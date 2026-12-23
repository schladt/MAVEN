"""Isolated unit and end-to-end tests for tools.maven.fence.

All tests run strictly against disposable temporary directories, disposable
SQLite databases, disposable subprocesses, disposable loopback HTTP servers,
and stateful fake launchctl/systemctl command runners. No real host state,
live profiles, credentials, or external services are touched.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import signal
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any
import unittest
from unittest.mock import patch
import hashlib
import plistlib

from tools.maven import fence


def _clear_immutable_recursive(root: Path) -> None:
    """Best-effort cleanup helper for temporary test directories on macOS."""
    if not root.exists():
        return
    has_chflags = sys.platform == "darwin" and hasattr(os, "chflags")
    for cur_root, dirs, files in os.walk(root, topdown=False):
        for name in files + dirs:
            p = Path(cur_root) / name
            try:
                st = os.lstat(p)
                if not stat.S_ISLNK(st.st_mode):
                    if has_chflags:
                        os.chflags(p, 0)
                    os.chmod(p, 0o700 if stat.S_ISDIR(st.st_mode) else 0o600)
            except OSError:
                pass


def _make_sqlite_db(path: Path, *, journal_mode: str = "WAL") -> Path:
    conn = sqlite3.connect(str(path))
    try:
        conn.execute(f"PRAGMA journal_mode={journal_mode}")
        conn.execute("CREATE TABLE records (id INTEGER PRIMARY KEY, val TEXT NOT NULL)")
        conn.execute("INSERT INTO records (id, val) VALUES (1, 'initial')")
        conn.commit()
    finally:
        conn.close()
    return path


class _FakeLaunchctlRunner:
    """Stateful in-memory launchctl simulator (never touches real host launchd)."""

    def __init__(self, *, loaded: bool = True, disabled: bool = False, available: bool = True) -> None:
        self.loaded = loaded
        self.disabled = disabled
        self.available = available
        self.calls: list[list[str]] = []

    def which(self, binary: str) -> str | None:
        if binary == "launchctl" and self.available:
            return "/fake/bin/launchctl"
        return None

    def run(self, argv: list[str], *, timeout: float = 15.0) -> fence.CommandResult:
        self.calls.append(list(argv))
        cmd = argv[1]
        if cmd == "print":
            if self.loaded:
                return fence.CommandResult(0, "state = running\npid = 4242\n", "")
            return fence.CommandResult(113, "", "Could not find service")
        if cmd == "print-disabled":
            state = "disabled" if self.disabled else "enabled"
            return fence.CommandResult(0, f'disabled services = {{\n\t"com.test.maven.writer" => {state}\n}}\n', "")
        if cmd == "disable":
            self.disabled = True
            return fence.CommandResult(0, "", "")
        if cmd == "enable":
            self.disabled = False
            return fence.CommandResult(0, "", "")
        if cmd == "bootout":
            self.loaded = False
            return fence.CommandResult(0, "", "")
        if cmd == "bootstrap":
            self.loaded = True
            return fence.CommandResult(0, "", "")
        return fence.CommandResult(1, "", f"unknown launchctl subcommand {cmd}")


class _FakeSystemctlRunner:
    """Stateful in-memory systemctl simulator (never touches real host systemd)."""

    def __init__(self, *, active: bool = True, masked: bool = False, exists: bool = True, available: bool = True) -> None:
        self.active = active
        self.masked = masked
        self.exists = exists
        self.available = available
        self.calls: list[list[str]] = []

    def which(self, binary: str) -> str | None:
        if binary == "systemctl" and self.available:
            return "/fake/bin/systemctl"
        return None

    def run(self, argv: list[str], *, timeout: float = 15.0) -> fence.CommandResult:
        self.calls.append(list(argv))
        args = argv[2:] if len(argv) > 2 and argv[1] == "--user" else argv[1:]
        cmd = args[0]
        if cmd == "show":
            if not self.exists:
                return fence.CommandResult(0, "LoadState=not-found\nActiveState=inactive\nMainPID=0\n", "")
            act = "active" if self.active else "inactive"
            ufs = "masked-runtime" if self.masked else "enabled"
            pid = "9911" if self.active else "0"
            return fence.CommandResult(
                0,
                f"LoadState=loaded\nActiveState={act}\nSubState={'running' if self.active else 'dead'}\n"
                f"MainPID={pid}\nUnitFileState={ufs}\nFragmentPath=/tmp/fake.service\n",
                "",
            )
        if cmd == "mask":
            self.masked = True
            return fence.CommandResult(0, "", "")
        if cmd == "unmask":
            self.masked = False
            return fence.CommandResult(0, "", "")
        if cmd == "stop":
            self.active = False
            return fence.CommandResult(0, "", "")
        if cmd == "start":
            if self.masked:
                return fence.CommandResult(1, "", "Unit is masked")
            self.active = True
            return fence.CommandResult(0, "", "")
        if cmd == "is-enabled":
            return fence.CommandResult(0 if not self.masked else 1, "masked-runtime\n" if self.masked else "enabled\n", "")
        if cmd == "is-active":
            return fence.CommandResult(0 if self.active else 3, "active\n" if self.active else "inactive\n", "")
        return fence.CommandResult(1, "", f"unknown systemctl cmd {cmd}")


class _BoundManager:
    """No host service commands. Reload consults the real disposable fragment."""
    args = "/disposable/python -m sample_dashboard"
    pid = 207004040
    active = True
    inhibited = False
    effective = True
    started = "Mon Sep 28 01:00:00 2026"
    fail = None
    unknown = False
    writer_after_stop = False

    def __init__(self, root, mac):
        self.mac = mac
        self.commands = []
        self.path = root / ("sample.plist" if mac else ".config/systemd/user/sample.service")
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.path.write_bytes(plistlib.dumps({"Label": "sample"}) if mac else b"[Service]\nExecStart=/disposable\n")
        self.target = dict(target_id="service", sqlite_targets=["db"],
                           definition_sha256=hashlib.sha256(self.path.read_bytes()).hexdigest(),
                           command_sha256=hashlib.sha256(self.args.encode()).hexdigest())
        if mac:
            self.target.update(kind="launchd_service", domain=f"gui/{os.geteuid()}", label="sample",
                               plist_path=str(self.path))
        else:
            self.target.update(kind="systemd_service", scope="user", unit=self.path.name, fragment_path=str(self.path))

    def which(self, binary):
        return "/disposable/" + binary

    def run(self, argv, *, timeout=15):
        cmd = argv[1 if self.mac else 2]
        self.commands.append(cmd)
        if self.fail == cmd:
            return fence.CommandResult(1, "", "manager unavailable")
        text = ""
        if cmd == "print-disabled":
            text = 'disabled services = {\n"sample" => ' + ("disabled" if self.inhibited else "enabled") + "\n}"
        elif cmd == "print":
            if not self.active:
                return fence.CommandResult(113, "", "Could not find service")
            text = f"\tpath = {self.path}\n\tstate = running\n\tpid = {self.pid}\n\t\tpid = 1\n"
        elif cmd == "show":
            fields = dict(Id=self.path.name, Names=self.path.name, DropInPaths="", Job="", NeedDaemonReload="no",
                          LoadState="masked" if self.inhibited else "loaded",
                          UnitFileState="masked" if self.inhibited else "enabled",
                          FragmentPath="" if self.inhibited else str(self.path),
                          ActiveState="active" if self.active else "inactive",
                          SubState="running" if self.active else "dead", MainPID=self.pid if self.active else 0)
            if self.unknown:
                del fields["MainPID"]
            text = "\n".join(f"{k}={v}" for k, v in fields.items())
        elif cmd == "daemon-reload":
            self.inhibited = self.effective and self.path.is_symlink() and os.readlink(self.path) == "/dev/null"
        elif cmd in ("disable", "enable"):
            self.inhibited = cmd == "disable"
        elif cmd in ("stop", "bootout"):
            assert self.inhibited
            self.active = False
        elif cmd in ("start", "bootstrap"):
            assert not self.inhibited
            self.active = True
            self.pid += 1
        else:
            raise AssertionError(argv)
        return fence.CommandResult(0, text, "")


class _DisposableCloudServer:
    """Real loopback HTTP server modeling a cloud writer control + write endpoint."""

    def __init__(self) -> None:
        self.state: dict[str, Any] = {
            "supports_freeze": True,
            "mode": "ready",
            "writable": True,
            "freeze_id": None,
            "etag": "etag-1",
            "generation": 1,
            "in_flight_writes": 0,
            "lie_accept_writes_when_frozen": False,
            "fail_thaw": False,
        }
        self._lock = threading.Lock()
        parent = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return

            def _send_json(self, code: int, payload: dict[str, Any], etag: str | None = None) -> None:
                raw = json.dumps(payload).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                if etag:
                    self.send_header("ETag", etag)
                self.end_headers()
                self.wfile.write(raw)

            def _read_json(self) -> dict[str, Any]:
                length = int(self.headers.get("Content-Length", "0"))
                if length <= 0:
                    return {}
                return json.loads(self.rfile.read(length).decode("utf-8"))

            def do_GET(self) -> None:
                with parent._lock:
                    if self.path == "/fence/status":
                        self._send_json(
                            200,
                            {
                                "supports_freeze": parent.state["supports_freeze"],
                                "mode": parent.state["mode"],
                                "writable": parent.state["writable"],
                                "freeze_id": parent.state["freeze_id"],
                                "etag": parent.state["etag"],
                                "generation": parent.state["generation"],
                                "in_flight_writes": parent.state["in_flight_writes"],
                            },
                            etag=parent.state["etag"],
                        )
                        return
                    self._send_json(404, {"error": "not_found"})

            def do_POST(self) -> None:
                body = self._read_json()
                with parent._lock:
                    if self.path == "/fence/freeze":
                        if_match = self.headers.get("If-Match")
                        if if_match and if_match != parent.state["etag"]:
                            self._send_json(412, {"error": "etag_mismatch"})
                            return
                        parent.state["mode"] = "maintenance"
                        parent.state["writable"] = False
                        parent.state["freeze_id"] = body.get("freeze_id")
                        parent.state["generation"] += 1
                        parent.state["etag"] = f"etag-{parent.state['generation']}"
                        self._send_json(
                            200,
                            {"mode": "maintenance", "etag": parent.state["etag"], "generation": parent.state["generation"]},
                            etag=parent.state["etag"],
                        )
                        return
                    if self.path == "/fence/thaw":
                        if parent.state["fail_thaw"]:
                            self._send_json(500, {"error": "injected_thaw_failure"})
                            return
                        if_match = self.headers.get("If-Match")
                        if if_match and if_match != parent.state["etag"]:
                            self._send_json(412, {"error": "etag_mismatch"})
                            return
                        parent.state["mode"] = body.get("restore_mode", "ready")
                        parent.state["writable"] = bool(body.get("restore_writable", True))
                        parent.state["freeze_id"] = None
                        parent.state["generation"] += 1
                        parent.state["etag"] = f"etag-{parent.state['generation']}"
                        self._send_json(200, {"mode": parent.state["mode"], "etag": parent.state["etag"]}, etag=parent.state["etag"])
                        return
                    if self.path == "/write":
                        if not parent.state["writable"] and not parent.state["lie_accept_writes_when_frozen"]:
                            self._send_json(423, {"error": "frozen_read_only", "freeze_id": parent.state["freeze_id"]})
                            return
                        self._send_json(200, {"written": True})
                        return
                    self._send_json(404, {"error": "not_found"})

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.url = f"http://127.0.0.1:{self._server.server_port}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=3)


class MavenFenceTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="hm_fence_test_")
        self.tmp = Path(self._tmp.name).resolve()
        self.state_dir = self.tmp / "fence_state"
        self._pids_to_cleanup: list[int] = []
        self._servers_to_cleanup: list[_DisposableCloudServer] = []

    def tearDown(self) -> None:
        for srv in self._servers_to_cleanup:
            try:
                srv.close()
            except Exception:
                pass
        # Stop any lock holders or disposable child processes recorded in receipts.
        if self.state_dir.exists():
            for fp in self.state_dir.glob("freeze-*.json"):
                try:
                    data = json.loads(fp.read_text(encoding="utf-8"))
                    for entry in data.get("frozen_targets") or []:
                        holder = (entry.get("enforcement") or {}).get("lock_holder")
                        if holder and holder.get("pid"):
                            self._pids_to_cleanup.append(int(holder["pid"]))
                except Exception:
                    pass
        for pid in self._pids_to_cleanup:
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass
        time.sleep(0.05)
        for pid in self._pids_to_cleanup:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
        _clear_immutable_recursive(self.tmp)
        self._tmp.cleanup()

    def _approved_scope(
        self,
        targets: list[dict[str, Any]],
        *,
        scope_id: str = "cutover-test-1",
        approval_key: bytes | None = None,
        change_window: dict[str, str] | None = None,
        rollback_decision_maker: str | None = "mike",
        rollback_limit: int | dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        scope: dict[str, Any] = {
            "schema_version": 1,
            "scope_id": scope_id,
            "operator": "mike",
            "targets": targets,
        }
        if rollback_decision_maker is not None:
            scope["rollback_decision_maker"] = rollback_decision_maker
        if rollback_limit is not None:
            scope["rollback_limit"] = rollback_limit
        if change_window is not None:
            scope["change_window"] = change_window
        scope["owner_approval"] = fence.build_approval(scope, approved_by="mike", approval_key=approval_key)
        return scope

    # ------------------------------------------------------------------
    # 1. Exact owner approval, anti-caller-boolean, and secret guards
    # ------------------------------------------------------------------

    def _bound_case(self, mac=False):
        manager = _BoundManager(self.tmp, mac)
        db = _make_sqlite_db(self.tmp / "sample.db")
        key = b"f" * 32
        opts = dict(platform_name="darwin" if mac else "linux", runner=manager)
        now = datetime.now(timezone.utc)
        scope = self._approved_scope([dict(target_id="db", kind="sqlite_db", db_path=str(db)), manager.target],
                                     change_window=dict(not_before=(now - timedelta(minutes=1)).isoformat(),
                                                        not_after=(now + timedelta(minutes=10)).isoformat()),
                                     rollback_limit=600, approval_key=key)
        original = fence._inspect_process

        def inspect(pid):
            if pid != manager.pid:
                return original(pid)
            if manager.active:
                return dict(uid=os.geteuid(), pid=pid, args=manager.args, lstart=manager.started)

        def holders(paths, **kwargs):
            if manager.active or manager.writer_after_stop:
                return [dict(pid=manager.pid, access="u", path=str(paths[-1]))]
            return []

        self.enterContext(patch.dict(os.environ, HOME=str(self.tmp)))
        self.enterContext(patch.object(fence, "_inspect_process", inspect))
        self.enterContext(patch.object(fence, "_find_open_file_holders", holders))
        self.manager, self.scope, self.opts, self.key = manager, scope, opts, key
        return manager

    def _bound_pf(self):
        return fence.preflight(self.scope, self.state_dir, approval_key=self.key, **self.opts)

    def _bound_freeze(self, pf=None):
        pf = pf or self._bound_pf()
        self.assertTrue(pf["passed"], pf["blockers"])
        return fence.freeze(self.scope, self.state_dir, preflight_id=pf["preflight_id"],
                            approval_key=self.key, **self.opts)

    def _bound_thaw(self, frz):
        return fence.thaw(self.scope, self.state_dir, frz["freeze_id"], approval_key=self.key, **self.opts)

    def _round_trip_bound(self, mac):
        mgr = self._bound_case(mac)
        original = mgr.path.stat()
        frz = self._bound_freeze()
        self.assertTrue(frz["passed"], frz["failed_targets"])
        self.assertFalse(mgr.active)
        if not mac:
            self.assertEqual(os.readlink(mgr.path), "/dev/null")
            self.assertNotIn("mask", mgr.commands)
        proof = fence.attest_host(self.scope, self.state_dir, frz["freeze_id"], approval_key=self.key,
                                  run_id="test", device_id="test", manifest="e" * 64, **self.opts)
        self.assertTrue(proof["live_verified"])
        thawed = self._bound_thaw(frz)
        self.assertTrue(thawed["passed"], thawed)
        self.assertEqual(mgr.path.stat().st_ino, original.st_ino)
        self.assertEqual(mgr.path.stat().st_mode, original.st_mode)
        self.assertFalse(list(mgr.path.parent.glob(".maven-fence-*")))
        self.assertTrue(mgr.active)
        self.assertFalse(mgr.inhibited)
        self.assertTrue(self._bound_thaw(frz)["passed"])
        self.assertEqual(mgr.commands.count("bootstrap" if mac else "start"), 1)

    def test_bound_user_service_empty_masked_fragment_after_reload_and_signed_attestation(self):
        self._round_trip_bound(False)

    def test_empty_loaded_fragment_blocks_preflight(self):
        mgr = self._bound_case()
        original = mgr.run

        def no_fragment(argv, **kw):
            result = original(argv, **kw)
            return fence.CommandResult(result.returncode, result.stdout.replace(str(mgr.path), ""), result.stderr)

        with patch.object(mgr, "run", no_fragment):
            self.assertFalse(self._bound_pf()["passed"])
        self.assertEqual(set(mgr.commands), {"show"})

    def test_empty_masked_fragment_requires_original_mask_after_reload(self):
        mgr = self._bound_case()
        original = mgr.run

        def replace_mask(argv, **kw):
            result = original(argv, **kw)
            if "daemon-reload" in argv:
                mgr.path.rename(mgr.path.with_name(".displaced"))
                mgr.path.symlink_to("/dev/null")
            return result

        with patch.object(mgr, "run", replace_mask):
            frz = self._bound_freeze()
        self.assertEqual(frz["status"], "partial_freeze")
        self.assertNotIn("stop", mgr.commands)
        self.assertFalse(self._bound_thaw(frz)["passed"])

    def test_bound_launch_agent_signed_attestation(self):
        self._round_trip_bound(True)

    def test_binding_never_includes_other_db_or_child_or_wrong_command(self):
        mgr = self._bound_case()
        db2 = _make_sqlite_db(self.tmp / "two.db")
        combined = self._approved_scope([*self.scope["targets"],
                                         dict(kind="sqlite_db", target_id="two", db_path=str(db2))],
                                        approval_key=self.key)
        pf = fence.preflight(combined, self.state_dir, approval_key=self.key, **self.opts)
        self.assertEqual([b["target_id"] for b in pf["blockers"]], ["two"])
        with patch.object(fence, "_find_open_file_holders", return_value=[dict(pid=mgr.pid+1, access="w")]):
            self.assertFalse(self._bound_pf()["passed"])
        mgr.args += " unexpected"
        self.assertFalse(self._bound_pf()["passed"])
        mgr.unknown = True
        self.assertFalse(self._bound_pf()["passed"])
        with self.assertRaises(fence.FenceError):
            fence.preflight(self._approved_scope(self.scope["targets"]), self.state_dir, **self.opts)

    def test_changed_start_identity_refuses_mutation(self):
        mgr = self._bound_case()
        pf = self._bound_pf()
        mgr.started += "new"
        self.assertFalse(self._bound_freeze(pf)["passed"])
        self.assertEqual(set(mgr.commands), {"show"})
        self.assertFalse(mgr.path.is_symlink())

    def test_ineffective_mask_refuses_stop_and_restores_original(self):
        mgr = self._bound_case()
        mgr.effective = False
        inode = mgr.path.stat().st_ino
        frz = self._bound_freeze()
        self.assertFalse(frz["passed"])
        self.assertNotIn("stop", mgr.commands)
        self.assertTrue(self._bound_thaw(frz)["passed"])
        self.assertEqual(mgr.path.stat().st_ino, inode)
        self.assertNotIn("start", mgr.commands)

    def test_interruption_after_exchange_uses_durable_inverse(self):
        mgr = self._bound_case()
        original = mgr.run

        def crash(argv, **kw):
            if "daemon-reload" in argv:
                raise KeyboardInterrupt()
            return original(argv, **kw)

        with patch.object(mgr, "run", crash), self.assertRaises(KeyboardInterrupt):
            self._bound_freeze()
        frz = json.loads(next(self.state_dir.glob("freeze-*.json")).read_text())
        self.assertEqual(frz["status"], "partial_freeze")
        self.assertTrue(mgr.path.is_symlink())
        self.assertTrue(self._bound_thaw(frz)["passed"])
        self.assertTrue(mgr.path.is_file())
        self.assertNotIn("stop", mgr.commands)

    def test_no_post_stop_pid_exception_and_no_false_verify(self):
        mgr = self._bound_case()
        mgr.writer_after_stop = True
        frz = self._bound_freeze()
        self.assertEqual(frz["failed_targets"][0]["target_id"], "db")
        self.assertFalse(fence.verify(self.state_dir, frz["freeze_id"], **self.opts)["passed"])
        self.assertTrue(self._bound_thaw(frz)["passed"])

    def test_verify_and_thaw_reject_fragment_drift(self):
        mgr = self._bound_case()
        frz = self._bound_freeze()
        self.assertTrue(frz["passed"], frz)
        slot = next(mgr.path.parent.glob(".maven-fence-*"))
        original = slot.read_bytes()
        slot.write_bytes(b"changed")
        self.assertFalse(fence.verify(self.state_dir, frz["freeze_id"], **self.opts)["passed"])
        with self.assertRaises(fence.FenceError):
            self._bound_thaw(frz)
        self.assertTrue(mgr.path.is_symlink())
        self.assertFalse(mgr.active)
        slot.write_bytes(original)
        self.assertTrue(self._bound_thaw(frz)["passed"])

    def test_launchctl_failure_is_not_proof_of_absence(self):
        mgr = self._bound_case(True)
        mgr.fail = "bootout"
        frz = self._bound_freeze()
        self.assertEqual(frz["status"], "partial_freeze")
        self.assertTrue(mgr.inhibited)
        mgr.fail = "print"
        self.assertFalse(self._bound_thaw(frz)["passed"])
        mgr.fail = None
        self.assertTrue(self._bound_thaw(frz)["passed"])
        self.assertFalse(mgr.inhibited)
        self.assertNotIn("bootstrap", mgr.commands)

    def test_resealed_journal_cannot_redirect_thaw(self):
        mgr = self._bound_case()
        mgr.fail = "daemon-reload"
        frz = self._bound_freeze()
        path = Path(frz["receipt_path"])
        state = json.loads(path.read_text())
        state["frozen_targets"][0]["pre_freeze_state"]["slot"] = "elsewhere"
        path.write_text(json.dumps(fence._seal_receipt(state)))
        with self.assertRaises(fence.FenceError):
            self._bound_thaw(frz)
        self.assertTrue(mgr.path.is_symlink())

    def test_exact_owner_approval_and_forbidden_caller_booleans(self) -> None:
        db = _make_sqlite_db(self.tmp / "app.db")
        key = b"test-approval-hmac-key-01"
        scope = self._approved_scope([{"target_id": "db-1", "kind": "sqlite_db", "db_path": str(db)}], approval_key=key)

        # Valid approval verifies cleanly.
        verified = fence.verify_owner_approval(scope, approval_key=key)
        self.assertEqual(verified["scope_digest"], fence.compute_scope_digest(scope))

        # Mutating a single character in target invalidates approval immediately.
        tampered = json.loads(json.dumps(scope))
        tampered["targets"][0]["db_path"] = str(self.tmp / "other.db")
        with self.assertRaises(fence.ScopeApprovalError):
            fence.verify_owner_approval(tampered, approval_key=key)

        # Wrong HMAC key fails closed.
        with self.assertRaises(fence.ScopeApprovalError):
            fence.verify_owner_approval(scope, approval_key=b"wrong-key")

        # Expired change window fails closed.
        past = datetime.now(timezone.utc) - timedelta(hours=2)
        expired_scope = self._approved_scope(
            [{"target_id": "db-1", "kind": "sqlite_db", "db_path": str(db)}],
            change_window={
                "not_before": (past - timedelta(hours=1)).isoformat(),
                "not_after": past.isoformat(),
            },
        )
        with self.assertRaises(fence.ScopeApprovalError):
            fence.verify_owner_approval(expired_scope)

        # Caller-claimed status booleans are rejected outright (never trusted!).
        for bad_flag in ("fenced", "stopped", "local_write_block", "owner_confirmed", "skip_preflight", "trust_marker", "synthetic"):
            bad_scope = {
                "schema_version": 1,
                "scope_id": "bad-bool",
                "operator": "mike",
                "targets": [{"target_id": "db-1", "kind": "sqlite_db", "db_path": str(db), bad_flag: True}],
            }
            with self.assertRaises(fence.FenceError):
                fence.compute_scope_digest(bad_scope)

        # Boolean owner_approval is rejected.
        bool_approval = {
            "schema_version": 1,
            "scope_id": "bool-app",
            "operator": "mike",
            "targets": [{"target_id": "db-1", "kind": "sqlite_db", "db_path": str(db)}],
            "owner_approval": True,
        }
        with self.assertRaises(fence.ScopeApprovalError):
            fence.verify_owner_approval(bool_approval)

        # Secrets and forbidden credential paths are rejected.
        secret_scope = {
            "schema_version": 1,
            "scope_id": "sec",
            "operator": "mike",
            "targets": [{"target_id": "c-1", "kind": "cloud_endpoint", "endpoint_url": "http://127.0.0.1:9", "api_key": "nope"}],
        }
        with self.assertRaises(fence.FenceError):
            fence.compute_scope_digest(secret_scope)

        cred_path_scope = self._approved_scope([{"target_id": "db-cred", "kind": "sqlite_db", "db_path": "/tmp/.aws/credentials.db"}])
        pf = fence.preflight(cred_path_scope, self.state_dir)
        self.assertFalse(pf["passed"])
        self.assertIn("forbidden credential path", pf["blockers"][0]["blocker"])

    # ------------------------------------------------------------------
    # 2. Symlink rejection across target, sidecar, intermediate dir, state_dir
    # ------------------------------------------------------------------

    def test_symlinks_rejected_everywhere(self) -> None:
        real_dir = self.tmp / "real"
        real_dir.mkdir()
        real_db = _make_sqlite_db(real_dir / "real.db")
        sym_db = self.tmp / "link.db"
        sym_db.symlink_to(real_db)

        sym_dir = self.tmp / "dir_link"
        sym_dir.symlink_to(real_dir)

        # 1. Symlink leaf DB -> blocked in preflight!
        s1 = self._approved_scope([{"target_id": "db-sym", "kind": "sqlite_db", "db_path": str(sym_db)}])
        pf1 = fence.preflight(s1, self.state_dir)
        self.assertFalse(pf1["passed"])
        self.assertIn("symlink_forbidden", pf1["blockers"][0]["blocker"])

        # 2. Symlink intermediate directory -> blocked in preflight!
        s2 = self._approved_scope([{"target_id": "db-dirsym", "kind": "sqlite_db", "db_path": str(sym_dir / "real.db")}])
        pf2 = fence.preflight(s2, self.state_dir)
        self.assertFalse(pf2["passed"])
        self.assertIn("symlink_forbidden", pf2["blockers"][0]["blocker"])

        # 3. Symlink WAL sidecar -> blocked in preflight!
        db_side = _make_sqlite_db(self.tmp / "side.db", journal_mode="DELETE")
        dummy = self.tmp / "dummy_wal"
        dummy.write_bytes(b"x")
        Path(str(db_side) + "-wal").symlink_to(dummy)
        s3 = self._approved_scope([{"target_id": "db-side", "kind": "sqlite_db", "db_path": str(db_side)}])
        pf3 = fence.preflight(s3, self.state_dir)
        self.assertFalse(pf3["passed"])
        self.assertIn("symlink_forbidden", pf3["blockers"][0]["blocker"])

        # 4. Symlink state_dir -> raises SymlinkError immediately!
        real_state = self.tmp / "real_state"
        real_state.mkdir(mode=0o700)
        sym_state = self.tmp / "sym_state"
        sym_state.symlink_to(real_state)
        s4 = self._approved_scope([{"target_id": "db-ok", "kind": "sqlite_db", "db_path": str(real_db)}])
        with self.assertRaises(fence.SymlinkError):
            fence.preflight(s4, sym_state)

    # ------------------------------------------------------------------
    # 3. Hold unsupported targets & cross-platform mechanisms
    # ------------------------------------------------------------------

    def test_hold_unsupported_targets_and_platforms(self) -> None:
        srv = _DisposableCloudServer()
        self._servers_to_cleanup.append(srv)
        srv.state["supports_freeze"] = False

        scope = self._approved_scope([
            {"target_id": "win-1", "kind": "windows_service", "name": "maven"},
            {"target_id": "sysd-on-mac", "kind": "systemd_service", "unit": "maven.service", "scope": "user"},
            {"target_id": "cloud-unsup", "kind": "cloud_endpoint", "endpoint_url": srv.url},
        ])
        pf = fence.preflight(scope, self.state_dir, platform_name="darwin")
        self.assertFalse(pf["passed"])
        self.assertEqual(pf["status"], "held_unsupported")
        self.assertEqual(len(pf["held_unsupported"]), 3)
        held_ids = {h["target_id"] for h in pf["held_unsupported"]}
        self.assertEqual(held_ids, {"win-1", "sysd-on-mac", "cloud-unsup"})

        # Attempting to freeze with a held preflight MUST fail closed.
        with self.assertRaises(fence.PreflightError):
            fence.freeze(scope, self.state_dir, preflight_id=pf["preflight_id"], platform_name="darwin")

        # launchd_service on Linux is also held_unsupported.
        s_linux = self._approved_scope([
            {"target_id": "ld-on-linux", "kind": "launchd_service", "domain": "gui/501", "label": "com.test.maven.writer"},
        ])
        pf_lin = fence.preflight(s_linux, self.state_dir, platform_name="linux")
        self.assertFalse(pf_lin["passed"])
        self.assertEqual(pf_lin["held_unsupported"][0]["target_id"], "ld-on-linux")

    # ------------------------------------------------------------------
    # 4. Real SQLite freeze (WAL & DELETE), no chmod-only proof, no marker trust
    # ------------------------------------------------------------------

    def test_sqlite_freeze_blocks_existing_and_new_writers_allows_ro_export_and_detects_holder_death(self) -> None:
        for mode in ("WAL", "DELETE"):
            with self.subTest(journal_mode=mode):
                db = _make_sqlite_db(self.tmp / f"legacy_{mode.lower()}.db", journal_mode=mode)

                # Open a rogue legacy connection BEFORE freeze and perform a read so FDs are open.
                rogue = sqlite3.connect(str(db), timeout=0.1)
                self.addCleanup(rogue.close)
                self.assertEqual(rogue.execute("SELECT id, val FROM records").fetchall(), [(1, "initial")])

                scope = self._approved_scope(
                    [{"target_id": f"db-{mode.lower()}", "kind": "sqlite_db", "db_path": str(db)}],
                    scope_id=f"scope-{mode.lower()}",
                )
                pf = fence.preflight(scope, self.state_dir)
                self.assertTrue(pf["passed"], pf)

                frz = fence.freeze(scope, self.state_dir, preflight_id=pf["preflight_id"])
                self.assertTrue(frz["passed"], frz)
                self.assertEqual(frz["status"], "frozen")

                # 1. Already-open rogue connection MUST be blocked from writing!
                with self.assertRaises(sqlite3.OperationalError):
                    rogue.execute("INSERT INTO records VALUES (2, 'rogue')")
                    rogue.commit()

                # 2. Fresh external process writer MUST be blocked!
                ext = subprocess.run(
                    [
                        sys.executable,
                        "-B",
                        "-c",
                        f"import sqlite3; c=sqlite3.connect({str(db)!r}, timeout=0.1); "
                        "c.execute('INSERT INTO records VALUES (3, \"ext\")'); c.commit()",
                    ],
                    capture_output=True,
                    text=True,
                )
                self.assertNotEqual(ext.returncode, 0)

                # 3. On macOS, replacement attack via os.replace MUST fail (UF_IMMUTABLE)!
                if sys.platform == "darwin":
                    fake = self.tmp / f"fake_{mode.lower()}.db"
                    fake.write_bytes(b"replaced")
                    with self.assertRaises(PermissionError):
                        os.replace(fake, db)

                # 4. Controlled read-only export STILL succeeds!
                ro = sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, timeout=0.5)
                try:
                    self.assertEqual(ro.execute("SELECT id, val FROM records").fetchall(), [(1, "initial")])
                finally:
                    ro.close()

                # 5. Live verify passes!
                ver1 = fence.verify(self.state_dir, frz["freeze_id"], scope=scope)
                self.assertTrue(ver1["passed"], ver1)

                # 6. NO CHMOD-ONLY PROOF / NO MARKER TRUST:
                # Kill the lock holder while chmod 0400 + UF_IMMUTABLE + freeze receipt remain intact!
                holder_pid = int(frz["frozen_targets"][0]["enforcement"]["lock_holder"]["pid"])
                os.kill(holder_pid, signal.SIGTERM)
                proc_ref = fence._SPAWNED_HOLDERS.pop(holder_pid, None)
                if proc_ref is not None:
                    proc_ref.wait(timeout=3)
                else:
                    time.sleep(0.2)
                ver2 = fence.verify(self.state_dir, frz["freeze_id"], scope=scope)
                self.assertFalse(ver2["passed"])
                self.assertTrue(
                    any("lock holder is no longer running" in f for d in ver2["drifted_targets"] for f in d["failures"]),
                    ver2,
                )

                # 7. Thaw restores permissions/flags cleanly and DB accepts writes again!
                thw = fence.thaw(scope, self.state_dir, frz["freeze_id"])
                self.assertTrue(thw["passed"], thw)
                c_after = sqlite3.connect(str(db), timeout=1.0)
                try:
                    c_after.execute("INSERT INTO records VALUES (4, 'post_thaw')")
                    c_after.commit()
                    rows = c_after.execute("SELECT id, val FROM records ORDER BY id").fetchall()
                    self.assertEqual(rows, [(1, "initial"), (4, "post_thaw")])
                finally:
                    c_after.close()

    def test_preflight_blocks_unaccounted_external_sqlite_writer(self) -> None:
        db = _make_sqlite_db(self.tmp / "busy.db")
        # Spawn a real external disposable writer holding an open RW handle on db.
        ext_proc = subprocess.Popen(
            [
                sys.executable,
                "-B",
                "-c",
                f"import sqlite3, time; c=sqlite3.connect({str(db)!r}); "
                "c.execute('INSERT INTO records VALUES (9, \"open\")'); c.commit(); "
                "print('READY', flush=True); time.sleep(30)",
            ],
            stdout=subprocess.PIPE,
            text=True,
        )
        self._pids_to_cleanup.append(ext_proc.pid)
        assert ext_proc.stdout is not None
        self.assertEqual(ext_proc.stdout.readline().strip(), "READY")
        try:
            scope = self._approved_scope([{"target_id": "db-busy", "kind": "sqlite_db", "db_path": str(db)}])
            pf = fence.preflight(scope, self.state_dir)
            self.assertFalse(pf["passed"], pf)
            self.assertTrue(any("unaccounted active process" in b["blocker"] for b in pf["blockers"]), pf)
        finally:
            if ext_proc.stdout is not None:
                ext_proc.stdout.close()
            ext_proc.terminate()
            ext_proc.wait(timeout=3)

    # ------------------------------------------------------------------
    # 5. Real disposable supervised process + respawn supervisor + SQLite
    # ------------------------------------------------------------------

    def test_supervised_process_stops_supervisor_and_worker_prevents_replacement_and_reverses(self) -> None:
        db = _make_sqlite_db(self.tmp / "svc.db")
        lock_file = self.tmp / "worker.lock"
        sup_pid_file = self.tmp / "supervisor.pid"
        wrk_pid_file = self.tmp / "worker.pid"
        launcher = self.tmp / "run_worker.sh"

        worker_py = self.tmp / "disposable_worker.py"
        worker_py.write_text(
            "import fcntl, os, signal, sqlite3, sys, time\n"
            "stop = False\n"
            "signal.signal(signal.SIGTERM, lambda s, f: globals().__setitem__('stop', True))\n"
            "lock_p, pid_p, db_p = sys.argv[1], sys.argv[2], sys.argv[3]\n"
            "fd = os.open(lock_p, os.O_CREAT | os.O_RDWR, 0o600)\n"
            "fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
            "open(pid_p, 'w').write(str(os.getpid()))\n"
            "conn = sqlite3.connect(db_p, timeout=0.5)\n"
            "n = 100\n"
            "while not stop:\n"
            "    conn.execute('INSERT OR REPLACE INTO records VALUES (?, ?)', (n, 'hb'))\n"
            "    conn.commit()\n"
            "    n += 1\n"
            "    time.sleep(0.05)\n"
            "conn.close()\n"
            "os.close(fd)\n",
            encoding="utf-8",
        )
        launcher.write_text(
            f"#!/bin/sh\nexec {sys.executable} -B {worker_py} {lock_file} {wrk_pid_file} {db}\n",
            encoding="utf-8",
        )
        os.chmod(launcher, 0o700)

        supervisor_py = self.tmp / "disposable_supervisor.py"
        supervisor_py.write_text(
            "import os, signal, subprocess, sys, time\n"
            "stop = False\n"
            "child = None\n"
            "def on_term(s, f):\n"
            "    global stop\n"
            "    stop = True\n"
            "signal.signal(signal.SIGTERM, on_term)\n"
            "sup_pid_p, launch_p = sys.argv[1], sys.argv[2]\n"
            "open(sup_pid_p, 'w').write(str(os.getpid()))\n"
            "while not stop:\n"
            "    if child is None or child.poll() is not None:\n"
            "        child = subprocess.Popen([launch_p])\n"
            "    time.sleep(0.05)\n"
            "if child is not None and child.poll() is None:\n"
            "    child.terminate()\n"
            "    try: child.wait(timeout=2)\n"
            "    except Exception: child.kill()\n",
            encoding="utf-8",
        )

        sup_proc = subprocess.Popen([sys.executable, "-B", str(supervisor_py), str(sup_pid_file), str(launcher)])
        self._pids_to_cleanup.append(sup_proc.pid)

        # Wait for supervisor and worker to start and write at least one heartbeat.
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if sup_pid_file.exists() and wrk_pid_file.exists() and lock_file.exists():
                ro = sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)
                cnt = ro.execute("SELECT COUNT(*) FROM records").fetchone()[0]
                ro.close()
                if cnt >= 2:
                    break
            time.sleep(0.05)
        self.assertTrue(wrk_pid_file.exists())

        scope = self._approved_scope([
            {
                "target_id": "svc-worker",
                "kind": "supervised_process",
                "supervisor_pid_file": str(sup_pid_file),
                "supervisor_match_cmdline": "disposable_supervisor.py",
                "pid_file": str(wrk_pid_file),
                "match_cmdline": "disposable_worker.py",
                "lock_path": str(lock_file),
                "launcher_path": str(launcher),
            },
            {
                "target_id": "db-svc",
                "kind": "sqlite_db",
                "db_path": str(db),
            },
        ])

        pf = fence.preflight(scope, self.state_dir)
        self.assertTrue(pf["passed"], pf)

        frz = fence.freeze(scope, self.state_dir, preflight_id=pf["preflight_id"])
        self.assertTrue(frz["passed"], frz)
        sup_proc.wait(timeout=3)

        # Replacement attempt 1: executing launcher MUST fail with PermissionError!
        with self.assertRaises(PermissionError):
            subprocess.Popen([str(launcher)])

        # Replacement attempt 2: invoking worker_py directly MUST fail flock!
        rep = subprocess.run(
            [sys.executable, "-B", str(worker_py), str(lock_file), str(wrk_pid_file), str(db)],
            capture_output=True,
            text=True,
            timeout=5,
        )
        self.assertNotEqual(rep.returncode, 0)
        self.assertIn("BlockingIOError", rep.stderr)

        # Live verify passes!
        ver = fence.verify(self.state_dir, frz["freeze_id"], scope=scope)
        self.assertTrue(ver["passed"], ver)

        # Thaw restores DB, launcher execute bit, and releases flock!
        thw = fence.thaw(scope, self.state_dir, frz["freeze_id"])
        self.assertTrue(thw["passed"], thw)
        self.assertTrue(os.access(launcher, os.X_OK))

    def test_no_broad_kill_and_wrong_pid_identity_blocked(self) -> None:
        lock_file = self.tmp / "p.lock"
        sleeper = subprocess.Popen([sys.executable, "-B", "-c", "import time; time.sleep(30)"])
        self._pids_to_cleanup.append(sleeper.pid)
        try:
            # 1. Broad kill field is blocked.
            s_broad = self._approved_scope([
                {
                    "target_id": "bad-broad",
                    "kind": "supervised_process",
                    "lock_path": str(lock_file),
                    "kill_pattern": "python*",
                }
            ])
            pf_b = fence.preflight(s_broad, self.state_dir)
            self.assertFalse(pf_b["passed"])
            self.assertTrue(any("broad kill" in b["blocker"] for b in pf_b["blockers"]), pf_b)

            # 2. PID without identity fingerprint is blocked.
            s_noid = self._approved_scope([
                {"target_id": "bad-noid", "kind": "supervised_process", "pid": sleeper.pid, "lock_path": str(lock_file)}
            ])
            pf_n = fence.preflight(s_noid, self.state_dir)
            self.assertFalse(pf_n["passed"])

            # 3. PID with mismatched cmdline is blocked (and sleeper stays alive!).
            s_wrong = self._approved_scope([
                {
                    "target_id": "bad-wrong",
                    "kind": "supervised_process",
                    "pid": sleeper.pid,
                    "match_cmdline": "maven_collector_never_matches",
                    "lock_path": str(lock_file),
                }
            ])
            pf_w = fence.preflight(s_wrong, self.state_dir)
            self.assertFalse(pf_w["passed"])
            self.assertIsNone(sleeper.poll())
        finally:
            sleeper.terminate()
            sleeper.wait(timeout=3)

    # ------------------------------------------------------------------
    # 6. macOS launchd & Linux systemd (disposable runners, zero real host changes)
    # ------------------------------------------------------------------

    def test_launchd_and_systemd_freeze_verify_drift_and_thaw(self) -> None:
        # macOS launchd
        plist = self.tmp / "com.test.maven.writer.plist"
        plist.write_text("<plist><dict><key>Label</key><string>com.test.maven.writer</string></dict></plist>\n", encoding="utf-8")
        ld_runner = _FakeLaunchctlRunner(loaded=True, disabled=False)
        ld_scope = self._approved_scope([
            {
                "target_id": "ld-1",
                "kind": "launchd_service",
                "domain": "gui/501",
                "label": "com.test.maven.writer",
                "plist_path": str(plist),
            }
        ])
        pf_ld = fence.preflight(ld_scope, self.state_dir, runner=ld_runner, platform_name="darwin")
        self.assertTrue(pf_ld["passed"], pf_ld)
        frz_ld = fence.freeze(ld_scope, self.state_dir, preflight_id=pf_ld["preflight_id"], runner=ld_runner, platform_name="darwin")
        self.assertTrue(frz_ld["passed"], frz_ld)
        self.assertTrue(ld_runner.disabled)
        self.assertFalse(ld_runner.loaded)
        self.assertTrue(fence.verify(self.state_dir, frz_ld["freeze_id"], runner=ld_runner, platform_name="darwin")["passed"])

        # Simulate external re-enable drift -> verify detects it!
        ld_runner.disabled = False
        self.assertFalse(fence.verify(self.state_dir, frz_ld["freeze_id"], runner=ld_runner, platform_name="darwin")["passed"])
        ld_runner.disabled = True

        thw_ld = fence.thaw(ld_scope, self.state_dir, frz_ld["freeze_id"], runner=ld_runner, platform_name="darwin")
        self.assertTrue(thw_ld["passed"], thw_ld)
        self.assertFalse(ld_runner.disabled)
        self.assertTrue(ld_runner.loaded)

        # Linux systemd
        sd_runner = _FakeSystemctlRunner(active=True, masked=False)
        sd_scope = self._approved_scope(
            [{"target_id": "sd-1", "kind": "systemd_service", "unit": "maven-collector.service", "scope": "user"}],
            scope_id="scope-linux",
        )
        pf_sd = fence.preflight(sd_scope, self.state_dir, runner=sd_runner, platform_name="linux")
        self.assertTrue(pf_sd["passed"], pf_sd)
        frz_sd = fence.freeze(sd_scope, self.state_dir, preflight_id=pf_sd["preflight_id"], runner=sd_runner, platform_name="linux")
        self.assertTrue(frz_sd["passed"], frz_sd)
        self.assertTrue(sd_runner.masked)
        self.assertFalse(sd_runner.active)
        self.assertTrue(fence.verify(self.state_dir, frz_sd["freeze_id"], runner=sd_runner, platform_name="linux")["passed"])

        # Drift: someone unmasks unit -> verify fails!
        sd_runner.masked = False
        self.assertFalse(fence.verify(self.state_dir, frz_sd["freeze_id"], runner=sd_runner, platform_name="linux")["passed"])
        sd_runner.masked = True

        thw_sd = fence.thaw(sd_scope, self.state_dir, frz_sd["freeze_id"], runner=sd_runner, platform_name="linux")
        self.assertTrue(thw_sd["passed"], thw_sd)
        self.assertFalse(sd_runner.masked)
        self.assertTrue(sd_runner.active)

    # ------------------------------------------------------------------
    # 7. Cron file freeze, live verify, and exact byte-for-byte thaw
    # ------------------------------------------------------------------

    def test_cron_file_narrow_freeze_and_exact_reversal(self) -> None:
        cron_p = self.tmp / "maven.cron"
        original = (
            "# Unrelated header\n"
            "*/5 * * * * /usr/local/bin/unrelated-job\n"
            "*/10 * * * * /opt/maven/bin/legacy-collector --sync\n"
        )
        cron_p.write_text(original, encoding="utf-8")

        scope = self._approved_scope([
            {"target_id": "cron-1", "kind": "cron_file", "cron_path": str(cron_p), "match_entries": ["legacy-collector"]}
        ])
        pf = fence.preflight(scope, self.state_dir)
        self.assertTrue(pf["passed"], pf)
        frz = fence.freeze(scope, self.state_dir, preflight_id=pf["preflight_id"])
        self.assertTrue(frz["passed"], frz)

        frozen_text = cron_p.read_text(encoding="utf-8")
        self.assertIn("*/5 * * * * /usr/local/bin/unrelated-job", frozen_text)
        self.assertIn("# MAVEN-FENCE-FROZEN:", frozen_text)
        self.assertTrue(fence.verify(self.state_dir, frz["freeze_id"], scope=scope)["passed"])

        thw = fence.thaw(scope, self.state_dir, frz["freeze_id"])
        self.assertTrue(thw["passed"], thw)
        self.assertEqual(cron_p.read_text(encoding="utf-8"), original)

    # ------------------------------------------------------------------
    # 8. Real loopback cloud endpoint freeze, write probe, no marker trust
    # ------------------------------------------------------------------

    def test_cloud_endpoint_live_freeze_write_probe_and_lying_status_rejection(self) -> None:
        srv = _DisposableCloudServer()
        self._servers_to_cleanup.append(srv)

        scope = self._approved_scope([{"target_id": "cloud-1", "kind": "cloud_endpoint", "endpoint_url": srv.url}])

        # In-flight writes block preflight!
        srv.state["in_flight_writes"] = 2
        pf_busy = fence.preflight(scope, self.state_dir)
        self.assertFalse(pf_busy["passed"])
        srv.state["in_flight_writes"] = 0

        pf = fence.preflight(scope, self.state_dir)
        self.assertTrue(pf["passed"], pf)

        # If server lies (claims writable=False in status but still accepts POST /write), freeze MUST fail!
        srv.state["lie_accept_writes_when_frozen"] = True
        frz_lie = fence.freeze(scope, self.state_dir, preflight_id=pf["preflight_id"])
        self.assertFalse(frz_lie["passed"])
        self.assertIn("write probe was NOT rejected", frz_lie["failed_targets"][0]["error"])

        # Reset server to honest freeze behavior and run clean freeze -> verify -> drift -> thaw.
        srv.state["lie_accept_writes_when_frozen"] = False
        srv.state["writable"] = True
        srv.state["mode"] = "ready"
        srv.state["freeze_id"] = None

        pf2 = fence.preflight(scope, self.state_dir)
        frz = fence.freeze(scope, self.state_dir, preflight_id=pf2["preflight_id"])
        self.assertTrue(frz["passed"], frz)
        self.assertTrue(fence.verify(self.state_dir, frz["freeze_id"], scope=scope)["passed"])

        # If cloud flips back to writable while freeze receipt stays on disk, verify detects drift!
        srv.state["writable"] = True
        self.assertFalse(fence.verify(self.state_dir, frz["freeze_id"], scope=scope)["passed"])
        srv.state["writable"] = False

        thw = fence.thaw(scope, self.state_dir, frz["freeze_id"])
        self.assertTrue(thw["passed"], thw)
        self.assertTrue(srv.state["writable"])

        # Plaintext non-loopback HTTP URL is rejected.
        bad_url_scope = self._approved_scope(
            [{"target_id": "cloud-http", "kind": "cloud_endpoint", "endpoint_url": "http://example.com/api"}]
        )
        self.assertFalse(fence.preflight(bad_url_scope, self.state_dir)["passed"])

    # ------------------------------------------------------------------
    # 9. Thaw partial failure & safe idempotent retry
    # ------------------------------------------------------------------

    def test_thaw_partial_failure_and_idempotent_retry(self) -> None:
        db = _make_sqlite_db(self.tmp / "multi.db")
        cron_p = self.tmp / "multi.cron"
        cron_p.write_text("0 * * * * /opt/maven/bin/sync\n", encoding="utf-8")
        srv = _DisposableCloudServer()
        self._servers_to_cleanup.append(srv)

        scope = self._approved_scope([
            {"target_id": "db-1", "kind": "sqlite_db", "db_path": str(db)},
            {"target_id": "cron-1", "kind": "cron_file", "cron_path": str(cron_p), "match_entries": ["/opt/maven/bin/sync"]},
            {"target_id": "cloud-1", "kind": "cloud_endpoint", "endpoint_url": srv.url},
        ])
        pf = fence.preflight(scope, self.state_dir)
        self.assertTrue(pf["passed"], pf)
        frz = fence.freeze(scope, self.state_dir, preflight_id=pf["preflight_id"])
        self.assertTrue(frz["passed"], frz)

        # Inject failure ONLY on cloud thaw -> partial_failure!
        srv.state["fail_thaw"] = True
        thw1 = fence.thaw(scope, self.state_dir, frz["freeze_id"])
        self.assertFalse(thw1["passed"])
        self.assertEqual(thw1["status"], "partial_failure")
        self.assertEqual(thw1["thawed_target_ids"], ["cron-1", "db-1"])
        self.assertEqual(thw1["remaining_fenced_target_ids"], ["cloud-1"])
        self.assertEqual(len(thw1["failed_targets"]), 1)
        self.assertEqual(thw1["failed_targets"][0]["target_id"], "cloud-1")

        # Fix cloud endpoint and retry thaw -> already-thawed targets skipped, cloud-1 thawed!
        srv.state["fail_thaw"] = False
        thw2 = fence.thaw(scope, self.state_dir, frz["freeze_id"])
        self.assertTrue(thw2["passed"], thw2)
        self.assertEqual(thw2["status"], "thawed")
        self.assertEqual(thw2["already_thawed_target_ids"], ["cron-1", "db-1"])
        self.assertEqual([t["target_id"] for t in thw2["thawed_this_run"]], ["cloud-1"])
        self.assertEqual(thw2["remaining_fenced_target_ids"], [])
        self.assertTrue(srv.state["writable"])

    # ------------------------------------------------------------------
    # 10. Operator module CLI end-to-end + receipt tamper detection
    # ------------------------------------------------------------------

    def test_operator_cli_end_to_end_and_receipt_tamper_detection(self) -> None:
        db = _make_sqlite_db(self.tmp / "cli.db")
        srv = _DisposableCloudServer()
        self._servers_to_cleanup.append(srv)

        scope_path = self.tmp / "scope.json"
        raw_scope = {
            "schema_version": 1,
            "scope_id": "cli-cutover-1",
            "operator": "mike",
            "targets": [
                {"target_id": "db-cli", "kind": "sqlite_db", "db_path": str(db)},
                {"target_id": "cloud-cli", "kind": "cloud_endpoint", "endpoint_url": srv.url},
            ],
        }
        scope_path.write_text(json.dumps(raw_scope), encoding="utf-8")

        def run_cli(*cli_args: str) -> tuple[int, dict[str, Any]]:
            proc = subprocess.run(
                [sys.executable, "-B", "-m", "tools.maven.fence", *cli_args],
                capture_output=True,
                text=True,
                env=fence._child_env(),
                timeout=20,
            )
            return proc.returncode, json.loads(proc.stdout)

        # 1. scope-digest
        rc, dig = run_cli("scope-digest", "--scope", str(scope_path))
        self.assertEqual(rc, 0, dig)
        raw_scope["owner_approval"] = fence.build_approval(raw_scope, approved_by="mike")
        self.assertEqual(raw_scope["owner_approval"]["scope_digest"], dig["scope_digest"])
        scope_path.write_text(json.dumps(raw_scope), encoding="utf-8")

        # 2. preflight
        rc, pf = run_cli("preflight", "--scope", str(scope_path), "--state-dir", str(self.state_dir))
        self.assertEqual(rc, 0, pf)
        self.assertTrue(pf["passed"])

        # 3. freeze
        rc, frz = run_cli(
            "freeze",
            "--scope", str(scope_path),
            "--state-dir", str(self.state_dir),
            "--preflight-id", pf["preflight_id"],
        )
        self.assertEqual(rc, 0, frz)
        self.assertTrue(frz["passed"])

        # After CLI freeze exits, the detached lock holder still blocks writes!
        blocked_write = subprocess.run(
            [
                sys.executable,
                "-B",
                "-c",
                f"import sqlite3; c=sqlite3.connect({str(db)!r}, timeout=0.1); "
                "c.execute('INSERT INTO records VALUES (77, \"blocked\")'); c.commit()",
            ],
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(blocked_write.returncode, 0)

        # 4. verify (live)
        rc, ver = run_cli("verify", "--state-dir", str(self.state_dir), "--freeze-id", frz["freeze_id"], "--scope", str(scope_path))
        self.assertEqual(rc, 0, ver)
        self.assertTrue(ver["live_verified"])
        self.assertTrue(ver["passed"])

        # 5. status (explicitly NOT live proof)
        rc, st = run_cli("status", "--state-dir", str(self.state_dir), "--freeze-id", frz["freeze_id"])
        self.assertEqual(rc, 0, st)
        self.assertFalse(st["live_verified"])

        # 6. thaw
        rc, thw = run_cli("thaw", "--scope", str(scope_path), "--state-dir", str(self.state_dir), "--freeze-id", frz["freeze_id"])
        self.assertEqual(rc, 0, thw)
        self.assertTrue(thw["passed"])

        # After CLI thaw exits, writes succeed again!
        c_ok = sqlite3.connect(str(db), timeout=1.0)
        try:
            c_ok.execute("INSERT INTO records VALUES (78, 'ok_after_cli_thaw')")
            c_ok.commit()
        finally:
            c_ok.close()

        # 7. Tampering with freeze receipt digest is detected!
        frz_file = self.state_dir / f"freeze-{frz['freeze_id']}.json"
        doc = json.loads(frz_file.read_text(encoding="utf-8"))
        doc["approved_by"] = "attacker"
        frz_file.write_text(json.dumps(doc), encoding="utf-8")
        rc, bad_st = run_cli("status", "--state-dir", str(self.state_dir), "--freeze-id", frz["freeze_id"])
        self.assertEqual(rc, 2)
        self.assertIn("receipt_digest mismatch", bad_st["error"])

    def test_partial_freeze_rollback_and_preflight_thaw_scope_mismatch_guards(self) -> None:
        cron_p = self.tmp / "rb.cron"
        original = "*/5 * * * * /opt/maven/bin/legacy-sync\n"
        cron_p.write_text(original, encoding="utf-8")
        srv = _DisposableCloudServer()
        self._servers_to_cleanup.append(srv)

        scope = self._approved_scope([
            {"target_id": "cron-rb", "kind": "cron_file", "cron_path": str(cron_p), "match_entries": ["legacy-sync"]},
            {"target_id": "cloud-rb", "kind": "cloud_endpoint", "endpoint_url": srv.url},
        ])
        pf = fence.preflight(scope, self.state_dir)
        self.assertTrue(pf["passed"], pf)

        # Re-approving a modified scope without re-running preflight MUST fail closed!
        changed_scope = self._approved_scope(
            [{"target_id": "cron-rb", "kind": "cron_file", "cron_path": str(cron_p), "match_entries": ["legacy-sync"]}],
            scope_id=scope["scope_id"],
        )
        with self.assertRaises(fence.PreflightError):
            fence.freeze(changed_scope, self.state_dir, preflight_id=pf["preflight_id"])

        # Force cloud_endpoint freeze to fail AFTER cron-rb froze; rollback_on_failure restores cron-rb!
        srv.state["lie_accept_writes_when_frozen"] = True
        frz = fence.freeze(
            scope,
            self.state_dir,
            preflight_id=pf["preflight_id"],
            rollback_on_failure=True,
        )
        self.assertFalse(frz["passed"])
        self.assertEqual(frz["status"], "partial_freeze")
        self.assertTrue(frz["rollback"]["passed"])
        self.assertEqual(cron_p.read_text(encoding="utf-8"), original)

        # Thaw with mismatched scope MUST fail closed!
        with self.assertRaises(fence.ScopeApprovalError):
            fence.thaw(changed_scope, self.state_dir, frz["freeze_id"])

    # ------------------------------------------------------------------
    # 11. Signed host readiness attestation & off-device validation
    # ------------------------------------------------------------------

    def _active_window(self, base: datetime | None = None, *, minutes: int = 30) -> dict[str, str]:
        now = base or datetime.now(timezone.utc)
        return {
            "not_before": (now - timedelta(minutes=5)).isoformat(),
            "not_after": (now + timedelta(minutes=minutes)).isoformat(),
        }

    def test_attest_host_and_off_device_validate_host_roundtrip(self) -> None:
        key = b"disposable-test-operator-hmac-key-32b!"
        manifest = "a" * 64
        run_id = "cutover-run-2026-12-22"
        device_id = "dev-mac-disposable-01"
        now = datetime.now(timezone.utc)

        db = _make_sqlite_db(self.tmp / "ready.db")
        plist = self.tmp / "com.test.maven.writer.plist"
        plist.write_text("<plist><dict><key>Label</key><string>com.test.maven.writer</string></dict></plist>\n", encoding="utf-8")
        ld_runner = _FakeLaunchctlRunner(loaded=True, disabled=False)
        srv = _DisposableCloudServer()
        self._servers_to_cleanup.append(srv)

        scope = self._approved_scope(
            [
                {"target_id": "db-1", "kind": "sqlite_db", "db_path": str(db)},
                {
                    "target_id": "ld-1",
                    "kind": "launchd_service",
                    "domain": "gui/501",
                    "label": "com.test.maven.writer",
                    "plist_path": str(plist),
                },
                {"target_id": "cloud-1", "kind": "cloud_endpoint", "endpoint_url": srv.url},
            ],
            scope_id="prod-readiness-test-1",
            approval_key=key,
            change_window=self._active_window(now),
            rollback_decision_maker="mike",
            rollback_limit={"max_rollback_seconds": 900, "max_loss_seconds": 0},
        )

        pf = fence.preflight(scope, self.state_dir, approval_key=key, runner=ld_runner, platform_name="darwin", now=now)
        self.assertTrue(pf["passed"], pf)
        frz = fence.freeze(
            scope,
            self.state_dir,
            preflight_id=pf["preflight_id"],
            approval_key=key,
            runner=ld_runner,
            platform_name="darwin",
            now=now,
        )
        self.assertTrue(frz["passed"], frz)

        att = fence.attest_host(
            scope,
            self.state_dir,
            frz["freeze_id"],
            run_id=run_id,
            manifest=manifest,
            device_id=device_id,
            approval_key=key,
            runner=ld_runner,
            platform_name="darwin",
            now=now,
        )
        self.assertEqual(att["signature_alg"], "HMAC-SHA256")
        self.assertTrue(att["live_verified"])
        self.assertEqual(att["ttl_seconds"], 180)
        self.assertEqual(att["approved_target_ids"], ["cloud-1", "db-1", "ld-1"])
        self.assertEqual(att["verified_target_ids"], ["cloud-1", "db-1", "ld-1"])
        self.assertEqual(att["sqlite_target_ids"], ["db-1"])
        self.assertEqual(att["process_stop_authority_target_ids"], ["ld-1"])
        self.assertEqual(len(att["readonly_snapshots"]), 1)
        self.assertTrue(att["readonly_snapshots"][0]["readonly_export_ok"])
        self.assertTrue(att["readonly_snapshots"][0]["write_blocked"])

        # Confirm controlled read-only export still reads committed rows while fenced.
        ro = sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, timeout=0.5)
        try:
            self.assertEqual(ro.execute("SELECT id, val FROM records").fetchall(), [(1, "initial")])
        finally:
            ro.close()

        # Round-trip JSON and verify off-device with ZERO filesystem/state_dir access.
        wire = json.loads(json.dumps(att))
        thw = fence.thaw(scope, self.state_dir, frz["freeze_id"], approval_key=key, runner=ld_runner, platform_name="darwin", now=now)
        self.assertTrue(thw["passed"], thw)
        for p in list(self.state_dir.iterdir()):
            p.unlink()

        validated = fence.validate_host(
            wire,
            run_id=run_id,
            manifest=manifest,
            device_id=device_id,
            approval_key=key,
            expected_scope_digest=fence.compute_scope_digest(scope),
            expected_freeze_id=frz["freeze_id"],
            now=now + timedelta(seconds=30),
        )
        self.assertTrue(validated["valid"])
        self.assertEqual(validated["freeze_id"], frz["freeze_id"])
        self.assertEqual(validated["manifest"], manifest)
        self.assertEqual(validated["verified_target_ids"], ["cloud-1", "db-1", "ld-1"])
        self.assertEqual(validated["readonly_snapshots"][0]["target_id"], "db-1")

    def test_attest_host_governance_key_ttl_and_authority_gates(self) -> None:
        key = b"disposable-test-operator-hmac-key-32b!"
        manifest = "b" * 64
        run_id = "run-gates-1"
        device_id = "dev-mac-02"
        now = datetime.now(timezone.utc)

        db = _make_sqlite_db(self.tmp / "gates.db")
        cron_p = self.tmp / "gates.cron"
        cron_p.write_text("*/5 * * * * /opt/maven/bin/legacy-sync\n", encoding="utf-8")
        plist = self.tmp / "com.test.maven.writer.plist"
        plist.write_text("<plist><dict/></plist>\n", encoding="utf-8")
        ld_runner = _FakeLaunchctlRunner(loaded=True, disabled=False)

        # 1. Missing process stop authority (sqlite_db + cron_file only) MUST fail!
        scope_no_proc = self._approved_scope(
            [
                {"target_id": "db-1", "kind": "sqlite_db", "db_path": str(db)},
                {"target_id": "cron-1", "kind": "cron_file", "cron_path": str(cron_p), "match_entries": ["legacy-sync"]},
            ],
            scope_id="no-proc-auth",
            approval_key=key,
            change_window=self._active_window(now),
            rollback_decision_maker="mike",
            rollback_limit=600,
        )
        pf1 = fence.preflight(scope_no_proc, self.state_dir, approval_key=key, now=now)
        frz1 = fence.freeze(scope_no_proc, self.state_dir, preflight_id=pf1["preflight_id"], approval_key=key, now=now)
        self.assertTrue(frz1["passed"])
        try:
            with self.assertRaises(fence.HostAttestationError) as ctx:
                fence.attest_host(
                    scope_no_proc,
                    self.state_dir,
                    frz1["freeze_id"],
                    run_id=run_id,
                    manifest=manifest,
                    device_id=device_id,
                    approval_key=key,
                    now=now,
                )
            self.assertIn("process stop authority", str(ctx.exception))
        finally:
            fence.thaw(scope_no_proc, self.state_dir, frz1["freeze_id"], approval_key=key, now=now)

        # 2. supervised_process with lock_path ONLY (no PID/pid_file selector) does NOT count as process stop authority!
        lock_only = self.tmp / "only.lock"
        scope_lock_only = self._approved_scope(
            [
                {"target_id": "db-1", "kind": "sqlite_db", "db_path": str(db)},
                {"target_id": "proc-lock", "kind": "supervised_process", "lock_path": str(lock_only)},
            ],
            scope_id="lock-only-auth",
            approval_key=key,
            change_window=self._active_window(now),
            rollback_decision_maker="mike",
            rollback_limit=600,
        )
        pf_lo = fence.preflight(scope_lock_only, self.state_dir, approval_key=key, now=now)
        frz_lo = fence.freeze(scope_lock_only, self.state_dir, preflight_id=pf_lo["preflight_id"], approval_key=key, now=now)
        self.assertTrue(frz_lo["passed"])
        try:
            with self.assertRaises(fence.HostAttestationError):
                fence.attest_host(
                    scope_lock_only,
                    self.state_dir,
                    frz_lo["freeze_id"],
                    run_id=run_id,
                    manifest=manifest,
                    device_id=device_id,
                    approval_key=key,
                    now=now,
                )
        finally:
            fence.thaw(scope_lock_only, self.state_dir, frz_lo["freeze_id"], approval_key=key, now=now)

        # 3. Missing sqlite_db (launchd_service only) MUST fail!
        scope_no_db = self._approved_scope(
            [{
                "target_id": "ld-1",
                "kind": "launchd_service",
                "domain": "gui/501",
                "label": "com.test.maven.writer",
                "plist_path": str(plist),
            }],
            scope_id="no-sqlite",
            approval_key=key,
            change_window=self._active_window(now),
            rollback_decision_maker="mike",
            rollback_limit=600,
        )
        pf_ndb = fence.preflight(scope_no_db, self.state_dir, approval_key=key, runner=ld_runner, platform_name="darwin", now=now)
        frz_ndb = fence.freeze(
            scope_no_db, self.state_dir, preflight_id=pf_ndb["preflight_id"], approval_key=key, runner=ld_runner, platform_name="darwin", now=now
        )
        try:
            with self.assertRaises(fence.HostAttestationError) as ctx:
                fence.attest_host(
                    scope_no_db,
                    self.state_dir,
                    frz_ndb["freeze_id"],
                    run_id=run_id,
                    manifest=manifest,
                    device_id=device_id,
                    approval_key=key,
                    runner=ld_runner,
                    platform_name="darwin",
                    now=now,
                )
            self.assertIn("sqlite_db", str(ctx.exception))
        finally:
            fence.thaw(scope_no_db, self.state_dir, frz_ndb["freeze_id"], approval_key=key, runner=ld_runner, platform_name="darwin", now=now)

        # 4. Missing governance fields, short key, bad manifest, TTL > 180s, and live drift all fail!
        scope_missing_rb = self._approved_scope(
            [
                {"target_id": "db-1", "kind": "sqlite_db", "db_path": str(db)},
                {
                    "target_id": "ld-1",
                    "kind": "launchd_service",
                    "domain": "gui/501",
                    "label": "com.test.maven.writer",
                    "plist_path": str(plist),
                },
            ],
            scope_id="missing-rblimit",
            approval_key=key,
            change_window=self._active_window(now),
            rollback_decision_maker="mike",
            rollback_limit=None,
        )
        pf_m = fence.preflight(scope_missing_rb, self.state_dir, approval_key=key, runner=ld_runner, platform_name="darwin", now=now)
        frz_m = fence.freeze(
            scope_missing_rb, self.state_dir, preflight_id=pf_m["preflight_id"], approval_key=key, runner=ld_runner, platform_name="darwin", now=now
        )
        try:
            # Missing rollback_limit
            with self.assertRaises(fence.HostAttestationError):
                fence.attest_host(
                    scope_missing_rb, self.state_dir, frz_m["freeze_id"],
                    run_id=run_id, manifest=manifest, device_id=device_id, approval_key=key,
                    runner=ld_runner, platform_name="darwin", now=now,
                )
            # Short approval_key (< 32 bytes)
            with self.assertRaises(fence.ScopeApprovalError):
                fence.attest_host(
                    scope_missing_rb, self.state_dir, frz_m["freeze_id"],
                    run_id=run_id, manifest=manifest, device_id=device_id, approval_key=b"too-short-key",
                    runner=ld_runner, platform_name="darwin", now=now,
                )
            # Invalid manifest (not 64 lowercase hex)
            with self.assertRaises(fence.FenceError):
                fence.attest_host(
                    scope_missing_rb, self.state_dir, frz_m["freeze_id"],
                    run_id=run_id, manifest="NOTHEX" * 10, device_id=device_id, approval_key=key,
                    runner=ld_runner, platform_name="darwin", now=now,
                )
            # TTL > 180s
            with self.assertRaises(fence.HostAttestationError):
                fence.attest_host(
                    scope_missing_rb, self.state_dir, frz_m["freeze_id"],
                    run_id=run_id, manifest=manifest, device_id=device_id, approval_key=key,
                    ttl_seconds=181, runner=ld_runner, platform_name="darwin", now=now,
                )
        finally:
            fence.thaw(scope_missing_rb, self.state_dir, frz_m["freeze_id"], approval_key=key, runner=ld_runner, platform_name="darwin", now=now)

        # 5. Live drift detection & capping expires_at to change_window.not_after
        short_window = {
            "not_before": (now - timedelta(seconds=10)).isoformat(),
            "not_after": (now + timedelta(seconds=60)).isoformat(),
        }
        scope_ok = self._approved_scope(
            [
                {"target_id": "db-1", "kind": "sqlite_db", "db_path": str(db)},
                {
                    "target_id": "ld-1",
                    "kind": "launchd_service",
                    "domain": "gui/501",
                    "label": "com.test.maven.writer",
                    "plist_path": str(plist),
                },
            ],
            scope_id="cap-window-and-drift",
            approval_key=key,
            change_window=short_window,
            rollback_decision_maker="mike",
            rollback_limit=300,
        )
        pf_ok = fence.preflight(scope_ok, self.state_dir, approval_key=key, runner=ld_runner, platform_name="darwin", now=now)
        frz_ok = fence.freeze(
            scope_ok, self.state_dir, preflight_id=pf_ok["preflight_id"], approval_key=key, runner=ld_runner, platform_name="darwin", now=now
        )
        try:
            att = fence.attest_host(
                scope_ok, self.state_dir, frz_ok["freeze_id"],
                run_id=run_id, manifest=manifest, device_id=device_id, approval_key=key,
                ttl_seconds=180, runner=ld_runner, platform_name="darwin", now=now,
            )
            # Capped to remaining 60s of change_window!
            self.assertEqual(att["ttl_seconds"], 60)
            self.assertEqual(att["expires_at"], short_window["not_after"])

            # Simulate live drift -> attest_host refuses to issue attestation!
            ld_runner.disabled = False
            with self.assertRaises(fence.HostAttestationError):
                fence.attest_host(
                    scope_ok, self.state_dir, frz_ok["freeze_id"],
                    run_id=run_id, manifest=manifest, device_id=device_id, approval_key=key,
                    runner=ld_runner, platform_name="darwin", now=now,
                )
            ld_runner.disabled = True
        finally:
            fence.thaw(scope_ok, self.state_dir, frz_ok["freeze_id"], approval_key=key, runner=ld_runner, platform_name="darwin", now=now)

        # Already-thawed freeze cannot be attested!
        with self.assertRaises(fence.HostAttestationError):
            fence.attest_host(
                scope_ok, self.state_dir, frz_ok["freeze_id"],
                run_id=run_id, manifest=manifest, device_id=device_id, approval_key=key,
                runner=ld_runner, platform_name="darwin", now=now,
            )

    def test_validate_host_rejects_tampering_expiry_rebind_and_forged_omissions(self) -> None:
        key = b"disposable-test-operator-hmac-key-32b!"
        wrong_key = b"different-disposable-hmac-key-32-bytes"
        manifest = "c" * 64
        run_id = "run-val-1"
        device_id = "dev-linux-01"
        now = datetime.now(timezone.utc)

        db = _make_sqlite_db(self.tmp / "val.db")
        sd_runner = _FakeSystemctlRunner(active=True, masked=False)
        scope = self._approved_scope(
            [
                {"target_id": "db-1", "kind": "sqlite_db", "db_path": str(db)},
                {"target_id": "sd-1", "kind": "systemd_service", "unit": "maven-writer.service", "scope": "user"},
            ],
            scope_id="val-linux-1",
            approval_key=key,
            change_window=self._active_window(now),
            rollback_decision_maker="mike",
            rollback_limit={"max_rollback_seconds": 600, "max_loss_seconds": 0},
        )
        pf = fence.preflight(scope, self.state_dir, approval_key=key, runner=sd_runner, platform_name="linux", now=now)
        frz = fence.freeze(
            scope, self.state_dir, preflight_id=pf["preflight_id"], approval_key=key, runner=sd_runner, platform_name="linux", now=now
        )
        try:
            att = fence.attest_host(
                scope, self.state_dir, frz["freeze_id"],
                run_id=run_id, manifest=manifest, device_id=device_id, approval_key=key,
                runner=sd_runner, platform_name="linux", now=now,
            )
        finally:
            fence.thaw(scope, self.state_dir, frz["freeze_id"], approval_key=key, runner=sd_runner, platform_name="linux", now=now)

        # Wrong key, run_id, manifest, device_id, scope_digest, freeze_id -> all raise!
        with self.assertRaises(fence.HostAttestationError):
            fence.validate_host(att, run_id=run_id, manifest=manifest, device_id=device_id, approval_key=wrong_key, now=now)
        with self.assertRaises(fence.HostAttestationError):
            fence.validate_host(att, run_id="other-run", manifest=manifest, device_id=device_id, approval_key=key, now=now)
        with self.assertRaises(fence.HostAttestationError):
            fence.validate_host(att, run_id=run_id, manifest="d" * 64, device_id=device_id, approval_key=key, now=now)
        with self.assertRaises(fence.HostAttestationError):
            fence.validate_host(att, run_id=run_id, manifest=manifest, device_id="other-dev", approval_key=key, now=now)
        with self.assertRaises(fence.HostAttestationError):
            fence.validate_host(att, run_id=run_id, manifest=manifest, device_id=device_id, approval_key=key, expected_freeze_id="frz-other", now=now)

        # Expired (> 180s) and future-dated attestations -> raise!
        with self.assertRaises(fence.HostAttestationError):
            fence.validate_host(att, run_id=run_id, manifest=manifest, device_id=device_id, approval_key=key, now=now + timedelta(seconds=181))
        with self.assertRaises(fence.HostAttestationError):
            fence.validate_host(att, run_id=run_id, manifest=manifest, device_id=device_id, approval_key=key, now=now - timedelta(seconds=60))

        # Tampered field without re-signing -> raises!
        tampered = json.loads(json.dumps(att))
        tampered["rollback_decision_maker"] = "eve"
        with self.assertRaises(fence.HostAttestationError):
            fence.validate_host(tampered, run_id=run_id, manifest=manifest, device_id=device_id, approval_key=key, now=now)

        # Even if re-signed with the valid HMAC key, structural policy violations MUST still raise!
        def resign(mutator: Any) -> dict[str, Any]:
            doc = json.loads(json.dumps(att))
            mutator(doc)
            body = {k: v for k, v in doc.items() if k != "signature"}
            doc["signature"] = fence._sign_host_attestation(body, key)
            return doc

        # 1. TTL > 180s
        bad_ttl = resign(lambda d: d.update({"ttl_seconds": 300, "expires_at": (now + timedelta(seconds=300)).isoformat()}))
        with self.assertRaises(fence.HostAttestationError):
            fence.validate_host(bad_ttl, run_id=run_id, manifest=manifest, device_id=device_id, approval_key=key, now=now)

        # 2. Omitted verified target vs approved_target_ids
        bad_omit = resign(lambda d: d.update({"verified_target_ids": ["db-1"]}))
        with self.assertRaises(fence.HostAttestationError):
            fence.validate_host(bad_omit, run_id=run_id, manifest=manifest, device_id=device_id, approval_key=key, now=now)

        # 3. Missing readonly snapshot
        bad_snap = resign(lambda d: d.update({"readonly_snapshots": []}))
        with self.assertRaises(fence.HostAttestationError):
            fence.validate_host(bad_snap, run_id=run_id, manifest=manifest, device_id=device_id, approval_key=key, now=now)

        # 4. Empty process_stop_authority_target_ids
        bad_proc = resign(lambda d: d.update({"process_stop_authority_target_ids": []}))
        with self.assertRaises(fence.HostAttestationError):
            fence.validate_host(bad_proc, run_id=run_id, manifest=manifest, device_id=device_id, approval_key=key, now=now)

        # 5. live_verified=False
        bad_live = resign(lambda d: d.update({"live_verified": False}))
        with self.assertRaises(fence.HostAttestationError):
            fence.validate_host(bad_live, run_id=run_id, manifest=manifest, device_id=device_id, approval_key=key, now=now)


if __name__ == "__main__":
    unittest.main()
