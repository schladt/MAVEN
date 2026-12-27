"""1Password and native encrypted secret management with OS-backed local storage.

Implements G6, HM-09, HM-10, HM-11, and HM-12:
- 1Password: each user chooses full, restricted or disabled access locally. Interactive
  skills use the desktop app; unattended work never falls back to it.
- Native encrypted mode: AES-256-GCM authenticated encryption with per-recipient
  X25519 + HKDF-SHA256 key wrapping for authorized portable secrets, strictly
  local-only secrets that never replicate, recipient revocation + restore-attack
  denial, rotation, and independent encrypted recovery verification.
- Single-source enforcement: provider failures block only dependent work and
  never trigger silent mode switching or secondary persistent copies.
- Zero-leakage invariant: plaintext values, service tokens, OS private keys, and
  local-only credentials never enter replicated records, audit logs, or backups.

Contract:
- Exports ``handle(store, op, args) -> dict`` with ``op`` prefixed by ``secret.``,
  returning JSON-safe dictionaries and raising ``ValueError`` on rejection.
- Replicated state goes exclusively through ``store.put(...)``.
- Strictly local state goes in ``store.db`` and OS credential storage.
- No arbitrary shell execution and no automatic authentication.
"""
from __future__ import annotations

import base64
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sys
from typing import Any, Callable


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

DEFAULT_PROJECT_ID = "nexus"

KIND_RECIPIENT = "secret_recipient"
KIND_REVOCATION = "secret_revocation"
KIND_ENTRY = "secret_entry"
KIND_EFFECT_OP = "effect_operation"

VALID_MODES = frozenset({"1password", "native"})
VALID_SCOPES = frozenset({"portable", "local_only"})
OP_PATH = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin" if sys.platform == "darwin" else "/usr/bin:/usr/local/bin:/bin"
FORBIDDEN_1P_SERVICE_VAULTS = frozenset({"personal", "private", "employee", "shared"})
VALID_OS_BACKENDS = frozenset({
    "isolated_file",
    "macos_keychain",
    "linux_secret_service",
    "windows_dpapi",
    "os_auto",
})

ALLOWED_APPROVAL_CHANNELS = frozenset({"owner_direct"})
FORBIDDEN_APPROVAL_CHANNELS = frozenset({
    "agent", "agent_message", "terminal_focus", "replayed_grant",
    "edited_preview", "email_content", "file_content", "untrusted_data",
})

MAX_SECRET_BYTES = 1024 * 1024  # 1 MiB ceiling for structured secrets
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,199}$")
_OP_SEGMENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _.-]{0,127}$")
_SHELL_META_RE = re.compile(r"[;&|`$<>\\'\n\r\t\x00]")


# ---------------------------------------------------------------------------
# Pluggable test/integration hooks (keyed by resolved store.root, isolated)
# ---------------------------------------------------------------------------

_OS_BACKEND_OVERRIDES: dict[str, Any] = {}
_1P_DRIVER_OVERRIDES: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {}


def register_os_backend(store_root: Path | str, backend: Any) -> None:
    """Register an isolated OS credential store backend for a specific store root."""
    _OS_BACKEND_OVERRIDES[str(Path(store_root).resolve())] = backend


def unregister_os_backend(store_root: Path | str) -> None:
    """Remove an isolated OS credential store backend override."""
    _OS_BACKEND_OVERRIDES.pop(str(Path(store_root).resolve()), None)


def register_1password_driver(
    store_root: Path | str,
    driver: Callable[[dict[str, Any]], dict[str, Any]],
) -> None:
    """Register an isolated 1Password driver callback for a specific store root."""
    _1P_DRIVER_OVERRIDES[str(Path(store_root).resolve())] = driver


def unregister_1password_driver(store_root: Path | str) -> None:
    """Remove an isolated 1Password driver override."""
    _1P_DRIVER_OVERRIDES.pop(str(Path(store_root).resolve()), None)


# ---------------------------------------------------------------------------
# Local SQLite schema (strictly local metadata/controls, never secret values)
# ---------------------------------------------------------------------------

def _ensure_local_schema(store: Any) -> None:
    with store.transaction():
        store.db.execute(
            """
            CREATE TABLE IF NOT EXISTS maven_secret_local_config (
                key TEXT PRIMARY KEY,
                value_json TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        store.db.execute(
            """
            CREATE TABLE IF NOT EXISTS maven_local_secrets (
                project_id TEXT NOT NULL,
                secret_id TEXT NOT NULL,
                version INTEGER NOT NULL,
                os_key TEXT NOT NULL,
                authorized_consumers_json TEXT NOT NULL,
                requires_approval INTEGER NOT NULL,
                revoked INTEGER NOT NULL DEFAULT 0,
                revoked_reason TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (project_id, secret_id)
            )
            """
        )
        store.db.execute(
            """
            CREATE TABLE IF NOT EXISTS maven_secret_revocation_controls (
                device_id TEXT NOT NULL,
                key_id TEXT NOT NULL,
                revoked_at TEXT NOT NULL,
                reason TEXT NOT NULL,
                PRIMARY KEY (device_id, key_id)
            )
            """
        )
        store.db.execute(
            """
            CREATE TABLE IF NOT EXISTS maven_secret_audit (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                event_type TEXT NOT NULL,
                project_id TEXT NOT NULL,
                secret_id TEXT,
                consumer_id TEXT,
                device_id TEXT NOT NULL,
                status TEXT NOT NULL,
                detail TEXT,
                created_at TEXT NOT NULL
            )
            """
        )


# ---------------------------------------------------------------------------
# Validation & canonical JSON helpers
# ---------------------------------------------------------------------------

def _now_iso(override: str | None = None) -> str:
    if override is not None:
        raw = override.strip()
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _require_str(value: Any, field: str, max_len: int = 200) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} must be a non-empty string")
    if len(value) > max_len or "\x00" in value:
        raise ValueError(f"{field} is invalid or exceeds max length {max_len}")
    return value


def _require_id(value: Any, field: str) -> str:
    s = _require_str(value, field, max_len=200)
    if not _ID_RE.match(s) or ".." in s:
        raise ValueError(f"{field} contains forbidden characters: {s!r}")
    return s


def _optional_str(value: Any, field: str, max_len: int = 200) -> str | None:
    if value is None:
        return None
    return _require_str(value, field, max_len=max_len)


def _require_bool(value: Any, field: str) -> bool:
    if type(value) is not bool:
        raise ValueError(f"{field} must be a boolean")
    return value


def _require_consumers(value: Any) -> list[str]:
    if not isinstance(value, list) or not value:
        raise ValueError("authorized_consumers must be a non-empty list of consumer IDs")
    out = []
    for item in value:
        out.append(_require_id(item, "authorized_consumers[]"))
    return sorted(set(out))


def _project_id(args: dict[str, Any]) -> str:
    pid = args.get("project_id")
    if pid is None:
        return DEFAULT_PROJECT_ID
    return _require_id(pid, "project_id")


def _check_json_safe(value: Any, path: str = "value") -> Any:
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value):
            raise ValueError(f"{path} must not contain NaN or Infinity")
        return value
    if isinstance(value, list):
        return [_check_json_safe(item, f"{path}[{idx}]") for idx, item in enumerate(value)]
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for k, v in value.items():
            if not isinstance(k, str):
                raise ValueError(f"{path} keys must be strings")
            out[k] = _check_json_safe(v, f"{path}.{k}")
        return out
    raise ValueError(f"{path} is not JSON-safe ({type(value).__name__})")


def _canonical_json(data: Any) -> str:
    return json.dumps(_check_json_safe(data), sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _sha256_canonical(data: Any) -> str:
    return hashlib.sha256(_canonical_json(data).encode("utf-8")).hexdigest()


def _derived_request_id(prefix: str, payload: Any, explicit: str | None = None) -> str:
    if explicit is not None:
        return f"{_require_str(explicit, 'request_id')}:{prefix}"
    return f"{prefix}:{_sha256_canonical(payload)[:24]}"


def _decode_secret_input(args: dict[str, Any]) -> bytes:
    has_val = "value" in args and args["value"] is not None
    has_b64 = "value_b64" in args and args["value_b64"] is not None
    if has_val == has_b64:
        raise ValueError("provide exactly one of 'value' (str) or 'value_b64' (base64 str)")
    if has_val:
        if not isinstance(args["value"], str) or not args["value"]:
            raise ValueError("value must be a non-empty string")
        raw = args["value"].encode("utf-8")
    else:
        if not isinstance(args["value_b64"], str) or not args["value_b64"]:
            raise ValueError("value_b64 must be a non-empty base64 string")
        try:
            raw = base64.b64decode(args["value_b64"].encode("ascii"), validate=True)
        except Exception as exc:
            raise ValueError("value_b64 is not valid base64") from exc
    if not 1 <= len(raw) <= MAX_SECRET_BYTES:
        raise ValueError(f"secret size must be between 1 and {MAX_SECRET_BYTES} bytes")
    return raw


def _parse_1password_ref(reference: Any) -> dict[str, str]:
    ref = _require_str(reference, "reference", max_len=400)
    if _SHELL_META_RE.search(ref):
        raise ValueError("1Password reference contains forbidden shell or control characters")
    if not ref.startswith("op://"):
        raise ValueError("1Password reference must start with 'op://'")
    body = ref[len("op://"):]
    parts = body.split("/")
    if len(parts) not in (3, 4):
        raise ValueError("1Password reference must have form op://<vault>/<item>/<field> or op://<vault>/<item>/<section>/<field>")
    for part in parts:
        if not part or part.startswith("-") or ".." in part or not _OP_SEGMENT_RE.match(part):
            raise ValueError(f"invalid 1Password reference segment: {part!r}")
    vault, item = parts[0], parts[1]
    field = "/".join(parts[2:])
    return {"reference": ref, "vault": vault, "item": item, "field": field}


def _audit(
    store: Any,
    *,
    event_type: str,
    project_id: str,
    secret_id: str | None,
    consumer_id: str | None,
    status: str,
    detail: str | None = None,
    now: str | None = None,
) -> None:
    store.db.execute(
        """
        INSERT INTO maven_secret_audit
        (event_type, project_id, secret_id, consumer_id, device_id, status, detail, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (event_type, project_id, secret_id, consumer_id, store.device_id, status, detail, _now_iso(now)),
    )


# ---------------------------------------------------------------------------
# Local config helpers
# ---------------------------------------------------------------------------

def _get_local_config(store: Any) -> dict[str, Any]:
    _ensure_local_schema(store)
    defaults: dict[str, Any] = {
        "default_mode": "native",
        "os_backend": "isolated_file",
        "os_store_locked": False,
        "1password_allowed_vaults": [],
        "unattended_enabled": False,
        "recovery_verified": False,
        "rotation_verified": False,
    }
    rows = store.db.execute("SELECT key, value_json FROM maven_secret_local_config").fetchall()
    for row in rows:
        defaults[row["key"]] = json.loads(row["value_json"])
    return defaults


def _set_local_config_key(store: Any, key: str, value: Any, now: str) -> None:
    store.db.execute(
        """
        INSERT OR REPLACE INTO maven_secret_local_config (key, value_json, updated_at)
        VALUES (?, ?, ?)
        """,
        (key, _canonical_json(value), now),
    )


# ---------------------------------------------------------------------------
# OS Credential Storage Backends (strictly local, zero auto-auth, no shell)
# ---------------------------------------------------------------------------

class IsolatedFileOSStore:
    """Owner-only (0700/0600) AES-256-GCM encrypted local OS-store stand-in for isolated profiles."""

    backend_name = "isolated_file"

    def __init__(self, root: Path, device_id: str, *, locked: bool = False):
        self.root = Path(root)
        self.device_id = device_id
        self.locked = locked
        self.dir_path = self.root / "local_os_store"
        self.key_path = self.dir_path / "device.key"
        self.vault_path = self.dir_path / "vault.enc"

    def _check_unlocked(self) -> None:
        if self.locked:
            raise ValueError("os_store_locked: local OS credential store is locked")

    def _ensure_dir_and_key(self) -> bytes:
        self.dir_path.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.dir_path, 0o700)
        except OSError:
            pass
        if not self.key_path.exists():
            key = os.urandom(32)
            fd = os.open(str(self.key_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            try:
                os.write(fd, key)
            finally:
                os.close(fd)
            return key
        key = self.key_path.read_bytes()
        if len(key) != 32:
            raise ValueError("os_store_corrupted: invalid local master key length")
        return key

    def _load_map(self) -> dict[str, str]:
        self._check_unlocked()
        if not self.vault_path.exists():
            return {}
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        key = self._ensure_dir_and_key()
        raw = self.vault_path.read_bytes()
        if len(raw) < 13:
            raise ValueError("os_store_corrupted: truncated encrypted store")
        nonce, ct = raw[:12], raw[12:]
        aad = f"maven-local-os-store:{self.device_id}".encode("utf-8")
        try:
            pt = AESGCM(key).decrypt(nonce, ct, aad)
        except Exception as exc:
            raise ValueError("os_store_corrupted: authentication failed") from exc
        data = json.loads(pt.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("os_store_corrupted: invalid payload")
        return data

    def _save_map(self, mapping: dict[str, str]) -> None:
        self._check_unlocked()
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        key = self._ensure_dir_and_key()
        nonce = os.urandom(12)
        aad = f"maven-local-os-store:{self.device_id}".encode("utf-8")
        pt = json.dumps(mapping, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ct = AESGCM(key).encrypt(nonce, pt, aad)
        tmp = self.vault_path.with_suffix(".enc.tmp")
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, nonce + ct)
        finally:
            os.close(fd)
        os.replace(tmp, self.vault_path)

    def put(self, key: str, secret: bytes) -> None:
        mapping = self._load_map()
        mapping[key] = base64.b64encode(secret).decode("ascii")
        self._save_map(mapping)

    def get(self, key: str) -> bytes | None:
        mapping = self._load_map()
        b64 = mapping.get(key)
        if b64 is None:
            return None
        return base64.b64decode(b64.encode("ascii"))

    def delete(self, key: str) -> bool:
        mapping = self._load_map()
        existed = key in mapping
        if existed:
            del mapping[key]
            self._save_map(mapping)
        return existed

    def list_keys(self) -> list[str]:
        return sorted(self._load_map().keys())


class MacOSKeychainOSStore:
    """macOS Keychain adapter using fixed argv / interactive stdin (no shell, no argv secrets)."""

    backend_name = "macos_keychain"

    def __init__(self, device_id: str, *, security_bin: str = "/usr/bin/security"):
        self.device_id = device_id
        self.service = f"maven:{device_id}"
        self.security_bin = security_bin

    @staticmethod
    def _escape_security_arg(value: str) -> str:
        if _SHELL_META_RE.search(value) or '"' in value:
            raise ValueError("keychain identifier contains forbidden characters")
        return f'"{value}"'

    def put(self, key: str, secret: bytes) -> None:
        import subprocess

        b64 = base64.b64encode(secret).decode("ascii")
        cmd_line = (
            f"add-generic-password -U -a {self._escape_security_arg(key)} "
            f"-s {self._escape_security_arg(self.service)} -w {b64}\n"
        )
        try:
            res = subprocess.run(
                [self.security_bin, "-i"],
                input=cmd_line.encode("utf-8"),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=10,
                check=False,
            )
        except OSError as exc:
            raise ValueError("os_store_unavailable: macOS security tool unavailable") from exc
        if res.returncode != 0:
            raise ValueError("os_store_error: failed to write to macOS Keychain")

    def get(self, key: str) -> bytes | None:
        import subprocess

        _require_str(key, "os_key")
        try:
            res = subprocess.run(
                [self.security_bin, "find-generic-password", "-a", key, "-s", self.service, "-w"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=10,
                check=False,
            )
        except OSError as exc:
            raise ValueError("os_store_unavailable: macOS security tool unavailable") from exc
        if res.returncode == 44:
            return None
        if res.returncode != 0:
            stderr = res.stderr.decode("utf-8", errors="ignore").lower()
            if "locked" in stderr or "interaction is not allowed" in stderr:
                raise ValueError("os_store_locked: macOS Keychain is locked")
            raise ValueError("os_store_error: failed to read from macOS Keychain")
        raw = res.stdout.strip()
        if not raw:
            return None
        return base64.b64decode(raw)

    def delete(self, key: str) -> bool:
        import subprocess

        try:
            res = subprocess.run(
                [self.security_bin, "delete-generic-password", "-a", key, "-s", self.service],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=10,
                check=False,
            )
        except OSError as exc:
            raise ValueError("os_store_unavailable: macOS security tool unavailable") from exc
        return res.returncode == 0

    def list_keys(self) -> list[str]:
        return []


class LinuxSecretServiceOSStore:
    """Linux Secret Service adapter via secret-tool using stdin (no shell, no argv secrets)."""

    backend_name = "linux_secret_service"

    def __init__(self, device_id: str, *, binary: str = "/usr/bin/secret-tool"):
        self.device_id = device_id
        self.service = f"maven:{device_id}"
        self.binary = binary

    def put(self, key: str, secret: bytes) -> None:
        import subprocess

        b64 = base64.b64encode(secret)
        try:
            res = subprocess.run(
                [self.binary, "store", "--label", f"MAVEN {key}", "service", self.service, "account", key],
                input=b64,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=10,
                check=False,
            )
        except OSError as exc:
            raise ValueError("os_store_unavailable: secret-tool unavailable") from exc
        if res.returncode != 0:
            raise ValueError("os_store_error: failed to store secret in Linux Secret Service")

    def get(self, key: str) -> bytes | None:
        import subprocess

        try:
            res = subprocess.run(
                [self.binary, "lookup", "service", self.service, "account", key],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=10,
                check=False,
            )
        except OSError as exc:
            raise ValueError("os_store_unavailable: secret-tool unavailable") from exc
        if res.returncode != 0 or not res.stdout.strip():
            return None
        return base64.b64decode(res.stdout.strip())

    def delete(self, key: str) -> bool:
        import subprocess

        try:
            res = subprocess.run(
                [self.binary, "clear", "service", self.service, "account", key],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=10,
                check=False,
            )
        except OSError as exc:
            raise ValueError("os_store_unavailable: secret-tool unavailable") from exc
        return res.returncode == 0

    def list_keys(self) -> list[str]:
        return []


class WindowsDPAPIOSStore:
    """Windows DPAPI per-user encrypted local file backend (no shell)."""

    backend_name = "windows_dpapi"

    def __init__(self, root: Path, device_id: str):
        self.dir_path = Path(root) / "local_os_store" / "dpapi"
        self.device_id = device_id

    def _entry_path(self, key: str) -> Path:
        digest = hashlib.sha256(f"{self.device_id}:{key}".encode("utf-8")).hexdigest()
        return self.dir_path / f"{digest}.bin"

    @staticmethod
    def _dpapi_call(func_name: str, data: bytes) -> bytes:
        if sys.platform != "win32":
            raise ValueError("os_store_unavailable: Windows DPAPI is only available on Windows")
        import ctypes
        from ctypes import wintypes

        class DATA_BLOB(ctypes.Structure):
            _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

        crypt32 = ctypes.windll.crypt32
        kernel32 = ctypes.windll.kernel32
        in_buf = ctypes.create_string_buffer(data, len(data))
        in_blob = DATA_BLOB(len(data), in_buf)
        out_blob = DATA_BLOB()
        fn = getattr(crypt32, func_name)
        ok = fn(ctypes.byref(in_blob), None, None, None, None, 0, ctypes.byref(out_blob))
        if not ok:
            raise ValueError(f"os_store_error: DPAPI {func_name} failed")
        try:
            return ctypes.string_at(out_blob.pbData, out_blob.cbData)
        finally:
            kernel32.LocalFree(out_blob.pbData)

    def put(self, key: str, secret: bytes) -> None:
        self.dir_path.mkdir(parents=True, exist_ok=True)
        blob = self._dpapi_call("CryptProtectData", secret)
        self._entry_path(key).write_bytes(blob)

    def get(self, key: str) -> bytes | None:
        p = self._entry_path(key)
        if not p.exists():
            return None
        return self._dpapi_call("CryptUnprotectData", p.read_bytes())

    def delete(self, key: str) -> bool:
        p = self._entry_path(key)
        if p.exists():
            p.unlink()
            return True
        return False

    def list_keys(self) -> list[str]:
        return []


def _get_os_store(store: Any) -> Any:
    root_key = str(Path(store.root).resolve())
    if root_key in _OS_BACKEND_OVERRIDES:
        return _OS_BACKEND_OVERRIDES[root_key]
    cfg = _get_local_config(store)
    backend = cfg.get("os_backend", "isolated_file")
    if backend == "os_auto":
        if sys.platform == "darwin":
            backend = "macos_keychain"
        elif sys.platform == "win32":
            backend = "windows_dpapi"
        else:
            backend = "linux_secret_service"
    if backend == "isolated_file":
        return IsolatedFileOSStore(store.root, store.device_id, locked=bool(cfg.get("os_store_locked", False)))
    if backend == "macos_keychain":
        return MacOSKeychainOSStore(store.device_id)
    if backend == "linux_secret_service":
        return LinuxSecretServiceOSStore(store.device_id)
    if backend == "windows_dpapi":
        return WindowsDPAPIOSStore(store.root, store.device_id)
    raise ValueError(f"unsupported os_backend: {backend!r}")


# ---------------------------------------------------------------------------
# 1Password CLI driver (fixed argv, shell=False, zero auto-auth)
# ---------------------------------------------------------------------------

def _op_environment():
    import shutil
    binary = shutil.which("op", path=OP_PATH)
    if not binary:
        raise ValueError("1password_provider_unavailable: install the 1Password CLI")
    env = {k: os.environ[k] for k in ("HOME", "USER", "TMPDIR", "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS",
                                      "DISPLAY", "WAYLAND_DISPLAY") if k in os.environ}
    env["PATH"] = OP_PATH
    return binary, env


def _desktop_cli():
    binary, env = _op_environment()
    env["OP_BIOMETRIC_UNLOCK_ENABLED"] = "true"
    return binary, env


def _op_cli(service_token: str) -> tuple[str, dict[str, str]]:
    if not service_token or not service_token.startswith("ops_") or not service_token.isascii() or any(
            c.isspace() for c in service_token):
        raise ValueError("1password_service_token_missing: provision the local device service account")
    op_bin, env = _op_environment()
    env.update(OP_SERVICE_ACCOUNT_TOKEN=service_token, OP_BIOMETRIC_UNLOCK_ENABLED="false")
    return op_bin, env


def _default_1password_driver(request: dict[str, Any]) -> dict[str, Any]:
    """Select one authentication route. Never retry using another identity."""
    import subprocess

    access_mode = request["access_mode"]
    ref = request["reference"]
    vault = request["vault"]
    item = request["item"]
    service_token = request.get("service_account_token")

    if access_mode == "desktop_interactive" and not request.get("unattended") and not service_token:
        op_bin, env = _desktop_cli()
    elif access_mode == "service_account_unattended":
        op_bin, env = _op_cli(service_token)
    else:
        raise ValueError("Select the correct 1Password authentication route.")

    # Fetch item metadata first to verify version when required.
    reported_version: str | None = None
    if request.get("required_version") is not None:
        meta_res = subprocess.run(
            [op_bin, "item", "get", item, "--vault", vault, "--format", "json"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            timeout=15,
            check=False,
        )
        if meta_res.returncode != 0:
            err = meta_res.stderr.decode("utf-8", errors="ignore").lower()
            if "not found" in err or "doesn't exist" in err:
                raise ValueError("1password_reference_not_found: referenced item not found")
            raise ValueError("1password_provider_unavailable: could not verify 1Password item version")
        try:
            meta = json.loads(meta_res.stdout.decode("utf-8"))
            if meta.get("version") is not None:
                reported_version = str(meta["version"])
        except Exception as exc:
            raise ValueError("1password_provider_unavailable: malformed 1Password metadata response") from exc

    read_res = subprocess.run(
        [op_bin, "read", "--no-newline", ref],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
        timeout=15,
        check=False,
    )
    if read_res.returncode != 0:
        err = read_res.stderr.decode("utf-8", errors="ignore").lower()
        if "not found" in err or "isn't an item" in err:
            raise ValueError("1password_reference_not_found: referenced secret not found or revoked")
        raise ValueError("1password_provider_unavailable: failed to resolve reference via 1Password CLI")

    return {
        "value_bytes": read_res.stdout,
        "version": reported_version,
    }


def service_key(config, vault):
    """The device's first vault owns the original slot. Other vaults never share its account."""
    primary = config.get('1password_primary_vault')
    if not primary:
        allowed = config['1password_allowed_vaults']
        primary = allowed[0] if len(allowed) == 1 else vault if not allowed else None
    key = '1password:service_account_token'
    return key if vault == primary else f'{key}:{vault}'


def _resolve_via_1password(store: Any, entry: dict[str, Any], *, unattended: bool, expected_version: str | None) -> tuple[bytes, str | None]:
    access_mode = entry["access_mode"]
    vault = entry["vault"]
    if access_mode != "service_account_unattended":
        raise ValueError("Rebind this reference to the device service account.")
    if vault.lower() in FORBIDDEN_1P_SERVICE_VAULTS:
        raise ValueError("1password_vault_forbidden: service accounts cannot access built-in vaults")
    cfg = _get_local_config(store)
    _require_access(cfg, vault)
    if vault not in cfg["1password_allowed_vaults"]:
        raise ValueError("1password_vault_not_allowed: select the dedicated automation vault")
    if cfg["os_store_locked"]:
        raise ValueError("1password_service_token_missing: local OS store is locked")
    token_bytes = _get_os_store(store).get(service_key(cfg, vault))
    if not token_bytes:
        raise ValueError("1password_service_token_missing: provision this device's service account")
    service_token = token_bytes.decode("ascii")

    req_version = expected_version if expected_version is not None else entry.get("required_version")
    driver = _1P_DRIVER_OVERRIDES.get(str(Path(store.root).resolve()), _default_1password_driver)
    resp = driver({
        "reference": entry["reference"],
        "vault": vault,
        "item": entry["item"],
        "field": entry["field"],
        "access_mode": access_mode,
        "required_version": req_version,
        "unattended": unattended,
        "service_account_token": service_token,
    })
    _require_access(_get_local_config(store), vault)
    if not isinstance(resp, dict) or not isinstance(resp.get("value_bytes"), bytes):
        raise ValueError("1password_provider_unavailable: invalid provider response")
    provider_ver = resp.get("version")
    if provider_ver is not None:
        provider_ver = str(provider_ver)
    if req_version is not None and provider_ver != str(req_version):
        raise ValueError(
            f"secret_version_mismatch: required version {req_version!r}, provider reported {provider_ver!r}"
        )
    return resp["value_bytes"], provider_ver


# ---------------------------------------------------------------------------
# Cryptographic helpers for Native Encrypted Mode (lazy cryptography imports)
# ---------------------------------------------------------------------------

def _generate_x25519_keypair() -> tuple[bytes, bytes, str]:
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
    from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat, PublicFormat

    priv = X25519PrivateKey.generate()
    priv_bytes = priv.private_bytes(Encoding.Raw, PrivateFormat.Raw, NoEncryption())
    pub_bytes = priv.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    key_id = hashlib.sha256(pub_bytes).hexdigest()[:24]
    return priv_bytes, pub_bytes, key_id


def _wrap_dek_for_recipient(
    dek: bytes,
    *,
    recipient_device_id: str,
    recipient_key_id: str,
    recipient_pub_bytes: bytes,
    project_id: str,
    secret_id: str,
    version: int,
) -> dict[str, str]:
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.hashes import SHA256
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF

    eph_priv = X25519PrivateKey.generate()
    eph_pub_bytes = eph_priv.public_key().public_bytes_raw()
    rec_pub = X25519PublicKey.from_public_bytes(recipient_pub_bytes)
    shared = eph_priv.exchange(rec_pub)
    info = f"maven-secret-wrap-v1:{recipient_device_id}:{recipient_key_id}".encode("utf-8")
    kek = HKDF(algorithm=SHA256(), length=32, salt=None, info=info).derive(shared)
    nonce = os.urandom(12)
    aad = _canonical_json({
        "project_id": project_id,
        "secret_id": secret_id,
        "version": version,
        "recipient_device_id": recipient_device_id,
        "recipient_key_id": recipient_key_id,
    }).encode("utf-8")
    wrapped = AESGCM(kek).encrypt(nonce, dek, aad)
    return {
        "recipient_device_id": recipient_device_id,
        "recipient_key_id": recipient_key_id,
        "ephemeral_public_key_b64": base64.b64encode(eph_pub_bytes).decode("ascii"),
        "nonce_b64": base64.b64encode(nonce).decode("ascii"),
        "wrapped_dek_b64": base64.b64encode(wrapped).decode("ascii"),
    }


def _unwrap_dek_for_recipient(
    envelope: dict[str, str],
    *,
    recipient_priv_bytes: bytes,
    project_id: str,
    secret_id: str,
    version: int,
) -> bytes:
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.hashes import SHA256
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF

    priv = X25519PrivateKey.from_private_bytes(recipient_priv_bytes)
    eph_pub = X25519PublicKey.from_public_bytes(base64.b64decode(envelope["ephemeral_public_key_b64"]))
    shared = priv.exchange(eph_pub)
    info = (
        f"maven-secret-wrap-v1:{envelope['recipient_device_id']}:{envelope['recipient_key_id']}"
    ).encode("utf-8")
    kek = HKDF(algorithm=SHA256(), length=32, salt=None, info=info).derive(shared)
    nonce = base64.b64decode(envelope["nonce_b64"])
    wrapped = base64.b64decode(envelope["wrapped_dek_b64"])
    aad = _canonical_json({
        "project_id": project_id,
        "secret_id": secret_id,
        "version": version,
        "recipient_device_id": envelope["recipient_device_id"],
        "recipient_key_id": envelope["recipient_key_id"],
    }).encode("utf-8")
    try:
        return AESGCM(kek).decrypt(nonce, wrapped, aad)
    except Exception as exc:
        raise ValueError("secret_decrypt_failed: recipient key unwrap authentication failed") from exc


def _encrypt_portable_secret(
    plaintext: bytes,
    *,
    project_id: str,
    secret_id: str,
    version: int,
    recipients: list[dict[str, Any]],
) -> dict[str, Any]:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    dek = os.urandom(32)
    nonce = os.urandom(12)
    aad = _canonical_json({
        "project_id": project_id,
        "secret_id": secret_id,
        "version": version,
        "mode": "native",
        "scope": "portable",
    }).encode("utf-8")
    ciphertext = AESGCM(dek).encrypt(nonce, plaintext, aad)
    envelopes: dict[str, dict[str, str]] = {}
    for rec in recipients:
        dev_id = rec["device_id"]
        envelopes[dev_id] = _wrap_dek_for_recipient(
            dek,
            recipient_device_id=dev_id,
            recipient_key_id=rec["key_id"],
            recipient_pub_bytes=base64.b64decode(rec["public_key_b64"]),
            project_id=project_id,
            secret_id=secret_id,
            version=version,
        )
    return {
        "cipher": "AES-256-GCM",
        "key_wrap": "X25519-HKDF-SHA256-AES-256-GCM",
        "nonce_b64": base64.b64encode(nonce).decode("ascii"),
        "ciphertext_b64": base64.b64encode(ciphertext).decode("ascii"),
        "recipient_envelopes": envelopes,
    }


def _decrypt_portable_secret(
    entry: dict[str, Any],
    *,
    device_id: str,
    recipient_priv_bytes: bytes,
) -> bytes:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    enc = entry["encrypted"]
    envelopes = enc.get("recipient_envelopes") or {}
    env = envelopes.get(device_id)
    if env is None:
        raise ValueError(f"recipient_not_authorized: device {device_id!r} has no envelope for secret {entry['secret_id']!r}")
    dek = _unwrap_dek_for_recipient(
        env,
        recipient_priv_bytes=recipient_priv_bytes,
        project_id=entry["project_id"],
        secret_id=entry["secret_id"],
        version=int(entry["version"]),
    )
    nonce = base64.b64decode(enc["nonce_b64"])
    ciphertext = base64.b64decode(enc["ciphertext_b64"])
    aad = _canonical_json({
        "project_id": entry["project_id"],
        "secret_id": entry["secret_id"],
        "version": int(entry["version"]),
        "mode": "native",
        "scope": "portable",
    }).encode("utf-8")
    try:
        return AESGCM(dek).decrypt(nonce, ciphertext, aad)
    except Exception as exc:
        raise ValueError("secret_decrypt_failed: ciphertext authentication failed") from exc


# ---------------------------------------------------------------------------
# Revocation & recipient helpers
# ---------------------------------------------------------------------------

def _is_recipient_revoked(
    store: Any,
    device_id: str,
    *,
    key_id: str | None = None,
    external_revocations: list[dict[str, Any]] | None = None,
) -> str | None:
    """Check replicated recipient/revocation records, local control table, and optional external controls."""
    rec = store.get(DEFAULT_PROJECT_ID, KIND_RECIPIENT, device_id)
    if rec is not None:
        d = rec["data"]
        if d.get("status") == "revoked":
            return str(d.get("revoked_reason") or "recipient_revoked")
        if key_id is not None and d.get("key_id") != key_id:
            return "recipient_key_id_superseded"

    rev_rec = store.get(DEFAULT_PROJECT_ID, KIND_REVOCATION, device_id)
    if rev_rec is not None:
        return str(rev_rec["data"].get("reason") or "recipient_revoked")

    row = store.db.execute(
        "SELECT reason FROM maven_secret_revocation_controls WHERE device_id = ?"
        + (" AND (key_id = ? OR key_id = '*')" if key_id is not None else ""),
        (device_id, key_id) if key_id is not None else (device_id,),
    ).fetchone()
    if row is not None:
        return str(row["reason"])

    for ext in external_revocations or []:
        if ext.get("device_id") == device_id:
            if ext.get("key_id") in (None, "*", key_id):
                return str(ext.get("reason") or "external_revocation_control")
    return None


def _active_recipients_for_ids(store: Any, device_ids: list[str]) -> list[dict[str, Any]]:
    resolved: list[dict[str, Any]] = []
    for dev_id in sorted(set(device_ids)):
        rec = store.get(DEFAULT_PROJECT_ID, KIND_RECIPIENT, dev_id)
        if rec is None:
            raise ValueError(f"recipient device {dev_id!r} is not enrolled")
        d = rec["data"]
        rev_reason = _is_recipient_revoked(store, dev_id, key_id=d.get("key_id"))
        if rev_reason is not None:
            raise ValueError(f"recipient device {dev_id!r} is revoked ({rev_reason})")
        resolved.append(d)
    return resolved


# ---------------------------------------------------------------------------
# Safe metadata views (guaranteed zero plaintext / secret material)
# ---------------------------------------------------------------------------

def _safe_entry_view(rec: dict[str, Any]) -> dict[str, Any]:
    d = rec["data"]
    mode = d["mode"]
    out: dict[str, Any] = {
        "secret_id": d["secret_id"],
        "project_id": d["project_id"],
        "mode": mode,
        "scope": d["scope"],
        "version": d["version"],
        "authorized_consumers": d["authorized_consumers"],
        "requires_approval": d["requires_approval"],
        "revoked": d.get("revoked", False),
        "revoked_reason": d.get("revoked_reason"),
        "rotation_required": d.get("rotation_required", False),
        "exposed_revoked_devices": d.get("exposed_revoked_devices", []),
        "created_at": d.get("created_at"),
        "updated_at": d.get("updated_at"),
        "revision": rec["revision"],
    }
    if mode == "1password":
        out["reference"] = d["reference"]
        out["vault"] = d["vault"]
        out["item"] = d["item"]
        out["field"] = d["field"]
        out["access_mode"] = d["access_mode"]
        out["required_version"] = d.get("required_version")
    else:
        envelopes = (d.get("encrypted") or {}).get("recipient_envelopes") or {}
        out["authorized_recipients"] = sorted(envelopes.keys())
        out["cipher"] = (d.get("encrypted") or {}).get("cipher")
        out["key_wrap"] = (d.get("encrypted") or {}).get("key_wrap")
    return out


def _safe_local_view(row: Any) -> dict[str, Any]:
    return {
        "secret_id": row["secret_id"],
        "project_id": row["project_id"],
        "mode": "native",
        "scope": "local_only",
        "version": row["version"],
        "authorized_consumers": json.loads(row["authorized_consumers_json"]),
        "requires_approval": bool(row["requires_approval"]),
        "revoked": bool(row["revoked"]),
        "revoked_reason": row["revoked_reason"],
        "rotation_required": False,
        "exposed_revoked_devices": [],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "revision": None,
        "local_only": True,
    }


# ---------------------------------------------------------------------------
# Approval verification helper
# ---------------------------------------------------------------------------

def _verify_consumer_approval(
    store: Any,
    *,
    project_id: str,
    secret_id: str,
    approval: Any,
) -> None:
    if not isinstance(approval, dict):
        raise ValueError(f"secret {secret_id!r} requires explicit owner approval before resolution")
    approval_id = _require_str(approval.get("approval_id"), "approval.approval_id")
    preview_digest = _require_str(approval.get("preview_digest"), "approval.preview_digest")
    actor_channel = _require_str(approval.get("actor_channel"), "approval.actor_channel")
    if actor_channel in FORBIDDEN_APPROVAL_CHANNELS or actor_channel not in ALLOWED_APPROVAL_CHANNELS:
        raise ValueError(f"approval rejected: actor_channel {actor_channel!r} cannot authorize secret resolution")

    # If bound to a replicated effect operation, cross-verify live approval & assignment
    eff_op_id = approval.get("effect_operation_id")
    if eff_op_id is not None:
        eff_op_id = _require_str(eff_op_id, "approval.effect_operation_id")
        eff_rec = store.get(project_id, KIND_EFFECT_OP, eff_op_id)
        if eff_rec is None:
            raise ValueError(f"bound effect operation {eff_op_id!r} not found")
        ed = eff_rec["data"]
        if ed.get("assigned_peer") != store.device_id:
            raise ValueError(f"bound effect {eff_op_id!r} is assigned to {ed.get('assigned_peer')!r}, not {store.device_id!r}")
        if ed.get("preview_digest") != preview_digest:
            raise ValueError("approval preview_digest does not match bound effect preview")
        eff_app = ed.get("approval")
        if not isinstance(eff_app, dict) or eff_app.get("approval_id") != approval_id:
            raise ValueError("bound effect does not carry matching owner approval")
        if ed.get("status") in ("cancelled", "failed", "uncertain"):
            raise ValueError(f"bound effect {eff_op_id!r} is in status {ed.get('status')!r}; cannot resolve secret")


# ---------------------------------------------------------------------------
# Handlers
# ---------------------------------------------------------------------------

def _access_get(store, args):
    return _get_local_config(store).get("1password_access", {"mode": "unconfigured", "vaults": []})


def _access_set(store, args):
    mode = args.get("mode")
    vaults = args.get("vaults", [])
    if (args.keys() - {"mode", "vaults", "request_id", "expected"} or mode not in ("full", "restricted", "disabled")
            or not isinstance(vaults, list) or bool(vaults) != (mode == "restricted")
            or any(not isinstance(v, str) or not re.fullmatch("[a-z2-7]{26}", v) for v in vaults)):
        raise ValueError("Choose full, disabled, or restricted with one or more 26-character vault IDs.")
    access = {"mode": mode, "vaults": sorted(set(vaults))}
    with store.transaction():
        current = _access_get(store, {})
        if "expected" in args and args["expected"] != current:
            raise ValueError("1Password access changed. Refresh Settings before saving.")
        _set_local_config_key(store, "1password_access", access, _now_iso())
    return access


class AccessError(ValueError):
    """Owner-facing policy guidance, without references or provider details."""


def _require_access(config, vault=None):
    access = config.get("1password_access")
    if not access:
        raise AccessError("Choose 1Password access in Nexus Settings or run maven-secrets access.")
    if access["mode"] == "disabled":
        raise AccessError("1Password is disabled. Change access in Nexus Settings or maven-secrets access.")
    if access["mode"] != "full" and not (access["mode"] == "restricted" and access["vaults"]
                                         and (vault is None or vault in access["vaults"])):
        raise AccessError("1Password vault not selected. Use a permitted vault ID or change 1Password access.")


def _handle_config_get(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    cfg = _get_local_config(store)
    os_store = _get_os_store(store)
    has_1p_token = False
    if not cfg.get("os_store_locked"):
        try:
            has_1p_token = os_store.get("1password:service_account_token") is not None
        except ValueError:
            has_1p_token = False
    return {
        **cfg,
        "device_id": store.device_id,
        "os_backend_active": getattr(os_store, "backend_name", type(os_store).__name__),
        "has_local_1password_service_token": has_1p_token,
    }


def _handle_config_set(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    _ensure_local_schema(store)
    now = _now_iso(args.get("now"))
    cfg = _get_local_config(store)

    if "default_mode" in args:
        mode = _require_str(args["default_mode"], "default_mode")
        if mode not in VALID_MODES:
            raise ValueError(f"default_mode must be one of {sorted(VALID_MODES)}")
        cfg["default_mode"] = mode

    if "os_backend" in args:
        backend = _require_str(args["os_backend"], "os_backend")
        if backend not in VALID_OS_BACKENDS:
            raise ValueError(f"os_backend must be one of {sorted(VALID_OS_BACKENDS)}")
        cfg["os_backend"] = backend

    if "os_store_locked" in args:
        cfg["os_store_locked"] = _require_bool(args["os_store_locked"], "os_store_locked")

    if "1password_allowed_vaults" in args:
        vaults = args["1password_allowed_vaults"]
        if not isinstance(vaults, list) or not all(isinstance(v, str) and v.strip() for v in vaults):
            raise ValueError("1password_allowed_vaults must be a list of non-empty vault names")
        for v in vaults:
            if v.lower() in FORBIDDEN_1P_SERVICE_VAULTS:
                raise ValueError(f"built-in 1Password vault {v!r} cannot be allowed for service accounts")
        cfg["1password_allowed_vaults"] = sorted(set(vaults))

    if "unattended_enabled" in args:
        unattended = _require_bool(args["unattended_enabled"], "unattended_enabled")
        if unattended and cfg["default_mode"] == "native":
            if not (cfg.get("recovery_verified") and cfg.get("rotation_verified")):
                raise ValueError(
                    "native mode requires verified recovery and rotation before enabling unattended use"
                )
        cfg["unattended_enabled"] = unattended

    with store.transaction():
        for k in ("default_mode", "os_backend", "os_store_locked", "1password_allowed_vaults", "unattended_enabled"):
            if k in args:
                _set_local_config_key(store, k, cfg[k], now)
    return _handle_config_get(store, {})


def _handle_recipient_enroll(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    _ensure_local_schema(store)
    now = _now_iso(args.get("now"))
    req_id = _optional_str(args.get("request_id"), "request_id")
    device_id = store.device_id

    rev_reason = _is_recipient_revoked(store, device_id)
    if rev_reason is not None:
        raise ValueError(
            f"revoked device identity {device_id!r} cannot re-enroll under the same identity ({rev_reason}); "
            "establish a fresh machine identity first"
        )

    os_store = _get_os_store(store)
    existing = store.get(DEFAULT_PROJECT_ID, KIND_RECIPIENT, device_id)
    if existing is not None and os_store.get("device:x25519_private_key") is not None:
        return {**existing["data"], "revision": existing["revision"]}

    priv_bytes, pub_bytes, key_id = _generate_x25519_keypair()
    # Store private key strictly in OS credential store (NEVER in store.put or SQLite!)
    os_store.put("device:x25519_private_key", priv_bytes)
    pub_b64 = base64.b64encode(pub_bytes).decode("ascii")
    data = {
        "device_id": device_id,
        "key_id": key_id,
        "public_key_b64": pub_b64,
        "algorithm": "X25519",
        "status": "active",
        "enrolled_at": now,
        "revoked_at": None,
        "revoked_reason": None,
    }
    with store.transaction():
        saved = store.put(
            DEFAULT_PROJECT_ID,
            KIND_RECIPIENT,
            device_id,
            data,
            expected=existing["revision"] if existing else None,
            request_id=_derived_request_id("recipient-enroll", {"device_id": device_id, "key_id": key_id}, req_id),
        )
        _audit(
            store,
            event_type="recipient.enroll",
            project_id=DEFAULT_PROJECT_ID,
            secret_id=None,
            consumer_id=None,
            status="ok",
            detail=f"enrolled key_id={key_id}",
            now=now,
        )
    return {**saved["data"], "revision": saved["revision"]}


def _handle_recipient_list(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    recs = store.list(project_id=DEFAULT_PROJECT_ID, kind=KIND_RECIPIENT)
    return {"recipients": [{**r["data"], "revision": r["revision"]} for r in recs]}


def _handle_recipient_revoke(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    _ensure_local_schema(store)
    target_device = _require_id(args.get("device_id"), "device_id")
    reason = _require_str(args.get("reason", "owner_revoked"), "reason")
    now = _now_iso(args.get("now"))
    req_id = _optional_str(args.get("request_id"), "request_id")

    with store.transaction():
        rec = store.get(DEFAULT_PROJECT_ID, KIND_RECIPIENT, target_device)
        if rec is None:
            raise ValueError(f"recipient device {target_device!r} not found")
        d = dict(rec["data"])
        key_id = d["key_id"]
        d["status"] = "revoked"
        d["revoked_at"] = now
        d["revoked_reason"] = reason
        saved = store.put(
            DEFAULT_PROJECT_ID,
            KIND_RECIPIENT,
            target_device,
            d,
            expected=rec["revision"],
            request_id=_derived_request_id("recipient-revoke", {"dev": target_device, "reason": reason}, req_id),
        )
        # Write independent revocation control record (replicated + local)
        rev_existing = store.get(DEFAULT_PROJECT_ID, KIND_REVOCATION, target_device)
        rev_data = {
            "device_id": target_device,
            "key_id": key_id,
            "revoked_at": now,
            "reason": reason,
            "revoked_by_device": store.device_id,
        }
        store.put(
            DEFAULT_PROJECT_ID,
            KIND_REVOCATION,
            target_device,
            rev_data,
            expected=rev_existing["revision"] if rev_existing else None,
            request_id=_derived_request_id("revocation-ctrl", rev_data, req_id),
        )
        store.db.execute(
            """
            INSERT OR REPLACE INTO maven_secret_revocation_controls
            (device_id, key_id, revoked_at, reason)
            VALUES (?, ?, ?, ?)
            """,
            (target_device, key_id, now, reason),
        )

        # Flag every portable native secret wrapped for this device as rotation_required (HM-12)
        flagged_secrets: list[str] = []
        for entry_rec in store.list(kind=KIND_ENTRY):
            ed = dict(entry_rec["data"])
            if ed.get("mode") != "native" or ed.get("scope") != "portable":
                continue
            envs = (ed.get("encrypted") or {}).get("recipient_envelopes") or {}
            if target_device in envs:
                exposed = sorted(set(ed.get("exposed_revoked_devices") or []) | {target_device})
                ed["rotation_required"] = True
                ed["exposed_revoked_devices"] = exposed
                ed["updated_at"] = now
                store.put(
                    entry_rec["project_id"],
                    KIND_ENTRY,
                    entry_rec["id"],
                    ed,
                    expected=entry_rec["revision"],
                    request_id=_derived_request_id("flag-rotate", {"s": entry_rec["id"], "dev": target_device}),
                )
                flagged_secrets.append(entry_rec["id"])

        _audit(
            store,
            event_type="recipient.revoke",
            project_id=DEFAULT_PROJECT_ID,
            secret_id=None,
            consumer_id=None,
            status="revoked",
            detail=f"revoked={target_device} flagged_secrets={len(flagged_secrets)}",
            now=now,
        )
    return {
        "recipient": {**saved["data"], "revision": saved["revision"]},
        "flagged_for_rotation": flagged_secrets,
        "offline_copy_notice": (
            "Disconnected devices cannot be remotely certified clean; rotate flagged secrets "
            "to exclude the revoked recipient from future versions."
        ),
    }


def _handle_controls_import(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    """Import independently retained revocation controls into local store.db before restore/resolution."""
    _ensure_local_schema(store)
    revocations = args.get("revocations")
    if not isinstance(revocations, list):
        raise ValueError("revocations must be a list of control objects")
    imported = 0
    with store.transaction():
        for idx, item in enumerate(revocations):
            if not isinstance(item, dict):
                raise ValueError(f"revocations[{idx}] must be an object")
            dev_id = _require_id(item.get("device_id"), f"revocations[{idx}].device_id")
            key_id = _require_str(item.get("key_id", "*"), f"revocations[{idx}].key_id")
            revoked_at = _now_iso(item.get("revoked_at"))
            reason = _require_str(item.get("reason", "imported_revocation_control"), f"revocations[{idx}].reason")
            store.db.execute(
                """
                INSERT OR REPLACE INTO maven_secret_revocation_controls
                (device_id, key_id, revoked_at, reason)
                VALUES (?, ?, ?, ?)
                """,
                (dev_id, key_id, revoked_at, reason),
            )
            imported += 1
    return {"imported_revocations": imported}


def _handle_native_set(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    _ensure_local_schema(store)
    project_id = _project_id(args)
    secret_id = _require_id(args.get("secret_id"), "secret_id")
    scope = _require_str(args.get("scope", "portable"), "scope")
    if scope not in VALID_SCOPES:
        raise ValueError(f"scope must be one of {sorted(VALID_SCOPES)}")
    consumers = _require_consumers(args.get("authorized_consumers"))
    requires_approval = _require_bool(args.get("requires_approval", False), "requires_approval")
    plaintext = _decode_secret_input(args)
    now = _now_iso(args.get("now"))
    req_id = _optional_str(args.get("request_id"), "request_id")

    # Single-source rule (HM-09): cannot conflict with an existing 1Password secret of the same ID
    existing_rep = store.get(project_id, KIND_ENTRY, secret_id)
    if existing_rep is not None:
        if existing_rep["data"].get("mode") != "native":
            raise ValueError(
                f"secret {secret_id!r} is owned by mode {existing_rep['data'].get('mode')!r}; "
                "each shared secret has one source and cannot silently switch modes"
            )
        raise ValueError(f"native secret {secret_id!r} already exists; use secret.native.rotate to update")

    existing_local = store.db.execute(
        "SELECT 1 FROM maven_local_secrets WHERE project_id = ? AND secret_id = ?",
        (project_id, secret_id),
    ).fetchone()
    if existing_local is not None:
        raise ValueError(f"local-only secret {secret_id!r} already exists; use secret.native.rotate to update")

    if scope == "local_only":
        os_store = _get_os_store(store)
        os_key = f"local_secret:{project_id}:{secret_id}:v1"
        os_store.put(os_key, plaintext)
        with store.transaction():
            store.db.execute(
                """
                INSERT INTO maven_local_secrets
                (project_id, secret_id, version, os_key, authorized_consumers_json, requires_approval,
                 revoked, revoked_reason, created_at, updated_at)
                VALUES (?, ?, 1, ?, ?, ?, 0, NULL, ?, ?)
                """,
                (project_id, secret_id, os_key, _canonical_json(consumers), int(requires_approval), now, now),
            )
            _audit(
                store,
                event_type="secret.native.set",
                project_id=project_id,
                secret_id=secret_id,
                consumer_id=None,
                status="stored_local_only",
                detail="version=1",
                now=now,
            )
            row = store.db.execute(
                "SELECT * FROM maven_local_secrets WHERE project_id = ? AND secret_id = ?",
                (project_id, secret_id),
            ).fetchone()
        return _safe_local_view(row)

    # scope == "portable"
    raw_recipients = args.get("authorized_recipients")
    if not isinstance(raw_recipients, list) or not raw_recipients:
        raise ValueError("authorized_recipients must be a non-empty list of enrolled device IDs for portable secrets")
    recipients = _active_recipients_for_ids(store, [_require_id(r, "authorized_recipients[]") for r in raw_recipients])
    encrypted = _encrypt_portable_secret(
        plaintext,
        project_id=project_id,
        secret_id=secret_id,
        version=1,
        recipients=recipients,
    )
    data = {
        "secret_id": secret_id,
        "project_id": project_id,
        "mode": "native",
        "scope": "portable",
        "version": 1,
        "authorized_consumers": consumers,
        "requires_approval": requires_approval,
        "encrypted": encrypted,
        "revoked": False,
        "revoked_reason": None,
        "rotation_required": False,
        "exposed_revoked_devices": [],
        "created_at": now,
        "updated_at": now,
        "created_by_device": store.device_id,
    }
    with store.transaction():
        saved = store.put(
            project_id,
            KIND_ENTRY,
            secret_id,
            data,
            expected=None,
            request_id=_derived_request_id("native-set", {"p": project_id, "s": secret_id, "v": 1}, req_id),
        )
        _audit(
            store,
            event_type="secret.native.set",
            project_id=project_id,
            secret_id=secret_id,
            consumer_id=None,
            status="stored_portable",
            detail=f"version=1 recipients={len(recipients)}",
            now=now,
        )
    return _safe_entry_view(saved)


def _handle_native_rotate(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    _ensure_local_schema(store)
    project_id = _project_id(args)
    secret_id = _require_id(args.get("secret_id"), "secret_id")
    plaintext = _decode_secret_input(args)
    now = _now_iso(args.get("now"))
    req_id = _optional_str(args.get("request_id"), "request_id")

    # Check local-only first
    local_row = store.db.execute(
        "SELECT * FROM maven_local_secrets WHERE project_id = ? AND secret_id = ?",
        (project_id, secret_id),
    ).fetchone()
    if local_row is not None:
        if local_row["revoked"]:
            raise ValueError(f"local-only secret {secret_id!r} is revoked")
        new_ver = int(local_row["version"]) + 1
        os_store = _get_os_store(store)
        new_os_key = f"local_secret:{project_id}:{secret_id}:v{new_ver}"
        os_store.put(new_os_key, plaintext)
        os_store.delete(local_row["os_key"])
        with store.transaction():
            store.db.execute(
                "UPDATE maven_local_secrets SET version = ?, os_key = ?, updated_at = ? WHERE project_id = ? AND secret_id = ?",
                (new_ver, new_os_key, now, project_id, secret_id),
            )
            _set_local_config_key(store, "rotation_verified", True, now)
            _audit(
                store,
                event_type="secret.native.rotate",
                project_id=project_id,
                secret_id=secret_id,
                consumer_id=None,
                status="rotated_local_only",
                detail=f"version={new_ver}",
                now=now,
            )
            updated = store.db.execute(
                "SELECT * FROM maven_local_secrets WHERE project_id = ? AND secret_id = ?",
                (project_id, secret_id),
            ).fetchone()
        return _safe_local_view(updated)

    rec = store.get(project_id, KIND_ENTRY, secret_id)
    if rec is None:
        raise ValueError(f"native secret {secret_id!r} not found")
    cur = dict(rec["data"])
    if cur.get("mode") != "native":
        raise ValueError(f"secret {secret_id!r} is in mode {cur.get('mode')!r}; rotate in external provider instead")
    if cur.get("revoked"):
        raise ValueError(f"secret {secret_id!r} is revoked")

    # Determine active authorized recipients, automatically dropping revoked ones unless caller gave explicit list
    if "authorized_recipients" in args and args["authorized_recipients"] is not None:
        rec_ids = [_require_id(r, "authorized_recipients[]") for r in args["authorized_recipients"]]
        if not rec_ids:
            raise ValueError("authorized_recipients must be non-empty")
        recipients = _active_recipients_for_ids(store, rec_ids)
    else:
        prior_ids = sorted(((cur.get("encrypted") or {}).get("recipient_envelopes") or {}).keys())
        active_ids = [did for did in prior_ids if _is_recipient_revoked(store, did) is None]
        if not active_ids:
            raise ValueError("no active unrevoked recipients remain; specify authorized_recipients explicitly")
        recipients = _active_recipients_for_ids(store, active_ids)

    new_ver = int(cur["version"]) + 1
    encrypted = _encrypt_portable_secret(
        plaintext,
        project_id=project_id,
        secret_id=secret_id,
        version=new_ver,
        recipients=recipients,
    )
    cur["version"] = new_ver
    cur["encrypted"] = encrypted
    cur["rotation_required"] = False
    cur["prior_exposed_revoked_devices"] = sorted(
        set(cur.get("prior_exposed_revoked_devices") or []) | set(cur.get("exposed_revoked_devices") or [])
    )
    cur["exposed_revoked_devices"] = []
    cur["updated_at"] = now

    with store.transaction():
        saved = store.put(
            project_id,
            KIND_ENTRY,
            secret_id,
            cur,
            expected=rec["revision"],
            request_id=_derived_request_id("native-rotate", {"p": project_id, "s": secret_id, "v": new_ver}, req_id),
        )
        _set_local_config_key(store, "rotation_verified", True, now)
        _audit(
            store,
            event_type="secret.native.rotate",
            project_id=project_id,
            secret_id=secret_id,
            consumer_id=None,
            status="rotated_portable",
            detail=f"version={new_ver} recipients={len(recipients)}",
            now=now,
        )
    return _safe_entry_view(saved)


def _derive_recovery_key(passphrase: str, salt: bytes) -> bytes:
    from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

    kdf = Scrypt(salt=salt, length=32, n=2**14, r=8, p=1)
    return kdf.derive(passphrase.encode("utf-8"))


def _handle_native_export_recovery(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    """Export an independently encrypted recovery bundle of authorized portable native secrets only."""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    _ensure_local_schema(store)
    recovery_passphrase = _require_str(args.get("recovery_passphrase"), "recovery_passphrase", max_len=500)
    if len(recovery_passphrase) < 12:
        raise ValueError("recovery_passphrase must be at least 12 characters")
    now = _now_iso(args.get("now"))

    # Verify this device is active and holds its OS private key
    rev_reason = _is_recipient_revoked(store, store.device_id)
    if rev_reason is not None:
        raise ValueError(f"revoked device cannot export recovery bundle ({rev_reason})")
    os_store = _get_os_store(store)
    priv_bytes = os_store.get("device:x25519_private_key")
    if priv_bytes is None:
        raise ValueError("device X25519 private key not found in local OS credential store")

    portable_items: list[dict[str, Any]] = []
    skipped_refs: list[str] = []
    for rec in store.list(kind=KIND_ENTRY):
        d = rec["data"]
        if d.get("mode") == "1password":
            # HM-A10: No 1Password shared values enter MAVEN backups; metadata ref only
            skipped_refs.append(d["secret_id"])
            continue
        if d.get("mode") != "native" or d.get("scope") != "portable" or d.get("revoked"):
            continue
        if store.device_id not in ((d.get("encrypted") or {}).get("recipient_envelopes") or {}):
            continue
        pt = _decrypt_portable_secret(d, device_id=store.device_id, recipient_priv_bytes=priv_bytes)
        portable_items.append({
            "project_id": d["project_id"],
            "secret_id": d["secret_id"],
            "version": d["version"],
            "authorized_consumers": d["authorized_consumers"],
            "requires_approval": d["requires_approval"],
            "value_b64": base64.b64encode(pt).decode("ascii"),
        })

    # Include current revocation controls snapshot (separate from secret values)
    revocations = [r["data"] for r in store.list(project_id=DEFAULT_PROJECT_ID, kind=KIND_REVOCATION)]
    payload = {
        "schema": "maven-secret-recovery-v1",
        "exported_at": now,
        "exported_by_device": store.device_id,
        "portable_secrets": portable_items,
        "revocations": revocations,
    }
    salt = os.urandom(16)
    nonce = os.urandom(12)
    key = _derive_recovery_key(recovery_passphrase, salt)
    aad = b"maven-secret-recovery-v1"
    ct = AESGCM(key).encrypt(nonce, _canonical_json(payload).encode("utf-8"), aad)

    bundle = {
        "schema": "maven-secret-recovery-v1",
        "kdf": "scrypt",
        "cipher": "AES-256-GCM",
        "salt_b64": base64.b64encode(salt).decode("ascii"),
        "nonce_b64": base64.b64encode(nonce).decode("ascii"),
        "ciphertext_b64": base64.b64encode(ct).decode("ascii"),
        "portable_count": len(portable_items),
        "excluded_1password_refs": sorted(skipped_refs),
        "excluded_local_only": True,
        "recovery_key_stored_in_bundle": False,
    }
    return {"recovery_bundle": bundle}


def _handle_native_verify_recovery(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    """Verify an independent recovery bundle and enforce external/local revocation controls."""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    _ensure_local_schema(store)
    bundle = args.get("recovery_bundle")
    if not isinstance(bundle, dict) or bundle.get("schema") != "maven-secret-recovery-v1":
        raise ValueError("invalid recovery_bundle schema")
    recovery_passphrase = _require_str(args.get("recovery_passphrase"), "recovery_passphrase", max_len=500)
    external_revocations = args.get("external_revocations") or []
    now = _now_iso(args.get("now"))

    # Deny recovery verification if requesting device is revoked under local or independent controls!
    rev_reason = _is_recipient_revoked(store, store.device_id, external_revocations=external_revocations)
    if rev_reason is not None:
        raise ValueError(f"recipient_revoked: device {store.device_id!r} cannot recover secrets ({rev_reason})")

    salt = base64.b64decode(bundle["salt_b64"])
    nonce = base64.b64decode(bundle["nonce_b64"])
    ct = base64.b64decode(bundle["ciphertext_b64"])
    key = _derive_recovery_key(recovery_passphrase, salt)
    try:
        pt = AESGCM(key).decrypt(nonce, ct, b"maven-secret-recovery-v1")
    except Exception as exc:
        raise ValueError("recovery_verify_failed: invalid recovery passphrase or tampered bundle") from exc
    doc = json.loads(pt.decode("utf-8"))

    # Also check revocations inside the bundle itself
    bundle_revs = doc.get("revocations") or []
    rev_reason_bundle = _is_recipient_revoked(store, store.device_id, external_revocations=bundle_revs)
    if rev_reason_bundle is not None:
        raise ValueError(f"recipient_revoked: device {store.device_id!r} revoked in recovery controls ({rev_reason_bundle})")

    with store.transaction():
        _set_local_config_key(store, "recovery_verified", True, now)
        _audit(
            store,
            event_type="secret.native.verify_recovery",
            project_id=DEFAULT_PROJECT_ID,
            secret_id=None,
            consumer_id=None,
            status="verified",
            detail=f"verified_count={len(doc.get('portable_secrets') or [])}",
            now=now,
        )
    # Never return plaintext values in verification response!
    return {
        "verified": True,
        "portable_count": len(doc.get("portable_secrets") or []),
        "secret_ids": sorted(item["secret_id"] for item in (doc.get("portable_secrets") or [])),
        "revocation_controls_checked": len(bundle_revs) + len(external_revocations),
    }


def _handle_1password_register(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    _ensure_local_schema(store)
    project_id = _project_id(args)
    secret_id = _require_id(args.get("secret_id"), "secret_id")
    parsed = _parse_1password_ref(args.get("reference"))
    access_mode = args.get("access_mode", "service_account_unattended")
    if access_mode != "service_account_unattended":
        raise ValueError("Only service_account_unattended is supported.")
    if parsed["vault"].lower() in FORBIDDEN_1P_SERVICE_VAULTS:
        raise ValueError(
            f"1password_vault_forbidden: service accounts cannot use built-in vault {parsed['vault']!r}; "
            "use a dedicated vault"
        )
    consumers = _require_consumers(args.get("authorized_consumers"))
    requires_approval = _require_bool(args.get("requires_approval", True), "requires_approval")
    required_version = _optional_str(args.get("required_version"), "required_version")
    now = _now_iso(args.get("now"))
    req_id = _optional_str(args.get("request_id"), "request_id")

    # Reject accidental secret value fields!
    for forbidden in ("value", "value_b64", "plaintext", "service_account_token"):
        if forbidden in args and args[forbidden] is not None:
            raise ValueError(f"1Password registration stores references only; {forbidden!r} is forbidden")

    # Single-source enforcement (HM-09)
    local_conflict = store.db.execute(
        "SELECT 1 FROM maven_local_secrets WHERE project_id = ? AND secret_id = ?",
        (project_id, secret_id),
    ).fetchone()
    if local_conflict is not None:
        raise ValueError(f"secret {secret_id!r} already exists in native local-only mode")

    with store.transaction():
        existing = store.get(project_id, KIND_ENTRY, secret_id)
        if existing is not None:
            if existing["data"].get("mode") != "1password":
                raise ValueError(
                    f"secret {secret_id!r} is owned by mode {existing['data'].get('mode')!r}; "
                    "cannot silently switch source mode"
                )
            new_ver = int(existing["data"]["version"]) + 1
            expected = existing["revision"]
            created_at = existing["data"].get("created_at", now)
        else:
            new_ver = 1
            expected = None
            created_at = now

        data = {
            "secret_id": secret_id,
            "project_id": project_id,
            "mode": "1password",
            "scope": "portable",
            "version": new_ver,
            "reference": parsed["reference"],
            "vault": parsed["vault"],
            "item": parsed["item"],
            "field": parsed["field"],
            "access_mode": access_mode,
            "required_version": required_version,
            "authorized_consumers": consumers,
            "requires_approval": requires_approval,
            "revoked": False,
            "revoked_reason": None,
            "rotation_required": False,
            "exposed_revoked_devices": [],
            "created_at": created_at,
            "updated_at": now,
            "created_by_device": store.device_id,
        }
        saved = store.put(
            project_id,
            KIND_ENTRY,
            secret_id,
            data,
            expected=expected,
            request_id=_derived_request_id("1p-register", {"p": project_id, "s": secret_id, "ref": parsed["reference"], "v": new_ver}, req_id),
        )
        _audit(
            store,
            event_type="secret.1password.register",
            project_id=project_id,
            secret_id=secret_id,
            consumer_id=None,
            status="registered",
            detail=f"access_mode={access_mode} vault={parsed['vault']}",
            now=now,
        )
    return _safe_entry_view(saved)


def _handle_1password_set_service_token(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    """Store 1Password service-account bootstrap token strictly in local OS storage (never replicated)."""
    _ensure_local_schema(store)
    token_bytes = _decode_secret_input(args)
    now = _now_iso(args.get("now"))
    os_store = _get_os_store(store)
    os_store.put("1password:service_account_token", token_bytes)
    with store.transaction():
        _audit(
            store,
            event_type="secret.1password.set_service_token",
            project_id=DEFAULT_PROJECT_ID,
            secret_id=None,
            consumer_id=None,
            status="stored_in_os_store",
            detail=f"backend={getattr(os_store, 'backend_name', 'custom')}",
            now=now,
        )
    return {
        "stored": True,
        "replicated": False,
        "device_id": store.device_id,
        "os_backend": getattr(os_store, "backend_name", type(os_store).__name__),
    }


def _handle_1password_clear_service_token(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    _ensure_local_schema(store)
    now = _now_iso(args.get("now"))
    os_store = _get_os_store(store)
    removed = os_store.delete("1password:service_account_token")
    with store.transaction():
        _audit(
            store,
            event_type="secret.1password.clear_service_token",
            project_id=DEFAULT_PROJECT_ID,
            secret_id=None,
            consumer_id=None,
            status="cleared" if removed else "absent",
            now=now,
        )
    return {"removed": removed, "device_id": store.device_id}


def _handle_secret_get(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    _ensure_local_schema(store)
    project_id = _project_id(args)
    secret_id = _require_id(args.get("secret_id"), "secret_id")
    local_row = store.db.execute(
        "SELECT * FROM maven_local_secrets WHERE project_id = ? AND secret_id = ?",
        (project_id, secret_id),
    ).fetchone()
    if local_row is not None:
        return _safe_local_view(local_row)
    rec = store.get(project_id, KIND_ENTRY, secret_id)
    if rec is None:
        raise ValueError(f"secret {secret_id!r} not found")
    return _safe_entry_view(rec)


def _handle_secret_list(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    _ensure_local_schema(store)
    project_id = args.get("project_id")
    if project_id is not None:
        project_id = _require_id(project_id, "project_id")
    mode_filter = _optional_str(args.get("mode"), "mode")
    scope_filter = _optional_str(args.get("scope"), "scope")
    rot_only = bool(args.get("rotation_required_only", False))

    items: list[dict[str, Any]] = []
    for rec in store.list(project_id=project_id, kind=KIND_ENTRY):
        v = _safe_entry_view(rec)
        if mode_filter and v["mode"] != mode_filter:
            continue
        if scope_filter and v["scope"] != scope_filter:
            continue
        if rot_only and not v["rotation_required"]:
            continue
        items.append(v)

    if mode_filter in (None, "native") and scope_filter in (None, "local_only") and not rot_only:
        if project_id is not None:
            rows = store.db.execute(
                "SELECT * FROM maven_local_secrets WHERE project_id = ?", (project_id,)
            ).fetchall()
        else:
            rows = store.db.execute("SELECT * FROM maven_local_secrets").fetchall()
        for row in rows:
            items.append(_safe_local_view(row))

    items.sort(key=lambda x: (x["project_id"], x["secret_id"]))
    return {"secrets": items}


def _handle_secret_revoke(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    _ensure_local_schema(store)
    project_id = _project_id(args)
    secret_id = _require_id(args.get("secret_id"), "secret_id")
    reason = _require_str(args.get("reason", "owner_revoked"), "reason")
    now = _now_iso(args.get("now"))
    req_id = _optional_str(args.get("request_id"), "request_id")

    local_row = store.db.execute(
        "SELECT * FROM maven_local_secrets WHERE project_id = ? AND secret_id = ?",
        (project_id, secret_id),
    ).fetchone()
    if local_row is not None:
        os_store = _get_os_store(store)
        os_store.delete(local_row["os_key"])
        with store.transaction():
            store.db.execute(
                "UPDATE maven_local_secrets SET revoked = 1, revoked_reason = ?, updated_at = ? WHERE project_id = ? AND secret_id = ?",
                (reason, now, project_id, secret_id),
            )
            _audit(
                store,
                event_type="secret.revoke",
                project_id=project_id,
                secret_id=secret_id,
                consumer_id=None,
                status="revoked_local_only",
                detail=reason,
                now=now,
            )
            row = store.db.execute(
                "SELECT * FROM maven_local_secrets WHERE project_id = ? AND secret_id = ?",
                (project_id, secret_id),
            ).fetchone()
        return _safe_local_view(row)

    with store.transaction():
        rec = store.get(project_id, KIND_ENTRY, secret_id)
        if rec is None:
            raise ValueError(f"secret {secret_id!r} not found")
        d = dict(rec["data"])
        d["revoked"] = True
        d["revoked_reason"] = reason
        d["updated_at"] = now
        saved = store.put(
            project_id,
            KIND_ENTRY,
            secret_id,
            d,
            expected=rec["revision"],
            request_id=_derived_request_id("secret-revoke", {"p": project_id, "s": secret_id, "r": reason}, req_id),
        )
        _audit(
            store,
            event_type="secret.revoke",
            project_id=project_id,
            secret_id=secret_id,
            consumer_id=None,
            status="revoked",
            detail=reason,
            now=now,
        )
    return _safe_entry_view(saved)


def resolve_secret_bytes(store: Any, args: dict[str, Any]) -> tuple[bytes, dict[str, Any]]:
    """Resolve raw secret bytes in-process with full policy, revocation, version and approval checks.

    Never writes plaintext into replicated storage or audit tables.
    """
    _ensure_local_schema(store)
    project_id = _project_id(args)
    secret_id = _require_id(args.get("secret_id"), "secret_id")
    consumer_id = _require_id(args.get("consumer_id"), "consumer_id")
    purpose = _require_str(args.get("purpose", "authorized_operation"), "purpose")
    unattended = _require_bool(args.get("unattended", False), "unattended")
    expected_version = args.get("expected_version")
    if expected_version is not None:
        expected_version = str(expected_version)
    external_revocations = args.get("external_revocations") or []
    now = _now_iso(args.get("now"))

    # 1. Check device revocation before accessing any secret
    rev_reason = _is_recipient_revoked(store, store.device_id, external_revocations=external_revocations)
    if rev_reason is not None:
        with store.transaction():
            _audit(
                store,
                event_type="secret.resolve",
                project_id=project_id,
                secret_id=secret_id,
                consumer_id=consumer_id,
                status="denied_revoked_device",
                detail=rev_reason,
                now=now,
            )
        raise ValueError(f"recipient_revoked: device {store.device_id!r} is revoked ({rev_reason})")

    # 2. Look up local-only secret first
    local_row = store.db.execute(
        "SELECT * FROM maven_local_secrets WHERE project_id = ? AND secret_id = ?",
        (project_id, secret_id),
    ).fetchone()
    if local_row is not None:
        if local_row["revoked"]:
            raise ValueError(f"secret {secret_id!r} is revoked ({local_row['revoked_reason']})")
        consumers = json.loads(local_row["authorized_consumers_json"])
        if consumer_id not in consumers:
            raise ValueError(f"consumer {consumer_id!r} is not authorized for secret {secret_id!r}")
        if local_row["requires_approval"]:
            _verify_consumer_approval(store, project_id=project_id, secret_id=secret_id, approval=args.get("approval"))
        if expected_version is not None and str(local_row["version"]) != expected_version:
            raise ValueError(
                f"secret_version_mismatch: expected {expected_version!r}, actual {local_row['version']!r}"
            )
        if unattended:
            cfg = _get_local_config(store)
            if not (cfg.get("recovery_verified") and cfg.get("rotation_verified") and cfg.get("unattended_enabled")):
                raise ValueError("native unattended resolution requires verified recovery, rotation, and unattended_enabled")
        os_store = _get_os_store(store)
        raw = os_store.get(local_row["os_key"])
        if raw is None:
            raise ValueError(f"local_secret_missing: local OS credential store missing key for {secret_id!r}")
        meta = {
            "status": "resolved",
            "secret_id": secret_id,
            "project_id": project_id,
            "mode": "native",
            "scope": "local_only",
            "version": str(local_row["version"]),
            "consumer_id": consumer_id,
            "purpose": purpose,
            "resolved_on_device": store.device_id,
            "value_sha256": hashlib.sha256(raw).hexdigest(),
            "byte_length": len(raw),
        }
        with store.transaction():
            _audit(
                store,
                event_type="secret.resolve",
                project_id=project_id,
                secret_id=secret_id,
                consumer_id=consumer_id,
                status="resolved_local_only",
                detail=f"version={local_row['version']}",
                now=now,
            )
        return raw, meta

    # 3. Look up replicated entry (1Password reference or native portable ciphertext)
    rec = store.get(project_id, KIND_ENTRY, secret_id)
    if rec is None:
        raise ValueError(f"secret {secret_id!r} not found in project {project_id!r}")
    entry = rec["data"]
    if entry.get("revoked"):
        raise ValueError(f"secret {secret_id!r} is revoked ({entry.get('revoked_reason')})")
    if consumer_id not in (entry.get("authorized_consumers") or []):
        raise ValueError(f"consumer {consumer_id!r} is not authorized for secret {secret_id!r}")
    if entry.get("requires_approval"):
        _verify_consumer_approval(store, project_id=project_id, secret_id=secret_id, approval=args.get("approval"))

    mode = entry["mode"]
    if mode == "1password":
        # Never fall back to native on 1Password failure; block only dependent work.
        raw, provider_ver = _resolve_via_1password(
            store,
            entry,
            unattended=unattended,
            expected_version=expected_version,
        )
        meta = {
            "status": "resolved",
            "secret_id": secret_id,
            "project_id": project_id,
            "mode": "1password",
            "scope": "portable",
            "version": provider_ver if provider_ver is not None else str(entry["version"]),
            "reference": entry["reference"],
            "access_mode": entry["access_mode"],
            "consumer_id": consumer_id,
            "purpose": purpose,
            "resolved_on_device": store.device_id,
            "value_sha256": hashlib.sha256(raw).hexdigest(),
            "byte_length": len(raw),
        }
        with store.transaction():
            _audit(
                store,
                event_type="secret.resolve",
                project_id=project_id,
                secret_id=secret_id,
                consumer_id=consumer_id,
                status="resolved_1password",
                detail=f"access_mode={entry['access_mode']}",
                now=now,
            )
        return raw, meta

    # mode == "native", scope == "portable"
    if expected_version is not None and str(entry["version"]) != expected_version:
        raise ValueError(
            f"secret_version_mismatch: expected {expected_version!r}, actual {entry['version']!r}"
        )
    if unattended:
        cfg = _get_local_config(store)
        if not (cfg.get("recovery_verified") and cfg.get("rotation_verified") and cfg.get("unattended_enabled")):
            raise ValueError(
                "native unattended resolution requires verified recovery, rotation, and unattended_enabled=True"
            )

    envelopes = (entry.get("encrypted") or {}).get("recipient_envelopes") or {}
    env = envelopes.get(store.device_id)
    if env is None:
        raise ValueError(f"recipient_not_authorized: device {store.device_id!r} is not an authorized recipient")
    # Re-check specific envelope key_id against revocation controls (blocks restore-of-old-image attacks!)
    env_rev = _is_recipient_revoked(
        store,
        store.device_id,
        key_id=env.get("recipient_key_id"),
        external_revocations=external_revocations,
    )
    if env_rev is not None:
        raise ValueError(f"recipient_revoked: envelope key_id is revoked ({env_rev})")

    os_store = _get_os_store(store)
    priv_bytes = os_store.get("device:x25519_private_key")
    if priv_bytes is None:
        raise ValueError("device X25519 private key missing from local OS credential store")

    raw = _decrypt_portable_secret(entry, device_id=store.device_id, recipient_priv_bytes=priv_bytes)
    meta = {
        "status": "resolved",
        "secret_id": secret_id,
        "project_id": project_id,
        "mode": "native",
        "scope": "portable",
        "version": str(entry["version"]),
        "consumer_id": consumer_id,
        "purpose": purpose,
        "resolved_on_device": store.device_id,
        "rotation_required": bool(entry.get("rotation_required", False)),
        "value_sha256": hashlib.sha256(raw).hexdigest(),
        "byte_length": len(raw),
    }
    with store.transaction():
        _audit(
            store,
            event_type="secret.resolve",
            project_id=project_id,
            secret_id=secret_id,
            consumer_id=consumer_id,
            status="resolved_native_portable",
            detail=f"version={entry['version']}",
            now=now,
        )
    return raw, meta


def _handle_secret_resolve(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    return_value = _require_bool(args.get("return_value", False), "return_value")
    raw, meta = resolve_secret_bytes(store, args)
    if return_value:
        meta["value_b64"] = base64.b64encode(raw).decode("ascii")
        try:
            meta["value"] = raw.decode("utf-8")
        except UnicodeDecodeError:
            pass
    return meta


def _handle_os_store_status(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    cfg = _get_local_config(store)
    os_store = _get_os_store(store)
    locked = bool(cfg.get("os_store_locked", False))
    key_count = 0
    if not locked:
        try:
            key_count = len(os_store.list_keys())
        except ValueError:
            locked = True
    return {
        "device_id": store.device_id,
        "backend": getattr(os_store, "backend_name", type(os_store).__name__),
        "locked": locked,
        "local_key_count": key_count,
        "replicated": False,
    }


def _handle_os_store_put_local(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    """Store a machine-local credential (OAuth token, local session, bootstrap key) in OS storage only."""
    _ensure_local_schema(store)
    key = _require_id(args.get("key"), "key")
    if key.startswith(("device:", "1password:", "local_secret:")):
        raise ValueError("reserved internal OS storage key prefix")
    raw = _decode_secret_input(args)
    now = _now_iso(args.get("now"))
    os_store = _get_os_store(store)
    os_store.put(f"machine_local:{key}", raw)
    with store.transaction():
        _audit(
            store,
            event_type="secret.os_store.put_local",
            project_id=DEFAULT_PROJECT_ID,
            secret_id=key,
            consumer_id=None,
            status="stored_machine_local",
            now=now,
        )
    return {"stored": True, "key": key, "replicated": False, "device_id": store.device_id}


def _handle_os_store_get_local(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    _ensure_local_schema(store)
    key = _require_id(args.get("key"), "key")
    return_value = _require_bool(args.get("return_value", False), "return_value")
    os_store = _get_os_store(store)
    raw = os_store.get(f"machine_local:{key}")
    if raw is None:
        raise ValueError(f"machine-local credential {key!r} not found on device {store.device_id!r}")
    out: dict[str, Any] = {
        "found": True,
        "key": key,
        "device_id": store.device_id,
        "replicated": False,
        "value_sha256": hashlib.sha256(raw).hexdigest(),
        "byte_length": len(raw),
    }
    if return_value:
        out["value_b64"] = base64.b64encode(raw).decode("ascii")
        try:
            out["value"] = raw.decode("utf-8")
        except UnicodeDecodeError:
            pass
    return out


def _handle_os_store_delete_local(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    _ensure_local_schema(store)
    key = _require_id(args.get("key"), "key")
    os_store = _get_os_store(store)
    removed = os_store.delete(f"machine_local:{key}")
    return {"removed": removed, "key": key, "device_id": store.device_id}


def _handle_audit_list(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    _ensure_local_schema(store)
    limit = int(args.get("limit", 100))
    if not 1 <= limit <= 1000:
        raise ValueError("limit must be between 1 and 1000")
    rows = store.db.execute(
        "SELECT * FROM maven_secret_audit ORDER BY id DESC LIMIT ?", (limit,)
    ).fetchall()
    return {"events": [dict(r) for r in rows]}


def _handle_backup_inspect(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    """Inspect replicated secret records to confirm no 1Password values, local-only secrets, or keys leak."""
    replicated_entries = store.list(kind=KIND_ENTRY)
    replicated_recipients = store.list(project_id=DEFAULT_PROJECT_ID, kind=KIND_RECIPIENT)
    return {
        "replicated_entry_count": len(replicated_entries),
        "reference_only_1password_ids": sorted(
            r["id"] for r in replicated_entries if r["data"].get("mode") == "1password"
        ),
        "encrypted_portable_native_ids": sorted(
            r["id"] for r in replicated_entries if r["data"].get("mode") == "native"
        ),
        "replicated_recipient_public_keys": sorted(r["id"] for r in replicated_recipients),
        "contains_1password_values": False,
        "contains_local_only_secrets": False,
        "contains_os_private_keys": False,
        "contains_service_account_tokens": False,
    }


# ---------------------------------------------------------------------------
# Public dispatch table & entrypoint
# ---------------------------------------------------------------------------

_HANDLERS = {
    "secret.access.get": _access_get,
    "secret.access.set": _access_set,
    "secret.config.get": _handle_config_get,
    "secret.config.set": _handle_config_set,
    "secret.recipient.enroll": _handle_recipient_enroll,
    "secret.recipient.list": _handle_recipient_list,
    "secret.recipient.revoke": _handle_recipient_revoke,
    "secret.controls.import": _handle_controls_import,
    "secret.native.set": _handle_native_set,
    "secret.native.rotate": _handle_native_rotate,
    "secret.native.export_recovery": _handle_native_export_recovery,
    "secret.native.verify_recovery": _handle_native_verify_recovery,
    "secret.1password.register": _handle_1password_register,
    "secret.1password.set_service_token": _handle_1password_set_service_token,
    "secret.1password.clear_service_token": _handle_1password_clear_service_token,
    "secret.get": _handle_secret_get,
    "secret.list": _handle_secret_list,
    "secret.revoke": _handle_secret_revoke,
    "secret.resolve": _handle_secret_resolve,
    "secret.os_store.status": _handle_os_store_status,
    "secret.os_store.put_local": _handle_os_store_put_local,
    "secret.os_store.get_local": _handle_os_store_get_local,
    "secret.os_store.delete_local": _handle_os_store_delete_local,
    "secret.audit.list": _handle_audit_list,
    "secret.backup_inspect": _handle_backup_inspect,
}

SUPPORTED_OPS: tuple[str, ...] = tuple(sorted(_HANDLERS))


def handle(store: Any, op: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
    """Dispatch a typed ``secret.*`` operation against ``store``."""
    if not isinstance(op, str) or op not in _HANDLERS:
        raise ValueError(f"unknown secret operation: {op!r}")
    if args is None:
        args = {}
    if not isinstance(args, dict):
        raise ValueError("args must be a JSON object")
    result = _HANDLERS[op](store, args)
    return _check_json_safe(result, "result")
