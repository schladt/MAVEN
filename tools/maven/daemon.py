"""Clean, reversible per-user daemon management for MAVEN (macOS launchd & Linux systemd --user).

Manages a foreground ``maven --root <ABS> serve --extension nexus --ui`` process
(never ``--review-console``, never a login shell, never secrets in service
environment) bound to an explicit owner-selected profile root and an absolute,
canonical, immutable installed launcher path.

Safety invariants:
- Refuses to overwrite, control, or remove foreign (unmanaged) launchd plists,
  systemd units, or loaded services.
- Refuses duplicate runtimes by checking ``service.lock`` and ``h.sock`` before
  starting, and waiting for full release before restart/update.
- Verifies live runtime health over ``h.sock`` using ``tools.maven.service.request``
  and confirms ``device_id`` matches ``<root>/maven.sqlite3`` (and optional
  ``--expected-device``), loaded extensions, and ``ui`` background state.
- Automatically rolls back failed installs (removing newly created units) and
  failed updates (restoring prior unit bytes and restarting if previously active).
- Keeps private 0700/0600 service logs inside the private profile (or an explicit
  owner-private log directory) with safe rename and copy-truncate rotation.
"""
from __future__ import annotations

import argparse
from contextlib import closing
from dataclasses import dataclass
import errno
import fcntl
import hashlib
from importlib import metadata as importlib_metadata
import json
import os
from pathlib import Path
import plistlib
import pwd
import re
import shlex
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Callable, Mapping, Protocol, Sequence
from uuid import UUID

from .runtime import PROTOCOL
from .service import request as service_request

SCHEMA_VERSION = 1

DEFAULT_LAUNCHD_LABEL = "com.maven.daemon"
DEFAULT_SYSTEMD_UNIT = "maven-daemon.service"
DEFAULT_EXTENSIONS: tuple[str, ...] = ("nexus",)
REQUIRED_NEXUS_CAPABILITIES: frozenset[str] = frozenset({
    "calendar",
    "collect",
    "inbox",
    "planning",
    "vault",
})
DEFAULT_MAX_LOG_BYTES = 5 * 1024 * 1024
DEFAULT_MAX_LOG_FILES = 5
DEFAULT_LOG_MAINTENANCE_INTERVAL = 60.0
DEFAULT_TIMEOUT = 15.0
DEFAULT_STATUS_TIMEOUT = 5.0
_SHEBANG_MAX_BYTES = 127

MANAGED_MARKER_ENV = "MAVEN_DAEMON_MANAGED"
MANAGED_MARKER_VALUE = "1"
LOG_DIR_ENV = "MAVEN_DAEMON_LOG_DIR"
LOG_MAX_BYTES_ENV = "MAVEN_DAEMON_LOG_MAX_BYTES"
LOG_MAX_FILES_ENV = "MAVEN_DAEMON_LOG_MAX_FILES"
LAUNCHER_SHA256_ENV = "MAVEN_DAEMON_LAUNCHER_SHA256"
MANAGED_COMMENT_TAG = "MAVEN-DAEMON-MANAGED: v1"

_LAUNCHD_LABEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,199}$")
_SYSTEMD_UNIT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,190}\.service$")
_EXTENSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_DBUS_UNIX_RE = re.compile(r"^unix:path=/[^\x00-\x1f\s;,]+$")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")
_PEM_RE = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")
_FORBIDDEN_SECRET_ENV_RE = re.compile(
    r"(?:SECRET|TOKEN|PASSWORD|PASSWD|PRIVATE_KEY|API_KEY|ACCESS_KEY|CREDENTIAL|"
    r"COOKIE|BEARER|AUTHORIZATION|AUTH_TOKEN|AWS_|OPENAI_|ANTHROPIC_|GEMINI_|"
    r"GITHUB_|SLACK_|SIGNAL_|OP_SERVICE_ACCOUNT)",
    re.IGNORECASE,
)

_FORBIDDEN_SHELL_NAMES = frozenset({
    "sh", "bash", "zsh", "dash", "fish", "csh", "tcsh", "ksh", "mksh", "ash",
    "nu", "pwsh", "env", "sudo", "su",
})
_DIRECT_TEMP_DIRS = frozenset({Path("/tmp"), Path("/var/tmp"), Path("/private/tmp")})
_SYNCED_FOLDER_NAMES = frozenset({
    "cloudstorage", "dropbox", "onedrive", "google drive", "mobile documents",
})
_ALLOWED_ENV_KEYS = frozenset({
    MANAGED_MARKER_ENV,
    LOG_DIR_ENV,
    LOG_MAX_BYTES_ENV,
    LOG_MAX_FILES_ENV,
    LAUNCHER_SHA256_ENV,
    "HOME",
    "USER",
    "LOGNAME",
    "PATH",
    "LANG",
    "PYTHONNOUSERSITE",
    "PYTHONDONTWRITEBYTECODE",
    "XDG_RUNTIME_DIR",
    "DBUS_SESSION_BUS_ADDRESS",
})


class DaemonError(ValueError):
    """Base error for MAVEN daemon validation, ownership, runtime, or service operations."""


class ForeignUnitError(DaemonError):
    """Raised when an existing service unit or loaded job is not MAVEN-managed."""


class DuplicateRuntimeError(DaemonError):
    """Raised when another runtime already holds the profile lock or socket."""


@dataclass(frozen=True)
class CommandResult:
    returncode: int
    stdout: str
    stderr: str


class CommandRunner(Protocol):
    def run(
        self,
        argv: Sequence[str],
        *,
        env: Mapping[str, str] | None = None,
        timeout: float = 30.0,
    ) -> CommandResult: ...

    def which(self, name: str, *, path: str | None = None) -> str | None: ...


class SubprocessRunner:
    """Direct argv subprocess runner (never invokes a shell)."""

    def run(
        self,
        argv: Sequence[str],
        *,
        env: Mapping[str, str] | None = None,
        timeout: float = 30.0,
    ) -> CommandResult:
        try:
            proc = subprocess.run(
                list(argv),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=dict(env) if env is not None else None,
                timeout=timeout,
                check=False,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
        except OSError as exc:
            raise DaemonError(f"Failed to execute {argv[0]}: {exc}") from exc
        except subprocess.TimeoutExpired as exc:
            raise DaemonError(f"Command timed out after {timeout}s: {argv[0]}") from exc
        return CommandResult(returncode=proc.returncode, stdout=proc.stdout, stderr=proc.stderr)

    def which(self, name: str, *, path: str | None = None) -> str | None:
        return shutil.which(name, path=path)


def _require_str(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value or _CONTROL_CHARS_RE.search(value):
        raise DaemonError(f"Invalid {label}: expected a non-empty single-line string.")
    return value


def _validate_uuid(value: str, label: str) -> str:
    text = _require_str(value, label)
    try:
        parsed = UUID(text)
    except ValueError as exc:
        raise DaemonError(f"Invalid {label}: expected a canonical UUID.") from exc
    if str(parsed) != text:
        raise DaemonError(f"Invalid {label}: expected a canonical lowercase UUID.")
    return text


def _normalize_platform(platform_name: str | None) -> str:
    plat = sys.platform if platform_name is None else platform_name
    if plat == "darwin":
        return "darwin"
    if isinstance(plat, str) and plat.startswith("linux"):
        return "linux"
    raise DaemonError(f"Unsupported platform {plat!r}: per-user daemon supports macOS launchd and Linux systemd --user.")


def _resolve_uid_user_home(
    *,
    uid: int | None = None,
    user: str | None = None,
    home: str | Path | None = None,
) -> tuple[int, str, Path]:
    effective_uid = os.geteuid() if uid is None else int(uid)
    if effective_uid < 0:
        raise DaemonError("Invalid user ID.")
    if user is None:
        try:
            effective_user = pwd.getpwuid(effective_uid).pw_name
        except KeyError as exc:
            raise DaemonError(f"Unable to determine username for UID {effective_uid}.") from exc
    else:
        effective_user = _require_str(user, "user")
        if not re.fullmatch(r"[A-Za-z0-9._-]+", effective_user):
            raise DaemonError(f"Invalid username: {effective_user!r}")
    if home is None:
        try:
            raw_home = Path(pwd.getpwuid(effective_uid).pw_dir)
        except KeyError:
            raw_home = Path.home()
    else:
        raw_home = Path(_require_str(str(home), "home"))
    if not raw_home.is_absolute() or ".." in raw_home.parts:
        raise DaemonError("Home directory must be an absolute path without '..'.")
    resolved_home = raw_home.resolve(strict=True)
    info = resolved_home.lstat()
    if not stat.S_ISDIR(info.st_mode):
        raise DaemonError(f"Home directory is not a directory: {resolved_home}")
    return effective_uid, effective_user, resolved_home


def _validate_service_name(name: str | None, platform_name: str) -> str:
    if platform_name == "darwin":
        label = DEFAULT_LAUNCHD_LABEL if name is None else _require_str(name, "launchd label")
        if (
            not _LAUNCHD_LABEL_RE.fullmatch(label)
            or ".." in label
            or label.startswith(".")
            or label.endswith(".")
        ):
            raise DaemonError(f"Invalid launchd label: {label!r}")
        return label
    unit = DEFAULT_SYSTEMD_UNIT if name is None else _require_str(name, "systemd unit")
    if not _SYSTEMD_UNIT_RE.fullmatch(unit) or ".." in unit or unit.startswith("."):
        raise DaemonError(f"Invalid systemd user service unit name: {unit!r}")
    return unit


def _validate_extensions(extensions: Sequence[str] | None) -> tuple[str, ...]:
    if extensions is None:
        return DEFAULT_EXTENSIONS
    result: list[str] = []
    seen: set[str] = set()
    for raw in extensions:
        item = _require_str(raw, "extension")
        if item.startswith("-") or not _EXTENSION_RE.fullmatch(item):
            raise DaemonError(f"Invalid extension name: {item!r}")
        if item not in seen:
            seen.add(item)
            result.append(item)
    return tuple(result)


def _check_no_symlinks(path: Path, label: str) -> None:
    for part in (path, *path.parents):
        if part.is_symlink():
            raise DaemonError(f"{label} must be a canonical physical path without symlinks: {part}")


def _validate_explicit_abs_path(raw: str | Path, label: str) -> Path:
    text = _require_str(str(raw), label)
    if text.startswith("~"):
        raise DaemonError(f"{label} must be an explicit absolute path, not '~': {text}")
    path = Path(text)
    if not path.is_absolute() or ".." in path.parts:
        raise DaemonError(f"{label} must be an explicit absolute path without '..': {text}")
    return path


def _validate_root(
    root: str | Path,
    *,
    expected_device: str | None = None,
    uid: int,
    env: Mapping[str, str] | None = None,
    platform_name: str,
) -> tuple[Path, str]:
    path = _validate_explicit_abs_path(root, "root")
    _check_no_symlinks(path, "root")
    try:
        resolved = path.resolve(strict=True)
    except OSError as exc:
        raise DaemonError(f"Profile root does not exist: {path}") from exc
    if resolved != path:
        raise DaemonError(f"Profile root must be canonical: {path} != {resolved}")
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != uid or (info.st_mode & 0o077):
        raise DaemonError("Profile root must be an owner-private directory (0700).")

    source_env = os.environ if env is None else env
    watched = [Path(p).expanduser().resolve() for p in source_env.get("MAVEN_SYNC_ROOTS", "").split(os.pathsep) if p]
    if any(path.is_relative_to(w) for w in watched) or any(
        p.name.casefold() in _SYNCED_FOLDER_NAMES
        or (p / ".git").exists()
        or (p / ".maven" / "project.json").exists()
        for p in (path, *path.parents)
    ):
        raise DaemonError("Profile root must be an unsynchronized private directory outside workspaces.")

    socket_limit = 104 if platform_name == "darwin" else 108
    if len(os.fsencode(str(path / "h.sock"))) >= socket_limit:
        raise DaemonError("Choose a shorter absolute path for the private profile (Unix socket path limit).")

    db_path = path / "maven.sqlite3"
    if not os.path.lexists(db_path):
        raise DaemonError(f"Profile database missing: {db_path}. Initialize the profile before installing the daemon.")
    for suffix in ("", "-wal", "-shm", "-journal"):
        item = db_path.with_name(db_path.name + suffix)
        try:
            st = item.lstat()
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(st.st_mode) or st.st_uid != uid or st.st_nlink != 1 or (st.st_mode & 0o077):
            raise DaemonError(f"Unsafe profile database or sidecar: {item}")

    try:
        with closing(sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True, timeout=5)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA trusted_schema=OFF")
            row = conn.execute("SELECT device, version FROM hm_profile WHERE singleton=1").fetchone()
    except sqlite3.Error as exc:
        raise DaemonError(f"Unable to read profile identity from {db_path}: {exc}") from exc

    if not row or row["version"] != 1:
        raise DaemonError("Profile database lacks a valid schema-1 hm_profile identity.")
    device_id = _validate_uuid(row["device"], "profile device_id")

    if expected_device is not None:
        wanted = _validate_uuid(expected_device, "expected_device")
        if device_id != wanted:
            raise DaemonError(f"Profile device mismatch: expected {wanted}, found {device_id}.")

    return path, device_id


def _validate_executable(executable: str | Path, *, root: Path, uid: int) -> dict[str, Any]:
    path = _validate_explicit_abs_path(executable, "executable")
    _check_no_symlinks(path, "executable")
    try:
        resolved = path.resolve(strict=True)
    except OSError as exc:
        raise DaemonError(f"Installed launcher does not exist: {path}") from exc
    if resolved != path:
        raise DaemonError(f"Installed launcher path must be canonical: {path} != {resolved}")

    if path.name.lower() in _FORBIDDEN_SHELL_NAMES:
        raise DaemonError(f"Refusing shell/wrapper launcher {path.name!r}; supply the installed maven executable directly.")
    if path.is_relative_to(root):
        raise DaemonError("Installed launcher must live outside the mutable profile root.")
    if path.parent in _DIRECT_TEMP_DIRS:
        raise DaemonError("Refusing mutable temporary directory as installed launcher location.")
    if any((p / ".git").exists() or (p / ".maven" / "project.json").exists() for p in path.parents):
        raise DaemonError("Refusing launcher inside a source checkout or project workspace.")

    parent_stat = path.parent.lstat()
    parent_mode = stat.S_IMODE(parent_stat.st_mode)
    if not stat.S_ISDIR(parent_stat.st_mode) or parent_stat.st_uid not in (uid, 0) or (parent_mode & 0o022):
        raise DaemonError(f"Launcher parent directory must be owned by user/root and not group/world-writable: {path.parent}")

    for ancestor in path.parents[1:]:
        ast = ancestor.lstat()
        amode = stat.S_IMODE(ast.st_mode)
        if ast.st_uid not in (uid, 0):
            raise DaemonError(f"Launcher ancestor directory has untrusted owner: {ancestor}")
        if (amode & 0o002) and not (amode & stat.S_ISVTX):
            raise DaemonError(f"Launcher ancestor directory is world-writable: {ancestor}")

    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as exc:
        raise DaemonError(f"Unable to open installed launcher {path}: {exc}") from exc
    try:
        info = os.fstat(fd)
        mode = stat.S_IMODE(info.st_mode)
        if not stat.S_ISREG(info.st_mode):
            raise DaemonError(f"Installed launcher must be a regular file: {path}")
        if info.st_uid not in (uid, 0):
            raise DaemonError(f"Installed launcher must be owned by current user or root: {path}")
        if info.st_nlink != 1:
            raise DaemonError(f"Installed launcher must have a single link (no hardlink aliases): {path}")
        if mode & 0o7022:
            raise DaemonError(
                f"Installed launcher has unsafe permissions ({oct(mode)}); must not be group/world-writable or setuid/setgid."
            )
        executable_ok = bool(mode & 0o100) if info.st_uid == uid else bool(mode & 0o001)
        if not executable_ok:
            raise DaemonError(f"Installed launcher is not executable by this user: {path}")

        digest = hashlib.sha256()
        head = bytearray()
        while chunk := os.read(fd, 65536):
            if len(head) < 1024:
                head.extend(chunk[: 1024 - len(head)])
            digest.update(chunk)
        after = os.fstat(fd)
        if any(
            getattr(after, attr) != getattr(info, attr)
            for attr in ("st_dev", "st_ino", "st_mode", "st_uid", "st_nlink", "st_size", "st_mtime_ns", "st_ctime_ns")
        ):
            raise DaemonError(f"Installed launcher changed while inspecting it: {path}")
    finally:
        os.close(fd)

    script_info = _inspect_launcher_header(bytes(head), path=path, uid=uid)
    package_version = _discover_launcher_package_version(path, script_info.get("interpreter"))

    return {
        "path": str(path),
        "sha256": digest.hexdigest(),
        "mode": mode,
        "uid": info.st_uid,
        "dev": info.st_dev,
        "ino": info.st_ino,
        "size": info.st_size,
        "launcher_kind": script_info["launcher_kind"],
        "interpreter": script_info["interpreter"],
        "resolved_interpreter": script_info["resolved_interpreter"],
        "package_version": package_version,
    }


def _validate_interpreter_binary(raw_interp: str, *, uid: int, source_path: Path) -> tuple[str, str]:
    interp = _validate_explicit_abs_path(raw_interp, "launcher interpreter")
    try:
        resolved = interp.resolve(strict=True)
        info = resolved.stat()
    except OSError as exc:
        raise DaemonError(f"Launcher interpreter not found for {source_path}: {interp}") from exc
    mode = stat.S_IMODE(info.st_mode)
    if not stat.S_ISREG(info.st_mode) or info.st_uid not in (uid, 0) or (mode & 0o7022):
        raise DaemonError(f"Launcher interpreter has unsafe ownership or permissions: {resolved}")
    executable_ok = bool(mode & 0o100) if info.st_uid == uid else bool(mode & 0o001)
    if not executable_ok:
        raise DaemonError(f"Launcher interpreter is not executable: {resolved}")
    return str(interp), str(resolved)


def _inspect_launcher_header(head: bytes, *, path: Path, uid: int) -> dict[str, str | None]:
    if not head.startswith(b"#!"):
        return {"launcher_kind": "binary", "interpreter": None, "resolved_interpreter": None}
    lines = head.splitlines()
    first_raw = lines[0]
    try:
        first_line = first_raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise DaemonError(f"Launcher shebang is not valid UTF-8: {path}") from exc
    shebang_body = first_line[2:].strip()
    if not shebang_body:
        raise DaemonError(f"Launcher has empty shebang: {path}")
    tokens = shebang_body.split()
    shebang_exe = tokens[0]
    shebang_args = tokens[1:]
    if any(arg in ("-l", "--login") or (arg.startswith("-") and not arg.startswith("--") and "l" in arg[1:]) for arg in shebang_args):
        raise DaemonError(f"Refusing login shell in launcher shebang: {path}")
    if Path(shebang_exe).name == "env":
        raise DaemonError(f"Refusing PATH-dependent '#!/usr/bin/env' launcher: {path}; use an absolute interpreter or pip launcher.")

    # Real pip console script for >127-char virtualenv paths uses a #!/bin/sh polyglot trampoline:
    #   #!/bin/sh
    #   '''exec' '/very/long/.../venv/bin/python' "$0" "$@"
    #   ' '''
    if shebang_exe == "/bin/sh" and not shebang_args:
        second_line = lines[1].decode("utf-8", errors="replace").strip() if len(lines) > 1 else ""
        if second_line.startswith("'''exec'"):
            rest = second_line[len("'''exec'"):].strip()
            try:
                exec_tokens = shlex.split(rest, posix=True)
            except ValueError as exc:
                raise DaemonError(f"Malformed pip trampoline in launcher {path}: {exc}") from exc
            if len(exec_tokens) < 3 or exec_tokens[-2:] != ["$0", "$@"]:
                raise DaemonError(f"Unexpected pip trampoline arguments in launcher {path}.")
            interp_str, resolved_str = _validate_interpreter_binary(exec_tokens[0], uid=uid, source_path=path)
            return {
                "launcher_kind": "pip_sh_trampoline",
                "interpreter": interp_str,
                "resolved_interpreter": resolved_str,
            }
        # Allow clean non-login /bin/sh exec wrappers while validating their target if present.
        if re.search(r"(?:^|\s)(?:-l|--login)\b", head.decode("utf-8", errors="ignore")):
            raise DaemonError(f"Refusing login shell invocation inside launcher wrapper: {path}")
        return {"launcher_kind": "sh_wrapper", "interpreter": "/bin/sh", "resolved_interpreter": str(Path("/bin/sh").resolve())}

    if len(first_raw) > _SHEBANG_MAX_BYTES:
        raise DaemonError(
            f"Launcher shebang exceeds {_SHEBANG_MAX_BYTES} bytes ({len(first_raw)} bytes) without a pip #!/bin/sh trampoline: {path}"
        )
    interp_str, resolved_str = _validate_interpreter_binary(shebang_exe, uid=uid, source_path=path)
    return {
        "launcher_kind": "script",
        "interpreter": interp_str,
        "resolved_interpreter": resolved_str,
    }


def _discover_launcher_package_version(exe_path: Path, interpreter: str | None) -> str | None:
    """Best-effort O(1) read-only inspection of maven-cloud-memory version in the launcher's venv."""
    candidates = [exe_path.parent.parent]
    if interpreter:
        candidates.append(Path(interpreter).parent.parent)
    seen: set[Path] = set()
    for venv_root in candidates:
        if venv_root in seen:
            continue
        seen.add(venv_root)
        if not (venv_root / "pyvenv.cfg").is_file():
            continue
        lib_dir = venv_root / "lib"
        if not lib_dir.is_dir():
            continue
        for meta in lib_dir.glob("python*/site-packages/maven_cloud_memory-*.dist-info/METADATA"):
            try:
                with open(meta, "r", encoding="utf-8", errors="replace") as handle:
                    for _ in range(40):
                        line = handle.readline()
                        if not line or line == "\n":
                            break
                        if line.startswith("Version:"):
                            ver = line.split(":", 1)[1].strip()
                            if ver:
                                return ver
            except OSError:
                continue
    return None


def _is_safe_dir_for_path(directory: Path, *, uid: int, require_owner: bool = False) -> Path | None:
    if not directory.is_absolute() or ".." in directory.parts:
        return None
    try:
        resolved = directory.resolve(strict=True)
        info = resolved.stat()
    except OSError:
        return None
    if not stat.S_ISDIR(info.st_mode):
        return None
    if resolved in _DIRECT_TEMP_DIRS:
        return None
    mode = stat.S_IMODE(info.st_mode)
    if mode & 0o022:
        return None
    allowed_uids = (uid,) if require_owner else (uid, 0)
    if info.st_uid not in allowed_uids:
        return None
    return resolved


def _validate_hc_path(hc_path: str | Path, *, uid: int) -> Path:
    path = _validate_explicit_abs_path(hc_path, "hc_path")
    try:
        resolved = path.resolve(strict=True)
        info = resolved.stat()
    except OSError as exc:
        raise DaemonError(f"Explicit hc executable not found: {path}") from exc
    mode = stat.S_IMODE(info.st_mode)
    if not stat.S_ISREG(info.st_mode) or info.st_uid not in (uid, 0) or (mode & 0o7022):
        raise DaemonError(f"Explicit hc executable is unsafe: {path}")
    if not ((mode & 0o100) if info.st_uid == uid else (mode & 0o001)):
        raise DaemonError(f"Explicit hc executable is not executable: {path}")
    safe_parent = _is_safe_dir_for_path(path.parent, uid=uid)
    if safe_parent is None:
        raise DaemonError(f"Explicit hc directory is unsafe for PATH: {path.parent}")
    return path


def _discover_hc(path_entries: Sequence[str], *, uid: int) -> str | None:
    for entry in path_entries:
        candidate = Path(entry) / "hc"
        try:
            resolved = candidate.resolve(strict=True)
            info = resolved.stat()
        except OSError:
            continue
        mode = stat.S_IMODE(info.st_mode)
        if (
            stat.S_ISREG(info.st_mode)
            and info.st_uid in (uid, 0)
            and not (mode & 0o7022)
            and ((mode & 0o100) if info.st_uid == uid else (mode & 0o001))
        ):
            return str(candidate)
    return None


def _assert_safe_env(service_env: Mapping[str, str]) -> None:
    for key, value in service_env.items():
        if key not in _ALLOWED_ENV_KEYS:
            raise DaemonError(f"Disallowed environment variable in service unit: {key!r}")
        if _FORBIDDEN_SECRET_ENV_RE.search(key):
            raise DaemonError(f"Refusing secret-like environment variable in service unit: {key!r}")
        if not isinstance(value, str) or _CONTROL_CHARS_RE.search(value) or _PEM_RE.search(value):
            raise DaemonError(f"Unsafe environment value for {key!r}")
    path_val = service_env.get("PATH", "")
    segments = path_val.split(":") if path_val else []
    if not segments:
        raise DaemonError("Service PATH cannot be empty.")
    for seg in segments:
        if not seg.startswith("/") or seg in (".", "..") or "/../" in seg or seg.endswith("/.."):
            raise DaemonError(f"Unsafe PATH segment in service environment: {seg!r}")


def _build_service_env(
    *,
    platform_name: str,
    home: Path,
    uid: int,
    user: str,
    hc_path: str | Path | None = None,
    caller_env: Mapping[str, str] | None = None,
    log_dir: Path | None = None,
    max_log_bytes: int | None = None,
    max_log_files: int | None = None,
    launcher_sha256: str | None = None,
) -> tuple[dict[str, str], dict[str, Any]]:
    path_entries: list[str] = []

    def add_dir(entry: str) -> None:
        if entry not in path_entries:
            path_entries.append(entry)

    explicit_hc: Path | None = None
    if hc_path is not None:
        explicit_hc = _validate_hc_path(hc_path, uid=uid)
        add_dir(str(explicit_hc.parent.resolve(strict=True)))

    local_bin = _is_safe_dir_for_path(home / ".local" / "bin", uid=uid, require_owner=True)
    if local_bin is not None:
        add_dir(str(local_bin))

    # If hc is not explicitly provided and not in ~/.local/bin, check caller PATH for a safe hc dir (e.g. Linux GEN).
    src = os.environ if caller_env is None else caller_env
    if explicit_hc is None and _discover_hc(path_entries, uid=uid) is None:
        caller_path = src.get("PATH", "")
        if caller_path:
            found_hc = shutil.which("hc", path=caller_path)
            if found_hc:
                hc_parent = Path(found_hc).parent
                safe_hc_dir = _is_safe_dir_for_path(hc_parent, uid=uid)
                if safe_hc_dir is not None and not any(
                    (p / ".git").exists() or (p / ".maven" / "project.json").exists()
                    for p in (safe_hc_dir, *safe_hc_dir.parents)
                ):
                    add_dir(str(safe_hc_dir))

    candidates = (
        ("/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin", "/usr/sbin", "/sbin")
        if platform_name == "darwin"
        else ("/usr/local/bin", "/usr/bin", "/bin", "/usr/sbin", "/sbin")
    )
    for raw_dir in candidates:
        safe = _is_safe_dir_for_path(Path(raw_dir), uid=uid)
        if safe is not None:
            # Keep standard POSIX directory spelling when valid (e.g. /usr/bin, /bin).
            add_dir(raw_dir)
    for required_dir in ("/usr/bin", "/bin"):
        if required_dir not in path_entries:
            add_dir(required_dir)

    service_env: dict[str, str] = {
        MANAGED_MARKER_ENV: MANAGED_MARKER_VALUE,
        "HOME": str(home),
        "USER": user,
        "LOGNAME": user,
        "PATH": ":".join(path_entries),
        "LANG": "en_US.UTF-8" if platform_name == "darwin" else "C.UTF-8",
        "PYTHONNOUSERSITE": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    if log_dir is not None:
        service_env[LOG_DIR_ENV] = str(log_dir)
    if max_log_bytes is not None:
        service_env[LOG_MAX_BYTES_ENV] = str(max_log_bytes)
    if max_log_files is not None:
        service_env[LOG_MAX_FILES_ENV] = str(max_log_files)
    if launcher_sha256 is not None:
        service_env[LAUNCHER_SHA256_ENV] = launcher_sha256

    keyring_info: dict[str, Any]
    if platform_name == "linux":
        raw_xdg = src.get("XDG_RUNTIME_DIR")
        if raw_xdg:
            xdg_path = _validate_explicit_abs_path(raw_xdg, "XDG_RUNTIME_DIR")
            xdg_runtime_dir = str(xdg_path)
        else:
            xdg_runtime_dir = f"/run/user/{uid}"
        raw_dbus = src.get("DBUS_SESSION_BUS_ADDRESS")
        if raw_dbus:
            if not _DBUS_UNIX_RE.fullmatch(raw_dbus):
                raise DaemonError(f"Unsafe DBUS_SESSION_BUS_ADDRESS for service unit: {raw_dbus!r}")
            dbus_addr = raw_dbus
        else:
            dbus_addr = f"unix:path={xdg_runtime_dir}/bus"
        service_env["XDG_RUNTIME_DIR"] = xdg_runtime_dir
        service_env["DBUS_SESSION_BUS_ADDRESS"] = dbus_addr
        keyring_info = {
            "backend": "secret_service",
            "xdg_runtime_dir": xdg_runtime_dir,
            "dbus_session_bus_address": dbus_addr,
        }
    else:
        keyring_info = {
            "backend": "macos_keychain",
            "session_type": "Aqua",
            "domain": f"gui/{uid}",
        }

    _assert_safe_env(service_env)
    discovered_hc = str(explicit_hc) if explicit_hc is not None else _discover_hc(path_entries, uid=uid)
    meta = {
        "hc_discoverable": discovered_hc is not None,
        "hc_path": discovered_hc,
        "keyring": keyring_info,
        "path_entries": list(path_entries),
    }
    return service_env, meta


def _build_command_argv(executable_path: str, root: Path, extensions: tuple[str, ...], ui: bool) -> list[str]:
    argv = [executable_path, "--root", str(root), "serve"]
    for ext in extensions:
        argv.extend(["--extension", ext])
    if ui:
        argv.append("--ui")
    if "--review-console" in argv:
        raise DaemonError("Daemon must never enable --review-console.")
    return argv


# ---------------------------------------------------------------------------
# Private service logs & rotation
# ---------------------------------------------------------------------------


def _resolve_log_dir(root: Path, log_dir: str | Path | None) -> Path:
    if log_dir is None:
        return root / "logs" / "daemon"
    return _validate_explicit_abs_path(log_dir, "log_dir")


def _validate_private_dir_chain(target: Path, *, root: Path, uid: int, create: bool) -> Path:
    if target.is_relative_to(root):
        rel_parts = target.relative_to(root).parts
        current = root
        for part in rel_parts:
            current = current / part
            if os.path.lexists(current):
                st = current.lstat()
                if not stat.S_ISDIR(st.st_mode) or st.st_uid != uid or (st.st_mode & 0o077):
                    raise DaemonError(f"Private log directory must be owner-only (0700) without symlinks: {current}")
            elif create:
                current.mkdir(mode=0o700)
                st = current.lstat()
                if not stat.S_ISDIR(st.st_mode) or st.st_uid != uid or (st.st_mode & 0o077):
                    raise DaemonError(f"Failed to enforce owner-only permissions on {current}")
            else:
                return target
        return target

    # Outside profile root: validate existing ancestors have no symlinks and are not synced/workspaces.
    if any(p.name.casefold() in _SYNCED_FOLDER_NAMES or (p / ".git").exists() for p in (target, *target.parents)):
        raise DaemonError(f"Log directory must be outside synced folders and workspaces: {target}")
    existing_parents = [p for p in target.parents if os.path.lexists(p)]
    for p in existing_parents:
        if p.is_symlink():
            raise DaemonError(f"Log directory path contains a symlink: {p}")
    if os.path.lexists(target):
        st = target.lstat()
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != uid or (st.st_mode & 0o077):
            raise DaemonError(f"Log directory must be owner-private (0700), not a symlink: {target}")
    elif create:
        if not target.parent.exists():
            raise DaemonError(f"Log directory parent does not exist: {target.parent}")
        target.mkdir(mode=0o700)
        st = target.lstat()
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != uid or (st.st_mode & 0o077):
            raise DaemonError(f"Failed to enforce owner-only permissions on {target}")
    return target


def _ensure_private_log_file(path: Path, *, uid: int) -> None:
    if os.path.lexists(path):
        st = path.lstat()
        if not stat.S_ISREG(st.st_mode) or st.st_uid != uid or st.st_nlink != 1 or (st.st_mode & 0o077):
            raise DaemonError(f"Unsafe private service log file (require regular 0600 owned by user): {path}")
        return
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    try:
        os.fchmod(fd, 0o600)
    finally:
        os.close(fd)


def _prepare_private_logs(root: Path, log_dir: str | Path | None, *, uid: int) -> tuple[Path, Path, Path]:
    resolved_dir = _resolve_log_dir(root, log_dir)
    _validate_private_dir_chain(resolved_dir, root=root, uid=uid, create=True)
    stdout_log = resolved_dir / "stdout.log"
    stderr_log = resolved_dir / "stderr.log"
    _ensure_private_log_file(stdout_log, uid=uid)
    _ensure_private_log_file(stderr_log, uid=uid)
    return resolved_dir, stdout_log, stderr_log


def _validate_rotation_params(max_log_bytes: int, max_log_files: int) -> tuple[int, int]:
    if type(max_log_bytes) is not int or max_log_bytes < 64:
        raise DaemonError("max_log_bytes must be an integer >= 64.")
    if type(max_log_files) is not int or not 1 <= max_log_files <= 20:
        raise DaemonError("max_log_files must be an integer between 1 and 20.")
    return max_log_bytes, max_log_files


def _rotate_single_log(
    path: Path,
    *,
    max_log_bytes: int,
    max_log_files: int,
    running: bool,
    force: bool,
    uid: int,
) -> dict[str, Any]:
    if not os.path.lexists(path):
        return {"path": str(path), "rotated": False, "size_bytes": 0, "reason": "missing"}
    st = path.lstat()
    if not stat.S_ISREG(st.st_mode) or st.st_uid != uid or st.st_nlink != 1 or (st.st_mode & 0o077):
        raise DaemonError(f"Refusing to rotate unsafe log file: {path}")
    size = st.st_size
    if size == 0:
        return {"path": str(path), "rotated": False, "size_bytes": 0, "reason": "empty"}
    if not force and size < max_log_bytes:
        return {"path": str(path), "rotated": False, "size_bytes": size, "reason": "below_threshold"}

    # Validate existing archives before shifting.
    for idx in range(1, max_log_files + 1):
        archive = path.with_name(f"{path.name}.{idx}")
        if os.path.lexists(archive):
            ast = archive.lstat()
            if not stat.S_ISREG(ast.st_mode) or ast.st_uid != uid or ast.st_nlink != 1 or (ast.st_mode & 0o077):
                raise DaemonError(f"Refusing to overwrite unsafe log archive: {archive}")

    oldest = path.with_name(f"{path.name}.{max_log_files}")
    if os.path.lexists(oldest):
        oldest.unlink()
    for idx in range(max_log_files - 1, 0, -1):
        src = path.with_name(f"{path.name}.{idx}")
        dst = path.with_name(f"{path.name}.{idx + 1}")
        if os.path.lexists(src):
            os.replace(src, dst)

    first_archive = path.with_name(f"{path.name}.1")
    if not running:
        os.replace(path, first_archive)
        os.chmod(first_archive, 0o600)
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        try:
            os.fchmod(fd, 0o600)
        finally:
            os.close(fd)
        mode = "rename"
    else:
        tmp_fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.rot.", dir=path.parent)
        tmp_path = Path(tmp_name)
        src_fd = os.open(path, os.O_RDWR | os.O_NOFOLLOW)
        try:
            src_st = os.fstat(src_fd)
            if not stat.S_ISREG(src_st.st_mode) or src_st.st_uid != uid or src_st.st_nlink != 1:
                raise DaemonError(f"Log file changed during rotation: {path}")
            os.fchmod(tmp_fd, 0o600)
            while True:
                block = os.read(src_fd, 65536)
                if not block:
                    break
                view = memoryview(block)
                written = 0
                while written < len(view):
                    written += os.write(tmp_fd, view[written:])
            os.fsync(tmp_fd)
            os.close(tmp_fd)
            tmp_fd = -1
            os.replace(tmp_path, first_archive)
            os.ftruncate(src_fd, 0)
            os.fsync(src_fd)
        except BaseException:
            if tmp_fd >= 0:
                os.close(tmp_fd)
            tmp_path.unlink(missing_ok=True)
            raise
        finally:
            os.close(src_fd)
        mode = "copytruncate"

    return {
        "path": str(path),
        "rotated": True,
        "previous_bytes": size,
        "archive": str(first_archive),
        "mode": mode,
    }


def _inspect_logs(log_dir: Path, *, max_log_bytes: int, uid: int) -> dict[str, Any]:
    files: dict[str, Any] = {}
    issues: list[str] = []
    if not os.path.lexists(log_dir):
        return {"log_dir": str(log_dir), "exists": False, "files": {}, "issues": []}
    dst = log_dir.lstat()
    if not stat.S_ISDIR(dst.st_mode) or dst.st_uid != uid or (dst.st_mode & 0o077):
        issues.append(f"Log directory permissions/ownership unsafe: {log_dir}")
    for name in ("stdout.log", "stderr.log"):
        p = log_dir / name
        if not os.path.lexists(p):
            files[name] = {"path": str(p), "exists": False, "size_bytes": 0, "rotation_due": False}
            continue
        st = p.lstat()
        safe = stat.S_ISREG(st.st_mode) and st.st_uid == uid and st.st_nlink == 1 and not (st.st_mode & 0o077)
        if not safe:
            issues.append(f"Unsafe permissions or type on log file: {p}")
        files[name] = {
            "path": str(p),
            "exists": True,
            "size_bytes": st.st_size if stat.S_ISREG(st.st_mode) else None,
            "mode": oct(stat.S_IMODE(st.st_mode)),
            "safe": safe,
            "rotation_due": bool(safe and st.st_size >= max_log_bytes),
        }
    return {"log_dir": str(log_dir), "exists": True, "files": files, "issues": issues}


# ---------------------------------------------------------------------------
# Atomic private unit writes
# ---------------------------------------------------------------------------


def _ensure_unit_parent_dir(parent: Path, *, uid: int) -> None:
    if os.path.lexists(parent):
        if parent.is_symlink():
            raise DaemonError(f"Service unit directory must not be a symlink: {parent}")
        st = parent.lstat()
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != uid or (stat.S_IMODE(st.st_mode) & 0o022):
            raise DaemonError(f"Service unit directory is not owner-safe: {parent}")
        return
    # Create missing ancestor chain under home safely without crossing symlinks.
    missing: list[Path] = []
    cursor = parent
    while not os.path.lexists(cursor):
        missing.append(cursor)
        cursor = cursor.parent
    if cursor.is_symlink():
        raise DaemonError(f"Service unit ancestor is a symlink: {cursor}")
    for directory in reversed(missing):
        directory.mkdir(mode=0o700)


def _atomic_write_unit(path: Path, data: bytes, *, uid: int, mode: int = 0o600) -> None:
    _ensure_unit_parent_dir(path.parent, uid=uid)
    if os.path.lexists(path) and path.is_symlink():
        raise ForeignUnitError(f"Refusing to overwrite symlink unit target: {path}")
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.tmp.", dir=path.parent)
    tmp_path = Path(tmp_name)
    try:
        os.fchmod(fd, mode)
        view = memoryview(data)
        written = 0
        while written < len(view):
            written += os.write(fd, view[written:])
        os.fsync(fd)
        os.close(fd)
        fd = -1
        os.replace(tmp_path, path)
    except BaseException:
        if fd >= 0:
            os.close(fd)
        tmp_path.unlink(missing_ok=True)
        raise


# ---------------------------------------------------------------------------
# Unit rendering & foreign-unit ownership verification
# ---------------------------------------------------------------------------


def _parse_argv_config(argv: Sequence[str]) -> dict[str, Any]:
    if not isinstance(argv, (list, tuple)) or len(argv) < 4:
        raise DaemonError("Malformed daemon ProgramArguments/ExecStart.")
    executable = str(argv[0])
    if "--review-console" in argv:
        raise DaemonError("Managed unit must never include --review-console.")
    if Path(executable).name.lower() in _FORBIDDEN_SHELL_NAMES:
        raise DaemonError("Managed unit must never invoke a shell wrapper.")
    if argv[1] != "--root" or argv[3] != "serve":
        raise DaemonError("Managed unit command does not match 'maven --root <ABS> serve ...'.")
    root_str = str(argv[2])
    extensions: list[str] = []
    ui = False
    i = 4
    while i < len(argv):
        tok = argv[i]
        if tok == "--extension":
            if i + 1 >= len(argv):
                raise DaemonError("Dangling --extension in managed unit.")
            extensions.append(str(argv[i + 1]))
            i += 2
        elif tok == "--ui":
            ui = True
            i += 1
        else:
            raise DaemonError(f"Unexpected argument in managed unit: {tok!r}")
    return {
        "executable": executable,
        "root": root_str,
        "extensions": extensions,
        "ui": ui,
    }


def _launchd_plist_path(home: Path, label: str) -> Path:
    return home / "Library" / "LaunchAgents" / f"{label}.plist"


def _render_launchd_plist(
    *,
    label: str,
    argv: Sequence[str],
    root: Path,
    stdout_log: Path,
    stderr_log: Path,
    service_env: Mapping[str, str],
    launcher_sha256: str,
) -> bytes:
    if not _HEX64_RE.fullmatch(launcher_sha256):
        raise DaemonError("Invalid launcher digest.")
    payload = {
        "Label": label,
        "ProgramArguments": list(argv),
        "RunAtLoad": True,
        "KeepAlive": {"SuccessfulExit": False},
        "ThrottleInterval": 10,
        "ExitTimeOut": 15,
        "ProcessType": "Standard",
        "LimitLoadToSessionType": "Aqua",
        "WorkingDirectory": str(root),
        "StandardOutPath": str(stdout_log),
        "StandardErrorPath": str(stderr_log),
        "Umask": 0o077,
        "EnvironmentVariables": dict(service_env),
    }
    raw = plistlib.dumps(payload, fmt=plistlib.FMT_XML, sort_keys=True)
    comment = f"<!-- {MANAGED_COMMENT_TAG} sha256={launcher_sha256} -->\n".encode("ascii")
    doctype = b'<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
    if doctype in raw:
        return raw.replace(doctype, doctype + comment, 1)
    return comment + raw


def _inspect_launchd_unit(plist_path: Path, *, label: str, uid: int) -> dict[str, Any]:
    if not os.path.lexists(plist_path):
        return {"exists": False, "managed": False, "foreign": False, "path": str(plist_path)}
    if plist_path.is_symlink():
        return {
            "exists": True,
            "managed": False,
            "foreign": True,
            "path": str(plist_path),
            "reason": "Existing launchd plist is a symlink.",
        }
    st = plist_path.lstat()
    if not stat.S_ISREG(st.st_mode) or st.st_uid != uid:
        return {
            "exists": True,
            "managed": False,
            "foreign": True,
            "path": str(plist_path),
            "reason": "Existing launchd plist is not a regular file owned by this user.",
        }
    try:
        raw = plist_path.read_bytes()
        text = raw.decode("utf-8")
        data = plistlib.loads(raw)
    except (OSError, UnicodeDecodeError, plistlib.InvalidFileException, ValueError):
        return {
            "exists": True,
            "managed": False,
            "foreign": True,
            "path": str(plist_path),
            "reason": "Existing launchd plist is unreadable or not valid XML plist.",
        }
    comment_match = re.search(
        rf"<!--\s*{re.escape(MANAGED_COMMENT_TAG)}\s+sha256=([0-9a-f]{{64}})\s*-->",
        text,
    )
    env_vars = data.get("EnvironmentVariables") if isinstance(data, dict) else None
    if (
        not isinstance(data, dict)
        or not comment_match
        or not isinstance(env_vars, dict)
        or env_vars.get(MANAGED_MARKER_ENV) != MANAGED_MARKER_VALUE
        or data.get("Label") != label
    ):
        return {
            "exists": True,
            "managed": False,
            "foreign": True,
            "path": str(plist_path),
            "reason": "Existing launchd plist is not MAVEN-managed.",
        }
    try:
        parsed = _parse_argv_config(data.get("ProgramArguments", []))
    except DaemonError as exc:
        return {
            "exists": True,
            "managed": False,
            "foreign": True,
            "path": str(plist_path),
            "reason": f"Existing launchd plist failed managed argv validation: {exc}",
        }
    stdout_path = data.get("StandardOutPath")
    log_dir = str(Path(stdout_path).parent) if isinstance(stdout_path, str) and stdout_path else None
    return {
        "exists": True,
        "managed": True,
        "foreign": False,
        "path": str(plist_path),
        "raw_bytes": raw,
        "recorded_launcher_sha256": comment_match.group(1),
        "label": label,
        "executable": parsed["executable"],
        "root": parsed["root"],
        "extensions": parsed["extensions"],
        "ui": parsed["ui"],
        "log_dir": log_dir,
        "env_keys": sorted(env_vars.keys()),
        "env": dict(env_vars),
    }


def _systemd_unit_path(home: Path, unit_name: str, *, caller_env: Mapping[str, str] | None = None, uid: int) -> Path:
    src = os.environ if caller_env is None else caller_env
    xdg_cfg = src.get("XDG_CONFIG_HOME")
    if xdg_cfg:
        cfg_path = _validate_explicit_abs_path(xdg_cfg, "XDG_CONFIG_HOME")
        if os.path.lexists(cfg_path):
            st = cfg_path.lstat()
            if not stat.S_ISDIR(st.st_mode) or st.st_uid != uid or (stat.S_IMODE(st.st_mode) & 0o022):
                raise DaemonError(f"Unsafe XDG_CONFIG_HOME directory: {cfg_path}")
        return cfg_path / "systemd" / "user" / unit_name
    return home / ".config" / "systemd" / "user" / unit_name


def _systemd_escape_arg(value: str) -> str:
    if _CONTROL_CHARS_RE.search(value):
        raise DaemonError(f"Control characters disallowed in systemd unit value: {value!r}")
    escaped = value.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")
    return f'"{escaped}"'


def _systemd_escape_env(key: str, value: str) -> str:
    return _systemd_escape_arg(f"{key}={value}")


def _render_systemd_unit(
    *,
    argv: Sequence[str],
    root: Path,
    stdout_log: Path,
    stderr_log: Path,
    service_env: Mapping[str, str],
    launcher_sha256: str,
) -> bytes:
    if not _HEX64_RE.fullmatch(launcher_sha256):
        raise DaemonError("Invalid launcher digest.")
    exec_start = " ".join(_systemd_escape_arg(part) for part in argv)
    stdout_spec = f"append:{str(stdout_log).replace('%', '%%')}"
    stderr_spec = f"append:{str(stderr_log).replace('%', '%%')}"
    lines = [
        f"# {MANAGED_COMMENT_TAG} sha256={launcher_sha256}",
        "# Managed by tools.maven.daemon; do not edit manually.",
        "[Unit]",
        "Description=MAVEN Local Service (managed)",
        "After=default.target",
        "StartLimitIntervalSec=120",
        "StartLimitBurst=5",
        "",
        "[Service]",
        "Type=simple",
        f"ExecStart={exec_start}",
        f"WorkingDirectory={str(root).replace('%', '%%')}",
        "UMask=0077",
        "Restart=on-failure",
        "RestartSec=5",
        "TimeoutStopSec=15",
        "KillMode=process",
        "StandardInput=null",
        f"StandardOutput={stdout_spec}",
        f"StandardError={stderr_spec}",
        "NoNewPrivileges=yes",
    ]
    for key in sorted(service_env):
        lines.append(f"Environment={_systemd_escape_env(key, service_env[key])}")
    lines.extend([
        "",
        "[Install]",
        "WantedBy=default.target",
        "",
    ])
    return "\n".join(lines).encode("utf-8")


def _systemd_unquote_exec(line: str) -> list[str]:
    tokens = shlex.split(line, posix=True)
    return [tok.replace("%%", "%") for tok in tokens]


def _inspect_systemd_unit(unit_path: Path, *, unit_name: str, uid: int) -> dict[str, Any]:
    if not os.path.lexists(unit_path):
        return {"exists": False, "managed": False, "foreign": False, "path": str(unit_path)}
    if unit_path.is_symlink():
        return {
            "exists": True,
            "managed": False,
            "foreign": True,
            "path": str(unit_path),
            "reason": "Existing systemd unit is a symlink.",
        }
    st = unit_path.lstat()
    if not stat.S_ISREG(st.st_mode) or st.st_uid != uid:
        return {
            "exists": True,
            "managed": False,
            "foreign": True,
            "path": str(unit_path),
            "reason": "Existing systemd unit is not a regular file owned by this user.",
        }
    try:
        raw = unit_path.read_bytes()
        text = raw.decode("utf-8")
    except (OSError, UnicodeDecodeError):
        return {
            "exists": True,
            "managed": False,
            "foreign": True,
            "path": str(unit_path),
            "reason": "Existing systemd unit is unreadable.",
        }
    header_match = re.search(
        rf"^#\s*{re.escape(MANAGED_COMMENT_TAG)}\s+sha256=([0-9a-f]{{64}})\s*$",
        text,
        re.MULTILINE,
    )
    if not header_match:
        return {
            "exists": True,
            "managed": False,
            "foreign": True,
            "path": str(unit_path),
            "reason": "Existing systemd unit is not MAVEN-managed.",
        }

    section: str | None = None
    exec_start: str | None = None
    stdout_path: str | None = None
    env_vars: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or line.startswith(";"):
            continue
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1]
            continue
        if section != "Service" or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key, val = key.strip(), val.strip()
        if key == "ExecStart":
            exec_start = val
        elif key == "StandardOutput" and val.startswith("append:"):
            stdout_path = val[len("append:"):].replace("%%", "%")
        elif key == "Environment":
            try:
                assignments = _systemd_unquote_exec(val)
            except ValueError:
                return {
                    "exists": True,
                    "managed": False,
                    "foreign": True,
                    "path": str(unit_path),
                    "reason": "Existing systemd unit contains malformed Environment directive.",
                }
            for item in assignments:
                if "=" in item:
                    ek, ev = item.split("=", 1)
                    env_vars[ek] = ev

    if env_vars.get(MANAGED_MARKER_ENV) != MANAGED_MARKER_VALUE or not exec_start:
        return {
            "exists": True,
            "managed": False,
            "foreign": True,
            "path": str(unit_path),
            "reason": "Existing systemd unit lacks MAVEN-managed marker or ExecStart.",
        }
    try:
        argv = _systemd_unquote_exec(exec_start)
        parsed = _parse_argv_config(argv)
    except (ValueError, DaemonError) as exc:
        return {
            "exists": True,
            "managed": False,
            "foreign": True,
            "path": str(unit_path),
            "reason": f"Existing systemd unit failed managed ExecStart validation: {exc}",
        }

    log_dir = str(Path(stdout_path).parent) if stdout_path else None
    return {
        "exists": True,
        "managed": True,
        "foreign": False,
        "path": str(unit_path),
        "raw_bytes": raw,
        "recorded_launcher_sha256": header_match.group(1),
        "unit": unit_name,
        "executable": parsed["executable"],
        "root": parsed["root"],
        "extensions": parsed["extensions"],
        "ui": parsed["ui"],
        "log_dir": log_dir,
        "env_keys": sorted(env_vars.keys()),
        "env": dict(env_vars),
    }


# ---------------------------------------------------------------------------
# OS service manager adapters (launchd & systemd --user)
# ---------------------------------------------------------------------------


def _parse_kv_lines(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in text.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def _launchd_parse_disabled(output: str, label: str) -> bool:
    pattern = re.compile(rf'"{re.escape(label)}"\s*=>\s*(disabled|true|enabled|false)', re.IGNORECASE)
    match = pattern.search(output)
    if not match:
        return False
    return match.group(1).lower() in ("disabled", "true")


def _launchd_parse_print(res: CommandResult) -> dict[str, Any]:
    if res.returncode == 0:
        path_match = re.search(r"^\s*path\s*=\s*(.+?)\s*$", res.stdout, re.MULTILINE)
        state_match = re.search(r"^\s*state\s*=\s*(.+?)\s*$", res.stdout, re.MULTILINE)
        pid_match = re.search(r"^\s*pid\s*=\s*(\d+)\s*$", res.stdout, re.MULTILINE)
        state_str = state_match.group(1).strip() if state_match else None
        pid_val = int(pid_match.group(1)) if pid_match else None
        return {
            "loaded": True,
            "active": (state_str == "running") or (pid_val is not None and pid_val > 0),
            "state": state_str or ("running" if pid_val else "loaded"),
            "pid": pid_val,
            "loaded_path": path_match.group(1).strip() if path_match else None,
        }
    if res.returncode in (3, 113) or "Could not find service" in res.stderr:
        return {"loaded": False, "active": False, "state": "not_loaded", "pid": None, "loaded_path": None}
    raise DaemonError(f"launchctl print failed (exit {res.returncode}): {res.stderr.strip()}")


def _launchd_inspect_manager(
    runner: CommandRunner,
    *,
    uid: int,
    label: str,
    plist_path: Path,
) -> dict[str, Any]:
    launchctl = runner.which("launchctl")
    if not launchctl:
        raise DaemonError("launchctl binary is unavailable.")
    domain = f"gui/{uid}"
    service_ref = f"{domain}/{label}"
    print_res = runner.run([launchctl, "print", service_ref])
    info = _launchd_parse_print(print_res)
    dis_res = runner.run([launchctl, "print-disabled", domain])
    disabled = _launchd_parse_disabled(dis_res.stdout, label) if dis_res.returncode == 0 else None
    foreign_loaded = False
    if info["loaded"]:
        loaded_path = info.get("loaded_path")
        if loaded_path is not None and Path(loaded_path) != plist_path:
            foreign_loaded = True
    return {
        "manager": "launchd",
        "domain": domain,
        "service_ref": service_ref,
        "loaded": info["loaded"],
        "active": info["active"],
        "state": info["state"],
        "pid": info["pid"],
        "loaded_path": info["loaded_path"],
        "disabled": disabled,
        "foreign_loaded": foreign_loaded,
    }


def _launchd_start(runner: CommandRunner, *, uid: int, label: str, plist_path: Path) -> None:
    launchctl = runner.which("launchctl")
    if not launchctl:
        raise DaemonError("launchctl binary is unavailable.")
    domain = f"gui/{uid}"
    service_ref = f"{domain}/{label}"
    en = runner.run([launchctl, "enable", service_ref])
    if en.returncode != 0:
        raise DaemonError(f"launchctl enable {service_ref} failed: {en.stderr.strip()}")
    bs = runner.run([launchctl, "bootstrap", domain, str(plist_path)])
    if bs.returncode != 0:
        raise DaemonError(f"launchctl bootstrap {domain} {plist_path} failed: {bs.stderr.strip()}")


def _launchd_stop(runner: CommandRunner, *, uid: int, label: str, disable: bool = False) -> bool:
    launchctl = runner.which("launchctl")
    if not launchctl:
        raise DaemonError("launchctl binary is unavailable.")
    domain = f"gui/{uid}"
    service_ref = f"{domain}/{label}"
    if disable:
        dis = runner.run([launchctl, "disable", service_ref])
        if dis.returncode != 0:
            raise DaemonError(f"launchctl disable {service_ref} failed: {dis.stderr.strip()}")
    state = _launchd_parse_print(runner.run([launchctl, "print", service_ref]))
    if not state["loaded"]:
        return False
    bo = runner.run([launchctl, "bootout", service_ref])
    if bo.returncode != 0:
        # Re-check whether it was already unloaded concurrently.
        post = _launchd_parse_print(runner.run([launchctl, "print", service_ref]))
        if post["loaded"]:
            raise DaemonError(f"launchctl bootout {service_ref} failed: {bo.stderr.strip()}")
    return True


def _systemd_cmd_env(uid: int, home: Path, caller_env: Mapping[str, str] | None) -> dict[str, str]:
    src = os.environ if caller_env is None else caller_env
    xdg_runtime_dir = src.get("XDG_RUNTIME_DIR") or f"/run/user/{uid}"
    dbus_addr = src.get("DBUS_SESSION_BUS_ADDRESS") or f"unix:path={xdg_runtime_dir}/bus"
    return {
        "HOME": str(home),
        "PATH": "/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin",
        "XDG_RUNTIME_DIR": xdg_runtime_dir,
        "DBUS_SESSION_BUS_ADDRESS": dbus_addr,
    }


def _check_linger(runner: CommandRunner, user: str, *, cmd_env: Mapping[str, str]) -> dict[str, Any]:
    loginctl = runner.which("loginctl")
    if not loginctl:
        return {"available": False, "enabled": None, "reason": "loginctl binary unavailable"}
    res = runner.run([loginctl, "show-user", user, "--property=Linger"], env=cmd_env)
    if res.returncode != 0:
        return {"available": True, "enabled": None, "reason": res.stderr.strip() or f"exit {res.returncode}"}
    props = _parse_kv_lines(res.stdout)
    val = props.get("Linger", "").lower()
    if val in ("yes", "true", "1"):
        return {"available": True, "enabled": True}
    if val in ("no", "false", "0"):
        return {"available": True, "enabled": False}
    return {"available": True, "enabled": None, "reason": f"unexpected Linger value: {val!r}"}


def _ensure_linger(
    runner: CommandRunner,
    user: str,
    *,
    require_linger: bool,
    cmd_env: Mapping[str, str],
) -> dict[str, Any]:
    status = _check_linger(runner, user, cmd_env=cmd_env)
    if status.get("enabled") is True:
        return status
    loginctl = runner.which("loginctl")
    if loginctl:
        enable_res = runner.run([loginctl, "enable-linger", user], env=cmd_env)
        if enable_res.returncode == 0:
            recheck = _check_linger(runner, user, cmd_env=cmd_env)
            if recheck.get("enabled") is True:
                return {**recheck, "enabled_now": True}
    hint = f"Run 'sudo loginctl enable-linger {user}' so the per-user systemd service survives logout."
    if require_linger:
        raise DaemonError(f"Linux systemd user lingering is not enabled for {user}. {hint}")
    return {**status, "enabled": False, "warning": hint}


def _systemd_inspect_manager(
    runner: CommandRunner,
    *,
    unit_name: str,
    unit_path: Path,
    user: str,
    cmd_env: Mapping[str, str],
) -> dict[str, Any]:
    systemctl = runner.which("systemctl")
    if not systemctl:
        raise DaemonError("systemctl binary is unavailable.")
    res = runner.run(
        [
            systemctl,
            "--user",
            "show",
            unit_name,
            "--property=LoadState,ActiveState,SubState,MainPID,UnitFileState,FragmentPath",
        ],
        env=cmd_env,
    )
    if res.returncode != 0:
        raise DaemonError(f"systemctl --user show {unit_name} failed: {res.stderr.strip()}")
    props = _parse_kv_lines(res.stdout)
    load_state = props.get("LoadState", "not-found")
    active_state = props.get("ActiveState", "inactive")
    sub_state = props.get("SubState", "dead")
    fragment_path = props.get("FragmentPath") or None
    main_pid_raw = props.get("MainPID", "0")
    pid = int(main_pid_raw) if main_pid_raw.isdigit() and int(main_pid_raw) > 0 else None
    foreign_loaded = bool(
        load_state == "loaded"
        and fragment_path is not None
        and Path(fragment_path) != unit_path
    )
    linger = _check_linger(runner, user, cmd_env=cmd_env)
    return {
        "manager": "systemd_user",
        "unit": unit_name,
        "loaded": load_state == "loaded",
        "active": active_state == "active",
        "load_state": load_state,
        "active_state": active_state,
        "sub_state": sub_state,
        "unit_file_state": props.get("UnitFileState", ""),
        "fragment_path": fragment_path,
        "pid": pid,
        "linger": linger,
        "foreign_loaded": foreign_loaded,
    }


def _systemd_reload(runner: CommandRunner, *, cmd_env: Mapping[str, str]) -> None:
    systemctl = runner.which("systemctl")
    if not systemctl:
        raise DaemonError("systemctl binary is unavailable.")
    res = runner.run([systemctl, "--user", "daemon-reload"], env=cmd_env)
    if res.returncode != 0:
        raise DaemonError(f"systemctl --user daemon-reload failed: {res.stderr.strip()}")


def _systemd_enable_start(runner: CommandRunner, *, unit_name: str, cmd_env: Mapping[str, str], enable: bool) -> None:
    systemctl = runner.which("systemctl")
    if not systemctl:
        raise DaemonError("systemctl binary is unavailable.")
    _systemd_reload(runner, cmd_env=cmd_env)
    cmd = [systemctl, "--user", "enable", "--now", unit_name] if enable else [systemctl, "--user", "start", unit_name]
    res = runner.run(cmd, env=cmd_env)
    if res.returncode != 0:
        raise DaemonError(f"{' '.join(cmd[1:])} failed: {res.stderr.strip()}")


def _systemd_stop(runner: CommandRunner, *, unit_name: str, cmd_env: Mapping[str, str], disable: bool = False) -> None:
    systemctl = runner.which("systemctl")
    if not systemctl:
        raise DaemonError("systemctl binary is unavailable.")
    if disable:
        res = runner.run([systemctl, "--user", "disable", "--now", unit_name], env=cmd_env)
        if res.returncode != 0 and "not-found" not in res.stderr.lower() and "does not exist" not in res.stderr.lower():
            raise DaemonError(f"systemctl --user disable --now {unit_name} failed: {res.stderr.strip()}")
    else:
        res = runner.run([systemctl, "--user", "stop", unit_name], env=cmd_env)
        if res.returncode != 0 and "not loaded" not in res.stderr.lower():
            raise DaemonError(f"systemctl --user stop {unit_name} failed: {res.stderr.strip()}")


# ---------------------------------------------------------------------------
# Duplicate runtime detection & live socket/device verification
# ---------------------------------------------------------------------------


def _lock_held(root: Path) -> bool:
    lock_path = root / "service.lock"
    if not os.path.lexists(lock_path):
        return False
    try:
        fd = os.open(lock_path, os.O_RDWR | os.O_NOFOLLOW)
    except FileNotFoundError:
        return False
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise DaemonError(f"Profile service.lock is a symlink: {lock_path}") from exc
        raise DaemonError(f"Unable to inspect profile service.lock: {exc}") from exc
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


def _default_probe_socket(root: Path, timeout: float = 2.0) -> dict[str, Any] | None:
    sock_path = root / "h.sock"
    if not os.path.lexists(sock_path):
        return None
    try:
        return service_request(root, "system.status", {}, timeout=timeout)
    except (FileNotFoundError, ConnectionRefusedError, ConnectionResetError, BrokenPipeError, TimeoutError):
        return None
    except ValueError as exc:
        if "Start the local MAVEN service" in str(exc):
            return None
        raise DaemonError(f"Live socket verification error: {exc}") from exc
    except OSError as exc:
        if exc.errno in (errno.ENOENT, errno.ECONNREFUSED, errno.EPIPE, errno.ECONNRESET):
            return None
        raise DaemonError(f"Live socket I/O error: {exc}") from exc


def _wait_for_stopped(
    root: Path,
    *,
    timeout: float,
    probe_socket: Callable[[Path, float], dict[str, Any] | None],
) -> None:
    deadline = time.monotonic() + max(0.5, float(timeout))
    while True:
        locked = _lock_held(root)
        live = probe_socket(root, min(1.0, max(0.2, deadline - time.monotonic())))
        if not locked and live is None:
            return
        if time.monotonic() >= deadline:
            raise DuplicateRuntimeError(
                f"Existing runtime on {root} did not stop and release service.lock/h.sock within {timeout}s."
            )
        time.sleep(0.1)


def _check_extensions_loaded(
    expected_extensions: Sequence[str],
    live_extensions: Sequence[str],
) -> tuple[bool, list[str]]:
    if not expected_extensions:
        return True, []
    live_set = set(live_extensions)
    missing: list[str] = []
    for ext in expected_extensions:
        if ext == "nexus":
            missing.extend(sorted(REQUIRED_NEXUS_CAPABILITIES - live_set))
        elif ext not in live_set and not live_set:
            missing.append(ext)
    # Deduplicate preserving order.
    dedup = list(dict.fromkeys(missing))
    return len(dedup) == 0, dedup


def _local_package_version() -> str:
    try:
        return importlib_metadata.version("maven-cloud-memory")
    except importlib_metadata.PackageNotFoundError:
        return "source"


def _default_inspect_process(pid: int) -> dict[str, Any] | None:
    """Read-only OS inspection of a running process's UID and full command line (no 127-char truncation)."""
    if type(pid) is not int or pid <= 0:
        return None
    proc_dir = Path(f"/proc/{pid}")
    if sys.platform.startswith("linux") and proc_dir.is_dir():
        try:
            uid = proc_dir.stat().st_uid
            raw = (proc_dir / "cmdline").read_bytes()
        except OSError:
            return None
        if not raw:
            return None
        argv = [part.decode("utf-8", errors="replace") for part in raw.rstrip(b"\x00").split(b"\x00") if part]
        return {"pid": pid, "uid": uid, "argv": argv, "cmdline": " ".join(argv)}
    if sys.platform == "darwin":
        ps = shutil.which("ps")
        if not ps:
            return None
        try:
            res = subprocess.run(
                [ps, "-ww", "-p", str(pid), "-o", "uid=,command="],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=5,
                check=False,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        if res.returncode != 0:
            return None
        line = res.stdout.strip()
        if not line:
            return None
        parts = line.split(None, 1)
        if len(parts) != 2 or not parts[0].isdigit():
            return None
        return {"pid": pid, "uid": int(parts[0]), "cmdline": parts[1]}
    return None


def _interpreter_matches(observed: str, exe_info: Mapping[str, Any]) -> bool:
    interp = exe_info.get("interpreter")
    resolved_interp = exe_info.get("resolved_interpreter")
    if not interp and not resolved_interp:
        return False
    if observed in (interp, resolved_interp):
        return True
    try:
        obs_path = Path(observed)
        if obs_path.is_absolute():
            obs_resolved = str(obs_path.resolve(strict=True))
            if obs_resolved in (interp, resolved_interp):
                return True
            # On macOS framework Python, argv[0] may point to Python.app/Contents/MacOS/Python
            # while venv/bin/python resolves to .../bin/python3.X in the same framework version.
            if resolved_interp and Path(obs_resolved).name.lower().startswith("python") and Path(resolved_interp).name.lower().startswith("python"):
                obs_parts = Path(obs_resolved).parts
                res_parts = Path(resolved_interp).parts
                if "Python.framework" in obs_parts and "Python.framework" in res_parts:
                    return True
    except OSError:
        return False
    return False


def _process_matches_launcher(
    proc_info: Mapping[str, Any],
    *,
    uid: int,
    exe_info: Mapping[str, Any],
    root: Path,
    extensions: Sequence[str],
    ui: bool,
) -> tuple[bool, str | None]:
    if proc_info.get("uid") != uid:
        return False, f"Running daemon UID mismatch: expected {uid}, got {proc_info.get('uid')!r}."
    expected_tail = ["--root", str(root), "serve"]
    for ext in extensions:
        expected_tail.extend(["--extension", ext])
    if ui:
        expected_tail.append("--ui")
    exe_path = str(exe_info["path"])

    argv = proc_info.get("argv")
    if isinstance(argv, list) and argv:
        if "--review-console" in argv:
            return False, "Running daemon process unexpectedly enables --review-console."
        if argv[0] == exe_path and argv[1:] == expected_tail:
            return True, None
        if len(argv) >= 2 and argv[1] == exe_path and argv[2:] == expected_tail:
            if _interpreter_matches(str(argv[0]), exe_info):
                return True, None
            return False, f"Running daemon interpreter {argv[0]!r} does not match launcher {exe_path!r}."
        return False, f"Running daemon argv does not match installed launcher {exe_path!r} and root {str(root)!r}."

    cmdline = proc_info.get("cmdline")
    if isinstance(cmdline, str) and cmdline:
        if "--review-console" in cmdline.split():
            return False, "Running daemon process unexpectedly enables --review-console."
        tail_str = " ".join([exe_path, *expected_tail])
        if cmdline == tail_str:
            return True, None
        marker = " " + tail_str
        if cmdline.endswith(marker):
            prefix = cmdline[: -len(marker)].strip()
            if _interpreter_matches(prefix, exe_info):
                return True, None
            return False, f"Running daemon interpreter {prefix!r} does not match launcher {exe_path!r}."
        return False, f"Running daemon command line does not match installed launcher {exe_path!r} and root {str(root)!r}."

    return False, "Unable to inspect running daemon command line."


def _inspect_database_health(root: Path, *, uid: int) -> dict[str, Any]:
    """O(1) read-only database health & latest peer integrity check (no full table scans)."""
    db_path = root / "maven.sqlite3"
    wal_path = root / "maven.sqlite3-wal"
    db_bytes = db_path.lstat().st_size
    wal_bytes = wal_path.lstat().st_size if os.path.lexists(wal_path) else 0

    with closing(sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True, timeout=5)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA trusted_schema=OFF")
        journal_mode = str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
        page_count = int(conn.execute("PRAGMA page_count").fetchone()[0])
        page_size = int(conn.execute("PRAGMA page_size").fetchone()[0])
        freelist_count = int(conn.execute("PRAGMA freelist_count").fetchone()[0])
        prof = conn.execute("SELECT device, version FROM hm_profile WHERE singleton=1").fetchone()
        schema_version = int(prof["version"]) if prof else None

        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_schema WHERE type='table' "
                "AND name IN ('hm_log','hm_revisions','hm_peer_integrity','hm_activation')"
            )
        }
        sequence = (
            int(conn.execute("SELECT coalesce(max(sequence), 0) FROM hm_log").fetchone()[0])
            if "hm_log" in tables
            else None
        )
        latest_revision_seq = (
            int(conn.execute("SELECT coalesce(max(seq), 0) FROM hm_revisions").fetchone()[0])
            if "hm_revisions" in tables
            else None
        )

        peer_integrity: dict[str, Any]
        if "hm_peer_integrity" not in tables:
            peer_integrity = {"available": False, "state": "unavailable", "failed": False}
        else:
            row = conn.execute(
                "SELECT through_seq, cursor, checked, started, verified, due, failed "
                "FROM hm_peer_integrity WHERE singleton=1"
            ).fetchone()
            if row is None:
                peer_integrity = {
                    "available": True,
                    "state": "pending",
                    "failed": False,
                    "last_verified": None,
                    "checked": 0,
                }
            else:
                failed_flag = bool(row["failed"])
                pi_state = "failed" if failed_flag else ("checking" if row["cursor"] < row["through_seq"] else "verified")
                peer_integrity = {
                    "available": True,
                    "state": pi_state,
                    "failed": failed_flag,
                    "last_verified": row["verified"],
                    "checked": int(row["checked"]),
                    "through_sequence": int(row["through_seq"]),
                    "cursor": int(row["cursor"]),
                    "next_check": row["due"],
                    "error": (
                        "Local revision integrity failure; verify against independent backup before resuming"
                        if failed_flag
                        else None
                    ),
                }

        activation_stage: str | None = None
        if "hm_activation" in tables:
            act_row = conn.execute("SELECT state FROM hm_activation WHERE singleton=1").fetchone()
            if act_row:
                try:
                    parsed_act = json.loads(act_row["state"])
                    if isinstance(parsed_act, dict) and isinstance(parsed_act.get("stage"), str):
                        activation_stage = parsed_act["stage"]
                except (ValueError, TypeError):
                    activation_stage = "unreadable"

    healthy = bool(journal_mode == "wal" and schema_version == 1 and not peer_integrity.get("failed"))
    return {
        "healthy": healthy,
        "journal_mode": journal_mode,
        "schema_version": schema_version,
        "database_bytes": db_bytes,
        "wal_bytes": wal_bytes,
        "page_count": page_count,
        "page_size": page_size,
        "freelist_count": freelist_count,
        "sequence": sequence,
        "latest_revision_seq": latest_revision_seq,
        "peer_integrity": peer_integrity,
        "activation_stage": activation_stage,
    }


def _live_build(reply: dict[str, Any] | None) -> dict[str, Any]:
    return {key: reply.get(key) if isinstance(reply, dict) else None for key in ("build_id", "mode", "dirty")}


def _verify_live_runtime(
    root: Path,
    expected_device_id: str,
    *,
    expected_extensions: Sequence[str],
    expect_ui: bool,
    exe_info: Mapping[str, Any] | None = None,
    uid: int | None = None,
    mgr_pid: int | None = None,
    inspect_process: Callable[[int], dict[str, Any] | None] | None = None,
    previous_instance: str | None = None,
    timeout: float = DEFAULT_TIMEOUT,
    probe_socket: Callable[[Path, float], dict[str, Any] | None],
) -> dict[str, Any]:
    deadline = time.monotonic() + max(0.5, float(timeout))
    last_reason = "socket h.sock unreachable"
    proc_inspector = _default_inspect_process if inspect_process is None else inspect_process
    effective_uid = os.geteuid() if uid is None else uid
    while True:
        remaining = max(0.2, deadline - time.monotonic())
        reply = probe_socket(root, min(2.0, remaining))
        if reply is not None:
            if not isinstance(reply, dict) or reply.get("protocol") != PROTOCOL:
                raise DaemonError("Live socket returned unsupported protocol status.")
            live_device = reply.get("device_id")
            if live_device != expected_device_id:
                raise DaemonError(
                    f"Live socket device mismatch: expected {expected_device_id}, got {live_device!r}."
                )
            instance = reply.get("instance")
            if not isinstance(instance, str) or not instance:
                raise DaemonError("Live socket returned missing runtime instance ID.")
            live_version = reply.get("version")
            if exe_info is not None:
                pkg_ver = exe_info.get("package_version")
                if pkg_ver and isinstance(live_version, str) and live_version not in ("", "source") and live_version != pkg_ver:
                    raise DaemonError(
                        f"Live runtime version mismatch: installed launcher is {pkg_ver!r}, live socket reports {live_version!r}."
                    )
            if previous_instance is not None and instance == previous_instance:
                last_reason = "runtime still reporting previous instance ID"
            else:
                exts = reply.get("extensions")
                if not isinstance(exts, list):
                    raise DaemonError("Live socket returned invalid extensions list.")
                exts_ok, missing_caps = _check_extensions_loaded(expected_extensions, exts)
                if not exts_ok:
                    last_reason = f"missing required extension capabilities: {', '.join(missing_caps)}"
                else:
                    services = reply.get("services") if isinstance(reply.get("services"), dict) else {}
                    ui_state = services.get("ui")
                    if expect_ui:
                        if isinstance(ui_state, str) and ui_state.startswith("failed:"):
                            raise DaemonError(f"Live runtime UI adapter failed: {ui_state}")
                        if ui_state != "started":
                            last_reason = f"UI adapter not yet started (state={ui_state!r})"
                            if time.monotonic() >= deadline:
                                raise DaemonError(
                                    f"Live daemon verification timed out after {timeout}s ({last_reason}). "
                                    f"Inspect private daemon logs under {root}."
                                )
                            time.sleep(0.1)
                            continue
                    process_match: bool | None = None
                    if exe_info is not None and mgr_pid is not None:
                        proc_info = proc_inspector(mgr_pid)
                        if proc_info is not None:
                            matched, reason = _process_matches_launcher(
                                proc_info,
                                uid=effective_uid,
                                exe_info=exe_info,
                                root=root,
                                extensions=expected_extensions,
                                ui=expect_ui,
                            )
                            if not matched:
                                raise DaemonError(f"Live launcher verification failed: {reason}")
                            process_match = True
                    return {
                        "verified": True,
                        "device_id": live_device,
                        "instance": instance,
                        "version": live_version,
                        **_live_build(reply),
                        "protocol": reply["protocol"],
                        "extensions": list(exts),
                        "services": dict(services),
                        "launcher_process_verified": process_match,
                    }
        if time.monotonic() >= deadline:
            raise DaemonError(
                f"Live daemon verification timed out after {timeout}s ({last_reason}). "
                f"Inspect private daemon logs under {root}."
            )
        time.sleep(0.1)


# ---------------------------------------------------------------------------
# Internal context assembly
# ---------------------------------------------------------------------------


def _unit_context(
    *,
    platform_name: str | None,
    name: str | None,
    home: str | Path | None,
    uid: int | None,
    user: str | None,
    env: Mapping[str, str] | None,
) -> dict[str, Any]:
    plat = _normalize_platform(platform_name)
    effective_uid, effective_user, resolved_home = _resolve_uid_user_home(uid=uid, user=user, home=home)
    service_name = _validate_service_name(name, plat)
    if plat == "darwin":
        unit_path = _launchd_plist_path(resolved_home, service_name)
        cmd_env: dict[str, str] = {}
    else:
        unit_path = _systemd_unit_path(resolved_home, service_name, caller_env=env, uid=effective_uid)
        cmd_env = _systemd_cmd_env(effective_uid, resolved_home, env)
    return {
        "platform": plat,
        "uid": effective_uid,
        "user": effective_user,
        "home": resolved_home,
        "service_name": service_name,
        "unit_path": unit_path,
        "cmd_env": cmd_env,
    }


def _inspect_unit(ctx: Mapping[str, Any]) -> dict[str, Any]:
    if ctx["platform"] == "darwin":
        return _inspect_launchd_unit(ctx["unit_path"], label=ctx["service_name"], uid=ctx["uid"])
    return _inspect_systemd_unit(ctx["unit_path"], unit_name=ctx["service_name"], uid=ctx["uid"])


def _inspect_manager(runner: CommandRunner, ctx: Mapping[str, Any]) -> dict[str, Any]:
    if ctx["platform"] == "darwin":
        return _launchd_inspect_manager(runner, uid=ctx["uid"], label=ctx["service_name"], plist_path=ctx["unit_path"])
    return _systemd_inspect_manager(
        runner,
        unit_name=ctx["service_name"],
        unit_path=ctx["unit_path"],
        user=ctx["user"],
        cmd_env=ctx["cmd_env"],
    )


def _assert_not_foreign(unit_info: Mapping[str, Any], mgr_info: Mapping[str, Any]) -> None:
    if unit_info.get("foreign"):
        raise ForeignUnitError(
            f"Refusing to overwrite or control foreign unit {unit_info['path']}: {unit_info.get('reason', 'unmanaged')}"
        )
    if mgr_info.get("foreign_loaded"):
        other = mgr_info.get("loaded_path") or mgr_info.get("fragment_path")
        raise ForeignUnitError(
            f"Refusing to conflict with foreign loaded service {other}; select a distinct --name or inspect the existing unit."
        )
    if not unit_info.get("exists") and mgr_info.get("loaded"):
        raise ForeignUnitError(
            f"Refusing to clobber loaded service with no managed unit file at {unit_info['path']}."
        )


def _require_managed_unit_for_root(unit_info: Mapping[str, Any], mgr_info: Mapping[str, Any], root: Path) -> None:
    _assert_not_foreign(unit_info, mgr_info)
    if not unit_info.get("exists") or not unit_info.get("managed"):
        raise DaemonError(f"MAVEN daemon unit is not installed at {unit_info['path']}; run install first.")
    if unit_info.get("root") != str(root):
        raise DaemonError(
            f"Managed unit at {unit_info['path']} is bound to root {unit_info.get('root')!r}, not {str(root)!r}."
        )


# ---------------------------------------------------------------------------
# Public lifecycle API
# ---------------------------------------------------------------------------


def install(
    root: str | Path,
    executable: str | Path,
    *,
    extensions: Sequence[str] | None = DEFAULT_EXTENSIONS,
    ui: bool = True,
    name: str | None = None,
    expected_device: str | None = None,
    log_dir: str | Path | None = None,
    hc_path: str | Path | None = None,
    max_log_bytes: int = DEFAULT_MAX_LOG_BYTES,
    max_log_files: int = DEFAULT_MAX_LOG_FILES,
    timeout: float = DEFAULT_TIMEOUT,
    require_linger: bool = True,
    runner: CommandRunner | None = None,
    platform_name: str | None = None,
    home: str | Path | None = None,
    uid: int | None = None,
    user: str | None = None,
    env: Mapping[str, str] | None = None,
    probe_socket: Callable[[Path, float], dict[str, Any] | None] | None = None,
    inspect_process: Callable[[int], dict[str, Any] | None] | None = None,
) -> dict[str, Any]:
    """Install, start, and live-verify a reversible per-user MAVEN daemon."""
    cmd_runner = runner or SubprocessRunner()
    probe = probe_socket or _default_probe_socket
    max_bytes, max_files = _validate_rotation_params(max_log_bytes, max_log_files)
    ctx = _unit_context(platform_name=platform_name, name=name, home=home, uid=uid, user=user, env=env)
    validated_root, device_id = _validate_root(
        root, expected_device=expected_device, uid=ctx["uid"], env=env, platform_name=ctx["platform"]
    )
    exe_info = _validate_executable(executable, root=validated_root, uid=ctx["uid"])
    ext_tuple = _validate_extensions(extensions)
    argv = _build_command_argv(exe_info["path"], validated_root, ext_tuple, bool(ui))

    unit_info = _inspect_unit(ctx)
    mgr_info = _inspect_manager(cmd_runner, ctx)
    _assert_not_foreign(unit_info, mgr_info)
    if unit_info.get("exists"):
        raise DaemonError(f"MAVEN daemon unit already installed at {ctx['unit_path']}; use update instead.")

    if _lock_held(validated_root) or probe(validated_root, 1.0) is not None:
        raise DuplicateRuntimeError(
            f"Profile {validated_root} is already served by another runtime; stop it first to avoid duplicate runtimes."
        )

    linger_info: dict[str, Any] | None = None
    if ctx["platform"] == "linux":
        linger_info = _ensure_linger(cmd_runner, ctx["user"], require_linger=require_linger, cmd_env=ctx["cmd_env"])

    resolved_log_dir, stdout_log, stderr_log = _prepare_private_logs(validated_root, log_dir, uid=ctx["uid"])
    service_env, env_meta = _build_service_env(
        platform_name=ctx["platform"],
        home=ctx["home"],
        uid=ctx["uid"],
        user=ctx["user"],
        hc_path=hc_path,
        caller_env=env,
        log_dir=resolved_log_dir,
        max_log_bytes=max_bytes,
        max_log_files=max_files,
        launcher_sha256=exe_info["sha256"],
    )
    rotations = {
        "stdout": _rotate_single_log(
            stdout_log, max_log_bytes=max_bytes, max_log_files=max_files, running=False, force=False, uid=ctx["uid"]
        ),
        "stderr": _rotate_single_log(
            stderr_log, max_log_bytes=max_bytes, max_log_files=max_files, running=False, force=False, uid=ctx["uid"]
        ),
    }

    if ctx["platform"] == "darwin":
        unit_bytes = _render_launchd_plist(
            label=ctx["service_name"],
            argv=argv,
            root=validated_root,
            stdout_log=stdout_log,
            stderr_log=stderr_log,
            service_env=service_env,
            launcher_sha256=exe_info["sha256"],
        )
    else:
        unit_bytes = _render_systemd_unit(
            argv=argv,
            root=validated_root,
            stdout_log=stdout_log,
            stderr_log=stderr_log,
            service_env=service_env,
            launcher_sha256=exe_info["sha256"],
        )

    unit_written = False
    try:
        _atomic_write_unit(ctx["unit_path"], unit_bytes, uid=ctx["uid"], mode=0o600)
        unit_written = True
        if ctx["platform"] == "darwin":
            _launchd_start(cmd_runner, uid=ctx["uid"], label=ctx["service_name"], plist_path=ctx["unit_path"])
        else:
            _systemd_enable_start(cmd_runner, unit_name=ctx["service_name"], cmd_env=ctx["cmd_env"], enable=True)

        post_mgr = _inspect_manager(cmd_runner, ctx)
        live = _verify_live_runtime(
            validated_root,
            device_id,
            expected_extensions=ext_tuple,
            expect_ui=bool(ui),
            exe_info=exe_info,
            uid=ctx["uid"],
            mgr_pid=post_mgr.get("pid"),
            inspect_process=inspect_process,
            timeout=timeout,
            probe_socket=probe,
        )
    except BaseException as exc:
        rollback_errors: list[str] = []
        if unit_written:
            try:
                if ctx["platform"] == "darwin":
                    _launchd_stop(cmd_runner, uid=ctx["uid"], label=ctx["service_name"], disable=True)
                else:
                    _systemd_stop(cmd_runner, unit_name=ctx["service_name"], cmd_env=ctx["cmd_env"], disable=True)
            except DaemonError as stop_exc:
                rollback_errors.append(str(stop_exc))
            try:
                _wait_for_stopped(validated_root, timeout=min(timeout, 5.0), probe_socket=probe)
            except DaemonError as wait_exc:
                rollback_errors.append(str(wait_exc))
            try:
                ctx["unit_path"].unlink(missing_ok=True)
            except OSError as rm_exc:
                rollback_errors.append(str(rm_exc))
            if ctx["platform"] == "linux":
                try:
                    _systemd_reload(cmd_runner, cmd_env=ctx["cmd_env"])
                except DaemonError as rel_exc:
                    rollback_errors.append(str(rel_exc))
        if isinstance(exc, DaemonError):
            suffix = (
                f" (rolled back cleanly)"
                if not rollback_errors
                else f" (rollback warnings: {'; '.join(rollback_errors)})"
            )
            raise DaemonError(f"{exc}{suffix}") from exc
        raise

    return {
        "status": "ok",
        "schema": SCHEMA_VERSION,
        "action": "install",
        "platform": ctx["platform"],
        "manager": "launchd" if ctx["platform"] == "darwin" else "systemd_user",
        "service_name": ctx["service_name"],
        "unit_path": str(ctx["unit_path"]),
        "root": str(validated_root),
        "executable": exe_info["path"],
        "launcher_sha256": exe_info["sha256"],
        "argv": argv,
        "log_dir": str(resolved_log_dir),
        "logs": {"stdout": str(stdout_log), "stderr": str(stderr_log), "rotation": rotations},
        "environment": env_meta,
        "linger": linger_info,
        "live": live,
    }


def update(
    root: str | Path,
    executable: str | Path,
    *,
    extensions: Sequence[str] | None = DEFAULT_EXTENSIONS,
    ui: bool = True,
    name: str | None = None,
    expected_device: str | None = None,
    log_dir: str | Path | None = None,
    hc_path: str | Path | None = None,
    max_log_bytes: int = DEFAULT_MAX_LOG_BYTES,
    max_log_files: int = DEFAULT_MAX_LOG_FILES,
    timeout: float = DEFAULT_TIMEOUT,
    require_linger: bool = True,
    start_service: bool = True,
    runner: CommandRunner | None = None,
    platform_name: str | None = None,
    home: str | Path | None = None,
    uid: int | None = None,
    user: str | None = None,
    env: Mapping[str, str] | None = None,
    probe_socket: Callable[[Path, float], dict[str, Any] | None] | None = None,
    inspect_process: Callable[[int], dict[str, Any] | None] | None = None,
) -> dict[str, Any]:
    """Atomically update an existing MAVEN-managed daemon unit with rollback on failure."""
    cmd_runner = runner or SubprocessRunner()
    probe = probe_socket or _default_probe_socket
    max_bytes, max_files = _validate_rotation_params(max_log_bytes, max_log_files)
    ctx = _unit_context(platform_name=platform_name, name=name, home=home, uid=uid, user=user, env=env)

    unit_info = _inspect_unit(ctx)
    mgr_info = _inspect_manager(cmd_runner, ctx)
    _assert_not_foreign(unit_info, mgr_info)
    if not unit_info.get("exists") or not unit_info.get("managed"):
        raise DaemonError(f"MAVEN daemon unit is not installed at {ctx['unit_path']}; run install first.")

    # Validate ALL new inputs before stopping the existing daemon.
    validated_root, device_id = _validate_root(
        root, expected_device=expected_device, uid=ctx["uid"], env=env, platform_name=ctx["platform"]
    )
    exe_info = _validate_executable(executable, root=validated_root, uid=ctx["uid"])
    ext_tuple = _validate_extensions(extensions)
    argv = _build_command_argv(exe_info["path"], validated_root, ext_tuple, bool(ui))

    old_root = Path(unit_info["root"])
    old_bytes: bytes = unit_info["raw_bytes"]
    was_active = bool(mgr_info.get("active") or mgr_info.get("loaded"))
    previous_live = probe(validated_root, 1.0) if old_root == validated_root else None
    previous_instance = previous_live.get("instance") if isinstance(previous_live, dict) else None

    if old_root != validated_root and (_lock_held(validated_root) or probe(validated_root, 1.0) is not None):
        raise DuplicateRuntimeError(
            f"Target profile {validated_root} is already served by another runtime; stop it before updating."
        )

    linger_info: dict[str, Any] | None = None
    if ctx["platform"] == "linux":
        linger_info = _ensure_linger(cmd_runner, ctx["user"], require_linger=require_linger, cmd_env=ctx["cmd_env"])

    resolved_log_dir, stdout_log, stderr_log = _prepare_private_logs(validated_root, log_dir, uid=ctx["uid"])
    service_env, env_meta = _build_service_env(
        platform_name=ctx["platform"],
        home=ctx["home"],
        uid=ctx["uid"],
        user=ctx["user"],
        hc_path=hc_path,
        caller_env=env,
        log_dir=resolved_log_dir,
        max_log_bytes=max_bytes,
        max_log_files=max_files,
        launcher_sha256=exe_info["sha256"],
    )

    if ctx["platform"] == "darwin":
        unit_bytes = _render_launchd_plist(
            label=ctx["service_name"],
            argv=argv,
            root=validated_root,
            stdout_log=stdout_log,
            stderr_log=stderr_log,
            service_env=service_env,
            launcher_sha256=exe_info["sha256"],
        )
    else:
        unit_bytes = _render_systemd_unit(
            argv=argv,
            root=validated_root,
            stdout_log=stdout_log,
            stderr_log=stderr_log,
            service_env=service_env,
            launcher_sha256=exe_info["sha256"],
        )

    # Stop the previous managed service and wait for lock/socket release before replacing.
    if ctx["platform"] == "darwin":
        _launchd_stop(cmd_runner, uid=ctx["uid"], label=ctx["service_name"], disable=False)
    else:
        _systemd_stop(cmd_runner, unit_name=ctx["service_name"], cmd_env=ctx["cmd_env"], disable=False)
    if old_root.exists():
        _wait_for_stopped(old_root, timeout=timeout, probe_socket=probe)

    rotations = {
        "stdout": _rotate_single_log(
            stdout_log, max_log_bytes=max_bytes, max_log_files=max_files, running=False, force=False, uid=ctx["uid"]
        ),
        "stderr": _rotate_single_log(
            stderr_log, max_log_bytes=max_bytes, max_log_files=max_files, running=False, force=False, uid=ctx["uid"]
        ),
    }

    unit_replaced = False
    live: dict[str, Any] | None = None
    try:
        _atomic_write_unit(ctx["unit_path"], unit_bytes, uid=ctx["uid"], mode=0o600)
        unit_replaced = True
        if ctx["platform"] == "linux":
            _systemd_reload(cmd_runner, cmd_env=ctx["cmd_env"])
        if start_service:
            if ctx["platform"] == "darwin":
                _launchd_start(cmd_runner, uid=ctx["uid"], label=ctx["service_name"], plist_path=ctx["unit_path"])
            else:
                _systemd_enable_start(cmd_runner, unit_name=ctx["service_name"], cmd_env=ctx["cmd_env"], enable=True)
            post_mgr = _inspect_manager(cmd_runner, ctx)
            live = _verify_live_runtime(
                validated_root,
                device_id,
                expected_extensions=ext_tuple,
                expect_ui=bool(ui),
                exe_info=exe_info,
                uid=ctx["uid"],
                mgr_pid=post_mgr.get("pid"),
                inspect_process=inspect_process,
                previous_instance=previous_instance,
                timeout=timeout,
                probe_socket=probe,
            )
    except BaseException as exc:
        rollback_errors: list[str] = []
        if unit_replaced:
            try:
                if ctx["platform"] == "darwin":
                    _launchd_stop(cmd_runner, uid=ctx["uid"], label=ctx["service_name"], disable=False)
                else:
                    _systemd_stop(cmd_runner, unit_name=ctx["service_name"], cmd_env=ctx["cmd_env"], disable=False)
            except DaemonError as stop_exc:
                rollback_errors.append(str(stop_exc))
            try:
                _wait_for_stopped(validated_root, timeout=min(timeout, 5.0), probe_socket=probe)
            except DaemonError as wait_exc:
                rollback_errors.append(str(wait_exc))
            try:
                _atomic_write_unit(ctx["unit_path"], old_bytes, uid=ctx["uid"], mode=0o600)
                if ctx["platform"] == "linux":
                    _systemd_reload(cmd_runner, cmd_env=ctx["cmd_env"])
                if was_active:
                    if ctx["platform"] == "darwin":
                        _launchd_start(
                            cmd_runner, uid=ctx["uid"], label=ctx["service_name"], plist_path=ctx["unit_path"]
                        )
                    else:
                        _systemd_enable_start(
                            cmd_runner, unit_name=ctx["service_name"], cmd_env=ctx["cmd_env"], enable=True
                        )
            except (DaemonError, OSError) as restore_exc:
                rollback_errors.append(str(restore_exc))
        if isinstance(exc, DaemonError):
            suffix = (
                " (rolled back to previous managed unit)"
                if not rollback_errors
                else f" (rollback warnings: {'; '.join(rollback_errors)})"
            )
            raise DaemonError(f"{exc}{suffix}") from exc
        raise

    return {
        "status": "ok",
        "schema": SCHEMA_VERSION,
        "action": "update",
        "platform": ctx["platform"],
        "manager": "launchd" if ctx["platform"] == "darwin" else "systemd_user",
        "service_name": ctx["service_name"],
        "unit_path": str(ctx["unit_path"]),
        "root": str(validated_root),
        "executable": exe_info["path"],
        "launcher_sha256": exe_info["sha256"],
        "argv": argv,
        "started": bool(start_service),
        "log_dir": str(resolved_log_dir),
        "logs": {"stdout": str(stdout_log), "stderr": str(stderr_log), "rotation": rotations},
        "environment": env_meta,
        "linger": linger_info,
        "live": live,
    }


def start(
    root: str | Path,
    *,
    name: str | None = None,
    expected_device: str | None = None,
    max_log_bytes: int | None = None,
    max_log_files: int | None = None,
    timeout: float = DEFAULT_TIMEOUT,
    runner: CommandRunner | None = None,
    platform_name: str | None = None,
    home: str | Path | None = None,
    uid: int | None = None,
    user: str | None = None,
    env: Mapping[str, str] | None = None,
    probe_socket: Callable[[Path, float], dict[str, Any] | None] | None = None,
    inspect_process: Callable[[int], dict[str, Any] | None] | None = None,
) -> dict[str, Any]:
    """Start an installed MAVEN-managed daemon and verify live socket + device."""
    cmd_runner = runner or SubprocessRunner()
    probe = probe_socket or _default_probe_socket
    ctx = _unit_context(platform_name=platform_name, name=name, home=home, uid=uid, user=user, env=env)
    validated_root, device_id = _validate_root(
        root, expected_device=expected_device, uid=ctx["uid"], env=env, platform_name=ctx["platform"]
    )
    unit_info = _inspect_unit(ctx)
    mgr_info = _inspect_manager(cmd_runner, ctx)
    _require_managed_unit_for_root(unit_info, mgr_info, validated_root)
    unit_bytes, unit_files = _unit_log_bounds(unit_info)
    max_bytes, max_files = _validate_rotation_params(
        unit_bytes if max_log_bytes is None else max_log_bytes,
        unit_files if max_log_files is None else max_log_files,
    )

    # Re-verify launcher immutability before starting.
    exe_info = _validate_executable(unit_info["executable"], root=validated_root, uid=ctx["uid"])

    if mgr_info.get("active"):
        live = _verify_live_runtime(
            validated_root,
            device_id,
            expected_extensions=unit_info["extensions"],
            expect_ui=bool(unit_info["ui"]),
            exe_info=exe_info,
            uid=ctx["uid"],
            mgr_pid=mgr_info.get("pid"),
            inspect_process=inspect_process,
            timeout=min(timeout, DEFAULT_STATUS_TIMEOUT),
            probe_socket=probe,
        )
        return {
            "status": "ok",
            "schema": SCHEMA_VERSION,
            "action": "start",
            "already_running": True,
            "platform": ctx["platform"],
            "service_name": ctx["service_name"],
            "unit_path": str(ctx["unit_path"]),
            "root": str(validated_root),
            "launcher_sha256": exe_info["sha256"],
            "live": live,
        }

    if _lock_held(validated_root) or probe(validated_root, 1.0) is not None:
        raise DuplicateRuntimeError(
            f"Unmanaged runtime already holds {validated_root}; refusing to launch a duplicate daemon."
        )

    _, stdout_log, stderr_log = _prepare_private_logs(validated_root, unit_info.get("log_dir"), uid=ctx["uid"])
    rotations = {
        "stdout": _rotate_single_log(
            stdout_log, max_log_bytes=max_bytes, max_log_files=max_files, running=False, force=False, uid=ctx["uid"]
        ),
        "stderr": _rotate_single_log(
            stderr_log, max_log_bytes=max_bytes, max_log_files=max_files, running=False, force=False, uid=ctx["uid"]
        ),
    }

    if ctx["platform"] == "darwin":
        if mgr_info.get("loaded"):
            _launchd_stop(cmd_runner, uid=ctx["uid"], label=ctx["service_name"], disable=False)
        _launchd_start(cmd_runner, uid=ctx["uid"], label=ctx["service_name"], plist_path=ctx["unit_path"])
    else:
        _systemd_enable_start(cmd_runner, unit_name=ctx["service_name"], cmd_env=ctx["cmd_env"], enable=False)

    post_mgr = _inspect_manager(cmd_runner, ctx)
    live = _verify_live_runtime(
        validated_root,
        device_id,
        expected_extensions=unit_info["extensions"],
        expect_ui=bool(unit_info["ui"]),
        exe_info=exe_info,
        uid=ctx["uid"],
        mgr_pid=post_mgr.get("pid"),
        inspect_process=inspect_process,
        timeout=timeout,
        probe_socket=probe,
    )
    return {
        "status": "ok",
        "schema": SCHEMA_VERSION,
        "action": "start",
        "already_running": False,
        "platform": ctx["platform"],
        "service_name": ctx["service_name"],
        "unit_path": str(ctx["unit_path"]),
        "root": str(validated_root),
        "launcher_sha256": exe_info["sha256"],
        "logs": {"rotation": rotations},
        "live": live,
    }


def stop(
    root: str | Path,
    *,
    name: str | None = None,
    timeout: float = DEFAULT_TIMEOUT,
    runner: CommandRunner | None = None,
    platform_name: str | None = None,
    home: str | Path | None = None,
    uid: int | None = None,
    user: str | None = None,
    env: Mapping[str, str] | None = None,
    probe_socket: Callable[[Path, float], dict[str, Any] | None] | None = None,
) -> dict[str, Any]:
    """Stop an installed MAVEN-managed daemon and verify lock/socket release."""
    cmd_runner = runner or SubprocessRunner()
    probe = probe_socket or _default_probe_socket
    ctx = _unit_context(platform_name=platform_name, name=name, home=home, uid=uid, user=user, env=env)
    validated_root, _ = _validate_root(root, uid=ctx["uid"], env=env, platform_name=ctx["platform"])
    unit_info = _inspect_unit(ctx)
    mgr_info = _inspect_manager(cmd_runner, ctx)
    _require_managed_unit_for_root(unit_info, mgr_info, validated_root)

    was_active = bool(mgr_info.get("active") or mgr_info.get("loaded"))
    if ctx["platform"] == "darwin":
        stopped_now = _launchd_stop(cmd_runner, uid=ctx["uid"], label=ctx["service_name"], disable=False)
    else:
        stopped_now = bool(mgr_info.get("active"))
        if stopped_now:
            _systemd_stop(cmd_runner, unit_name=ctx["service_name"], cmd_env=ctx["cmd_env"], disable=False)

    if was_active or _lock_held(validated_root) or probe(validated_root, 0.5) is not None:
        _wait_for_stopped(validated_root, timeout=timeout, probe_socket=probe)

    return {
        "status": "ok",
        "schema": SCHEMA_VERSION,
        "action": "stop",
        "already_stopped": not stopped_now,
        "platform": ctx["platform"],
        "service_name": ctx["service_name"],
        "unit_path": str(ctx["unit_path"]),
        "root": str(validated_root),
        "lock_held": False,
        "socket_reachable": False,
    }


def restart(
    root: str | Path,
    *,
    name: str | None = None,
    expected_device: str | None = None,
    max_log_bytes: int | None = None,
    max_log_files: int | None = None,
    timeout: float = DEFAULT_TIMEOUT,
    runner: CommandRunner | None = None,
    platform_name: str | None = None,
    home: str | Path | None = None,
    uid: int | None = None,
    user: str | None = None,
    env: Mapping[str, str] | None = None,
    probe_socket: Callable[[Path, float], dict[str, Any] | None] | None = None,
    inspect_process: Callable[[int], dict[str, Any] | None] | None = None,
) -> dict[str, Any]:
    """Stop, rotate logs if due, start, and verify a fresh live instance with matching device."""
    cmd_runner = runner or SubprocessRunner()
    probe = probe_socket or _default_probe_socket
    ctx = _unit_context(platform_name=platform_name, name=name, home=home, uid=uid, user=user, env=env)
    validated_root, device_id = _validate_root(
        root, expected_device=expected_device, uid=ctx["uid"], env=env, platform_name=ctx["platform"]
    )
    unit_info = _inspect_unit(ctx)
    mgr_info = _inspect_manager(cmd_runner, ctx)
    _require_managed_unit_for_root(unit_info, mgr_info, validated_root)
    unit_bytes, unit_files = _unit_log_bounds(unit_info)
    max_bytes, max_files = _validate_rotation_params(
        unit_bytes if max_log_bytes is None else max_log_bytes,
        unit_files if max_log_files is None else max_log_files,
    )

    exe_info = _validate_executable(unit_info["executable"], root=validated_root, uid=ctx["uid"])
    previous_live = probe(validated_root, 1.0)
    previous_instance = previous_live.get("instance") if isinstance(previous_live, dict) else None

    if ctx["platform"] == "darwin":
        _launchd_stop(cmd_runner, uid=ctx["uid"], label=ctx["service_name"], disable=False)
    else:
        _systemd_stop(cmd_runner, unit_name=ctx["service_name"], cmd_env=ctx["cmd_env"], disable=False)
    _wait_for_stopped(validated_root, timeout=timeout, probe_socket=probe)

    _, stdout_log, stderr_log = _prepare_private_logs(validated_root, unit_info.get("log_dir"), uid=ctx["uid"])
    rotations = {
        "stdout": _rotate_single_log(
            stdout_log, max_log_bytes=max_bytes, max_log_files=max_files, running=False, force=False, uid=ctx["uid"]
        ),
        "stderr": _rotate_single_log(
            stderr_log, max_log_bytes=max_bytes, max_log_files=max_files, running=False, force=False, uid=ctx["uid"]
        ),
    }

    if ctx["platform"] == "darwin":
        _launchd_start(cmd_runner, uid=ctx["uid"], label=ctx["service_name"], plist_path=ctx["unit_path"])
    else:
        _systemd_enable_start(cmd_runner, unit_name=ctx["service_name"], cmd_env=ctx["cmd_env"], enable=False)

    post_mgr = _inspect_manager(cmd_runner, ctx)
    live = _verify_live_runtime(
        validated_root,
        device_id,
        expected_extensions=unit_info["extensions"],
        expect_ui=bool(unit_info["ui"]),
        exe_info=exe_info,
        uid=ctx["uid"],
        mgr_pid=post_mgr.get("pid"),
        inspect_process=inspect_process,
        previous_instance=previous_instance,
        timeout=timeout,
        probe_socket=probe,
    )
    return {
        "status": "ok",
        "schema": SCHEMA_VERSION,
        "action": "restart",
        "platform": ctx["platform"],
        "service_name": ctx["service_name"],
        "unit_path": str(ctx["unit_path"]),
        "root": str(validated_root),
        "previous_instance": previous_instance,
        "launcher_sha256": exe_info["sha256"],
        "logs": {"rotation": rotations},
        "live": live,
    }


def remove(
    root: str | Path,
    *,
    name: str | None = None,
    timeout: float = DEFAULT_TIMEOUT,
    runner: CommandRunner | None = None,
    platform_name: str | None = None,
    home: str | Path | None = None,
    uid: int | None = None,
    user: str | None = None,
    env: Mapping[str, str] | None = None,
    probe_socket: Callable[[Path, float], dict[str, Any] | None] | None = None,
) -> dict[str, Any]:
    """Stop, disable, and remove the MAVEN-managed unit (preserving profile data and logs)."""
    cmd_runner = runner or SubprocessRunner()
    probe = probe_socket or _default_probe_socket
    ctx = _unit_context(platform_name=platform_name, name=name, home=home, uid=uid, user=user, env=env)
    validated_root, _ = _validate_root(root, uid=ctx["uid"], env=env, platform_name=ctx["platform"])
    unit_info = _inspect_unit(ctx)
    mgr_info = _inspect_manager(cmd_runner, ctx)
    _assert_not_foreign(unit_info, mgr_info)

    if not unit_info.get("exists"):
        return {
            "status": "ok",
            "schema": SCHEMA_VERSION,
            "action": "remove",
            "removed": False,
            "already_absent": True,
            "platform": ctx["platform"],
            "service_name": ctx["service_name"],
            "unit_path": str(ctx["unit_path"]),
            "root": str(validated_root),
        }

    if unit_info.get("root") != str(validated_root):
        raise DaemonError(
            f"Managed unit at {ctx['unit_path']} is bound to root {unit_info.get('root')!r}, not {str(validated_root)!r}."
        )

    if ctx["platform"] == "darwin":
        _launchd_stop(cmd_runner, uid=ctx["uid"], label=ctx["service_name"], disable=True)
    else:
        _systemd_stop(cmd_runner, unit_name=ctx["service_name"], cmd_env=ctx["cmd_env"], disable=True)

    _wait_for_stopped(validated_root, timeout=timeout, probe_socket=probe)
    ctx["unit_path"].unlink()

    if ctx["platform"] == "linux":
        _systemd_reload(cmd_runner, cmd_env=ctx["cmd_env"])

    post_mgr = _inspect_manager(cmd_runner, ctx)
    if post_mgr.get("active") or (ctx["platform"] == "darwin" and post_mgr.get("loaded")):
        raise DaemonError(f"Service {ctx['service_name']} remained active after removal.")

    return {
        "status": "ok",
        "schema": SCHEMA_VERSION,
        "action": "remove",
        "removed": True,
        "already_absent": False,
        "platform": ctx["platform"],
        "service_name": ctx["service_name"],
        "unit_path": str(ctx["unit_path"]),
        "root": str(validated_root),
        "profile_preserved": True,
        "logs_preserved": True,
    }


def _unit_log_bounds(unit_info: Mapping[str, Any]) -> tuple[int, int]:
    env_map = unit_info.get("env") if isinstance(unit_info.get("env"), dict) else {}
    raw_bytes = env_map.get(LOG_MAX_BYTES_ENV)
    raw_files = env_map.get(LOG_MAX_FILES_ENV)
    try:
        max_bytes = int(raw_bytes) if raw_bytes is not None else DEFAULT_MAX_LOG_BYTES
    except ValueError:
        max_bytes = DEFAULT_MAX_LOG_BYTES
    try:
        max_files = int(raw_files) if raw_files is not None else DEFAULT_MAX_LOG_FILES
    except ValueError:
        max_files = DEFAULT_MAX_LOG_FILES
    if max_bytes < 64:
        max_bytes = DEFAULT_MAX_LOG_BYTES
    if not 1 <= max_files <= 20:
        max_files = DEFAULT_MAX_LOG_FILES
    return max_bytes, max_files


def status(
    root: str | Path,
    *,
    name: str | None = None,
    expected_device: str | None = None,
    max_log_bytes: int | None = None,
    timeout: float = DEFAULT_STATUS_TIMEOUT,
    runner: CommandRunner | None = None,
    platform_name: str | None = None,
    home: str | Path | None = None,
    uid: int | None = None,
    user: str | None = None,
    env: Mapping[str, str] | None = None,
    probe_socket: Callable[[Path, float], dict[str, Any] | None] | None = None,
    inspect_process: Callable[[int], dict[str, Any] | None] | None = None,
) -> dict[str, Any]:
    """Read-only inspection of daemon unit ownership, service manager, live socket, device, version, DB health, and logs."""
    cmd_runner = runner or SubprocessRunner()
    probe = probe_socket or _default_probe_socket
    proc_inspector = _default_inspect_process if inspect_process is None else inspect_process
    ctx = _unit_context(platform_name=platform_name, name=name, home=home, uid=uid, user=user, env=env)
    validated_root, expected_dev = _validate_root(
        root, expected_device=expected_device, uid=ctx["uid"], env=env, platform_name=ctx["platform"]
    )
    unit_info = _inspect_unit(ctx)
    mgr_info = _inspect_manager(cmd_runner, ctx)
    db_health = _inspect_database_health(validated_root, uid=ctx["uid"])

    lock_held = _lock_held(validated_root)
    socket_error: str | None = None
    live_reply: dict[str, Any] | None = None
    try:
        live_reply = probe(validated_root, min(float(timeout), 5.0))
    except DaemonError as exc:
        socket_error = str(exc)

    live_device = live_reply.get("device_id") if isinstance(live_reply, dict) else None
    live_version = live_reply.get("version") if isinstance(live_reply, dict) else None
    device_verified = bool(live_reply is not None and live_device == expected_dev)
    live_services = live_reply.get("services", {}) if isinstance(live_reply, dict) else {}
    live_extensions = live_reply.get("extensions", []) if isinstance(live_reply, dict) else []

    issues: list[str] = []
    foreign = bool(unit_info.get("foreign") or mgr_info.get("foreign_loaded") or (not unit_info.get("exists") and mgr_info.get("loaded")))
    if foreign:
        reason = unit_info.get("reason") or "Foreign loaded service conflicts with managed unit name."
        issues.append(reason)

    if not db_health["healthy"]:
        if db_health["peer_integrity"].get("failed"):
            issues.append(db_health["peer_integrity"]["error"])
        if db_health["journal_mode"] != "wal":
            issues.append(f"Profile database journal_mode is {db_health['journal_mode']!r}, expected 'wal'.")

    unit_max_bytes, _ = _unit_log_bounds(unit_info)
    effective_max_bytes = unit_max_bytes if max_log_bytes is None else max_log_bytes

    launcher_integrity: dict[str, Any] | None = None
    launcher_pkg_version: str | None = None
    root_matches: bool | None = None
    ui_verified: bool | None = None
    extensions_verified: bool | None = None
    missing_capabilities: list[str] = []
    log_dir = _resolve_log_dir(validated_root, unit_info.get("log_dir") if unit_info.get("managed") else None)
    logs_info = _inspect_logs(log_dir, max_log_bytes=effective_max_bytes, uid=ctx["uid"])
    issues.extend(logs_info["issues"])

    env_hc_path: str | None = None
    if unit_info.get("managed"):
        root_matches = unit_info.get("root") == str(validated_root)
        if not root_matches:
            issues.append(f"Managed unit points to root {unit_info.get('root')!r}, not {str(validated_root)!r}.")
        exe_check: dict[str, Any] | None = None
        try:
            exe_check = _validate_executable(unit_info["executable"], root=validated_root, uid=ctx["uid"])
            launcher_pkg_version = exe_check.get("package_version")
            recorded_sha = unit_info.get("recorded_launcher_sha256")
            drifted = bool(recorded_sha and exe_check["sha256"] != recorded_sha)
            process_match: bool | None = None
            process_match_error: str | None = None
            mgr_pid = mgr_info.get("pid")
            if mgr_info.get("active") and isinstance(mgr_pid, int) and mgr_pid > 0:
                proc_info = proc_inspector(mgr_pid)
                if proc_info is not None:
                    matched, reason = _process_matches_launcher(
                        proc_info,
                        uid=ctx["uid"],
                        exe_info=exe_check,
                        root=validated_root,
                        extensions=unit_info["extensions"],
                        ui=bool(unit_info["ui"]),
                    )
                    process_match = matched
                    process_match_error = reason
                    if not matched and reason:
                        issues.append(reason)
            launcher_integrity = {
                "valid": True,
                "path": exe_check["path"],
                "sha256": exe_check["sha256"],
                "recorded_sha256": recorded_sha,
                "drifted": drifted,
                "launcher_kind": exe_check["launcher_kind"],
                "interpreter": exe_check["interpreter"],
                "package_version": launcher_pkg_version,
                "process_match": process_match,
                "process_match_error": process_match_error,
            }
            if drifted:
                issues.append("Installed launcher digest changed since unit was written; run update.")
        except DaemonError as exc:
            launcher_integrity = {
                "valid": False,
                "path": unit_info.get("executable"),
                "recorded_sha256": unit_info.get("recorded_launcher_sha256"),
                "drifted": None,
                "error": str(exc),
            }
            issues.append(f"Launcher integrity check failed: {exc}")

        unit_path_env = unit_info.get("env", {}).get("PATH", "")
        env_hc_path = _discover_hc(unit_path_env.split(":") if unit_path_env else [], uid=ctx["uid"])

        if live_reply is not None:
            if not device_verified:
                issues.append(f"Live socket device mismatch: expected {expected_dev}, got {live_device!r}.")
            expect_ui = bool(unit_info.get("ui"))
            ui_verified = (live_services.get("ui") == "started") if expect_ui else True
            if expect_ui and not ui_verified:
                issues.append(f"UI adapter not started (state={live_services.get('ui')!r}).")
            expect_exts = unit_info.get("extensions", [])
            extensions_verified, missing_capabilities = _check_extensions_loaded(expect_exts, live_extensions)
            if not extensions_verified:
                issues.append(f"Missing required extension capabilities: {', '.join(missing_capabilities)}.")

    version_match: bool | None = None
    if launcher_pkg_version and isinstance(live_version, str) and live_version not in ("", "source"):
        version_match = live_version == launcher_pkg_version
        if not version_match:
            issues.append(
                f"Live runtime version ({live_version!r}) does not match installed launcher version ({launcher_pkg_version!r})."
            )

    if socket_error:
        issues.append(socket_error)

    if foreign:
        overall = "foreign_unit"
    elif not unit_info.get("exists"):
        overall = "not_installed"
        if lock_held or live_reply is not None:
            issues.append("Unmanaged runtime is currently serving this profile.")
    else:
        if mgr_info.get("active") and live_reply is not None and device_verified and not issues:
            overall = "running"
        elif not mgr_info.get("active") and not lock_held and live_reply is None:
            overall = "stopped" if not issues else "degraded"
        else:
            overall = "degraded"
            if mgr_info.get("active") and live_reply is None:
                issues.append("Service manager reports active, but live socket h.sock is unreachable.")
            if not mgr_info.get("active") and (lock_held or live_reply is not None):
                issues.append("Service manager is inactive, but a runtime holds this profile lock/socket.")

    return {
        "status": "ok",
        "schema": SCHEMA_VERSION,
        "action": "status",
        "state": overall,
        "platform": ctx["platform"],
        "manager": mgr_info,
        "service_name": ctx["service_name"],
        "unit_path": str(ctx["unit_path"]),
        "installed": bool(unit_info.get("exists")),
        "managed": bool(unit_info.get("managed")),
        "foreign": foreign,
        "root": str(validated_root),
        "root_matches": root_matches,
        "expected_device_id": expected_dev,
        "version": {
            "live": live_version,
            "launcher": launcher_pkg_version,
            "local_package": _local_package_version(),
            "sqlite": sqlite3.sqlite_version,
            "schema": db_health["schema_version"],
            "version_match": version_match,
        },
        "database": db_health,
        "launcher": launcher_integrity,
        "hc_discoverable": env_hc_path is not None if unit_info.get("managed") else None,
        "hc_path": env_hc_path,
        "lock_held": lock_held,
        "socket": {
            "reachable": live_reply is not None,
            "device_verified": device_verified,
            "device_id": live_device,
            "instance": live_reply.get("instance") if isinstance(live_reply, dict) else None,
            "version": live_version,
            **_live_build(live_reply),
            "protocol": live_reply.get("protocol") if isinstance(live_reply, dict) else None,
            "extensions": live_extensions if live_reply is not None else [],
            "services": live_services if live_reply is not None else {},
            "ui_verified": ui_verified,
            "extensions_verified": extensions_verified,
            "missing_capabilities": missing_capabilities,
            "error": socket_error,
        },
        "logs": logs_info,
        "issues": issues,
    }


def maintain_logs(
    root: str | Path,
    *,
    log_dir: str | Path | None = None,
    max_log_bytes: int | None = None,
    max_log_files: int | None = None,
    env: Mapping[str, str] | None = None,
    uid: int | None = None,
) -> dict[str, Any]:
    """Single-shot unattended log-bound check and copy-truncate rotation for a running daemon.

    Designed for periodic invocation from ``tools.maven.service.serve`` (see
    ``run_log_maintenance``). Reads configured bounds from ``MAVEN_DAEMON_LOG_*``
    environment variables when not explicitly passed, and performs a no-op if
    the daemon log directory does not exist (non-daemon foreground runs).
    """
    src = os.environ if env is None else env
    effective_uid = os.geteuid() if uid is None else int(uid)
    root_path = Path(root).expanduser().resolve(strict=True)

    raw_dir = log_dir if log_dir is not None else src.get(LOG_DIR_ENV)
    resolved_dir = _resolve_log_dir(root_path, raw_dir) if raw_dir else (root_path / "logs" / "daemon")
    if not os.path.lexists(resolved_dir):
        return {"status": "noop", "reason": "log_dir_absent", "log_dir": str(resolved_dir)}

    raw_bytes = max_log_bytes if max_log_bytes is not None else (
        int(src[LOG_MAX_BYTES_ENV]) if src.get(LOG_MAX_BYTES_ENV, "").isdigit() else DEFAULT_MAX_LOG_BYTES
    )
    raw_files = max_log_files if max_log_files is not None else (
        int(src[LOG_MAX_FILES_ENV]) if src.get(LOG_MAX_FILES_ENV, "").isdigit() else DEFAULT_MAX_LOG_FILES
    )
    max_bytes, max_files = _validate_rotation_params(raw_bytes, raw_files)
    _validate_private_dir_chain(resolved_dir, root=root_path, uid=effective_uid, create=False)

    results = {
        "stdout": _rotate_single_log(
            resolved_dir / "stdout.log",
            max_log_bytes=max_bytes,
            max_log_files=max_files,
            running=True,
            force=False,
            uid=effective_uid,
        ),
        "stderr": _rotate_single_log(
            resolved_dir / "stderr.log",
            max_log_bytes=max_bytes,
            max_log_files=max_files,
            running=True,
            force=False,
            uid=effective_uid,
        ),
    }
    return {
        "status": "ok",
        "log_dir": str(resolved_dir),
        "max_log_bytes": max_bytes,
        "max_log_files": max_files,
        "results": results,
    }


def run_log_maintenance(
    root: str | Path,
    stop_event: threading.Event,
    *,
    interval: float = DEFAULT_LOG_MAINTENANCE_INTERVAL,
    log_dir: str | Path | None = None,
    max_log_bytes: int | None = None,
    max_log_files: int | None = None,
    env: Mapping[str, str] | None = None,
    uid: int | None = None,
) -> None:
    """Periodic background loop for ``tools.maven.service.serve``:
    ``start('daemon_logs', lambda: daemon.run_log_maintenance(runtime.root, runtime.stop))``.
    """
    cadence = max(0.05, float(interval))
    while not stop_event.is_set():
        try:
            maintain_logs(
                root,
                log_dir=log_dir,
                max_log_bytes=max_log_bytes,
                max_log_files=max_log_files,
                env=env,
                uid=uid,
            )
        except (DaemonError, OSError, ValueError):
            # Log rotation issues must never kill the foreground service.
            pass
        stop_event.wait(cadence)


def rotate_logs(
    root: str | Path,
    *,
    name: str | None = None,
    log_dir: str | Path | None = None,
    max_log_bytes: int | None = None,
    max_log_files: int | None = None,
    force: bool = False,
    runner: CommandRunner | None = None,
    platform_name: str | None = None,
    home: str | Path | None = None,
    uid: int | None = None,
    user: str | None = None,
    env: Mapping[str, str] | None = None,
    probe_socket: Callable[[Path, float], dict[str, Any] | None] | None = None,
) -> dict[str, Any]:
    """Rotate private daemon stdout/stderr logs safely (rename if stopped, copytruncate if running)."""
    cmd_runner = runner or SubprocessRunner()
    probe = probe_socket or _default_probe_socket
    ctx = _unit_context(platform_name=platform_name, name=name, home=home, uid=uid, user=user, env=env)
    validated_root, _ = _validate_root(root, uid=ctx["uid"], env=env, platform_name=ctx["platform"])
    unit_info = _inspect_unit(ctx)
    unit_bytes, unit_files = _unit_log_bounds(unit_info)
    max_bytes, max_files = _validate_rotation_params(
        unit_bytes if max_log_bytes is None else max_log_bytes,
        unit_files if max_log_files is None else max_log_files,
    )
    effective_log_dir = log_dir if log_dir is not None else (unit_info.get("log_dir") if unit_info.get("managed") else None)
    resolved_dir = _resolve_log_dir(validated_root, effective_log_dir)
    _validate_private_dir_chain(resolved_dir, root=validated_root, uid=ctx["uid"], create=False)

    running = _lock_held(validated_root) or probe(validated_root, 0.5) is not None
    if not running and unit_info.get("managed"):
        mgr = _inspect_manager(cmd_runner, ctx)
        running = bool(mgr.get("active"))

    results = {
        "stdout": _rotate_single_log(
            resolved_dir / "stdout.log",
            max_log_bytes=max_bytes,
            max_log_files=max_files,
            running=running,
            force=force,
            uid=ctx["uid"],
        ),
        "stderr": _rotate_single_log(
            resolved_dir / "stderr.log",
            max_log_bytes=max_bytes,
            max_log_files=max_files,
            running=running,
            force=force,
            uid=ctx["uid"],
        ),
    }
    return {
        "status": "ok",
        "schema": SCHEMA_VERSION,
        "action": "rotate-logs",
        "root": str(validated_root),
        "log_dir": str(resolved_dir),
        "running": running,
        "results": results,
    }


# ---------------------------------------------------------------------------
# CLI interface: python -m tools.maven.daemon
# ---------------------------------------------------------------------------


def _add_common_root_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--root", type=Path, required=True, help="Explicit absolute path to private 0700 MAVEN profile")
    parser.add_argument("--name", help="Override launchd label (macOS) or systemd user unit name (Linux)")


def _add_install_like_args(parser: argparse.ArgumentParser) -> None:
    _add_common_root_args(parser)
    parser.add_argument(
        "--executable",
        type=Path,
        required=True,
        help="Explicit absolute canonical path to immutable installed maven launcher",
    )
    extensions = parser.add_mutually_exclusive_group()
    extensions.add_argument(
        "--extension",
        dest="extensions",
        action="append",
        default=None,
        help="Extension to load (repeatable; defaults to nexus)",
    )
    extensions.add_argument(
        "--public-only", dest="extensions", action="store_const", const=(),
        help="Start the public runtime without the optional Nexus extension",
    )
    parser.add_argument("--no-ui", action="store_true", help="Omit --ui (default enables --ui)")
    parser.add_argument("--expected-device", help="Require exact profile and live socket device UUID")
    parser.add_argument("--log-dir", type=Path, help="Override private log directory (default: <root>/logs/daemon)")
    parser.add_argument("--hc-path", type=Path, help="Explicit absolute path to hc executable")
    parser.add_argument("--max-log-bytes", type=int, default=DEFAULT_MAX_LOG_BYTES, help="Log rotation threshold in bytes")
    parser.add_argument("--max-log-files", type=int, default=DEFAULT_MAX_LOG_FILES, help="Rotated log archive count")
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT, help="Live verification timeout in seconds")
    parser.add_argument(
        "--allow-no-linger",
        action="store_true",
        help="Linux only: allow install/update without verified systemd user lingering",
    )


def register_subcommands(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Register daemon subcommands on an existing argparse subparsers group."""
    p_install = subparsers.add_parser("install", help="Install, start, and verify the per-user MAVEN daemon")
    _add_install_like_args(p_install)

    p_update = subparsers.add_parser("update", help="Update an existing MAVEN-managed daemon unit with rollback")
    _add_install_like_args(p_update)
    p_update.add_argument("--no-start", action="store_true", help="Update unit without starting immediately")

    p_start = subparsers.add_parser("start", help="Start an installed MAVEN-managed daemon and verify live status")
    _add_common_root_args(p_start)
    p_start.add_argument("--expected-device", help="Require exact profile and live socket device UUID")
    p_start.add_argument("--max-log-bytes", type=int, default=None)
    p_start.add_argument("--max-log-files", type=int, default=None)
    p_start.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT)

    p_stop = subparsers.add_parser("stop", help="Stop an installed MAVEN-managed daemon")
    _add_common_root_args(p_stop)
    p_stop.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT)

    p_restart = subparsers.add_parser("restart", help="Restart an installed MAVEN-managed daemon and verify new instance")
    _add_common_root_args(p_restart)
    p_restart.add_argument("--expected-device", help="Require exact profile and live socket device UUID")
    p_restart.add_argument("--max-log-bytes", type=int, default=None)
    p_restart.add_argument("--max-log-files", type=int, default=None)
    p_restart.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT)

    p_status = subparsers.add_parser("status", help="Inspect daemon unit, service manager, live socket, device, version, DB health, and logs")
    _add_common_root_args(p_status)
    p_status.add_argument("--expected-device", help="Require exact profile and live socket device UUID")
    p_status.add_argument("--max-log-bytes", type=int, default=None)
    p_status.add_argument("--timeout", type=float, default=DEFAULT_STATUS_TIMEOUT)

    p_remove = subparsers.add_parser("remove", help="Stop, disable, and remove the MAVEN-managed daemon unit")
    _add_common_root_args(p_remove)
    p_remove.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT)

    p_rotate = subparsers.add_parser("rotate-logs", help="Rotate private daemon stdout/stderr logs")
    _add_common_root_args(p_rotate)
    p_rotate.add_argument("--log-dir", type=Path, help="Override private log directory")
    p_rotate.add_argument("--max-log-bytes", type=int, default=None)
    p_rotate.add_argument("--max-log-files", type=int, default=None)
    p_rotate.add_argument("--force", action="store_true", help="Rotate even when below max-log-bytes")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m tools.maven.daemon",
        description="Manage a clean, reversible per-user MAVEN daemon (launchd on macOS, systemd --user on Linux).",
    )
    sub = parser.add_subparsers(dest="daemon_command", required=True)
    register_subcommands(sub)
    return parser


def dispatch_args(
    options: argparse.Namespace,
    *,
    runner: CommandRunner | None = None,
    platform_name: str | None = None,
    home: str | Path | None = None,
    uid: int | None = None,
    user: str | None = None,
    env: Mapping[str, str] | None = None,
    probe_socket: Callable[[Path, float], dict[str, Any] | None] | None = None,
    inspect_process: Callable[[int], dict[str, Any] | None] | None = None,
) -> dict[str, Any]:
    """Dispatch parsed CLI options to the corresponding daemon API function."""
    cmd = options.daemon_command
    injected = dict(
        runner=runner,
        platform_name=platform_name,
        home=home,
        uid=uid,
        user=user,
        env=env,
        probe_socket=probe_socket,
    )
    if cmd == "install":
        return install(
            options.root,
            options.executable,
            extensions=options.extensions if options.extensions is not None else DEFAULT_EXTENSIONS,
            ui=not options.no_ui,
            name=options.name,
            expected_device=options.expected_device,
            log_dir=options.log_dir,
            hc_path=options.hc_path,
            max_log_bytes=options.max_log_bytes,
            max_log_files=options.max_log_files,
            timeout=options.timeout,
            require_linger=not options.allow_no_linger,
            inspect_process=inspect_process,
            **injected,
        )
    if cmd == "update":
        return update(
            options.root,
            options.executable,
            extensions=options.extensions if options.extensions is not None else DEFAULT_EXTENSIONS,
            ui=not options.no_ui,
            name=options.name,
            expected_device=options.expected_device,
            log_dir=options.log_dir,
            hc_path=options.hc_path,
            max_log_bytes=options.max_log_bytes,
            max_log_files=options.max_log_files,
            timeout=options.timeout,
            require_linger=not options.allow_no_linger,
            start_service=not options.no_start,
            inspect_process=inspect_process,
            **injected,
        )
    if cmd == "start":
        return start(
            options.root,
            name=options.name,
            expected_device=options.expected_device,
            max_log_bytes=options.max_log_bytes,
            max_log_files=options.max_log_files,
            timeout=options.timeout,
            inspect_process=inspect_process,
            **injected,
        )
    if cmd == "stop":
        return stop(options.root, name=options.name, timeout=options.timeout, **injected)
    if cmd == "restart":
        return restart(
            options.root,
            name=options.name,
            expected_device=options.expected_device,
            max_log_bytes=options.max_log_bytes,
            max_log_files=options.max_log_files,
            timeout=options.timeout,
            inspect_process=inspect_process,
            **injected,
        )
    if cmd == "status":
        return status(
            options.root,
            name=options.name,
            expected_device=options.expected_device,
            max_log_bytes=options.max_log_bytes,
            timeout=options.timeout,
            inspect_process=inspect_process,
            **injected,
        )
    if cmd == "remove":
        return remove(options.root, name=options.name, timeout=options.timeout, **injected)
    if cmd == "rotate-logs":
        return rotate_logs(
            options.root,
            name=options.name,
            log_dir=options.log_dir,
            max_log_bytes=options.max_log_bytes,
            max_log_files=options.max_log_files,
            force=options.force,
            **injected,
        )
    raise DaemonError(f"Unknown daemon command: {cmd!r}")


def _emit(value: Any) -> None:
    print(json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False), flush=True)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    options = parser.parse_args(argv)
    try:
        result = dispatch_args(options)
    except DaemonError as exc:
        _emit({"status": "error", "error": type(exc).__name__, "next_action": str(exc)})
        return 2
    except OSError as exc:
        _emit({"status": "error", "error": "OSError", "next_action": str(exc)})
        return 2
    _emit(result)
    return 0


if __name__ == "__main__":
    sys.exit(main())
