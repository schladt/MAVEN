"""Focused disposable tests for tools.maven.daemon (launchd & systemd --user)."""
from __future__ import annotations

from contextlib import closing
import io
import json
import os
from pathlib import Path
import plistlib
import shlex
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from uuid import uuid4

from tools.maven import daemon, peer_integrity
from tools.maven.runtime import Runtime
from tools.maven.service import serve
from tools.maven.store import Store


_NEXUS_STUB_EXTS = {
    cap: (lambda store, op, args: {"items": []})
    for cap in sorted(daemon.REQUIRED_NEXUS_CAPABILITIES)
}


class _LiveRuntimeHarness:
    """Runs a real tools.maven.runtime.Runtime + tools.maven.service.serve in-process on a disposable root."""

    def __init__(
        self,
        root: Path,
        *,
        extensions: dict | None = None,
        with_extension: bool = True,
        ui_state: str = "started",
    ):
        self.root = root
        self.extensions = dict(_NEXUS_STUB_EXTS) if (extensions is None and with_extension) else (extensions or {})
        self.ui_state = ui_state
        self.runtime: Runtime | None = None
        self.thread: threading.Thread | None = None
        self._lock = threading.Lock()

    def start(self) -> None:
        with self._lock:
            if self.runtime is not None and not self.runtime.stop.is_set():
                return
            runtime = Runtime(self.root, extensions=self.extensions)
            started = threading.Event()
            services = {"ui": lambda: runtime.stop.wait()} if self.ui_state == "started" else None

            def run() -> None:
                if self.ui_state == "failed":
                    runtime.background["ui"] = "failed: synthetic test failure"
                serve(runtime, ui=False, ready=lambda _: started.set(), services=services)

            thread = threading.Thread(target=run, name="test-maven-daemon", daemon=True)
            thread.start()
            if not started.wait(5):
                runtime.stop.set()
                thread.join(timeout=3)
                raise RuntimeError("Synthetic live Runtime did not start in time")
            self.runtime = runtime
            self.thread = thread

    def stop(self) -> None:
        with self._lock:
            runtime, thread = self.runtime, self.thread
            self.runtime, self.thread = None, None
        if runtime is not None:
            runtime.stop.set()
        if thread is not None:
            thread.join(timeout=5)


class _FakeLaunchdRunner:
    """In-memory macOS launchctl simulator that drives a real disposable Runtime on bootstrap/bootout."""

    def __init__(self, harness_by_root: dict[Path, _LiveRuntimeHarness]):
        self.harness_by_root = harness_by_root
        self.calls: list[list[str]] = []
        self.loaded: dict[str, dict[str, object]] = {}
        self.disabled: dict[str, bool] = {}
        self.fail_next: dict[str, str] = {}
        self._pid = 41000

    def which(self, name: str, *, path: str | None = None) -> str | None:
        return "/bin/launchctl" if name == "launchctl" else None

    def run(self, argv, *, env=None, timeout=30.0) -> daemon.CommandResult:
        cmd = list(argv)
        self.calls.append(cmd)
        sub = cmd[1]
        if sub in self.fail_next:
            err = self.fail_next.pop(sub)
            return daemon.CommandResult(1, "", err)

        if sub == "print":
            ref = cmd[2]
            entry = self.loaded.get(ref)
            if not entry:
                return daemon.CommandResult(113, "", f"Could not find service {ref}")
            stdout = (
                f"{ref} = {{\n"
                f"    path = {entry['path']}\n"
                f"    state = {entry['state']}\n"
                f"    pid = {entry['pid']}\n"
                f"}}\n"
            )
            return daemon.CommandResult(0, stdout, "")

        if sub == "print-disabled":
            lines = ["disabled services = {"]
            for label, is_dis in self.disabled.items():
                lines.append(f'    "{label}" => {"disabled" if is_dis else "enabled"}')
            lines.append("}")
            return daemon.CommandResult(0, "\n".join(lines) + "\n", "")

        if sub == "enable":
            label = cmd[2].split("/", 2)[-1]
            self.disabled[label] = False
            return daemon.CommandResult(0, "", "")

        if sub == "disable":
            label = cmd[2].split("/", 2)[-1]
            self.disabled[label] = True
            return daemon.CommandResult(0, "", "")

        if sub == "bootstrap":
            domain, plist_path = cmd[2], Path(cmd[3])
            data = plistlib.loads(plist_path.read_bytes())
            label = data["Label"]
            ref = f"{domain}/{label}"
            root = Path(data["WorkingDirectory"])
            self._pid += 1
            self.loaded[ref] = {"path": str(plist_path), "state": "running", "pid": self._pid, "root": root}
            if root in self.harness_by_root:
                self.harness_by_root[root].start()
            return daemon.CommandResult(0, "", "")

        if sub == "bootout":
            ref = cmd[2]
            entry = self.loaded.pop(ref, None)
            if not entry:
                return daemon.CommandResult(113, "", f"Could not find service {ref}")
            root = entry.get("root")
            if isinstance(root, Path) and root in self.harness_by_root:
                self.harness_by_root[root].stop()
            return daemon.CommandResult(0, "", "")

        return daemon.CommandResult(1, "", f"unexpected launchctl subcommand: {sub}")


class _FakeSystemdRunner:
    """In-memory Linux systemctl --user + loginctl simulator driving a real disposable Runtime."""

    def __init__(
        self,
        harness_by_root: dict[Path, _LiveRuntimeHarness],
        unit_dir: Path,
        *,
        linger_enabled: bool = False,
        allow_enable_linger: bool = True,
    ):
        self.harness_by_root = harness_by_root
        self.unit_dir = unit_dir
        self.linger_enabled = linger_enabled
        self.allow_enable_linger = allow_enable_linger
        self.calls: list[list[str]] = []
        self.active: dict[str, dict[str, object]] = {}
        self.enabled_units: set[str] = set()
        self.foreign_fragments: dict[str, str] = {}
        self.fail_next: dict[str, str] = {}
        self._pid = 52000

    def which(self, name: str, *, path: str | None = None) -> str | None:
        if name == "systemctl":
            return "/usr/bin/systemctl"
        if name == "loginctl":
            return "/usr/bin/loginctl"
        return None

    def _unit_root(self, unit_name: str) -> Path | None:
        unit_path = self.unit_dir / unit_name
        if not unit_path.is_file():
            return None
        for line in unit_path.read_text(encoding="utf-8").splitlines():
            if line.startswith("WorkingDirectory="):
                return Path(line.split("=", 1)[1].strip().replace("%%", "%"))
        return None

    def run(self, argv, *, env=None, timeout=30.0) -> daemon.CommandResult:
        cmd = list(argv)
        self.calls.append(cmd)
        binary = Path(cmd[0]).name

        if binary == "loginctl":
            sub = cmd[1]
            if sub == "show-user":
                return daemon.CommandResult(0, f"Linger={'yes' if self.linger_enabled else 'no'}\n", "")
            if sub == "enable-linger":
                if not self.allow_enable_linger:
                    return daemon.CommandResult(1, "", "Could not enable linger: Access denied")
                self.linger_enabled = True
                return daemon.CommandResult(0, "", "")
            return daemon.CommandResult(1, "", f"unexpected loginctl subcommand: {sub}")

        # systemctl --user <subcommand> ...
        assert cmd[1] == "--user", f"expected --user, got {cmd}"
        sub = cmd[2]
        if sub in self.fail_next:
            err = self.fail_next.pop(sub)
            return daemon.CommandResult(1, "", err)

        if sub == "daemon-reload":
            return daemon.CommandResult(0, "", "")

        if sub == "show":
            unit = cmd[3]
            if unit in self.foreign_fragments:
                frag = self.foreign_fragments[unit]
                out = (
                    f"LoadState=loaded\nActiveState=active\nSubState=running\n"
                    f"MainPID=99999\nUnitFileState=enabled\nFragmentPath={frag}\n"
                )
                return daemon.CommandResult(0, out, "")
            unit_path = self.unit_dir / unit
            exists = unit_path.is_file()
            act = self.active.get(unit)
            load_state = "loaded" if exists else "not-found"
            active_state = "active" if act else "inactive"
            sub_state = "running" if act else "dead"
            main_pid = str(act["pid"]) if act else "0"
            unit_file_state = "enabled" if unit in self.enabled_units else ("disabled" if exists else "")
            fragment = str(unit_path) if exists else ""
            out = (
                f"LoadState={load_state}\nActiveState={active_state}\nSubState={sub_state}\n"
                f"MainPID={main_pid}\nUnitFileState={unit_file_state}\nFragmentPath={fragment}\n"
            )
            return daemon.CommandResult(0, out, "")

        if sub in ("enable", "start"):
            unit = cmd[-1]
            if sub == "enable":
                self.enabled_units.add(unit)
            if sub == "start" or "--now" in cmd:
                root = self._unit_root(unit)
                self._pid += 1
                self.active[unit] = {"pid": self._pid, "root": root}
                if root in self.harness_by_root:
                    self.harness_by_root[root].start()
            return daemon.CommandResult(0, "", "")

        if sub in ("stop", "disable"):
            unit = cmd[-1]
            if sub == "disable":
                self.enabled_units.discard(unit)
            if sub == "stop" or "--now" in cmd:
                entry = self.active.pop(unit, None)
                root = entry.get("root") if entry else self._unit_root(unit)
                if isinstance(root, Path) and root in self.harness_by_root:
                    self.harness_by_root[root].stop()
            return daemon.CommandResult(0, "", "")

        return daemon.CommandResult(1, "", f"unexpected systemctl subcommand: {sub}")


class DaemonTestBase(unittest.TestCase):
    def setUp(self):
        # Keep paths short so Unix socket path (<root>/h.sock) stays well under 104 bytes on macOS.
        tmp = tempfile.TemporaryDirectory(prefix="mvnd_")
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve(strict=True)
        os.chmod(self.base, 0o700)

        self.home = self.base / "home"
        self.home.mkdir(mode=0o700)
        self.local_bin = self.home / ".local" / "bin"
        self.local_bin.mkdir(parents=True, mode=0o700)
        self.hc_bin = self.local_bin / "hc"
        self.hc_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        os.chmod(self.hc_bin, 0o700)

        self.install_bin = self.base / "install" / "bin"
        self.install_bin.mkdir(parents=True, mode=0o755)
        self.exe = self._make_launcher("maven", "#!/bin/sh\n# v1\n")
        self.exe_v2 = self._make_launcher("maven-v2", "#!/bin/sh\n# v2\n")

        self.profile = self.base / "prof"
        self.profile.mkdir(mode=0o700)
        with closing(Store(self.profile)) as store:
            self.device_id = store.device_id

        self.harnesses: dict[Path, _LiveRuntimeHarness] = {}
        self.addCleanup(self._stop_all_harnesses)

    def _stop_all_harnesses(self) -> None:
        for harness in list(self.harnesses.values()):
            harness.stop()

    def _make_launcher(self, name: str, body: str, mode: int = 0o755) -> Path:
        path = self.install_bin / name
        path.write_text(body, encoding="utf-8")
        os.chmod(path, mode)
        return path

    def _make_harness(
        self,
        root: Path,
        *,
        extensions: dict | None = None,
        with_extension: bool = True,
        ui_state: str = "started",
    ) -> _LiveRuntimeHarness:
        h = _LiveRuntimeHarness(root, extensions=extensions, with_extension=with_extension, ui_state=ui_state)
        self.harnesses[root] = h
        return h


class LaunchdLifecycleTests(DaemonTestBase):
    def test_full_reversible_launchd_lifecycle_and_plutil_lint(self):
        self._make_harness(self.profile)
        runner = _FakeLaunchdRunner(self.harnesses)
        dirty_env = {
            "AWS_SECRET_ACCESS_KEY": "do-not-leak",
            "OPENAI_API_KEY": "sk-secret",
            "GH_TOKEN": "ghp_secret",
            "MAVEN_PASSWORD": "secret",
        }

        installed = daemon.install(
            self.profile,
            self.exe,
            expected_device=self.device_id,
            runner=runner,
            platform_name="darwin",
            home=self.home,
            user="testuser",
            env=dirty_env,
        )
        self.assertEqual(installed["status"], "ok")
        self.assertEqual(installed["manager"], "launchd")
        self.assertEqual(installed["service_name"], daemon.DEFAULT_LAUNCHD_LABEL)
        self.assertEqual(
            installed["argv"],
            [str(self.exe), "--root", str(self.profile), "serve", "--extension", "nexus", "--ui"],
        )
        self.assertTrue(installed["live"]["verified"])
        self.assertEqual(installed["live"]["device_id"], self.device_id)
        self.assertTrue(installed["environment"]["hc_discoverable"])
        self.assertEqual(installed["environment"]["hc_path"], str(self.hc_bin))

        plist_path = Path(installed["unit_path"])
        self.assertTrue(plist_path.is_file())
        self.assertEqual(stat.S_IMODE(plist_path.lstat().st_mode), 0o600)
        raw_plist = plist_path.read_bytes()
        text_plist = raw_plist.decode("utf-8")
        self.assertIn(daemon.MANAGED_COMMENT_TAG, text_plist)
        for leaked in ("AWS_SECRET_ACCESS_KEY", "OPENAI_API_KEY", "GH_TOKEN", "MAVEN_PASSWORD", "do-not-leak", "sk-secret"):
            self.assertNotIn(leaked, text_plist)

        parsed = plistlib.loads(raw_plist)
        self.assertEqual(parsed["LimitLoadToSessionType"], "Aqua")
        self.assertEqual(parsed["Umask"], 0o077)
        self.assertTrue(parsed["RunAtLoad"])
        self.assertEqual(parsed["KeepAlive"], {"SuccessfulExit": False})
        self.assertEqual(parsed["ProgramArguments"], installed["argv"])
        self.assertEqual(parsed["EnvironmentVariables"][daemon.MANAGED_MARKER_ENV], "1")
        self.assertIn(str(self.local_bin), parsed["EnvironmentVariables"]["PATH"].split(":"))

        if sys.platform == "darwin" and shutil.which("plutil"):
            lint = subprocess.run(["plutil", "-lint", "-"], input=raw_plist, capture_output=True, check=False)
            self.assertEqual(lint.returncode, 0, lint.stderr.decode("utf-8", errors="replace"))

        # Private logs created with 0700 dir and 0600 files
        log_dir = Path(installed["log_dir"])
        self.assertEqual(stat.S_IMODE(log_dir.lstat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE((log_dir / "stdout.log").lstat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE((log_dir / "stderr.log").lstat().st_mode), 0o600)

        # Status verified running + matching device
        st = daemon.status(
            self.profile, expected_device=self.device_id, runner=runner, platform_name="darwin", home=self.home, user="testuser"
        )
        self.assertEqual(st["state"], "running")
        self.assertTrue(st["managed"])
        self.assertFalse(st["foreign"])
        self.assertTrue(st["socket"]["device_verified"])
        self.assertTrue(st["socket"]["ui_verified"])
        self.assertTrue(st["launcher"]["valid"])
        self.assertEqual(st["issues"], [])

        # Idempotent start when already running
        already = daemon.start(self.profile, runner=runner, platform_name="darwin", home=self.home, user="testuser")
        self.assertTrue(already["already_running"])
        first_instance = installed["live"]["instance"]
        self.assertEqual(already["live"]["instance"], first_instance)

        # Restart produces a fresh runtime instance
        restarted = daemon.restart(self.profile, runner=runner, platform_name="darwin", home=self.home, user="testuser")
        second_instance = restarted["live"]["instance"]
        self.assertNotEqual(second_instance, first_instance)
        self.assertEqual(restarted["previous_instance"], first_instance)
        self.assertEqual(restarted["live"]["device_id"], self.device_id)

        # Update to v2 launcher updates plist and restarts cleanly
        updated = daemon.update(
            self.profile, self.exe_v2, runner=runner, platform_name="darwin", home=self.home, user="testuser"
        )
        self.assertEqual(updated["executable"], str(self.exe_v2))
        self.assertNotEqual(updated["live"]["instance"], second_instance)

        # Stop releases lock & socket
        stopped = daemon.stop(self.profile, runner=runner, platform_name="darwin", home=self.home, user="testuser")
        self.assertFalse(stopped["already_stopped"])
        self.assertFalse(stopped["lock_held"])
        st_stopped = daemon.status(self.profile, runner=runner, platform_name="darwin", home=self.home, user="testuser")
        self.assertEqual(st_stopped["state"], "stopped")

        # Start again from stopped
        started = daemon.start(self.profile, runner=runner, platform_name="darwin", home=self.home, user="testuser")
        self.assertFalse(started["already_running"])
        self.assertTrue(started["live"]["verified"])

        # Remove cleans up unit while preserving profile DB & logs
        removed = daemon.remove(self.profile, runner=runner, platform_name="darwin", home=self.home, user="testuser")
        self.assertTrue(removed["removed"])
        self.assertFalse(plist_path.exists())
        self.assertTrue((self.profile / "maven.sqlite3").is_file())
        self.assertTrue((log_dir / "stdout.log").is_file())

        st_gone = daemon.status(self.profile, runner=runner, platform_name="darwin", home=self.home, user="testuser")
        self.assertEqual(st_gone["state"], "not_installed")

        # Idempotent remove when already absent
        removed_again = daemon.remove(self.profile, runner=runner, platform_name="darwin", home=self.home, user="testuser")
        self.assertFalse(removed_again["removed"])
        self.assertTrue(removed_again["already_absent"])


class SystemdUserLifecycleTests(DaemonTestBase):
    def test_full_systemd_user_lifecycle_with_lingering(self):
        self._make_harness(self.profile)
        unit_dir = self.home / ".config" / "systemd" / "user"
        runner = _FakeSystemdRunner(self.harnesses, unit_dir, linger_enabled=False, allow_enable_linger=True)
        linux_env = {
            "XDG_RUNTIME_DIR": "/run/user/1000",
            "DBUS_SESSION_BUS_ADDRESS": "unix:path=/run/user/1000/bus",
            "AWS_SECRET_ACCESS_KEY": "must-not-appear",
        }

        installed = daemon.install(
            self.profile,
            self.exe,
            runner=runner,
            platform_name="linux",
            home=self.home,
            uid=os.geteuid(),
            user="testuser",
            env=linux_env,
        )
        self.assertEqual(installed["manager"], "systemd_user")
        self.assertEqual(installed["service_name"], daemon.DEFAULT_SYSTEMD_UNIT)
        self.assertTrue(installed["linger"]["enabled"])
        self.assertTrue(installed["linger"]["enabled_now"])
        self.assertEqual(installed["environment"]["keyring"]["backend"], "secret_service")
        self.assertEqual(installed["environment"]["keyring"]["dbus_session_bus_address"], "unix:path=/run/user/1000/bus")

        unit_path = Path(installed["unit_path"])
        unit_text = unit_path.read_text(encoding="utf-8")
        self.assertIn(f"# {daemon.MANAGED_COMMENT_TAG}", unit_text)
        self.assertIn("UMask=0077", unit_text)
        self.assertIn("StandardInput=null", unit_text)
        self.assertIn(f"WorkingDirectory={self.profile}", unit_text)
        self.assertNotIn(f'WorkingDirectory="{self.profile}"', unit_text)
        self.assertIn('Environment="DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/1000/bus"', unit_text)
        self.assertIn('Environment="XDG_RUNTIME_DIR=/run/user/1000"', unit_text)
        self.assertIn('Environment="MAVEN_DAEMON_MANAGED=1"', unit_text)
        self.assertNotIn("AWS_SECRET_ACCESS_KEY", unit_text)

        # Existing managed headers can carry additional metadata.
        tag = daemon.MANAGED_COMMENT_TAG
        unit_path.write_text(unit_text.replace(tag, tag + " build=old"))

        st = daemon.status(
            self.profile, runner=runner, platform_name="linux", home=self.home, uid=os.geteuid(), user="testuser", env=linux_env
        )
        self.assertEqual(st["state"], "running")
        self.assertTrue(st["manager"]["linger"]["enabled"])
        self.assertTrue(st["socket"]["device_verified"])

        updated = daemon.update(
            self.profile,
            self.exe_v2,
            runner=runner,
            platform_name="linux",
            home=self.home,
            uid=os.geteuid(),
            user="testuser",
            env=linux_env,
        )
        self.assertEqual(updated["executable"], str(self.exe_v2))

        daemon.stop(self.profile, runner=runner, platform_name="linux", home=self.home, uid=os.geteuid(), user="testuser", env=linux_env)
        daemon.start(self.profile, runner=runner, platform_name="linux", home=self.home, uid=os.geteuid(), user="testuser", env=linux_env)
        daemon.restart(self.profile, runner=runner, platform_name="linux", home=self.home, uid=os.geteuid(), user="testuser", env=linux_env)
        removed = daemon.remove(
            self.profile, runner=runner, platform_name="linux", home=self.home, uid=os.geteuid(), user="testuser", env=linux_env
        )
        self.assertTrue(removed["removed"])
        self.assertFalse(unit_path.exists())
        self.assertTrue(any(c[:3] == ["/usr/bin/systemctl", "--user", "daemon-reload"] for c in runner.calls))

    def test_linux_linger_denied_fails_closed_unless_explicitly_allowed(self):
        self._make_harness(self.profile)
        unit_dir = self.home / ".config" / "systemd" / "user"
        runner = _FakeSystemdRunner(self.harnesses, unit_dir, linger_enabled=False, allow_enable_linger=False)

        with self.assertRaisesRegex(daemon.DaemonError, "loginctl enable-linger"):
            daemon.install(
                self.profile, self.exe, runner=runner, platform_name="linux", home=self.home, user="testuser"
            )
        self.assertFalse((unit_dir / daemon.DEFAULT_SYSTEMD_UNIT).exists())

        res = daemon.install(
            self.profile,
            self.exe,
            require_linger=False,
            runner=runner,
            platform_name="linux",
            home=self.home,
            user="testuser",
        )
        self.assertFalse(res["linger"]["enabled"])
        self.assertIn("sudo loginctl enable-linger", res["linger"]["warning"])


class SafetyAndRollbackTests(DaemonTestBase):
    def test_refuses_foreign_units_on_macos_and_linux(self):
        # macOS foreign plist
        plist_dir = self.home / "Library" / "LaunchAgents"
        plist_dir.mkdir(parents=True, mode=0o700)
        foreign_plist = plist_dir / f"{daemon.DEFAULT_LAUNCHD_LABEL}.plist"
        foreign_bytes = plistlib.dumps({"Label": daemon.DEFAULT_LAUNCHD_LABEL, "ProgramArguments": ["/usr/bin/true"]})
        foreign_plist.write_bytes(foreign_bytes)

        mac_runner = _FakeLaunchdRunner(self.harnesses)
        for fn in (
            lambda: daemon.install(self.profile, self.exe, runner=mac_runner, platform_name="darwin", home=self.home, user="u"),
            lambda: daemon.update(self.profile, self.exe, runner=mac_runner, platform_name="darwin", home=self.home, user="u"),
            lambda: daemon.start(self.profile, runner=mac_runner, platform_name="darwin", home=self.home, user="u"),
            lambda: daemon.stop(self.profile, runner=mac_runner, platform_name="darwin", home=self.home, user="u"),
            lambda: daemon.restart(self.profile, runner=mac_runner, platform_name="darwin", home=self.home, user="u"),
            lambda: daemon.remove(self.profile, runner=mac_runner, platform_name="darwin", home=self.home, user="u"),
        ):
            with self.assertRaises(daemon.ForeignUnitError):
                fn()
        self.assertEqual(foreign_plist.read_bytes(), foreign_bytes)
        mac_st = daemon.status(self.profile, runner=mac_runner, platform_name="darwin", home=self.home, user="u")
        self.assertEqual(mac_st["state"], "foreign_unit")
        self.assertTrue(mac_st["foreign"])

        # Linux foreign unit + foreign loaded fragment
        unit_dir = self.home / ".config" / "systemd" / "user"
        unit_dir.mkdir(parents=True, mode=0o700)
        foreign_unit = unit_dir / daemon.DEFAULT_SYSTEMD_UNIT
        foreign_unit_text = "[Unit]\nDescription=Other service\n[Service]\nExecStart=/usr/bin/true\n"
        foreign_unit.write_text(foreign_unit_text, encoding="utf-8")
        lin_runner = _FakeSystemdRunner(self.harnesses, unit_dir, linger_enabled=True)
        with self.assertRaises(daemon.ForeignUnitError):
            daemon.install(self.profile, self.exe, runner=lin_runner, platform_name="linux", home=self.home, user="u")
        with self.assertRaises(daemon.ForeignUnitError):
            daemon.remove(self.profile, runner=lin_runner, platform_name="linux", home=self.home, user="u")
        self.assertEqual(foreign_unit.read_text(encoding="utf-8"), foreign_unit_text)

        # Foreign loaded unit from system path (even if user unit file absent)
        foreign_unit.unlink()
        lin_runner.foreign_fragments[daemon.DEFAULT_SYSTEMD_UNIT] = "/usr/lib/systemd/user/maven-daemon.service"
        with self.assertRaises(daemon.ForeignUnitError):
            daemon.install(self.profile, self.exe, runner=lin_runner, platform_name="linux", home=self.home, user="u")

    def test_refuses_duplicate_runtime_on_install_and_start(self):
        harness = self._make_harness(self.profile)
        harness.start()
        runner = _FakeLaunchdRunner(self.harnesses)

        # Install must refuse while an existing runtime holds service.lock/h.sock
        with self.assertRaises(daemon.DuplicateRuntimeError):
            daemon.install(self.profile, self.exe, runner=runner, platform_name="darwin", home=self.home, user="u")
        self.assertFalse((self.home / "Library" / "LaunchAgents" / f"{daemon.DEFAULT_LAUNCHD_LABEL}.plist").exists())

        # Stop harness, install normally, stop managed service, then start an unmanaged harness -> start refuses
        harness.stop()
        daemon.install(self.profile, self.exe, runner=runner, platform_name="darwin", home=self.home, user="u")
        daemon.stop(self.profile, runner=runner, platform_name="darwin", home=self.home, user="u")
        harness.start()
        with self.assertRaises(daemon.DuplicateRuntimeError):
            daemon.start(self.profile, runner=runner, platform_name="darwin", home=self.home, user="u")

    def test_install_rollback_on_device_mismatch_and_ui_failure(self):
        self._make_harness(self.profile)
        runner = _FakeLaunchdRunner(self.harnesses)
        wrong_device = str(uuid4())

        # Probe returns None before bootstrap (no duplicate runtime), then wrong device_id once loaded
        def wrong_device_probe(r, t):
            if not runner.loaded:
                return None
            return {
                "protocol": 1,
                "device_id": wrong_device,
                "instance": "inst-bad",
                "extensions": sorted(daemon.REQUIRED_NEXUS_CAPABILITIES),
                "services": {"ui": "started"},
            }

        with self.assertRaisesRegex(daemon.DaemonError, "device mismatch.*rolled back"):
            daemon.install(
                self.profile,
                self.exe,
                runner=runner,
                platform_name="darwin",
                home=self.home,
                user="u",
                timeout=1.0,
                probe_socket=wrong_device_probe,
            )
        plist_path = self.home / "Library" / "LaunchAgents" / f"{daemon.DEFAULT_LAUNCHD_LABEL}.plist"
        self.assertFalse(plist_path.exists())
        self.assertEqual(runner.loaded, {})

        # UI adapter failed -> rollback removes plist
        self._make_harness(self.profile, ui_state="failed")
        with self.assertRaisesRegex(daemon.DaemonError, "UI adapter failed.*rolled back"):
            daemon.install(
                self.profile, self.exe, runner=runner, platform_name="darwin", home=self.home, user="u", timeout=1.0
            )
        self.assertFalse(plist_path.exists())

    def test_status_reports_degraded_on_live_device_mismatch_and_foreign_loaded_launchd(self):
        self._make_harness(self.profile)
        runner = _FakeLaunchdRunner(self.harnesses)
        daemon.install(self.profile, self.exe, runner=runner, platform_name="darwin", home=self.home, user="u")

        wrong_device = str(uuid4())
        degraded = daemon.status(
            self.profile,
            runner=runner,
            platform_name="darwin",
            home=self.home,
            user="u",
            probe_socket=lambda r, t: {
                "protocol": 1,
                "device_id": wrong_device,
                "instance": "inst-wrong",
                "extensions": sorted(daemon.REQUIRED_NEXUS_CAPABILITIES),
                "services": {"ui": "started"},
            },
        )
        self.assertEqual(degraded["state"], "degraded")
        self.assertFalse(degraded["socket"]["device_verified"])
        self.assertTrue(any("device mismatch" in issue for issue in degraded["issues"]))

        # Foreign loaded launchd service (different plist path) and symlink unit target are refused
        daemon.remove(self.profile, runner=runner, platform_name="darwin", home=self.home, user="u")
        plist_dir = self.home / "Library" / "LaunchAgents"
        plist_dir.mkdir(parents=True, exist_ok=True)
        plist_path = plist_dir / f"{daemon.DEFAULT_LAUNCHD_LABEL}.plist"
        target_other = self.base / "other.plist"
        target_other.write_text("foreign", encoding="utf-8")
        plist_path.symlink_to(target_other)
        with self.assertRaises(daemon.ForeignUnitError):
            daemon.install(self.profile, self.exe, runner=runner, platform_name="darwin", home=self.home, user="u")
        plist_path.unlink()

        ref = f"gui/{os.geteuid()}/{daemon.DEFAULT_LAUNCHD_LABEL}"
        runner.loaded[ref] = {"path": "/Library/LaunchAgents/foreign.plist", "state": "running", "pid": 9999, "root": None}
        with self.assertRaises(daemon.ForeignUnitError):
            daemon.install(self.profile, self.exe, runner=runner, platform_name="darwin", home=self.home, user="u")

    def test_explicit_hc_path_validation_and_linux_update_rollback(self):
        custom_bin = self.base / "custom_hc_bin"
        custom_bin.mkdir(mode=0o755)
        custom_hc = custom_bin / "hc"
        custom_hc.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        os.chmod(custom_hc, 0o755)

        self._make_harness(self.profile)
        unit_dir = self.home / ".config" / "systemd" / "user"
        runner = _FakeSystemdRunner(self.harnesses, unit_dir, linger_enabled=True)

        # Missing explicit --hc-path fails closed
        with self.assertRaisesRegex(daemon.DaemonError, "Explicit hc executable not found"):
            daemon.install(
                self.profile,
                self.exe,
                hc_path=custom_bin / "missing-hc",
                runner=runner,
                platform_name="linux",
                home=self.home,
                user="u",
            )

        # Valid explicit --hc-path puts its directory first in PATH
        installed = daemon.install(
            self.profile,
            self.exe,
            hc_path=custom_hc,
            runner=runner,
            platform_name="linux",
            home=self.home,
            user="u",
        )
        self.assertEqual(installed["environment"]["hc_path"], str(custom_hc))
        self.assertEqual(installed["environment"]["path_entries"][0], str(custom_bin))

        unit_path = Path(installed["unit_path"])
        original_unit = unit_path.read_bytes()
        with self.assertRaisesRegex(daemon.DaemonError, "rolled back to previous managed unit"):
            daemon.update(
                self.profile,
                self.exe_v2,
                runner=runner,
                platform_name="linux",
                home=self.home,
                user="u",
                timeout=0.5,
                probe_socket=lambda r, t: None,
            )
        self.assertEqual(unit_path.read_bytes(), original_unit)
        st = daemon.status(self.profile, runner=runner, platform_name="linux", home=self.home, user="u")
        self.assertEqual(st["state"], "running")

    def test_update_rollback_restores_previous_unit_and_service(self):
        self._make_harness(self.profile)
        runner = _FakeLaunchdRunner(self.harnesses)
        installed = daemon.install(
            self.profile, self.exe, runner=runner, platform_name="darwin", home=self.home, user="u"
        )
        plist_path = Path(installed["unit_path"])
        original_bytes = plist_path.read_bytes()

        # Simulate update failing during live verification (socket unreachable)
        with self.assertRaisesRegex(daemon.DaemonError, "rolled back to previous managed unit"):
            daemon.update(
                self.profile,
                self.exe_v2,
                runner=runner,
                platform_name="darwin",
                home=self.home,
                user="u",
                timeout=0.5,
                probe_socket=lambda r, t: None,
            )
        self.assertEqual(plist_path.read_bytes(), original_bytes)
        self.assertTrue(bool(runner.loaded))
        st = daemon.status(self.profile, runner=runner, platform_name="darwin", home=self.home, user="u")
        self.assertEqual(st["state"], "running")

    def test_update_upgrades_offline_schema_before_starting_new_launcher(self):
        from tools.maven.store import _schema
        old = self.profile
        self._make_harness(old)
        options = dict(runner=_FakeLaunchdRunner(self.harnesses), platform_name='darwin', home=self.home, user='u')
        daemon.install(old, self.exe, **options)
        daemon.stop(old, **options)
        # A prior release left a schema-1 database and a stopped managed unit.
        with closing(sqlite3.connect(':memory:', isolation_level=None)) as db:
            for statement in _schema()[0]:
                db.execute(statement)
            db.execute('INSERT INTO hm_profile VALUES(1,?,1)', (self.device_id,))
            with closing(sqlite3.connect(old / 'maven.sqlite3')) as target:
                db.backup(target)
                target.execute('PRAGMA journal_mode=WAL')
        upgraded = daemon.update(old, self.exe_v2, expected_device=self.device_id, **options)
        self.assertEqual(upgraded['live']['device_id'], self.device_id)
        with closing(sqlite3.connect(old / upgraded['profile_snapshot'])) as db:
            self.assertEqual(db.execute('SELECT version FROM hm_profile').fetchone(), (1,))
        self.assertEqual(daemon.status(old, **options)['version']['schema'], 2)
        self.assertIsNone(daemon.update(old, self.exe_v2, **options)['profile_snapshot'])

    def test_launcher_upgrade_preserves_root_binding(self):
        self._make_harness(self.profile)
        options = dict(runner=_FakeLaunchdRunner(self.harnesses), platform_name="darwin", home=self.home, user="u")
        installed = daemon.install(self.profile, self.exe, **options)
        plist = Path(installed["unit_path"])
        tag = daemon.MANAGED_COMMENT_TAG
        plist.write_text(plist.read_text().replace(tag, tag + " build=old"))
        self.exe.write_text("#!/bin/sh\n# updated in place\n", encoding="utf-8")
        self.assertEqual(daemon.status(self.profile, **options)["state"], "running")
        updated = daemon.update(self.profile, self.exe, **options)
        self.assertNotEqual(updated["live"]["instance"], installed["live"]["instance"])
        self.assertNotIn("build=old", plist.read_text())

        # Another profile root cannot stop/remove the unit bound to self.profile
        other_profile = self.base / "prof2"
        other_profile.mkdir(mode=0o700)
        with closing(Store(other_profile)):
            pass
        with self.assertRaisesRegex(daemon.DaemonError, "bound to root"):
            daemon.stop(other_profile, **options)
        with self.assertRaisesRegex(daemon.DaemonError, "bound to root"):
            daemon.remove(other_profile, **options)

    def test_root_and_immutable_launcher_validations(self):
        runner = _FakeLaunchdRunner(self.harnesses)

        # Relative and ~ paths rejected
        with self.assertRaisesRegex(daemon.DaemonError, "explicit absolute"):
            daemon.install(Path("relative/prof"), self.exe, runner=runner, platform_name="darwin", home=self.home, user="u")
        with self.assertRaisesRegex(daemon.DaemonError, "explicit absolute"):
            daemon.install(Path("~/.maven/prof"), self.exe, runner=runner, platform_name="darwin", home=self.home, user="u")

        # Symlinked root rejected
        sym_root = self.base / "symprof"
        sym_root.symlink_to(self.profile)
        with self.assertRaisesRegex(daemon.DaemonError, "without symlinks"):
            daemon.install(sym_root, self.exe, runner=runner, platform_name="darwin", home=self.home, user="u")

        # Symlinked launcher rejected
        sym_exe = self.install_bin / "maven-link"
        sym_exe.symlink_to(self.exe)
        with self.assertRaisesRegex(daemon.DaemonError, "without symlinks"):
            daemon.install(self.profile, sym_exe, runner=runner, platform_name="darwin", home=self.home, user="u")

        # Shell interpreter launcher rejected
        fake_sh = self._make_launcher("zsh", "#!/bin/sh\n")
        with self.assertRaisesRegex(daemon.DaemonError, "shell/wrapper"):
            daemon.install(self.profile, fake_sh, runner=runner, platform_name="darwin", home=self.home, user="u")

        # Group-writable launcher rejected
        bad_mode = self._make_launcher("maven-gw", "#!/bin/sh\n", mode=0o775)
        with self.assertRaisesRegex(daemon.DaemonError, "unsafe permissions"):
            daemon.install(self.profile, bad_mode, runner=runner, platform_name="darwin", home=self.home, user="u")

        # Hardlinked launcher rejected
        hard_exe = self.install_bin / "maven-hard"
        os.link(self.exe, hard_exe)
        with self.assertRaisesRegex(daemon.DaemonError, "single link"):
            daemon.install(self.profile, hard_exe, runner=runner, platform_name="darwin", home=self.home, user="u")
        hard_exe.unlink()

        # Launcher inside git checkout rejected
        repo = self.base / "repo"
        (repo / ".git").mkdir(parents=True, mode=0o700)
        repo_exe = repo / "maven"
        repo_exe.write_text("#!/bin/sh\n", encoding="utf-8")
        os.chmod(repo_exe, 0o755)
        with self.assertRaisesRegex(daemon.DaemonError, "source checkout"):
            daemon.install(self.profile, repo_exe, runner=runner, platform_name="darwin", home=self.home, user="u")

        # Launcher inside profile root rejected
        in_root_exe = self.profile / "maven"
        in_root_exe.write_text("#!/bin/sh\n", encoding="utf-8")
        os.chmod(in_root_exe, 0o700)
        with self.assertRaisesRegex(daemon.DaemonError, "outside the mutable profile root"):
            daemon.install(self.profile, in_root_exe, runner=runner, platform_name="darwin", home=self.home, user="u")
        in_root_exe.unlink()

        # Flags cannot be injected via extension names.
        with self.assertRaisesRegex(daemon.DaemonError, "Invalid extension"):
            daemon.install(
                self.profile,
                self.exe,
                extensions=["--ui"],
                runner=runner,
                platform_name="darwin",
                home=self.home,
                user="u",
            )

        # Unsafe DBUS_SESSION_BUS_ADDRESS rejected on Linux
        lin_runner = _FakeSystemdRunner(self.harnesses, self.home / ".config/systemd/user", linger_enabled=True)
        with self.assertRaisesRegex(daemon.DaemonError, "Unsafe DBUS_SESSION_BUS_ADDRESS"):
            daemon.install(
                self.profile,
                self.exe,
                runner=lin_runner,
                platform_name="linux",
                home=self.home,
                user="u",
                env={"DBUS_SESSION_BUS_ADDRESS": "unix:path=/tmp/bus;exec=evil"},
            )


class PrivateLogRotationAndCLITests(DaemonTestBase):
    def test_private_log_rotation_rename_and_copytruncate(self):
        self._make_harness(self.profile)
        runner = _FakeLaunchdRunner(self.harnesses)
        installed = daemon.install(
            self.profile, self.exe, runner=runner, platform_name="darwin", home=self.home, user="u"
        )
        log_dir = Path(installed["log_dir"])
        stdout_log = log_dir / "stdout.log"

        # Running daemon -> copytruncate preserves open file descriptor
        with open(stdout_log, "ab") as writer:
            writer.write(b"A" * 128)
            writer.flush()
            res_running = daemon.rotate_logs(
                self.profile,
                max_log_bytes=64,
                max_log_files=2,
                runner=runner,
                platform_name="darwin",
                home=self.home,
                user="u",
            )
            self.assertTrue(res_running["running"])
            self.assertTrue(res_running["results"]["stdout"]["rotated"])
            self.assertEqual(res_running["results"]["stdout"]["mode"], "copytruncate")
            self.assertEqual((log_dir / "stdout.log.1").read_bytes(), b"A" * 128)
            self.assertEqual(stat.S_IMODE((log_dir / "stdout.log.1").lstat().st_mode), 0o600)
            self.assertEqual(stdout_log.stat().st_size, 0)
            # Subsequent write to original open fd still lands in stdout.log
            writer.write(b"B" * 90)
            writer.flush()

        # Stop daemon -> rename mode rotates and enforces max_log_files retention
        daemon.stop(self.profile, runner=runner, platform_name="darwin", home=self.home, user="u")
        res_stopped = daemon.rotate_logs(
            self.profile,
            max_log_bytes=64,
            max_log_files=2,
            runner=runner,
            platform_name="darwin",
            home=self.home,
            user="u",
        )
        self.assertFalse(res_stopped["running"])
        self.assertTrue(res_stopped["results"]["stdout"]["rotated"])
        self.assertEqual(res_stopped["results"]["stdout"]["mode"], "rename")
        self.assertEqual((log_dir / "stdout.log.1").read_bytes(), b"B" * 90)
        self.assertEqual((log_dir / "stdout.log.2").read_bytes(), b"A" * 128)
        self.assertEqual(stdout_log.stat().st_size, 0)

        # Third rotation prunes .3 (cap=2)
        stdout_log.write_bytes(b"C" * 100)
        daemon.rotate_logs(
            self.profile,
            max_log_bytes=64,
            max_log_files=2,
            runner=runner,
            platform_name="darwin",
            home=self.home,
            user="u",
        )
        self.assertEqual((log_dir / "stdout.log.1").read_bytes(), b"C" * 100)
        self.assertEqual((log_dir / "stdout.log.2").read_bytes(), b"B" * 90)
        self.assertFalse((log_dir / "stdout.log.3").exists())

        # Unsafe log permissions refused
        os.chmod(stdout_log, 0o644)
        with self.assertRaisesRegex(daemon.DaemonError, "unsafe log file"):
            daemon.rotate_logs(
                self.profile, force=True, runner=runner, platform_name="darwin", home=self.home, user="u"
            )

    def test_public_only_service_runs_without_private_adapters(self):
        self._make_harness(self.profile, with_extension=False)
        runner = _FakeLaunchdRunner(self.harnesses)
        parser = daemon.build_parser()
        flags = ["--root", str(self.profile), "--executable", str(self.exe), "--public-only"]
        for action in ("install", "update"):
            opts = parser.parse_args([action, *flags])
            res = daemon.dispatch_args(opts, runner=runner, platform_name="darwin", home=self.home, user="u")
            self.assertTrue(res["live"]["verified"])
            self.assertNotIn("--extension", res["argv"])

    def test_cli_dispatch_and_module_entrypoint(self):
        self._make_harness(self.profile)
        runner = _FakeLaunchdRunner(self.harnesses)
        parser = daemon.build_parser()

        opts = parser.parse_args(["install", "--root", str(self.profile), "--executable", str(self.exe)])
        res = daemon.dispatch_args(opts, runner=runner, platform_name="darwin", home=self.home, user="u")
        self.assertEqual(res["action"], "install")
        self.assertTrue(res["live"]["verified"])

        opts_st = parser.parse_args(["status", "--root", str(self.profile)])
        res_st = daemon.dispatch_args(opts_st, runner=runner, platform_name="darwin", home=self.home, user="u")
        self.assertEqual(res_st["state"], "running")

        opts_rm = parser.parse_args(["remove", "--root", str(self.profile)])
        res_rm = daemon.dispatch_args(opts_rm, runner=runner, platform_name="darwin", home=self.home, user="u")
        self.assertTrue(res_rm["removed"])

        # Real subprocess invocation of python -m tools.maven.daemon --help and structured JSON error on bad root
        repo_root = Path(__file__).resolve().parent.parent
        env = dict(os.environ, PYTHONPATH=str(repo_root))
        help_proc = subprocess.run(
            [sys.executable, "-B", "-m", "tools.maven.daemon", "--help"],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        self.assertEqual(help_proc.returncode, 0)
        self.assertIn("install", help_proc.stdout)
        self.assertIn("rotate-logs", help_proc.stdout)

        err_proc = subprocess.run(
            [sys.executable, "-B", "-m", "tools.maven.daemon", "status", "--root", "relative/not-abs"],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        self.assertEqual(err_proc.returncode, 2)
        payload = json.loads(err_proc.stdout)
        self.assertEqual(payload["status"], "error")
        self.assertIn("explicit absolute", payload["next_action"])


class PassTwoVerificationAndSmokeTests(DaemonTestBase):
    def test_live_build_comes_from_socket_not_inspecting_process(self):
        self._make_harness(self.profile)
        runner = _FakeLaunchdRunner(self.harnesses)
        build = dict(build_id="fast-dev-456", mode="fast-dev", dirty=True)

        def probe(root, timeout):
            reply = daemon._default_probe_socket(root, timeout)
            return dict(reply, **build) if reply else None

        options = dict(runner=runner, platform_name="darwin", home=self.home, user="u", probe_socket=probe)
        installed = daemon.install(self.profile, self.exe, **options)
        status = daemon.status(self.profile, **options)
        self.assertTrue(status["socket"]["device_verified"])
        for observed in (installed["live"], status["socket"]):
            self.assertEqual({key: observed[key] for key in build}, build)
        offline = daemon.status(self.profile, **dict(options, probe_socket=lambda r, t: None))
        self.assertFalse(offline["socket"]["reachable"])
        for key in build:
            self.assertIsNone(offline["socket"][key])

    def test_nexus_capability_enforcement_and_version_db_peer_integrity_status(self):
        # Partial Nexus capabilities (only inbox, missing calendar/collect/planning/vault) must fail closed & roll back
        self._make_harness(self.profile, extensions={"inbox": lambda s, o, a: {"items": []}})
        runner = _FakeLaunchdRunner(self.harnesses)
        with self.assertRaisesRegex(daemon.DaemonError, "missing required extension capabilities: calendar, collect, planning, vault"):
            daemon.install(
                self.profile,
                self.exe,
                runner=runner,
                platform_name="darwin",
                home=self.home,
                user="u",
                timeout=0.6,
            )
        plist_path = self.home / "Library" / "LaunchAgents" / f"{daemon.DEFAULT_LAUNCHD_LABEL}.plist"
        self.assertFalse(plist_path.exists())

        # Full Nexus capabilities succeed and status reports version + O(1) DB health + peer_integrity
        self._make_harness(self.profile)
        installed = daemon.install(
            self.profile,
            self.exe,
            max_log_bytes=2048,
            max_log_files=3,
            runner=runner,
            platform_name="darwin",
            home=self.home,
            user="u",
        )
        self.assertTrue(installed["live"]["verified"])
        self.assertIsNotNone(installed["live"]["version"])

        # Populate hm_peer_integrity using real peer_integrity.step()
        with closing(Store(self.profile)) as store:
            store.db.execute(peer_integrity.SCHEMA)
            peer_integrity.step(store)

        st = daemon.status(self.profile, runner=runner, platform_name="darwin", home=self.home, user="u")
        self.assertEqual(st["state"], "running")
        self.assertTrue(st["socket"]["extensions_verified"])
        self.assertEqual(st["socket"]["missing_capabilities"], [])
        self.assertEqual(st["version"]["live"], installed["live"]["version"])
        self.assertEqual(st["version"]["schema"], 2)
        self.assertEqual(st["version"]["sqlite"], sqlite3.sqlite_version)
        self.assertTrue(st["database"]["healthy"])
        self.assertEqual(st["database"]["journal_mode"], "wal")
        self.assertGreater(st["database"]["database_bytes"], 0)
        self.assertGreater(st["database"]["page_count"], 0)
        self.assertTrue(st["database"]["peer_integrity"]["available"])
        self.assertEqual(st["database"]["peer_integrity"]["state"], "verified")
        self.assertFalse(st["database"]["peer_integrity"]["failed"])

        # Simulate peer integrity failure -> status degrades cleanly without full scan
        with closing(sqlite3.connect(self.profile / "maven.sqlite3", isolation_level=None)) as conn:
            conn.execute("UPDATE hm_peer_integrity SET failed=1 WHERE singleton=1")
        degraded = daemon.status(self.profile, runner=runner, platform_name="darwin", home=self.home, user="u")
        self.assertEqual(degraded["state"], "degraded")
        self.assertFalse(degraded["database"]["healthy"])
        self.assertEqual(degraded["database"]["peer_integrity"]["state"], "failed")
        self.assertTrue(any("integrity failure" in issue for issue in degraded["issues"]))

    def test_pip_long_venv_trampoline_shebang_rules_and_launcher_process_match(self):
        # Build a >127-char virtualenv path containing a real pip #!/bin/sh '''exec' trampoline
        long_venv = self.base / ("long_venv_" + "x" * 70) / ("nested_install_" + "y" * 60)
        venv_bin = long_venv / "bin"
        venv_bin.mkdir(parents=True, mode=0o755)
        (long_venv / "pyvenv.cfg").write_text("home = /usr/bin\n", encoding="utf-8")
        venv_py = venv_bin / "python"
        venv_py.symlink_to(Path(sys.executable))
        self.assertGreater(len(str(venv_py)), 127)

        meta_dir = long_venv / "lib" / "python3.14" / "site-packages" / "maven_cloud_memory-0.2.0.dist-info"
        meta_dir.mkdir(parents=True, mode=0o755)
        (meta_dir / "METADATA").write_text("Metadata-Version: 2.1\nName: maven-cloud-memory\nVersion: 0.2.0\n", encoding="utf-8")

        pip_launcher = venv_bin / "maven"
        pip_launcher.write_text(
            f"#!/bin/sh\n'''exec' '{venv_py}' \"$0\" \"$@\"\n' '''\nimport sys\n",
            encoding="utf-8",
        )
        os.chmod(pip_launcher, 0o755)

        exe_info = daemon._validate_executable(pip_launcher, root=self.profile, uid=os.geteuid())
        self.assertEqual(exe_info["launcher_kind"], "pip_sh_trampoline")
        self.assertEqual(exe_info["interpreter"], str(venv_py))
        self.assertEqual(exe_info["package_version"], "0.2.0")

        # Direct >127-char shebang without pip trampoline MUST be rejected
        bad_long = venv_bin / "maven-direct-long"
        bad_long.write_text(f"#!{venv_py}\nimport sys\n", encoding="utf-8")
        os.chmod(bad_long, 0o755)
        with self.assertRaisesRegex(daemon.DaemonError, "exceeds 127 bytes"):
            daemon._validate_executable(bad_long, root=self.profile, uid=os.geteuid())

        # PATH-dependent #!/usr/bin/env and login shell #!/bin/sh -l MUST be rejected
        env_launcher = self._make_launcher("maven-env", "#!/usr/bin/env python3\n")
        with self.assertRaisesRegex(daemon.DaemonError, "PATH-dependent"):
            daemon._validate_executable(env_launcher, root=self.profile, uid=os.geteuid())
        login_launcher = self._make_launcher("maven-login-sh", "#!/bin/sh -l\nexec /bin/true\n")
        with self.assertRaisesRegex(daemon.DaemonError, "login shell"):
            daemon._validate_executable(login_launcher, root=self.profile, uid=os.geteuid())

        # Launcher process mismatch fails closed during install (and rolls back)
        self._make_harness(self.profile)
        runner = _FakeLaunchdRunner(self.harnesses)
        with self.assertRaisesRegex(daemon.DaemonError, "Live launcher verification failed.*rolled back"):
            daemon.install(
                self.profile,
                pip_launcher,
                runner=runner,
                platform_name="darwin",
                home=self.home,
                user="u",
                inspect_process=lambda pid: {
                    "pid": pid,
                    "uid": os.geteuid(),
                    "argv": [str(venv_py), "/some/other/maven", "--root", str(self.profile), "serve", "--extension", "nexus", "--ui"],
                },
                probe_socket=lambda r, t: None
                if not runner.loaded
                else {
                    "protocol": 1,
                    "device_id": self.device_id,
                    "instance": "inst-1",
                    "version": "0.2.0",
                    "extensions": sorted(daemon.REQUIRED_NEXUS_CAPABILITIES),
                    "services": {"ui": "started"},
                },
            )

        # Matching pip trampoline argv + matching version passes install and status
        matching_proc = lambda pid: {
            "pid": pid,
            "uid": os.geteuid(),
            "argv": [str(venv_py), str(pip_launcher), "--root", str(self.profile), "serve", "--extension", "nexus", "--ui"],
        }
        matching_probe = lambda r, t: None if not runner.loaded else {
            "protocol": 1,
            "device_id": self.device_id,
            "instance": "inst-2",
            "version": "0.2.0",
            "extensions": sorted(daemon.REQUIRED_NEXUS_CAPABILITIES),
            "services": {"ui": "started"},
        }
        installed = daemon.install(
            self.profile,
            pip_launcher,
            runner=runner,
            platform_name="darwin",
            home=self.home,
            user="u",
            inspect_process=matching_proc,
            probe_socket=matching_probe,
        )
        self.assertTrue(installed["live"]["launcher_process_verified"])

        st_ok = daemon.status(
            self.profile,
            runner=runner,
            platform_name="darwin",
            home=self.home,
            user="u",
            inspect_process=matching_proc,
            probe_socket=matching_probe,
        )
        self.assertEqual(st_ok["state"], "running")
        self.assertTrue(st_ok["launcher"]["process_match"])
        self.assertTrue(st_ok["version"]["version_match"])

        # Version mismatch degrades status
        st_ver_bad = daemon.status(
            self.profile,
            runner=runner,
            platform_name="darwin",
            home=self.home,
            user="u",
            inspect_process=matching_proc,
            probe_socket=lambda r, t: {
                "protocol": 1,
                "device_id": self.device_id,
                "instance": "inst-2",
                "version": "0.1.0",
                "extensions": sorted(daemon.REQUIRED_NEXUS_CAPABILITIES),
                "services": {"ui": "started"},
            },
        )
        self.assertEqual(st_ver_bad["state"], "degraded")
        self.assertFalse(st_ver_bad["version"]["version_match"])

    def test_unattended_background_log_maintenance_and_noop(self):
        # Non-daemon profile without logs/daemon directory is a safe no-op
        noop = daemon.maintain_logs(self.profile, env={})
        self.assertEqual(noop["status"], "noop")
        self.assertFalse((self.profile / "logs").exists())

        log_dir = self.profile / "logs" / "daemon"
        log_dir.mkdir(parents=True, mode=0o700)
        stdout_log = log_dir / "stdout.log"
        stderr_log = log_dir / "stderr.log"
        for p in (stdout_log, stderr_log):
            p.write_bytes(b"")
            os.chmod(p, 0o600)

        unit_env = {
            daemon.LOG_DIR_ENV: str(log_dir),
            daemon.LOG_MAX_BYTES_ENV: "64",
            daemon.LOG_MAX_FILES_ENV: "2",
        }
        stop_ev = threading.Event()
        worker = threading.Thread(
            target=daemon.run_log_maintenance,
            args=(self.profile, stop_ev),
            kwargs={"interval": 0.05, "env": unit_env},
            daemon=True,
        )
        worker.start()
        try:
            with open(stdout_log, "ab") as writer:
                writer.write(b"L" * 120)
                writer.flush()
                deadline = time.monotonic() + 3.0
                while not (log_dir / "stdout.log.1").exists() and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertTrue((log_dir / "stdout.log.1").is_file())
                self.assertEqual((log_dir / "stdout.log.1").read_bytes(), b"L" * 120)
                self.assertEqual(stat.S_IMODE((log_dir / "stdout.log.1").lstat().st_mode), 0o600)
                writer.write(b"next")
                writer.flush()
            self.assertEqual(stdout_log.read_bytes(), b"next")
        finally:
            stop_ev.set()
            worker.join(timeout=3)

    def test_linux_gen_caller_path_hc_discovery_and_crash_restart_directives(self):
        # Remove ~/.local/bin/hc so discovery uses safe caller PATH (e.g. Linux GEN custom bin dir)
        self.hc_bin.unlink()
        gen_bin = self.base / "gen_tools_bin"
        gen_bin.mkdir(mode=0o755)
        gen_hc = gen_bin / "hc"
        gen_hc.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        os.chmod(gen_hc, 0o755)

        self._make_harness(self.profile)
        unit_dir = self.home / ".config" / "systemd" / "user"
        runner = _FakeSystemdRunner(self.harnesses, unit_dir, linger_enabled=True)
        caller_env = {
            "PATH": f"{gen_bin}:/usr/bin:/bin",
            "XDG_RUNTIME_DIR": "/run/user/1000",
            "DBUS_SESSION_BUS_ADDRESS": "unix:path=/run/user/1000/bus",
            "OP_SERVICE_ACCOUNT_TOKEN": "must-never-leak",
            "AWS_SECRET_ACCESS_KEY": "must-never-leak",
        }
        installed = daemon.install(
            self.profile,
            self.exe,
            max_log_bytes=1024,
            max_log_files=4,
            runner=runner,
            platform_name="linux",
            home=self.home,
            user="genuser",
            env=caller_env,
        )
        self.assertTrue(installed["environment"]["hc_discoverable"])
        self.assertEqual(installed["environment"]["hc_path"], str(gen_hc))
        self.assertIn(str(gen_bin), installed["environment"]["path_entries"])

        unit_text = Path(installed["unit_path"]).read_text(encoding="utf-8")
        self.assertIn("StartLimitIntervalSec=120", unit_text)
        self.assertIn("StartLimitBurst=5", unit_text)
        self.assertIn("Restart=on-failure", unit_text)
        self.assertIn("RestartSec=5", unit_text)
        self.assertIn("StandardInput=null", unit_text)
        self.assertIn("UMask=0077", unit_text)
        self.assertIn(f'Environment="{daemon.LOG_MAX_BYTES_ENV}=1024"', unit_text)
        self.assertIn(f'Environment="{daemon.LOG_MAX_FILES_ENV}=4"', unit_text)
        self.assertNotIn("OP_SERVICE_ACCOUNT_TOKEN", unit_text)
        self.assertNotIn("AWS_SECRET_ACCESS_KEY", unit_text)

    def test_real_process_disposable_smoke_long_venv_pip_launcher_log_rotation_and_crash_recovery(self):
        """Spawn a real >127-char pip trampoline child process (no live OS service registration)."""
        repo_root = Path(__file__).resolve().parent.parent
        long_venv = self.base / ("smoke_venv_" + "a" * 70) / ("sub_" + "b" * 60)
        venv_bin = long_venv / "bin"
        venv_bin.mkdir(parents=True, mode=0o755)
        (long_venv / "pyvenv.cfg").write_text("home = /usr/bin\n", encoding="utf-8")
        venv_py = venv_bin / "python"
        venv_py.symlink_to(Path(sys.executable))
        self.assertGreater(len(str(venv_py)), 127)

        # Real pip #!/bin/sh '''exec' trampoline invoking foreground Runtime + serve + run_log_maintenance
        site_paths = [str(repo_root), *[p for p in sys.path if p]]
        smoke_launcher = venv_bin / "maven"
        smoke_launcher.write_text(
            f"#!/bin/sh\n"
            f"'''exec' '{venv_py}' \"$0\" \"$@\"\n"
            f"' '''\n"
            f"import os, signal, sys, time\n"
            f"for p in reversed({site_paths!r}):\n"
            f"    if p not in sys.path:\n"
            f"        sys.path.insert(0, p)\n"
            f"from pathlib import Path\n"
            f"from tools.maven import daemon\n"
            f"from tools.maven.runtime import Runtime\n"
            f"from tools.maven.service import serve\n"
            f"root = Path(sys.argv[2])\n"
            f"exts = {{c: (lambda s, o, a: {{'items': []}}) for c in sorted(daemon.REQUIRED_NEXUS_CAPABILITIES)}}\n"
            f"rt = Runtime(root, extensions=exts)\n"
            f"for sig in (signal.SIGTERM, signal.SIGINT):\n"
            f"    signal.signal(sig, lambda *_: rt.stop.set())\n"
            f"def emit_ready(info):\n"
            f"    print('READY ' + ('X' * 120), flush=True)\n"
            f"services = {{\n"
            f"    'ui': lambda: rt.stop.wait(),\n"
            f"    'daemon_logs': lambda: daemon.run_log_maintenance(rt.root, rt.stop, interval=0.05),\n"
            f"}}\n"
            f"serve(rt, ui=False, ready=emit_ready, services=services)\n",
            encoding="utf-8",
        )
        os.chmod(smoke_launcher, 0o755)

        exe_info = daemon._validate_executable(smoke_launcher, root=self.profile, uid=os.geteuid())
        self.assertEqual(exe_info["launcher_kind"], "pip_sh_trampoline")

        log_dir, stdout_log, stderr_log = daemon._prepare_private_logs(self.profile, None, uid=os.geteuid())
        service_env, _ = daemon._build_service_env(
            platform_name="darwin" if sys.platform == "darwin" else "linux",
            home=self.home,
            uid=os.geteuid(),
            user="smokeuser",
            log_dir=log_dir,
            max_log_bytes=64,
            max_log_files=2,
        )
        argv = daemon._build_command_argv(exe_info["path"], self.profile, ("nexus",), True)
        plist_bytes = daemon._render_launchd_plist(
            label=daemon.DEFAULT_LAUNCHD_LABEL,
            argv=argv,
            root=self.profile,
            stdout_log=stdout_log,
            stderr_log=stderr_log,
            service_env=service_env,
        )
        parsed = plistlib.loads(plist_bytes)

        def spawn_from_plist() -> subprocess.Popen:
            out_fd = os.open(parsed["StandardOutPath"], os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW)
            err_fd = os.open(parsed["StandardErrorPath"], os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW)
            try:
                return subprocess.Popen(
                    parsed["ProgramArguments"],
                    cwd=parsed["WorkingDirectory"],
                    env=parsed["EnvironmentVariables"],
                    stdin=subprocess.DEVNULL,
                    stdout=out_fd,
                    stderr=err_fd,
                )
            finally:
                os.close(out_fd)
                os.close(err_fd)

        proc1 = spawn_from_plist()
        proc2: subprocess.Popen | None = None
        try:
            # Verify live socket + Nexus capabilities + exact device + real OS process launcher match
            live1 = daemon._verify_live_runtime(
                self.profile,
                self.device_id,
                expected_extensions=("nexus",),
                expect_ui=True,
                exe_info=exe_info,
                uid=os.geteuid(),
                mgr_pid=proc1.pid,
                timeout=8.0,
                probe_socket=daemon._default_probe_socket,
            )
            self.assertTrue(live1["verified"])
            self.assertEqual(live1["device_id"], self.device_id)
            self.assertTrue(daemon.REQUIRED_NEXUS_CAPABILITIES <= set(live1["extensions"]))
            self.assertTrue(live1["launcher_process_verified"])

            # Verify unattended run_log_maintenance rotated READY log automatically inside real child process
            deadline = time.monotonic() + 5.0
            while not (log_dir / "stdout.log.1").exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertTrue((log_dir / "stdout.log.1").is_file())
            self.assertIn(b"READY ", (log_dir / "stdout.log.1").read_bytes())

            # Simulate crash (SIGKILL) -> lock releases and replacement starts cleanly with a new instance
            proc1.send_signal(signal.SIGKILL)
            proc1.wait(timeout=5)
            self.assertFalse(daemon._lock_held(self.profile))

            proc2 = spawn_from_plist()
            live2 = daemon._verify_live_runtime(
                self.profile,
                self.device_id,
                expected_extensions=("nexus",),
                expect_ui=True,
                exe_info=exe_info,
                uid=os.geteuid(),
                mgr_pid=proc2.pid,
                previous_instance=live1["instance"],
                timeout=8.0,
                probe_socket=daemon._default_probe_socket,
            )
            self.assertNotEqual(live2["instance"], live1["instance"])
            self.assertEqual(live2["device_id"], self.device_id)
            self.assertTrue(live2["launcher_process_verified"])

            # Clean SIGTERM exits 0 and removes h.sock
            proc2.send_signal(signal.SIGTERM)
            self.assertEqual(proc2.wait(timeout=5), 0)
            self.assertFalse((self.profile / "h.sock").exists())
        finally:
            for p in (proc1, proc2):
                if p is not None and p.poll() is None:
                    p.kill()
                    p.wait(timeout=5)


if __name__ == "__main__":
    unittest.main()
