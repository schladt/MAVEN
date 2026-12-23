"""Real, enforceable, reversible writer freeze for MAVEN migration cutover.

Narrow OS and endpoint mechanisms for:
- Legacy local SQLite databases (WAL checkpoint, dedicated cross-process
  ``BEGIN IMMEDIATE`` lock holder, read-only permissions, macOS ``UF_IMMUTABLE``,
  isolated write-rejection probe, controlled read-only export preservation).
- Local services, schedules, and restart paths on macOS (``launchd``) and Linux
  (``systemd``), plus portable ``supervised_process`` (exact verified PID +
  exclusive ``fcntl.flock`` lock holder + launcher execute fence) and
  ``cron_file`` targets.
- Cloud HTTP control endpoints (optimistic concurrency / ETag, read-only freeze,
  live write-rejection probe, reversible thaw).

Safety invariants:
- Exact owner-approved scope bound by canonical SHA-256 ``scope_digest`` and
  exact target-ID set; never trusts caller status booleans or marker files.
- Verified read-only preflight before any mutation; unsupported target kinds or
  unavailable platform mechanisms are explicitly held (``held_unsupported``).
- Rejects symlinks across state directories, target paths, and sidecars.
- Narrow verified process identity checks (PID + UID + start time + cmdline);
  never performs broad kills.
- Durable digest-bound receipts for preflight, freeze, live verify, and thaw,
  including partial thaw failure tracking and idempotent retry of remaining
  fenced targets.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
import ctypes
from datetime import datetime, timedelta, timezone
import errno
import fcntl
import hashlib
import hmac
import http.client
import json
import os
from pathlib import Path
import plistlib
import re
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import time
from typing import Any, Callable, Protocol
from urllib.parse import urljoin, urlparse
from uuid import uuid4

SCHEMA_VERSION = 1

SUPPORTED_TARGET_KINDS = frozenset({
    "sqlite_db",
    "launchd_service",
    "systemd_service",
    "supervised_process",
    "cron_file",
    "cloud_endpoint",
})

# Freeze services/restarts before cloud endpoints, and local SQLite last so
# active local writers drain cleanly first. Thaw runs in exact reverse order.
FREEZE_ORDER: tuple[str, ...] = (
    "launchd_service",
    "systemd_service",
    "cron_file",
    "supervised_process",
    "cloud_endpoint",
    "sqlite_db",
)
THAW_ORDER: tuple[str, ...] = tuple(reversed(FREEZE_ORDER))

# Caller-supplied status/bypass booleans are explicitly rejected rather than trusted.
FORBIDDEN_CALLER_BOOLEANS = frozenset({
    "fenced",
    "stopped",
    "frozen",
    "verified",
    "local_write_block",
    "binary_fenced",
    "approved",
    "owner_approved",
    "owner_confirmed",
    "skip_preflight",
    "skip_verify",
    "trust_marker",
    "force_pass",
    "synthetic",
    "allow_live",
})

FORBIDDEN_SECRET_KEYS = frozenset({
    "password",
    "passwd",
    "secret",
    "private_key",
    "api_key",
    "access_token",
    "refresh_token",
    "session_cookie",
    "recovery_key",
    "backup_key",
    "control_key",
    "supplement_key",
    "oauth_token",
    "aws_secret_access_key",
    "service_account_token",
    "authorization",
    "bearer_token",
})

_PEM_RE = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")
FORBIDDEN_CREDENTIAL_PATH_MARKERS = ("/.ssh", "/.aws", "/.config/1password")

_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_LAUNCHD_DOMAIN_RE = re.compile(r"^(?:gui/\d+|user/\d+|system)$")
_LAUNCHD_LABEL_RE = re.compile(r"^[A-Za-z0-9._-]{1,200}$")
_SYSTEMD_UNIT_RE = re.compile(r"^[A-Za-z0-9@._:-]{1,200}\.(?:service|timer|socket|path)$")
_CRON_TAG_PREFIX = "# MAVEN-FENCE-FROZEN:"
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})
_CLOUD_REJECT_STATUSES = frozenset({403, 405, 409, 423, 503})
_DARWIN_SYSTEM_SYMLINKS = {
    "/var": ("private/var", "/private/var"),
    "/tmp": ("private/tmp", "/private/tmp"),
    "/etc": ("private/etc", "/private/etc"),
}

PROCESS_STOP_AUTHORITY_KINDS = frozenset({
    "launchd_service",
    "systemd_service",
    "supervised_process",
})
MIN_APPROVAL_KEY_BYTES = 32
MAX_ATTESTATION_TTL_SECONDS = 180
_MAX_ROLLBACK_LIMIT_SECONDS = 86400
_ATTESTATION_TYPE = "maven_host_readiness"
_ATTESTATION_SIG_ALG = "HMAC-SHA256"
_ATTESTATION_SIG_DOMAIN = "maven-host-readiness-v1"
_ATTESTATION_CLOCK_SKEW_SECONDS = 5


class FenceError(ValueError):
    """Base error for writer fence validation, enforcement, or reversal."""


class ScopeApprovalError(FenceError):
    """Raised when owner approval is missing, malformed, stale, or mismatched."""


class SymlinkError(FenceError):
    """Raised when a forbidden symlink is encountered in any inspected path."""


class PreflightError(FenceError):
    """Raised when a freeze lacks a valid matching passed preflight receipt."""


class HostAttestationError(FenceError):
    """Raised when host readiness attestation or off-device validation fails."""


@dataclass(frozen=True)
class CommandResult:
    returncode: int
    stdout: str
    stderr: str


class CommandRunner(Protocol):
    def which(self, binary: str) -> str | None: ...
    def run(self, argv: list[str], *, timeout: float = 15.0) -> CommandResult: ...


class SubprocessRunner:
    """Default narrow command runner (never uses shell=True)."""

    def which(self, binary: str) -> str | None:
        return shutil.which(binary)

    def run(self, argv: list[str], *, timeout: float = 15.0) -> CommandResult:
        if not argv or not all(isinstance(a, str) and a for a in argv):
            raise FenceError("command argv must be a non-empty list of strings")
        env = dict(os.environ)
        env["LC_ALL"] = "C"
        proc = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
            shell=False,
        )
        return CommandResult(proc.returncode, proc.stdout, proc.stderr)


@dataclass(frozen=True)
class HttpResponse:
    status: int
    headers: dict[str, str]
    body: bytes

    def json(self) -> dict[str, Any]:
        if not self.body:
            return {}
        parsed = json.loads(self.body.decode("utf-8"))
        if not isinstance(parsed, dict):
            raise FenceError("cloud endpoint response must be a JSON object")
        return parsed


class CloudHttpClient(Protocol):
    def request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        json_body: dict[str, Any] | None = None,
        timeout: float = 10.0,
    ) -> HttpResponse: ...


class StdlibCloudHttpClient:
    """Minimal stdlib HTTP/HTTPS client that never follows redirects."""

    def __init__(self, *, header_provider: Callable[[str], dict[str, str]] | None = None) -> None:
        self._header_provider = header_provider

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        json_body: dict[str, Any] | None = None,
        timeout: float = 10.0,
    ) -> HttpResponse:
        parsed = _validate_cloud_url(url)
        conn_cls = (
            http.client.HTTPSConnection
            if parsed.scheme == "https"
            else http.client.HTTPConnection
        )
        host = parsed.hostname
        if not host:
            raise FenceError(f"invalid cloud endpoint URL: {url!r}")
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"

        req_headers = {"Accept": "application/json", "User-Agent": "maven-fence/1"}
        if headers:
            req_headers.update(headers)
        body_bytes: bytes | None = None
        if json_body is not None:
            body_bytes = _canonical_bytes(json_body)
            req_headers["Content-Type"] = "application/json"
            req_headers["Content-Length"] = str(len(body_bytes))

        conn = conn_cls(host, port, timeout=timeout)
        try:
            conn.request(method.upper(), path, body=body_bytes, headers=req_headers)
            resp = conn.getresponse()
            raw = resp.read(2 * 1024 * 1024 + 1)
            if len(raw) > 2 * 1024 * 1024:
                raise FenceError("cloud endpoint response exceeded 2 MiB safety limit")
            if 300 <= resp.status < 400:
                raise FenceError(f"cloud endpoint returned redirect ({resp.status}); redirects are forbidden")
            hdrs = {k.lower(): v for k, v in resp.getheaders()}
            return HttpResponse(status=resp.status, headers=hdrs, body=raw)
        finally:
            conn.close()


# ---------------------------------------------------------------------------
# Basic deterministic helpers, validation, and safe file I/O
# ---------------------------------------------------------------------------


def _now_utc(now: datetime | None = None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)


def _now_iso(now: datetime | None = None) -> str:
    return _now_utc(now).isoformat()


def _parse_iso(value: Any, name: str) -> datetime:
    text = _require_nonempty_str(value, name)
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise FenceError(f"{name} must be a valid ISO-8601 timestamp: {value!r}") from exc
    if dt.tzinfo is None:
        raise FenceError(f"{name} must include a timezone offset: {value!r}")
    return dt.astimezone(timezone.utc)


def _canonical_bytes(obj: Any) -> bytes:
    return json.dumps(
        obj,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    ).encode("utf-8")


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise FenceError(f"expected regular file for digest: {path}")
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            h.update(chunk)
    finally:
        os.close(fd)
    return h.hexdigest()


def _require_nonempty_str(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise FenceError(f"{name} must be a non-empty string")
    return value


def _require_safe_id(value: Any, name: str) -> str:
    text = _require_nonempty_str(value, name)
    if not _SAFE_ID_RE.match(text):
        raise FenceError(f"{name} contains disallowed characters: {value!r}")
    return text


def _require_hex64(value: Any, name: str) -> str:
    if not isinstance(value, str) or not _HEX64_RE.match(value):
        raise FenceError(f"{name} must be a 64-character lowercase hex digest")
    return value


def _require_approval_key(approval_key: Any) -> bytes:
    if not isinstance(approval_key, bytes):
        raise ScopeApprovalError("approval_key must be bytes")
    if len(approval_key) < MIN_APPROVAL_KEY_BYTES:
        raise ScopeApprovalError(
            f"approval_key must be at least {MIN_APPROVAL_KEY_BYTES} bytes (got {len(approval_key)})"
        )
    return approval_key


def _normalize_rollback_limit(raw: Any, *, name: str = "scope.rollback_limit") -> dict[str, Any]:
    if type(raw) is int:
        if raw <= 0 or raw > _MAX_ROLLBACK_LIMIT_SECONDS:
            raise FenceError(
                f"{name} must be between 1 and {_MAX_ROLLBACK_LIMIT_SECONDS} seconds (got {raw!r})"
            )
        return {"max_rollback_seconds": raw}
    if not isinstance(raw, dict):
        raise FenceError(
            f"{name} must be a positive integer (seconds) or object with max_rollback_seconds"
        )
    allowed = {"max_rollback_seconds", "max_loss_seconds", "rollback_deadline"}
    extra = set(raw.keys()) - allowed
    if extra:
        raise FenceError(f"unexpected fields in {name}: {sorted(extra)}")
    max_rb = raw.get("max_rollback_seconds")
    if type(max_rb) is not int or max_rb <= 0 or max_rb > _MAX_ROLLBACK_LIMIT_SECONDS:
        raise FenceError(
            f"{name}.max_rollback_seconds must be an integer in 1..{_MAX_ROLLBACK_LIMIT_SECONDS}"
        )
    out: dict[str, Any] = {"max_rollback_seconds": max_rb}
    if "max_loss_seconds" in raw and raw["max_loss_seconds"] is not None:
        max_loss = raw["max_loss_seconds"]
        if type(max_loss) is not int or max_loss < 0 or max_loss > _MAX_ROLLBACK_LIMIT_SECONDS:
            raise FenceError(
                f"{name}.max_loss_seconds must be an integer in 0..{_MAX_ROLLBACK_LIMIT_SECONDS}"
            )
        out["max_loss_seconds"] = max_loss
    if "rollback_deadline" in raw and raw["rollback_deadline"] is not None:
        out["rollback_deadline"] = _parse_iso(raw["rollback_deadline"], f"{name}.rollback_deadline").isoformat()
    return out


def _require_dict(value: Any, name: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise FenceError(f"{name} must be a JSON object")
    return value


def _check_no_secrets_or_caller_booleans(value: Any, *, context: str = "scope") -> None:
    if isinstance(value, dict):
        for k, v in value.items():
            kl = str(k).lower()
            if kl in FORBIDDEN_SECRET_KEYS:
                raise FenceError(f"forbidden secret/credential field {k!r} in {context}")
            if kl in FORBIDDEN_CALLER_BOOLEANS:
                raise FenceError(
                    f"forbidden caller-claimed status/bypass field {k!r} in {context}; "
                    "fence verifies live state directly and never trusts caller booleans"
                )
            _check_no_secrets_or_caller_booleans(v, context=f"{context}.{k}")
    elif isinstance(value, list):
        for idx, item in enumerate(value):
            _check_no_secrets_or_caller_booleans(item, context=f"{context}[{idx}]")
    elif isinstance(value, str):
        if _PEM_RE.search(value):
            raise FenceError(f"private key material is forbidden in {context}")


def _check_credential_path_guard(raw_path: str, name: str) -> None:
    if "\x00" in raw_path:
        raise FenceError(f"{name} contains NUL byte")
    norm = raw_path.replace("\\", "/")
    for marker in FORBIDDEN_CREDENTIAL_PATH_MARKERS:
        if marker in norm:
            raise FenceError(f"{name} targets a forbidden credential path ({marker}): {raw_path!r}")


def _is_allowed_darwin_system_symlink(cur: Path) -> bool:
    if sys.platform != "darwin":
        return False
    allowed = _DARWIN_SYSTEM_SYMLINKS.get(str(cur))
    if not allowed:
        return False
    try:
        return os.readlink(cur) in allowed
    except OSError:
        return False


def _validate_path(
    raw_path: Any,
    *,
    name: str,
    must_exist: bool = True,
    expect_dir: bool = False,
    allow_missing_leaf: bool = False,
) -> Path:
    """Validate an absolute path, rejecting symlinks on leaf and intermediate components."""
    raw = _require_nonempty_str(raw_path, name)
    _check_credential_path_guard(raw, name)
    p = Path(raw)
    if not p.is_absolute():
        raise FenceError(f"{name} must be an absolute path: {raw!r}")

    # Check every component from root downward for symlinks.
    parts = p.parts
    cur = Path(parts[0])
    for idx, part in enumerate(parts[1:], start=1):
        if part in ("", ".", ".."):
            raise FenceError(f"{name} must be normalized without '.' or '..' components: {raw!r}")
        cur = cur / part
        is_leaf = idx == len(parts) - 1
        try:
            st = os.lstat(cur)
        except FileNotFoundError:
            if is_leaf and (allow_missing_leaf or not must_exist):
                continue
            raise FenceError(f"{name} does not exist: {cur}") from None
        if stat.S_ISLNK(st.st_mode):
            if not is_leaf and _is_allowed_darwin_system_symlink(cur):
                continue
            raise SymlinkError(f"{name} must not traverse or target a symlink: {cur}")
        if not is_leaf and not stat.S_ISDIR(st.st_mode):
            raise FenceError(f"{name} parent component is not a directory: {cur}")

    resolved = p.resolve(strict=False)
    _check_credential_path_guard(str(resolved), name)

    if os.path.lexists(resolved):
        st = os.lstat(resolved)
        if stat.S_ISLNK(st.st_mode):
            raise SymlinkError(f"{name} must not be a symlink: {resolved}")
        if expect_dir and not stat.S_ISDIR(st.st_mode):
            raise FenceError(f"{name} must be a directory: {resolved}")
        if not expect_dir and not stat.S_ISREG(st.st_mode):
            raise FenceError(f"{name} must be a regular file: {resolved}")
    elif must_exist and not allow_missing_leaf:
        raise FenceError(f"{name} does not exist: {resolved}")

    return resolved


def _validate_optional_sidecar(path: Path, name: str) -> Path | None:
    if not os.path.lexists(path):
        return None
    st = os.lstat(path)
    if stat.S_ISLNK(st.st_mode):
        raise SymlinkError(f"{name} sidecar must not be a symlink: {path}")
    if not stat.S_ISREG(st.st_mode):
        raise FenceError(f"{name} sidecar must be a regular file: {path}")
    return path


def _ensure_private_state_dir(state_dir: str | Path) -> Path:
    raw = str(state_dir)
    path = _validate_path(raw, name="state_dir", must_exist=False, expect_dir=True, allow_missing_leaf=True)
    if not os.path.lexists(path):
        # Ensure parent exists and is not a symlink (already checked by _validate_path).
        if not path.parent.exists():
            raise FenceError(f"state_dir parent does not exist: {path.parent}")
        os.mkdir(path, 0o700)
    st = os.lstat(path)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise SymlinkError(f"state_dir must be a non-symlink directory: {path}")
    if st.st_uid != os.geteuid():
        raise FenceError(f"state_dir must be owned by current user: {path}")
    if stat.S_IMODE(st.st_mode) & 0o077:
        raise FenceError(f"state_dir must be private (mode 0700): {path}")
    return path


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    written = 0
    while written < len(view):
        written += os.write(fd, view[written:])


def _fsync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    tmp = path.parent / f".{path.name}.{uuid4().hex}.tmp"
    encoded = (json.dumps(payload, sort_keys=True, indent=2, ensure_ascii=True, allow_nan=False) + "\n").encode("utf-8")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        try:
            _write_all(fd, encoded)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, path)
        _fsync_directory(path.parent)
    finally:
        if os.path.lexists(tmp):
            os.unlink(tmp)


def _read_json_nofollow(path: Path, *, name: str = "file") -> dict[str, Any]:
    validated = _validate_path(str(path), name=name, must_exist=True, expect_dir=False)
    fd = os.open(validated, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise FenceError(f"{name} must be a regular file: {validated}")
        chunks: list[bytes] = []
        total = 0
        while True:
            block = os.read(fd, 65536)
            if not block:
                break
            total += len(block)
            if total > 8 * 1024 * 1024:
                raise FenceError(f"{name} exceeds 8 MiB limit: {validated}")
            chunks.append(block)
    finally:
        os.close(fd)
    parsed = json.loads(b"".join(chunks).decode("utf-8"))
    if not isinstance(parsed, dict):
        raise FenceError(f"{name} must contain a JSON object: {validated}")
    return parsed


def _seal_receipt(receipt: dict[str, Any]) -> dict[str, Any]:
    body = {k: v for k, v in receipt.items() if k != "receipt_digest"}
    digest = _sha256_bytes(_canonical_bytes(body))
    return {**body, "receipt_digest": digest}


def _verify_receipt_digest(receipt: dict[str, Any], name: str = "receipt") -> dict[str, Any]:
    expected = receipt.get("receipt_digest")
    if not isinstance(expected, str) or len(expected) != 64:
        raise FenceError(f"{name} missing valid receipt_digest")
    body = {k: v for k, v in receipt.items() if k != "receipt_digest"}
    actual = _sha256_bytes(_canonical_bytes(body))
    if not hmac.compare_digest(expected, actual):
        raise FenceError(f"{name} integrity check failed: receipt_digest mismatch")
    return receipt


def _has_darwin_chflags() -> bool:
    return sys.platform == "darwin" and hasattr(os, "chflags") and hasattr(stat, "UF_IMMUTABLE")


def _get_file_flags(st: os.stat_result) -> int:
    return int(getattr(st, "st_flags", 0))


def _set_file_immutable(path: Path, orig_flags: int) -> bool:
    if not _has_darwin_chflags():
        return False
    os.chflags(path, orig_flags | stat.UF_IMMUTABLE)
    return True


def _restore_file_flags(path: Path, orig_flags: int) -> None:
    if _has_darwin_chflags():
        os.chflags(path, orig_flags)


def _validate_cloud_url(url: str) -> Any:
    text = _require_nonempty_str(url, "endpoint_url")
    parsed = urlparse(text)
    if parsed.scheme not in ("https", "http"):
        raise FenceError(f"unsupported cloud endpoint scheme: {parsed.scheme!r}")
    if parsed.username is not None or parsed.password is not None:
        raise FenceError("embedded credentials in endpoint_url are forbidden")
    host = (parsed.hostname or "").lower()
    if not host:
        raise FenceError(f"endpoint_url missing hostname: {url!r}")
    if parsed.scheme == "http" and host not in _LOOPBACK_HOSTS:
        raise FenceError(
            f"plaintext http:// cloud endpoints are permitted only on loopback ({sorted(_LOOPBACK_HOSTS)}), got {host!r}"
        )
    return parsed


# ---------------------------------------------------------------------------
# Scope normalization, digesting, and exact owner approval verification
# ---------------------------------------------------------------------------


def _scope_body(scope: dict[str, Any]) -> dict[str, Any]:
    _require_dict(scope, "scope")
    _check_no_secrets_or_caller_booleans(scope, context="scope")
    if scope.get("schema_version", SCHEMA_VERSION) != SCHEMA_VERSION:
        raise FenceError(f"unsupported scope schema_version: {scope.get('schema_version')!r}")
    scope_id = _require_safe_id(scope.get("scope_id"), "scope.scope_id")
    operator = _require_nonempty_str(scope.get("operator"), "scope.operator")
    targets = scope.get("targets")
    if not isinstance(targets, list) or not targets:
        raise FenceError("scope.targets must be a non-empty list")

    seen_ids: set[str] = set()
    normalized_targets: list[dict[str, Any]] = []
    for idx, t in enumerate(targets):
        _require_dict(t, f"scope.targets[{idx}]")
        tid = _require_safe_id(t.get("target_id"), f"scope.targets[{idx}].target_id")
        if tid in seen_ids:
            raise FenceError(f"duplicate target_id in scope: {tid!r}")
        seen_ids.add(tid)
        _require_nonempty_str(t.get("kind"), f"scope.targets[{idx}].kind")
        normalized_targets.append(json.loads(_canonical_bytes(t).decode("utf-8")))

    body: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "scope_id": scope_id,
        "operator": operator,
        "targets": sorted(normalized_targets, key=lambda x: x["target_id"]),
    }
    if "rollback_decision_maker" in scope and scope["rollback_decision_maker"] is not None:
        body["rollback_decision_maker"] = _require_nonempty_str(
            scope["rollback_decision_maker"], "scope.rollback_decision_maker"
        )
    if "rollback_limit" in scope and scope["rollback_limit"] is not None:
        body["rollback_limit"] = _normalize_rollback_limit(scope["rollback_limit"])
    if "change_window" in scope and scope["change_window"] is not None:
        cw = _require_dict(scope["change_window"], "scope.change_window")
        nb = _parse_iso(cw.get("not_before"), "scope.change_window.not_before")
        na = _parse_iso(cw.get("not_after"), "scope.change_window.not_after")
        if na <= nb:
            raise FenceError("scope.change_window.not_after must be after not_before")
        body["change_window"] = {"not_before": nb.isoformat(), "not_after": na.isoformat()}
    return body


def compute_scope_digest(scope: dict[str, Any]) -> str:
    """Compute canonical SHA-256 digest of the exact scope excluding owner_approval."""
    return _sha256_bytes(_canonical_bytes(_scope_body(scope)))


def build_approval(
    scope: dict[str, Any],
    *,
    approved_by: str,
    approved_at: str | None = None,
    approval_key: bytes | None = None,
) -> dict[str, Any]:
    """Construct an exact owner approval bound to scope_digest and target IDs."""
    body = _scope_body(scope)
    digest = _sha256_bytes(_canonical_bytes(body))
    who = _require_nonempty_str(approved_by, "approved_by")
    when = _parse_iso(approved_at, "approved_at").isoformat() if approved_at else _now_iso()
    target_ids = sorted(t["target_id"] for t in body["targets"])
    approval: dict[str, Any] = {
        "approved_by": who,
        "approved_at": when,
        "scope_id": body["scope_id"],
        "scope_digest": digest,
        "approved_target_ids": target_ids,
    }
    if approval_key is not None:
        if not isinstance(approval_key, (bytes, bytearray)) or not approval_key:
            raise ScopeApprovalError("approval_key must be non-empty bytes")
        mac = hmac.new(bytes(approval_key), _canonical_bytes(approval), hashlib.sha256).hexdigest()
        approval["approval_mac"] = mac
    return approval


def verify_owner_approval(
    scope: dict[str, Any],
    *,
    approval_key: bytes | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Verify exact owner approval binding; never accepts caller booleans."""
    body = _scope_body(scope)
    expected_digest = _sha256_bytes(_canonical_bytes(body))
    raw_approval = scope.get("owner_approval")
    if not isinstance(raw_approval, dict):
        raise ScopeApprovalError(
            "scope.owner_approval must be an exact approval object bound to scope_digest"
        )
    allowed_keys = {"approved_by", "approved_at", "scope_id", "scope_digest", "approved_target_ids", "approval_mac"}
    extra_keys = set(raw_approval.keys()) - allowed_keys
    if extra_keys:
        raise ScopeApprovalError(f"unexpected fields in owner_approval: {sorted(extra_keys)}")

    approved_by = _require_nonempty_str(raw_approval.get("approved_by"), "owner_approval.approved_by")
    approved_at = _parse_iso(raw_approval.get("approved_at"), "owner_approval.approved_at").isoformat()
    if raw_approval.get("scope_id") != body["scope_id"]:
        raise ScopeApprovalError("owner_approval.scope_id does not match scope.scope_id")

    claimed_digest = raw_approval.get("scope_digest")
    if not isinstance(claimed_digest, str) or not hmac.compare_digest(claimed_digest, expected_digest):
        raise ScopeApprovalError(
            "owner_approval.scope_digest does not match exact scope; re-approve the modified scope"
        )

    approved_ids = raw_approval.get("approved_target_ids")
    expected_ids = sorted(t["target_id"] for t in body["targets"])
    if (
        not isinstance(approved_ids, list)
        or len(approved_ids) != len(set(approved_ids))
        or sorted(approved_ids) != expected_ids
    ):
        raise ScopeApprovalError(
            "owner_approval.approved_target_ids must match the exact target set in scope"
        )

    has_mac = "approval_mac" in raw_approval
    if approval_key is not None or has_mac:
        if not approval_key:
            raise ScopeApprovalError("approval_mac is present but no approval_key was provided to verify it")
        claimed_mac = raw_approval.get("approval_mac")
        if not isinstance(claimed_mac, str):
            raise ScopeApprovalError("owner_approval.approval_mac is required when approval_key is enforced")
        mac_body = {k: v for k, v in raw_approval.items() if k != "approval_mac"}
        expected_mac = hmac.new(bytes(approval_key), _canonical_bytes(mac_body), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(claimed_mac, expected_mac):
            raise ScopeApprovalError("owner_approval.approval_mac verification failed")

    if "change_window" in body:
        current = _now_utc(now)
        nb = _parse_iso(body["change_window"]["not_before"], "change_window.not_before")
        na = _parse_iso(body["change_window"]["not_after"], "change_window.not_after")
        if current < nb or current > na:
            raise ScopeApprovalError(
                f"current time {current.isoformat()} is outside approved change_window [{nb.isoformat()}, {na.isoformat()}]"
            )

    return {
        "scope_id": body["scope_id"],
        "scope_digest": expected_digest,
        "approved_by": approved_by,
        "approved_at": approved_at,
        "approved_target_ids": expected_ids,
    }


# ---------------------------------------------------------------------------
# Narrow OS inspection, process verification, and isolated subprocess probes
# ---------------------------------------------------------------------------


def _child_env() -> dict[str, str]:
    env = dict(os.environ)
    env["LC_ALL"] = "C"
    # Ensure tools.maven.fence is importable in helper subprocesses.
    repo_root = str(Path(__file__).resolve().parents[2])
    existing = env.get("PYTHONPATH", "")
    parts = [p for p in existing.split(os.pathsep) if p]
    if repo_root not in parts:
        parts.insert(0, repo_root)
    env["PYTHONPATH"] = os.pathsep.join(parts)
    return env


# Tracks detached lock-holder Popen objects spawned by this Python process so
# _stop_lock_holder can cleanly reap them without zombies or ResourceWarnings.
_SPAWNED_HOLDERS: dict[int, subprocess.Popen[str]] = {}


def _inspect_process(pid: int) -> dict[str, Any] | None:
    if type(pid) is not int or pid <= 1:
        return None
    env = dict(os.environ)
    env["LC_ALL"] = "C"
    proc = subprocess.run(
        ["ps", "-ww", "-o", "pid=,uid=,state=,lstart=,args=", "-p", str(pid)],
        capture_output=True,
        text=True,
        timeout=5.0,
        env=env,
        shell=False,
    )
    if proc.returncode != 0:
        return None
    lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
    if not lines:
        return None
    parts = lines[0].split(None, 8)
    if len(parts) < 9:
        return None
    try:
        parsed_pid = int(parts[0])
        parsed_uid = int(parts[1])
    except ValueError:
        return None
    proc_state = parts[2]
    # A zombie process has already terminated and holds no FDs or locks.
    if proc_state.startswith("Z"):
        return None
    return {
        "pid": parsed_pid,
        "uid": parsed_uid,
        "state": proc_state,
        "lstart": " ".join(parts[3:8]),
        "args": parts[8],
    }


def _read_pid_file(path: Path) -> int | None:
    if not os.path.lexists(path):
        return None
    _validate_path(str(path), name="pid_file", must_exist=True, expect_dir=False)
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    try:
        raw = os.read(fd, 64).decode("utf-8", errors="strict").strip()
    finally:
        os.close(fd)
    if not raw:
        return None
    if not raw.isdigit():
        raise FenceError(f"pid_file {path} does not contain a valid positive PID: {raw!r}")
    pid = int(raw)
    if pid <= 1:
        raise FenceError(f"refusing unsafe PID {pid} from {path}")
    return pid


def _process_matches_identity(
    info: dict[str, Any],
    *,
    expected_uid: int,
    match_cmdline: str | None = None,
    match_executable: str | None = None,
) -> bool:
    if info["uid"] != expected_uid:
        return False
    if not match_cmdline and not match_executable:
        return False
    args_text = info["args"]
    if match_executable:
        first_tok = args_text.split(None, 1)[0] if args_text else ""
        if first_tok != match_executable and Path(first_tok).name != Path(match_executable).name:
            return False
    if match_cmdline and match_cmdline not in args_text:
        return False
    return True


def _stop_verified_process(
    pid: int,
    expected_lstart: str,
    *,
    expected_uid: int,
    match_cmdline: str | None = None,
    match_executable: str | None = None,
    grace_seconds: float = 5.0,
    allow_sigkill: bool = False,
) -> dict[str, Any]:
    """Stop one exact verified process; never performs broad kills or PID-reuse kills."""
    if pid <= 1 or pid == os.getpid():
        raise FenceError(f"refusing to signal protected PID {pid}")
    live = _inspect_process(pid)
    if live is None or live["lstart"] != expected_lstart:
        return {"pid": pid, "already_exited": True, "signal_sent": None}
    if not _process_matches_identity(
        live,
        expected_uid=expected_uid,
        match_cmdline=match_cmdline,
        match_executable=match_executable,
    ):
        raise FenceError(f"PID {pid} identity changed before signaling; refusing to signal")

    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return {"pid": pid, "already_exited": True, "signal_sent": None}

    deadline = time.monotonic() + max(0.5, float(grace_seconds))
    while time.monotonic() < deadline:
        cur = _inspect_process(pid)
        if cur is None or cur["lstart"] != expected_lstart:
            return {"pid": pid, "already_exited": False, "signal_sent": "SIGTERM"}
        time.sleep(0.05)

    if allow_sigkill:
        cur = _inspect_process(pid)
        if cur is not None and cur["lstart"] == expected_lstart and _process_matches_identity(
            cur,
            expected_uid=expected_uid,
            match_cmdline=match_cmdline,
            match_executable=match_executable,
        ):
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                return {"pid": pid, "already_exited": False, "signal_sent": "SIGTERM"}
            kill_deadline = time.monotonic() + 2.0
            while time.monotonic() < kill_deadline:
                cur2 = _inspect_process(pid)
                if cur2 is None or cur2["lstart"] != expected_lstart:
                    return {"pid": pid, "already_exited": False, "signal_sent": "SIGKILL"}
                time.sleep(0.05)

    raise FenceError(f"verified process PID {pid} did not exit cleanly within {grace_seconds}s")


def _find_open_file_holders(paths: list[Path], *, exclude_pids: set[int] | None = None) -> list[dict[str, Any]]:
    """Narrowly inspect processes holding any of the exact specified files open."""
    excluded = set(exclude_pids or set())
    excluded.add(os.getpid())
    existing = [p for p in paths if os.path.lexists(p)]
    if not existing:
        return []

    holders: dict[tuple[int, str], dict[str, Any]] = {}

    if sys.platform.startswith("linux") and Path("/proc").is_dir():
        target_ids: dict[tuple[int, int], str] = {}
        for p in existing:
            st = os.lstat(p)
            target_ids[(st.st_dev, st.st_ino)] = str(p)
        for entry in Path("/proc").iterdir():
            if not entry.name.isdigit():
                continue
            pid = int(entry.name)
            if pid in excluded:
                continue
            fd_dir = entry / "fd"
            try:
                fd_entries = list(fd_dir.iterdir())
            except OSError:
                continue
            for fd_link in fd_entries:
                try:
                    st = os.stat(fd_link)
                except OSError:
                    continue
                key = (st.st_dev, st.st_ino)
                if key in target_ids:
                    access = "u"
                    try:
                        fdinfo = (entry / "fdinfo" / fd_link.name).read_text(encoding="utf-8", errors="ignore")
                        for ln in fdinfo.splitlines():
                            if ln.startswith("flags:"):
                                fl = int(ln.split(":", 1)[1].strip(), 8)
                                acc_bits = fl & os.O_ACCMODE
                                access = "r" if acc_bits == os.O_RDONLY else ("w" if acc_bits == os.O_WRONLY else "u")
                                break
                    except OSError:
                        pass
                    if access != "r" or (pid, target_ids[key]) not in holders:
                        holders[(pid, target_ids[key])] = {"pid": pid, "access": access, "path": target_ids[key]}
        return list(holders.values())

    lsof_bin = shutil.which("lsof")
    if not lsof_bin:
        raise FenceError("cannot enumerate SQLite file holders without lsof")
    proc = subprocess.run(
        [lsof_bin, "-n", "-P", "-F", "pcan", "--", *[str(p) for p in existing]],
        capture_output=True,
        text=True,
        timeout=5.0,
        shell=False,
    )
    if proc.returncode not in (0, 1) or (proc.returncode and proc.stderr.strip()):
        raise FenceError("lsof could not verify SQLite file holders")
    cur_pid: int | None = None
    cur_cmd = ""
    cur_access = ""
    for line in proc.stdout.splitlines():
        if not line:
            continue
        tag, val = line[0], line[1:]
        if tag == "p":
            cur_pid = int(val) if val.isdigit() else None
            cur_cmd = ""
            cur_access = ""
        elif tag == "c":
            cur_cmd = val
        elif tag == "a":
            cur_access = val
        elif tag == "n" and cur_pid is not None and cur_pid not in excluded:
            if cur_access == "r" and (cur_pid, val) in holders:
                continue
            holders[(cur_pid, val)] = {
                "pid": cur_pid,
                "command": cur_cmd,
                "access": cur_access if cur_access in ("r", "w") else "u",
                "path": val,
            }
    return list(holders.values())


def _spawn_lock_holder(
    *,
    db_path: Path | None = None,
    lock_paths: list[Path] | None = None,
    token: str,
) -> dict[str, Any]:
    """Start a narrow detached subprocess holding SQLite BEGIN IMMEDIATE and/or flock(LOCK_EX)."""
    argv = [sys.executable, "-B", "-m", "tools.maven.fence", "_hold-lock", "--token", token]
    if db_path is not None:
        argv.extend(["--sqlite-db", str(db_path)])
    for lp in lock_paths or []:
        argv.extend(["--lock-file", str(lp)])

    proc = subprocess.Popen(
        argv,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=_child_env(),
        start_new_session=True,
    )
    try:
        assert proc.stdout is not None and proc.stderr is not None
        ready_line = proc.stdout.readline()
        if not ready_line:
            err = proc.stderr.read().strip()
            proc.wait(timeout=3)
            raise FenceError(f"lock holder failed to start: {err or 'no readiness signal'}")
        info = json.loads(ready_line)
        if not isinstance(info, dict) or info.get("ready") is not True:
            err = proc.stderr.read().strip()
            proc.terminate()
            proc.wait(timeout=3)
            raise FenceError(f"lock holder reported error: {info.get('error') or err}")
        proc.stdout.close()
        proc.stderr.close()
    except Exception:
        try:
            proc.terminate()
            proc.wait(timeout=2)
        except Exception:
            pass
        raise

    live = _inspect_process(int(info["pid"]))
    if live is None:
        try:
            proc.wait(timeout=1)
        except Exception:
            pass
        raise FenceError("lock holder exited immediately after signaling readiness")
    _SPAWNED_HOLDERS[int(info["pid"])] = proc
    info["lstart"] = live["lstart"]
    info["uid"] = live["uid"]
    info["token"] = token
    return info


def _stop_lock_holder(holder: dict[str, Any]) -> dict[str, Any]:
    pid = int(holder["pid"])
    lstart = str(holder["lstart"])
    token = str(holder["token"])
    try:
        return _stop_verified_process(
            pid,
            lstart,
            expected_uid=int(holder.get("uid", os.geteuid())),
            match_cmdline=token,
            grace_seconds=5.0,
            allow_sigkill=True,
        )
    finally:
        proc = _SPAWNED_HOLDERS.pop(pid, None)
        if proc is not None:
            try:
                proc.wait(timeout=2)
            except Exception:
                pass


def _probe_sqlite_write_blocked(db_path: Path) -> dict[str, Any]:
    """Run an isolated subprocess probe proving writes are actively rejected (not chmod-only)."""
    proc = subprocess.run(
        [sys.executable, "-B", "-m", "tools.maven.fence", "_probe-sqlite", "--db", str(db_path)],
        capture_output=True,
        text=True,
        timeout=10.0,
        env=_child_env(),
        shell=False,
    )
    out = proc.stdout.strip()
    if not out:
        raise FenceError(f"SQLite write probe produced no output (rc={proc.returncode}): {proc.stderr.strip()}")
    return json.loads(out)


def _probe_flock_held(lock_path: Path) -> dict[str, Any]:
    """Run an isolated subprocess probe proving exclusive flock is actively held."""
    proc = subprocess.run(
        [sys.executable, "-B", "-m", "tools.maven.fence", "_probe-flock", "--lock-file", str(lock_path)],
        capture_output=True,
        text=True,
        timeout=10.0,
        env=_child_env(),
        shell=False,
    )
    out = proc.stdout.strip()
    if not out:
        raise FenceError(f"flock probe produced no output (rc={proc.returncode}): {proc.stderr.strip()}")
    return json.loads(out)


def _probe_sqlite_readonly_export(db_path: Path) -> dict[str, Any]:
    """Verify controlled read-only export still succeeds against the frozen database."""
    uri = db_path.absolute().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True, isolation_level=None, timeout=1.0)
    try:
        conn.execute("PRAGMA trusted_schema=OFF")
        conn.execute("PRAGMA query_only=ON")
        dv = conn.execute("PRAGMA data_version").fetchone()[0]
        sv = conn.execute("PRAGMA schema_version").fetchone()[0]
        jm = conn.execute("PRAGMA journal_mode").fetchone()[0]
        tables = conn.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='table'").fetchone()[0]
        return {
            "readonly_export_ok": True,
            "data_version": int(dv),
            "schema_version": int(sv),
            "journal_mode": str(jm).lower(),
            "table_count": int(tables),
        }
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Per-target preflight, freeze, verify, and thaw implementations
# ---------------------------------------------------------------------------


def _sqlite_sidecars(db_path: Path) -> list[Path]:
    return [Path(str(db_path) + suf) for suf in ("-wal", "-shm", "-journal")]


def _in_scope_process_pids(scope_targets: list[dict[str, Any]]) -> set[int]:
    pids: set[int] = set()
    for t in scope_targets:
        if t.get("kind") != "supervised_process":
            continue
        for key in ("pid", "supervisor_pid"):
            val = t.get(key)
            if type(val) is int and val > 1:
                pids.add(val)
        for pkey in ("pid_file", "supervisor_pid_file"):
            pval = t.get(pkey)
            if isinstance(pval, str) and pval.strip():
                try:
                    p = _validate_path(pval, name=pkey, must_exist=False, expect_dir=False)
                    found = _read_pid_file(p)
                    if found:
                        pids.add(found)
                except FenceError:
                    pass
    return pids


def _preflight_sqlite(target: dict[str, Any], scope_targets: list[dict[str, Any]],
                      service_pids: set[int]) -> dict[str, Any]:
    db_path = _validate_path(target.get("db_path"), name="sqlite_db.db_path", must_exist=True, expect_dir=False)
    for sc in _sqlite_sidecars(db_path):
        _validate_optional_sidecar(sc, "sqlite_db")
    lock_paths: list[str] = []
    for lp in target.get("lock_paths") or []:
        validated = _validate_path(lp, name="sqlite_db.lock_paths", must_exist=False, expect_dir=False, allow_missing_leaf=True)
        lock_paths.append(str(validated))

    ro_info = _probe_sqlite_readonly_export(db_path)
    st = os.lstat(db_path)
    sha = _sha256_file(db_path)

    # Check for active external writers holding DB/sidecars open for write.
    all_files = [db_path, *[p for p in _sqlite_sidecars(db_path) if os.path.lexists(p)]]
    holders = _find_open_file_holders(all_files)
    in_scope_pids = service_pids if any(target["target_id"] in t.get("sqlite_targets", ())
                                       for t in scope_targets) else _in_scope_process_pids(scope_targets)
    unaccounted_writers = [
        h for h in holders
        if h.get("access") in ("w", "u") and h["pid"] not in in_scope_pids
    ]
    blockers: list[str] = []
    if unaccounted_writers:
        blockers.append(
            f"unaccounted active process(es) hold writable FD on {db_path}: "
            + ", ".join(f"pid={h['pid']}" for h in unaccounted_writers)
        )

    return {
        "target_id": target["target_id"],
        "kind": "sqlite_db",
        "status": "blocked" if blockers else "ready",
        "blockers": blockers,
        "inspection": {
            "db_path": str(db_path),
            "dev": st.st_dev,
            "ino": st.st_ino,
            "size": st.st_size,
            "mode": oct(stat.S_IMODE(st.st_mode)),
            "flags": _get_file_flags(st),
            "sha256": sha,
            "lock_paths": lock_paths,
            **ro_info,
            "open_holders": holders,
        },
    }


def _freeze_sqlite(target: dict[str, Any], freeze_id: str) -> dict[str, Any]:
    db_path = _validate_path(target.get("db_path"), name="sqlite_db.db_path", must_exist=True, expect_dir=False)
    for sc in _sqlite_sidecars(db_path):
        _validate_optional_sidecar(sc, "sqlite_db")
    lock_paths = [
        _validate_path(lp, name="sqlite_db.lock_paths", must_exist=False, expect_dir=False, allow_missing_leaf=True)
        for lp in (target.get("lock_paths") or [])
    ]

    # Ensure no external process still holds a writable FD after services stopped.
    all_files_before = [db_path, *[p for p in _sqlite_sidecars(db_path) if os.path.lexists(p)]]
    external_writers = [h for h in _find_open_file_holders(all_files_before) if h.get("access") in ("w", "u")]
    if external_writers:
        raise FenceError(
            f"cannot freeze {db_path}: active external writer(s) still hold DB open: "
            + ", ".join(f"pid={h['pid']}" for h in external_writers)
        )

    token = f"maven-fence-{freeze_id}-{target['target_id']}-{uuid4().hex[:8]}"
    holder = _spawn_lock_holder(db_path=db_path, lock_paths=lock_paths, token=token)

    saved_files: list[dict[str, Any]] = []
    try:
        # Snapshot exact quiesced DB state while holder owns BEGIN IMMEDIATE.
        db_st = os.lstat(db_path)
        db_sha = _sha256_file(db_path)
        ro_info = _probe_sqlite_readonly_export(db_path)

        files_to_protect = [db_path]
        for sc in _sqlite_sidecars(db_path):
            if _validate_optional_sidecar(sc, "sqlite_db") is not None:
                files_to_protect.append(sc)

        for fpath in files_to_protect:
            st = os.lstat(fpath)
            orig_mode = stat.S_IMODE(st.st_mode)
            orig_flags = _get_file_flags(st)
            os.chmod(fpath, 0o400)
            immutable_applied = _set_file_immutable(fpath, orig_flags)
            saved_files.append({
                "path": str(fpath),
                "dev": st.st_dev,
                "ino": st.st_ino,
                "orig_mode": orig_mode,
                "orig_flags": orig_flags,
                "immutable_applied": immutable_applied,
            })

        # Live verification probes (NO chmod-only proof!).
        write_probe = _probe_sqlite_write_blocked(db_path)
        if not write_probe.get("write_blocked"):
            raise FenceError(f"live SQLite write probe was NOT blocked on {db_path}: {write_probe}")

        flock_probes = []
        for lp in lock_paths:
            fp = _probe_flock_held(lp)
            if not fp.get("lock_held"):
                raise FenceError(f"live flock probe failed on {lp}: {fp}")
            flock_probes.append(fp)

        ro_after = _probe_sqlite_readonly_export(db_path)
        if any(h["access"] != "r" for h in _find_open_file_holders(files_to_protect, exclude_pids={holder["pid"]})):
            raise FenceError("external writable FD detected after SQLite lock acquisition")
    except Exception:
        # Cleanly undo partial file mutations and stop holder so nothing leaks.
        for item in saved_files:
            try:
                p = Path(item["path"])
                if os.path.lexists(p) and not stat.S_ISLNK(os.lstat(p).st_mode):
                    _restore_file_flags(p, item["orig_flags"])
                    os.chmod(p, item["orig_mode"])
            except OSError:
                pass
        try:
            _stop_lock_holder(holder)
        except Exception:
            pass
        raise

    return {
        "target_id": target["target_id"],
        "kind": "sqlite_db",
        "mechanism": "sqlite_begin_immediate_holder+chmod_0400" + ("+darwin_uchg" if _has_darwin_chflags() else ""),
        "status": "frozen",
        "pre_freeze_state": {
            "db_path": str(db_path),
            "dev": db_st.st_dev,
            "ino": db_st.st_ino,
            "sha256": db_sha,
            "data_version": ro_info["data_version"],
            "schema_version": ro_info["schema_version"],
            "journal_mode": ro_info["journal_mode"],
            "files": saved_files,
            "lock_paths": [str(lp) for lp in lock_paths],
        },
        "enforcement": {
            "lock_holder": holder,
        },
        "verification": {
            "write_probe": write_probe,
            "flock_probes": flock_probes,
            "readonly_export": ro_after,
        },
    }


def _verify_sqlite(frozen_entry: dict[str, Any]) -> dict[str, Any]:
    pre = frozen_entry["pre_freeze_state"]
    holder = frozen_entry["enforcement"]["lock_holder"]
    db_path = _validate_path(pre["db_path"], name="sqlite_db.db_path", must_exist=True, expect_dir=False)
    failures: list[str] = []

    st = os.lstat(db_path)
    if (st.st_dev, st.st_ino) != (pre["dev"], pre["ino"]):
        failures.append("database inode changed since freeze (possible file replacement)")

    # 1. Verify lock holder process is still alive (rejects chmod-only state!).
    live_holder = _inspect_process(int(holder["pid"]))
    if (
        live_holder is None
        or live_holder["lstart"] != holder["lstart"]
        or holder["token"] not in live_holder["args"]
    ):
        failures.append("SQLite BEGIN IMMEDIATE lock holder is no longer running")

    # 2. Live isolated write-rejection probe.
    write_probe = _probe_sqlite_write_blocked(db_path)
    if not write_probe.get("write_blocked"):
        failures.append(f"live SQLite write probe succeeded (writes not blocked): {write_probe}")

    # 3. Verify O_RDWR open fails at kernel layer.
    try:
        fd = os.open(db_path, os.O_RDWR | getattr(os, "O_NOFOLLOW", 0))
        os.close(fd)
        failures.append("O_RDWR open succeeded on frozen SQLite file")
    except PermissionError:
        pass
    except OSError as exc:
        if exc.errno not in (errno.EACCES, errno.EPERM, errno.EROFS):
            failures.append(f"unexpected O_RDWR check error: {exc}")

    # 4. Verify macOS UF_IMMUTABLE if applied.
    for item in pre["files"]:
        fp = Path(item["path"])
        if not os.path.lexists(fp):
            failures.append(f"protected file disappeared: {fp}")
            continue
        fst = os.lstat(fp)
        if stat.S_ISLNK(fst.st_mode):
            failures.append(f"protected file replaced with symlink: {fp}")
            continue
        if item.get("immutable_applied") and not (_get_file_flags(fst) & getattr(stat, "UF_IMMUTABLE", 0)):
            failures.append(f"UF_IMMUTABLE flag cleared on {fp}")

    # 5. Verify DB digest & versions unchanged since freeze.
    cur_sha = _sha256_file(db_path)
    if not hmac.compare_digest(cur_sha, pre["sha256"]):
        failures.append("SQLite database SHA-256 changed while frozen")

    ro_check = _probe_sqlite_readonly_export(db_path)
    if ro_check["schema_version"] != pre["schema_version"]:
        failures.append("SQLite schema_version changed while frozen")

    # 6. Verify associated lockfiles still held.
    for lp_str in pre.get("lock_paths") or []:
        lp = _validate_path(lp_str, name="sqlite_db.lock_paths", must_exist=True, expect_dir=False)
        fp_probe = _probe_flock_held(lp)
        if not fp_probe.get("lock_held"):
            failures.append(f"lockfile {lp} is no longer exclusively held")

    # 7. Verify no unauthorized external writable FD exists.
    all_files = [db_path, *[p for p in _sqlite_sidecars(db_path) if os.path.lexists(p)]]
    ext_writers = [
        h for h in _find_open_file_holders(all_files, exclude_pids={int(holder["pid"])})
        if h.get("access") in ("w", "u")
    ]
    if ext_writers:
        failures.append("unauthorized external writable FD on frozen DB: " + ", ".join(str(h["pid"]) for h in ext_writers))

    return {
        "target_id": frozen_entry["target_id"],
        "kind": "sqlite_db",
        "passed": len(failures) == 0,
        "failures": failures,
        "write_probe": write_probe,
        "readonly_export": ro_check,
        "sha256": cur_sha,
    }


def _thaw_sqlite(frozen_entry: dict[str, Any]) -> dict[str, Any]:
    pre = frozen_entry["pre_freeze_state"]
    holder = frozen_entry["enforcement"]["lock_holder"]
    db_path = _validate_path(pre["db_path"], name="sqlite_db.db_path", must_exist=True, expect_dir=False)
    st = os.lstat(db_path)
    if (st.st_dev, st.st_ino) != (pre["dev"], pre["ino"]):
        raise FenceError(f"refusing to thaw {db_path}: database inode changed since freeze")

    # Restore flags & modes BEFORE releasing lock holder so there is no unlocked-but-corrupt window.
    for item in pre["files"]:
        fp = Path(item["path"])
        if not os.path.lexists(fp):
            raise FenceError(f"cannot restore missing protected file during thaw: {fp}")
        fst = os.lstat(fp)
        if stat.S_ISLNK(fst.st_mode):
            raise SymlinkError(f"refusing to restore symlink during thaw: {fp}")
        if (fst.st_dev, fst.st_ino) != (item["dev"], item["ino"]):
            raise FenceError(f"refusing to thaw {fp}: inode changed since freeze")
        _restore_file_flags(fp, int(item["orig_flags"]))
        os.chmod(fp, int(item["orig_mode"]))

    stop_res = _stop_lock_holder(holder)

    # Confirm DB is writable again via non-mutating write probe.
    probe = _probe_sqlite_write_blocked(db_path)
    if probe.get("write_blocked"):
        raise FenceError(f"SQLite database remained write-blocked after thaw: {probe}")

    return {
        "target_id": frozen_entry["target_id"],
        "kind": "sqlite_db",
        "status": "thawed",
        "holder_stop": stop_res,
        "post_thaw_write_probe": probe,
    }


# ---------------------------------------------------------------------------
# macOS launchd service target
# ---------------------------------------------------------------------------


def _validate_launchd_target(target: dict[str, Any]) -> tuple[str, str, Path | None]:
    domain = _require_nonempty_str(target.get("domain"), "launchd_service.domain")
    if not _LAUNCHD_DOMAIN_RE.match(domain):
        raise FenceError(f"invalid launchd domain: {domain!r}")
    label = _require_nonempty_str(target.get("label"), "launchd_service.label")
    if not _LAUNCHD_LABEL_RE.match(label):
        raise FenceError(f"invalid launchd label: {label!r}")
    plist_raw = target.get("plist_path")
    plist_path = (
        _validate_path(plist_raw, name="launchd_service.plist_path", must_exist=True, expect_dir=False)
        if plist_raw is not None
        else None
    )
    return domain, label, plist_path


def _launchd_parse_disabled(output: str, label: str) -> bool:
    # launchctl print-disabled outputs lines like: "com.example.job" => disabled (or => true)
    pattern = re.compile(rf'"{re.escape(label)}"\s*=>\s*(disabled|true|enabled|false)', re.IGNORECASE)
    match = pattern.search(output)
    if not match:
        return False
    return match.group(1).lower() in ("disabled", "true")


def _launchd_loaded(result: CommandResult) -> bool:
    if result.returncode == 0:
        return True
    if result.returncode == 113 and "Could not find service" in result.stderr:
        return False
    raise FenceError("launchctl print did not establish service state")


def _preflight_launchd(target: dict[str, Any], runner: CommandRunner, platform_name: str) -> dict[str, Any]:
    if platform_name != "darwin":
        return {
            "target_id": target["target_id"],
            "kind": "launchd_service",
            "status": "held_unsupported",
            "reason": f"launchd_service is unsupported on platform {platform_name!r}",
            "blockers": [],
        }
    launchctl = runner.which("launchctl")
    if not launchctl:
        return {
            "target_id": target["target_id"],
            "kind": "launchd_service",
            "status": "held_unsupported",
            "reason": "launchctl binary not available on host",
            "blockers": [],
        }
    domain, label, plist_path = _validate_launchd_target(target)
    service_ref = f"{domain}/{label}"
    print_res = runner.run([launchctl, "print", service_ref])
    disabled_res = runner.run([launchctl, "print-disabled", domain])
    blockers: list[str] = []
    if disabled_res.returncode != 0:
        blockers.append(f"launchctl print-disabled failed for {domain}: {disabled_res.stderr.strip()}")
    loaded = _launchd_loaded(print_res)
    disabled = _launchd_parse_disabled(disabled_res.stdout, label) if disabled_res.returncode == 0 else False
    if loaded and plist_path is None:
        blockers.append("launchd_service.plist_path is required to reversibly thaw a loaded launchd service")
    return {
        "target_id": target["target_id"],
        "kind": "launchd_service",
        "status": "blocked" if blockers else "ready",
        "blockers": blockers,
        "inspection": {
            "domain": domain,
            "label": label,
            "plist_path": str(plist_path) if plist_path else None,
            "plist_sha256": _sha256_file(plist_path) if plist_path else None,
            "loaded": loaded,
            "disabled": disabled,
        },
    }


def _freeze_launchd(target: dict[str, Any], runner: CommandRunner, platform_name: str) -> dict[str, Any]:
    if platform_name != "darwin":
        raise FenceError(f"launchd_service unsupported on platform {platform_name!r}")
    launchctl = runner.which("launchctl")
    if not launchctl:
        raise FenceError("launchctl binary unavailable")
    domain, label, plist_path = _validate_launchd_target(target)
    service_ref = f"{domain}/{label}"

    pre_print = runner.run([launchctl, "print", service_ref])
    pre_disabled_res = runner.run([launchctl, "print-disabled", domain])
    if pre_disabled_res.returncode != 0:
        raise FenceError(f"launchctl print-disabled failed: {pre_disabled_res.stderr.strip()}")
    was_loaded = _launchd_loaded(pre_print)
    was_disabled = _launchd_parse_disabled(pre_disabled_res.stdout, label)

    # 1. Disable first so KeepAlive / calendar triggers cannot respawn a replacement writer.
    dis_res = runner.run([launchctl, "disable", service_ref])
    if dis_res.returncode != 0:
        raise FenceError(f"launchctl disable {service_ref} failed: {dis_res.stderr.strip()}")

    # 2. Bootout if currently loaded.
    bootout_performed = False
    if was_loaded:
        bo_res = runner.run([launchctl, "bootout", service_ref])
        if bo_res.returncode != 0:
            raise FenceError(f"launchctl bootout {service_ref} failed: {bo_res.stderr.strip()}")
        bootout_performed = True

    # 3. Protect plist against modification while frozen if provided.
    plist_state = None
    if plist_path is not None:
        st = os.lstat(plist_path)
        orig_mode = stat.S_IMODE(st.st_mode)
        orig_flags = _get_file_flags(st)
        plist_sha = _sha256_file(plist_path)
        os.chmod(plist_path, 0o400)
        imm = _set_file_immutable(plist_path, orig_flags)
        plist_state = {
            "path": str(plist_path),
            "dev": st.st_dev,
            "ino": st.st_ino,
            "sha256": plist_sha,
            "orig_mode": orig_mode,
            "orig_flags": orig_flags,
            "immutable_applied": imm,
        }

    # 4. Live verification.
    post_disabled = runner.run([launchctl, "print-disabled", domain])
    if post_disabled.returncode != 0 or not _launchd_parse_disabled(post_disabled.stdout, label):
        raise FenceError(f"launchd service {service_ref} did not verify as disabled")
    post_print = runner.run([launchctl, "print", service_ref])
    if _launchd_loaded(post_print):
        raise FenceError(f"launchd service {service_ref} is still loaded after bootout")

    return {
        "target_id": target["target_id"],
        "kind": "launchd_service",
        "mechanism": "launchctl_disable+bootout",
        "status": "frozen",
        "pre_freeze_state": {
            "domain": domain,
            "label": label,
            "was_loaded": was_loaded,
            "was_disabled": was_disabled,
            "plist": plist_state,
        },
        "enforcement": {
            "disabled": True,
            "bootout_performed": bootout_performed,
        },
        "verification": {
            "disabled_verified": True,
            "unloaded_verified": True,
        },
    }


def _verify_launchd(frozen_entry: dict[str, Any], runner: CommandRunner, platform_name: str) -> dict[str, Any]:
    if platform_name != "darwin":
        return {
            "target_id": frozen_entry["target_id"],
            "kind": "launchd_service",
            "passed": False,
            "failures": [f"launchd_service unsupported on platform {platform_name!r}"],
        }
    launchctl = runner.which("launchctl")
    if not launchctl:
        return {
            "target_id": frozen_entry["target_id"],
            "kind": "launchd_service",
            "passed": False,
            "failures": ["launchctl binary unavailable"],
        }
    pre = frozen_entry["pre_freeze_state"]
    domain, label = pre["domain"], pre["label"]
    service_ref = f"{domain}/{label}"
    failures: list[str] = []

    dis = runner.run([launchctl, "print-disabled", domain])
    if dis.returncode != 0 or not _launchd_parse_disabled(dis.stdout, label):
        failures.append(f"launchd service {service_ref} is no longer disabled")
    pr = runner.run([launchctl, "print", service_ref])
    if _launchd_loaded(pr):
        failures.append(f"launchd service {service_ref} is loaded/running again")

    plist_info = pre.get("plist")
    if plist_info:
        pp = _validate_path(plist_info["path"], name="launchd_service.plist_path", must_exist=True, expect_dir=False)
        if not hmac.compare_digest(_sha256_file(pp), plist_info["sha256"]):
            failures.append(f"launchd plist changed while frozen: {pp}")

    return {
        "target_id": frozen_entry["target_id"],
        "kind": "launchd_service",
        "passed": len(failures) == 0,
        "failures": failures,
    }


def _thaw_launchd(frozen_entry: dict[str, Any], runner: CommandRunner, platform_name: str) -> dict[str, Any]:
    if platform_name != "darwin":
        raise FenceError(f"launchd_service unsupported on platform {platform_name!r}")
    launchctl = runner.which("launchctl")
    if not launchctl:
        raise FenceError("launchctl binary unavailable")
    pre = frozen_entry["pre_freeze_state"]
    domain, label = pre["domain"], pre["label"]
    service_ref = f"{domain}/{label}"

    plist_info = pre.get("plist")
    if plist_info:
        pp = _validate_path(plist_info["path"], name="launchd_service.plist_path", must_exist=True, expect_dir=False)
        st = os.lstat(pp)
        if (st.st_dev, st.st_ino) != (plist_info["dev"], plist_info["ino"]):
            raise FenceError(f"launchd plist inode changed: {pp}")
        _restore_file_flags(pp, int(plist_info["orig_flags"]))
        os.chmod(pp, int(plist_info["orig_mode"]))

    if not pre.get("was_disabled"):
        en = runner.run([launchctl, "enable", service_ref])
        if en.returncode != 0:
            raise FenceError(f"launchctl enable {service_ref} failed: {en.stderr.strip()}")

    bootstrapped = False
    if pre.get("was_loaded"):
        if not plist_info:
            raise FenceError(f"cannot bootstrap {service_ref}: plist_path not recorded")
        bs = runner.run([launchctl, "bootstrap", domain, plist_info["path"]])
        if bs.returncode != 0:
            raise FenceError(f"launchctl bootstrap {domain} {plist_info['path']} failed: {bs.stderr.strip()}")
        bootstrapped = True

    return {
        "target_id": frozen_entry["target_id"],
        "kind": "launchd_service",
        "status": "thawed",
        "re_enabled": not pre.get("was_disabled"),
        "bootstrapped": bootstrapped,
    }


# ---------------------------------------------------------------------------
# Linux systemd service / timer target
# ---------------------------------------------------------------------------


def _validate_systemd_target(target: dict[str, Any]) -> tuple[str, str]:
    unit = _require_nonempty_str(target.get("unit"), "systemd_service.unit")
    if not _SYSTEMD_UNIT_RE.match(unit):
        raise FenceError(f"invalid systemd unit name: {unit!r}")
    scope = str(target.get("scope", "user"))
    if scope not in ("user", "system"):
        raise FenceError(f"systemd_service.scope must be 'user' or 'system', got {scope!r}")
    return unit, scope


def _systemctl_prefix(systemctl: str, scope: str) -> list[str]:
    return [systemctl, "--user"] if scope == "user" else [systemctl]


def _parse_kv_lines(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in text.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def _preflight_systemd(target: dict[str, Any], runner: CommandRunner, platform_name: str) -> dict[str, Any]:
    if not platform_name.startswith("linux"):
        return {
            "target_id": target["target_id"],
            "kind": "systemd_service",
            "status": "held_unsupported",
            "reason": f"systemd_service is unsupported on platform {platform_name!r}",
            "blockers": [],
        }
    systemctl = runner.which("systemctl")
    if not systemctl:
        return {
            "target_id": target["target_id"],
            "kind": "systemd_service",
            "status": "held_unsupported",
            "reason": "systemctl binary not available on host",
            "blockers": [],
        }
    unit, scope = _validate_systemd_target(target)
    base = _systemctl_prefix(systemctl, scope)
    show = runner.run([
        *base,
        "show",
        unit,
        "--property=LoadState,ActiveState,SubState,MainPID,UnitFileState,FragmentPath",
    ])
    if show.returncode != 0:
        return {
            "target_id": target["target_id"],
            "kind": "systemd_service",
            "status": "blocked",
            "blockers": [f"systemctl show {unit} failed: {show.stderr.strip()}"],
        }
    props = _parse_kv_lines(show.stdout)
    blockers: list[str] = []
    if props.get("LoadState") == "not-found":
        blockers.append(f"systemd unit {unit} was not found")
    if scope == "user" and props.get("FragmentPath") == str(Path.home() / ".config/systemd/user" / unit):
        blockers.append("user fragment shadows runtime masks; require an approved fragment_path binding")
    return {
        "target_id": target["target_id"],
        "kind": "systemd_service",
        "status": "blocked" if blockers else "ready",
        "blockers": blockers,
        "inspection": {"unit": unit, "scope": scope, "properties": props},
    }


def _freeze_systemd(target: dict[str, Any], runner: CommandRunner, platform_name: str) -> dict[str, Any]:
    if not platform_name.startswith("linux"):
        raise FenceError(f"systemd_service unsupported on platform {platform_name!r}")
    systemctl = runner.which("systemctl")
    if not systemctl:
        raise FenceError("systemctl binary unavailable")
    unit, scope = _validate_systemd_target(target)
    base = _systemctl_prefix(systemctl, scope)

    show = runner.run([
        *base,
        "show",
        unit,
        "--property=LoadState,ActiveState,SubState,MainPID,UnitFileState,FragmentPath",
    ])
    if show.returncode != 0:
        raise FenceError(f"systemctl show {unit} failed: {show.stderr.strip()}")
    props = _parse_kv_lines(show.stdout)
    if scope == "user" and props.get("FragmentPath") == str(Path.home() / ".config/systemd/user" / unit):
        raise FenceError("refusing ineffective runtime mask over a user fragment")
    was_active = props.get("ActiveState") in ("active", "activating", "reloading")
    was_masked = props.get("UnitFileState") in ("masked", "masked-runtime")

    # 1. Runtime mask prevents Restart=always, timers, sockets, and manual re-activation.
    if not was_masked:
        mres = runner.run([*base, "mask", "--runtime", unit])
        if mres.returncode != 0:
            raise FenceError(f"systemctl mask --runtime {unit} failed: {mres.stderr.strip()}")

    # 2. Stop unit if active.
    if was_active:
        sres = runner.run([*base, "stop", unit])
        if sres.returncode != 0:
            raise FenceError(f"systemctl stop {unit} failed: {sres.stderr.strip()}")

    # 3. Live verify.
    en_res = runner.run([*base, "is-enabled", unit])
    en_state = en_res.stdout.strip()
    if en_state not in ("masked", "masked-runtime"):
        raise FenceError(f"systemd unit {unit} did not verify as masked (got {en_state!r})")
    act_res = runner.run([*base, "is-active", unit])
    act_state = act_res.stdout.strip()
    if act_state == "active":
        raise FenceError(f"systemd unit {unit} is still active after stop")
    post_show = _parse_kv_lines(runner.run([*base, "show", unit, "--property=MainPID"]).stdout)
    if post_show.get("MainPID", "0") not in ("0", ""):
        raise FenceError(f"systemd unit {unit} still has MainPID={post_show.get('MainPID')}")

    return {
        "target_id": target["target_id"],
        "kind": "systemd_service",
        "mechanism": "systemctl_mask_runtime+stop",
        "status": "frozen",
        "pre_freeze_state": {
            "unit": unit,
            "scope": scope,
            "was_active": was_active,
            "was_masked": was_masked,
            "unit_file_state": props.get("UnitFileState"),
        },
        "enforcement": {"masked_runtime": True, "stopped": True},
        "verification": {"is_enabled": en_state, "is_active": act_state, "main_pid": post_show.get("MainPID", "0")},
    }


def _verify_systemd(frozen_entry: dict[str, Any], runner: CommandRunner, platform_name: str) -> dict[str, Any]:
    if not platform_name.startswith("linux"):
        return {
            "target_id": frozen_entry["target_id"],
            "kind": "systemd_service",
            "passed": False,
            "failures": [f"systemd_service unsupported on platform {platform_name!r}"],
        }
    systemctl = runner.which("systemctl")
    if not systemctl:
        return {
            "target_id": frozen_entry["target_id"],
            "kind": "systemd_service",
            "passed": False,
            "failures": ["systemctl binary unavailable"],
        }
    pre = frozen_entry["pre_freeze_state"]
    unit, scope = pre["unit"], pre["scope"]
    base = _systemctl_prefix(systemctl, scope)
    failures: list[str] = []

    en_state = runner.run([*base, "is-enabled", unit]).stdout.strip()
    if en_state not in ("masked", "masked-runtime"):
        failures.append(f"systemd unit {unit} is no longer masked (state={en_state!r})")
    act_state = runner.run([*base, "is-active", unit]).stdout.strip()
    if act_state == "active":
        failures.append(f"systemd unit {unit} became active while frozen")
    post_show = _parse_kv_lines(runner.run([*base, "show", unit, "--property=MainPID"]).stdout)
    if post_show.get("MainPID", "0") not in ("0", ""):
        failures.append(f"systemd unit {unit} has running MainPID={post_show.get('MainPID')}")

    return {
        "target_id": frozen_entry["target_id"],
        "kind": "systemd_service",
        "passed": len(failures) == 0,
        "failures": failures,
    }


def _thaw_systemd(frozen_entry: dict[str, Any], runner: CommandRunner, platform_name: str) -> dict[str, Any]:
    if not platform_name.startswith("linux"):
        raise FenceError(f"systemd_service unsupported on platform {platform_name!r}")
    systemctl = runner.which("systemctl")
    if not systemctl:
        raise FenceError("systemctl binary unavailable")
    pre = frozen_entry["pre_freeze_state"]
    unit, scope = pre["unit"], pre["scope"]
    base = _systemctl_prefix(systemctl, scope)

    if not pre.get("was_masked"):
        um = runner.run([*base, "unmask", "--runtime", unit])
        if um.returncode != 0:
            raise FenceError(f"systemctl unmask --runtime {unit} failed: {um.stderr.strip()}")

    restarted = False
    if pre.get("was_active"):
        st = runner.run([*base, "start", unit])
        if st.returncode != 0:
            raise FenceError(f"systemctl start {unit} failed: {st.stderr.strip()}")
        restarted = True

    return {
        "target_id": frozen_entry["target_id"],
        "kind": "systemd_service",
        "status": "thawed",
        "unmasked": not pre.get("was_masked"),
        "restarted": restarted,
    }


# ---------------------------------------------------------------------------
# Explicit manager-owned SQLite writers. Never treat an arbitrary PID, child,
# process name, or writable file elsewhere in the scope as a service binding.
# ---------------------------------------------------------------------------


def _service_mac(receipt, key):
    body = {k: v for k, v in receipt.items() if k not in ("receipt_digest", "service_mac")}
    return hmac.digest(_require_approval_key(key), b"maven-service-journal-v1\0" + _canonical_bytes(body),
                       "sha256").hex()


def _check_service_mac(receipt, key):
    if not hmac.compare_digest(_service_mac(receipt, key), str(receipt.get("service_mac", ""))):
        raise FenceError("invalid manager journal authentication")


def _bound_services(targets, approval_key):
    db_ids = {t["target_id"] for t in targets if t["kind"] == "sqlite_db"}
    bound = {}
    for t in targets:
        if not ({"sqlite_targets", "fragment_path", "definition_sha256", "command_sha256"} & t.keys()):
            continue
        _require_approval_key(approval_key)
        ids = t.get("sqlite_targets")
        if (t["kind"] not in ("launchd_service", "systemd_service") or not isinstance(ids, list)
                or not ids or not all(isinstance(i, str) and i in db_ids for i in ids)
                or len(set(ids)) != len(ids)):
            raise FenceError("sqlite_targets must name distinct SQLite targets in this signed scope")
        for field in ("definition_sha256", "command_sha256"):
            _require_hex64(t.get(field), field)
        bound[t["target_id"]] = t
    return bound


def _service_path(t):
    if t["kind"] == "launchd_service":
        domain, _, path = _validate_launchd_target(t)
        if domain not in (f"gui/{os.geteuid()}", f"user/{os.geteuid()}") or path is None:
            raise FenceError("bound launch agent requires own domain and exact plist")
    else:
        unit, scope = _validate_systemd_target(t)
        path = Path(_require_nonempty_str(t.get("fragment_path"), "fragment_path"))
        expected = Path.home() / ".config/systemd/user" / unit
        if scope != "user" or not unit.endswith(".service") or unit.startswith("-") or path != expected:
            raise FenceError("expected the exact user service fragment under ~/.config/systemd/user")
    parent = _validate_path(str(path.parent), name="service directory", expect_dir=True)
    st = parent.stat()
    if st.st_uid != os.geteuid() or st.st_mode & 0o022:
        raise FenceError("unsafe service directory")
    return parent / path.name


def _definition(path, t):
    path = _validate_path(str(path), name="service definition")
    st = path.lstat()
    if (st.st_uid != os.geteuid() or st.st_mode & 0o022 or st.st_nlink != 1
            or _sha256_file(path) != t["definition_sha256"]):
        raise FenceError("service definition ownership, mode or hash mismatch")
    if t["kind"] == "launchd_service":
        try:
            label = plistlib.loads(path.read_bytes()).get("Label")
        except (ValueError, plistlib.InvalidFileException, AttributeError) as exc:
            raise FenceError("invalid launch agent plist") from exc
        if label != t["label"]:
            raise FenceError("launch agent label mismatch")
    return dict(dev=st.st_dev, ino=st.st_ino, mode=stat.S_IMODE(st.st_mode), flags=_get_file_flags(st))


def _manager(t, runner, plat):
    mac = t["kind"] == "launchd_service"
    if (mac and plat != "darwin") or (not mac and not plat.startswith("linux")):
        raise FenceError("wrong host for approved service")
    binary = runner.which("launchctl" if mac else "systemctl")
    if not binary:
        raise FenceError("service manager unavailable")
    return [binary] if mac else [binary, "--user"]


def _checked(runner, argv):
    result = runner.run(argv)
    if result.returncode:
        raise FenceError(f"service manager {argv[1]} failed ({result.returncode})")
    return result.stdout


def _service_state(t, path, runner, base):
    """Return (restart inhibited, exact active PID or zero); refuse ambiguous states."""
    if t["kind"] == "launchd_service":
        domain, label = t["domain"], t["label"]
        output = _checked(runner, [*base, "print-disabled", domain])
        if "disabled services = {" not in output or "}" not in output:
            raise FenceError("launchd disabled state unavailable")
        disabled = _launchd_parse_disabled(output, label)
        result = runner.run([*base, "print", f"{domain}/{label}"])
        if not _launchd_loaded(result):
            return disabled, 0
        # Ignore nested launchd dictionary fields (including child PIDs).
        def field(name):
            values = re.findall(rf"^\t?{name} = (.+)$", result.stdout, re.M)
            if len(values) != 1:
                raise FenceError("ambiguous launchd service identity")
            return values[0]

        if field("path") != str(path) or field("state") != "running":
            raise FenceError("unexpected launchd service path or state")
        pid = field("pid")
    else:
        unit = t["unit"]
        properties = "Id,Names,LoadState,ActiveState,SubState,MainPID,UnitFileState,FragmentPath,DropInPaths,NeedDaemonReload,Job"
        p = _parse_kv_lines(_checked(runner, [*base, "show", unit, "--all", "--property=" + properties]))
        masked = p.get("LoadState") == "masked"
        if (p.get("Id") != unit or p.get("Names") != unit or p.get("DropInPaths") != ""
                or p.get("Job") not in ("", "0") or p.get("NeedDaemonReload") != "no"
                or p.get("FragmentPath") not in (("", str(path), "/dev/null") if masked else (str(path),))
                or (p.get("LoadState"), p.get("UnitFileState")) not in (("loaded", "enabled"), ("masked", "masked"))):
            raise FenceError("user unit identity, effective mask or manager state unverified")
        if (p.get("ActiveState"), p.get("SubState"), p.get("MainPID")) == ("inactive", "dead", "0"):
            return masked, 0
        if (p.get("ActiveState"), p.get("SubState")) != ("active", "running"):
            raise FenceError("ambiguous systemd service state")
        disabled, pid = masked, p.get("MainPID", "")
    if not pid.isdecimal() or int(pid) <= 1 or int(pid) == os.getpid():
        raise FenceError("unsafe service PID")
    return disabled, int(pid)


def _service_process(t, pid):
    proc = _inspect_process(pid)
    if (not proc or proc["pid"] != pid or proc["uid"] != os.geteuid()
            or _sha256_bytes(proc["args"].encode()) != t["command_sha256"]):
        raise FenceError("service main process identity mismatch")
    return {"pid": pid, "uid": proc["uid"], "lstart": proc["lstart"]}


def _bound_inspection(t, runner, plat):
    path = _service_path(t)
    definition = _definition(path, t)
    disabled, pid = _service_state(t, path, runner, _manager(t, runner, plat))
    if disabled or not pid:
        raise FenceError("bound writer must be active and restart-enabled before freeze")
    return dict(definition=definition, process=_service_process(t, pid))


def _exchange_mask(path, slot):
    # A plain replace would destroy an unexpected unit or leave a load-path
    # gap. Require filesystem support for one atomic, same-directory exchange.
    libc = ctypes.CDLL(None, use_errno=True)
    if sys.platform == "darwin":
        swap = getattr(libc, "renamex_np", None)
        args = (os.fsencode(path), os.fsencode(slot), 2)  # RENAME_SWAP
    else:
        swap = getattr(libc, "renameat2", None)
        args = (-100, os.fsencode(path), -100, os.fsencode(slot), 2)  # AT_FDCWD, RENAME_EXCHANGE
    if swap is None or swap(*args) != 0:
        raise FenceError("atomic user unit mask exchange unavailable or failed")
    _fsync_directory(path.parent)


def _mask_identity(path):
    st = path.lstat()
    if (not stat.S_ISLNK(st.st_mode) or st.st_uid != os.geteuid() or st.st_nlink != 1
            or os.readlink(path) != "/dev/null"):
        raise FenceError("foreign systemd mask")
    return [st.st_dev, st.st_ino, st.st_ctime_ns]


def _check_service_files(entry, path, *, swapped):
    pre = entry["pre_freeze_state"]
    t = pre["target"]
    original = path
    if t["kind"] == "systemd_service":
        slot = path.with_name(pre["slot"])
        original, mask = (slot, path) if swapped else (path, slot)
        if swapped or os.path.lexists(mask):
            identity = _mask_identity(mask)
            if identity[:2] != pre.get("mask") or (swapped and identity[2] != pre.get("mask_ctime", identity[2])):
                raise FenceError("user unit mask identity changed")
    expected = pre["definition"]
    if t["kind"] == "launchd_service" and swapped:
        expected = dict(expected, mode=0o400, flags=expected["flags"] | (
            stat.UF_IMMUTABLE if _has_darwin_chflags() else 0))
    if _definition(original, t) != expected:
        raise FenceError("service definition changed since preflight")


def _verify_bound_service(entry, runner, plat):
    pre = entry["pre_freeze_state"]
    t = pre["target"]
    path = _service_path(t)
    _check_service_files(entry, path, swapped=True)
    if _service_state(t, path, runner, _manager(t, runner, plat)) != (True, 0):
        raise FenceError("service is not demonstrably inhibited and stopped")
    if _inspect_process(pre["process"]["pid"]) is not None:
        raise FenceError("original service PID still present")
    return dict(target_id=t["target_id"], kind=t["kind"], passed=True, failures=[])


def _freeze_bound_service(t, inspection, runner, plat, journal):
    if _bound_inspection(t, runner, plat) != inspection:
        raise FenceError("service changed since preflight; repeat the review")
    path, base = _service_path(t), _manager(t, runner, plat)
    pre = dict(inspection, target=t)
    entry = dict(target_id=t["target_id"], kind=t["kind"], status="freezing", pre_freeze_state=pre)
    mac = t["kind"] == "launchd_service"
    if mac:
        ref = f"{t['domain']}/{t['label']}"
        journal(entry)
        _checked(runner, [*base, "disable", ref])
    else:
        pre["slot"] = ".maven-fence-" + uuid4().hex
        slot = path.with_name(pre["slot"])
        journal(entry)
        os.symlink("/dev/null", slot)
        _fsync_directory(path.parent)
        pre["mask"] = _mask_identity(slot)[:2]
        journal(entry)
        _check_service_files(entry, path, swapped=False)
        _exchange_mask(path, slot)
        pre["mask_ctime"] = _mask_identity(path)[2]
        _check_service_files(entry, path, swapped=True)
        journal(entry)
        _checked(runner, [*base, "daemon-reload"])
    inhibited, pid = _service_state(t, path, runner, base)
    if not inhibited or not pid or _service_process(t, pid) != pre["process"]:
        raise FenceError("service changed or restart inhibition ineffective; refusing stop")
    if not mac:
        _check_service_files(entry, path, swapped=True)
    _checked(runner, [*base, "bootout", ref] if mac else [*base, "stop", t["unit"]])
    deadline = time.monotonic() + 5
    while _inspect_process(pid) is not None:
        if time.monotonic() >= deadline:
            raise FenceError("service process has not exited")
        time.sleep(0.05)
    if mac:
        _check_service_files(entry, path, swapped=False)
        os.chmod(path, 0o400)
        _set_file_immutable(path, pre["definition"]["flags"])
    _verify_bound_service(entry, runner, plat)
    entry.update(status="frozen", mechanism="launchctl_disable+bootout" if mac else "user_fragment_mask+stop",
                 enforcement={"disabled": True} if mac else {"fragment_masked": True, "stopped": True},
                 verification={"disabled_verified": True, "unloaded_verified": True} if mac else {"main_pid": "0"})
    return entry


def _thaw_bound_service(entry, runner, plat, resume):
    pre = entry["pre_freeze_state"]
    t = pre["target"]
    path, base = _service_path(t), _manager(t, runner, plat)
    mac = t["kind"] == "launchd_service"
    if mac:
        original = pre["definition"]
        current = _definition(path, t)
        if current != original:
            if current != dict(original, mode=0o400):
                _check_service_files(entry, path, swapped=True)
            _restore_file_flags(path, original["flags"])
            os.chmod(path, original["mode"])
        _check_service_files(entry, path, swapped=False)
    else:
        swapped = path.is_symlink()
        _check_service_files(entry, path, swapped=swapped)
        slot = path.with_name(pre["slot"])
        if swapped:
            _exchange_mask(path, slot)
            _check_service_files(entry, path, swapped=False)
        if os.path.lexists(slot):
            slot.unlink()
            _fsync_directory(path.parent)
        _checked(runner, [*base, "daemon-reload"])
    disabled, pid = _service_state(t, path, runner, base)
    if pid:
        current = _service_process(t, pid)
        if not resume and current != pre["process"]:
            raise FenceError("refusing to adopt replacement service")
    if mac and disabled:
        _checked(runner, [*base, "enable", f"{t['domain']}/{t['label']}"])
    elif disabled:
        raise FenceError("original user unit not effective after reload")
    if not pid:
        _checked(runner, [*base, "bootstrap", t["domain"], str(path)] if mac else [*base, "start", t["unit"]])
    deadline = time.monotonic() + 5
    while True:
        try:
            current = _bound_inspection(t, runner, plat)
            break
        except FenceError:
            if pid or time.monotonic() >= deadline:
                raise
            time.sleep(0.1)
    if current["definition"] != pre["definition"]:
        raise FenceError("service definition drift after restart")
    return dict(target_id=t["target_id"], kind=t["kind"], status="thawed", restarted=not pid)


# ---------------------------------------------------------------------------
# Portable supervised / managed local process + restart prevention
# ---------------------------------------------------------------------------


def _resolve_target_process(
    *,
    pid_val: Any,
    pid_file_val: Any,
    match_cmdline: str | None,
    match_executable: str | None,
    role_name: str,
) -> tuple[dict[str, Any] | None, list[str]]:
    blockers: list[str] = []
    if pid_val is None and pid_file_val is None:
        return None, blockers

    if not match_cmdline and not match_executable:
        blockers.append(
            f"{role_name} requires match_cmdline or match_executable to prevent broad/wrong-process signaling"
        )
        return None, blockers

    pid: int | None = None
    if pid_file_val is not None:
        pf = _validate_path(pid_file_val, name=f"{role_name}.pid_file", must_exist=False, expect_dir=False, allow_missing_leaf=True)
        pid = _read_pid_file(pf)
    elif pid_val is not None:
        if type(pid_val) is not int or pid_val <= 1:
            blockers.append(f"{role_name}.pid must be an integer > 1")
            return None, blockers
        pid = pid_val

    if pid is None:
        return None, blockers

    if pid == os.getpid():
        blockers.append(f"{role_name} targets current fence process PID {pid}")
        return None, blockers

    info = _inspect_process(pid)
    if info is None:
        return None, blockers

    if not _process_matches_identity(
        info,
        expected_uid=os.geteuid(),
        match_cmdline=match_cmdline,
        match_executable=match_executable,
    ):
        blockers.append(
            f"{role_name} PID {pid} does not match expected UID/identity (refusing broad or wrong-process kill)"
        )
        return None, blockers

    return info, blockers


def _preflight_supervised_process(target: dict[str, Any]) -> dict[str, Any]:
    blockers: list[str] = []
    # Reject broad kill specifications outright.
    for forbidden in ("kill_pattern", "pkill", "killall", "process_name_glob", "signal_process_group"):
        if forbidden in target:
            blockers.append(f"broad kill field {forbidden!r} is forbidden")

    has_replacement_guard = bool(
        target.get("lock_path") or target.get("launcher_path") or target.get("supervisor_pid_file") or target.get("supervisor_pid")
    )
    if not has_replacement_guard:
        blockers.append(
            "supervised_process must specify a replacement-writer guard (lock_path, launcher_path, or verified supervisor PID)"
        )

    lock_path = None
    if target.get("lock_path") is not None:
        lock_path = _validate_path(
            target["lock_path"], name="supervised_process.lock_path", must_exist=False, expect_dir=False, allow_missing_leaf=True
        )

    launcher_path = None
    if target.get("launcher_path") is not None:
        launcher_path = _validate_path(
            target["launcher_path"], name="supervised_process.launcher_path", must_exist=True, expect_dir=False
        )

    sup_info, sup_b = _resolve_target_process(
        pid_val=target.get("supervisor_pid"),
        pid_file_val=target.get("supervisor_pid_file"),
        match_cmdline=target.get("supervisor_match_cmdline"),
        match_executable=target.get("supervisor_match_executable"),
        role_name="supervised_process.supervisor",
    )
    blockers.extend(sup_b)

    wrk_info, wrk_b = _resolve_target_process(
        pid_val=target.get("pid"),
        pid_file_val=target.get("pid_file"),
        match_cmdline=target.get("match_cmdline"),
        match_executable=target.get("match_executable"),
        role_name="supervised_process.worker",
    )
    blockers.extend(wrk_b)

    return {
        "target_id": target["target_id"],
        "kind": "supervised_process",
        "status": "blocked" if blockers else "ready",
        "blockers": blockers,
        "inspection": {
            "supervisor": sup_info,
            "worker": wrk_info,
            "lock_path": str(lock_path) if lock_path else None,
            "launcher_path": str(launcher_path) if launcher_path else None,
            "pid_file": str(target["pid_file"]) if target.get("pid_file") else None,
            "supervisor_pid_file": str(target["supervisor_pid_file"]) if target.get("supervisor_pid_file") else None,
        },
    }


def _freeze_supervised_process(target: dict[str, Any], freeze_id: str) -> dict[str, Any]:
    grace = float(target.get("grace_seconds", 5.0))
    allow_sigkill = bool(target.get("allow_sigkill", False))

    lock_path = (
        _validate_path(target["lock_path"], name="supervised_process.lock_path", must_exist=False, expect_dir=False, allow_missing_leaf=True)
        if target.get("lock_path") is not None
        else None
    )
    launcher_path = (
        _validate_path(target["launcher_path"], name="supervised_process.launcher_path", must_exist=True, expect_dir=False)
        if target.get("launcher_path") is not None
        else None
    )

    sup_info, sup_b = _resolve_target_process(
        pid_val=target.get("supervisor_pid"),
        pid_file_val=target.get("supervisor_pid_file"),
        match_cmdline=target.get("supervisor_match_cmdline"),
        match_executable=target.get("supervisor_match_executable"),
        role_name="supervised_process.supervisor",
    )
    if sup_b:
        raise FenceError("; ".join(sup_b))

    # 1. Fence launcher executable FIRST so nothing new can spawn while stopping.
    launcher_state = None
    holder = None
    try:
        if launcher_path is not None:
            st = os.lstat(launcher_path)
            orig_mode = stat.S_IMODE(st.st_mode)
            orig_flags = _get_file_flags(st)
            launcher_sha = _sha256_file(launcher_path)
            os.chmod(launcher_path, orig_mode & ~0o111 & ~0o222)
            imm = _set_file_immutable(launcher_path, orig_flags)
            launcher_state = {
                "path": str(launcher_path),
                "dev": st.st_dev,
                "ino": st.st_ino,
                "sha256": launcher_sha,
                "orig_mode": orig_mode,
                "orig_flags": orig_flags,
                "immutable_applied": imm,
            }

        # 2. Stop verified supervisor FIRST so it cannot respawn replacement workers.
        sup_stop = None
        if sup_info is not None:
            sup_stop = _stop_verified_process(
                sup_info["pid"],
                sup_info["lstart"],
                expected_uid=os.geteuid(),
                match_cmdline=target.get("supervisor_match_cmdline"),
                match_executable=target.get("supervisor_match_executable"),
                grace_seconds=grace,
                allow_sigkill=allow_sigkill,
            )

        # 3. Re-read worker PID (in case supervisor spawned a fresh one right before stopping) and stop it.
        wrk_info, wrk_b = _resolve_target_process(
            pid_val=target.get("pid"),
            pid_file_val=target.get("pid_file"),
            match_cmdline=target.get("match_cmdline"),
            match_executable=target.get("match_executable"),
            role_name="supervised_process.worker",
        )
        if wrk_b:
            raise FenceError("; ".join(wrk_b))
        wrk_stop = None
        if wrk_info is not None:
            wrk_stop = _stop_verified_process(
                wrk_info["pid"],
                wrk_info["lstart"],
                expected_uid=os.geteuid(),
                match_cmdline=target.get("match_cmdline"),
                match_executable=target.get("match_executable"),
                grace_seconds=grace,
                allow_sigkill=allow_sigkill,
            )

        # 4. Acquire exclusive flock on lock_path via narrow lock holder to block replacement writers.
        flock_probe = None
        if lock_path is not None:
            token = f"maven-fence-proc-{freeze_id}-{target['target_id']}-{uuid4().hex[:8]}"
            holder = _spawn_lock_holder(lock_paths=[lock_path], token=token)
            flock_probe = _probe_flock_held(lock_path)
            if not flock_probe.get("lock_held"):
                raise FenceError(f"live flock verification failed on {lock_path}: {flock_probe}")

        # 5. Live verify launcher non-executable and no replacement worker alive.
        if launcher_path is not None and os.access(launcher_path, os.X_OK):
            raise FenceError(f"launcher {launcher_path} is still executable after freeze")
        if target.get("pid_file"):
            pf = _validate_path(target["pid_file"], name="pid_file", must_exist=False, expect_dir=False, allow_missing_leaf=True)
            rem_pid = _read_pid_file(pf)
            if rem_pid is not None:
                rem_info = _inspect_process(rem_pid)
                if rem_info is not None and _process_matches_identity(
                    rem_info,
                    expected_uid=os.geteuid(),
                    match_cmdline=target.get("match_cmdline"),
                    match_executable=target.get("match_executable"),
                ):
                    raise FenceError(f"replacement worker PID {rem_pid} is still running")
    except Exception:
        if launcher_state is not None:
            try:
                lp = Path(launcher_state["path"])
                if os.path.lexists(lp) and not stat.S_ISLNK(os.lstat(lp).st_mode):
                    _restore_file_flags(lp, launcher_state["orig_flags"])
                    os.chmod(lp, launcher_state["orig_mode"])
            except OSError:
                pass
        if holder is not None:
            try:
                _stop_lock_holder(holder)
            except Exception:
                pass
        raise

    return {
        "target_id": target["target_id"],
        "kind": "supervised_process",
        "mechanism": "verified_pid_stop+flock_holder+launcher_noexec",
        "status": "frozen",
        "pre_freeze_state": {
            "supervisor": sup_info,
            "worker": wrk_info,
            "pid_file": str(target["pid_file"]) if target.get("pid_file") else None,
            "supervisor_pid_file": str(target["supervisor_pid_file"]) if target.get("supervisor_pid_file") else None,
            "match_cmdline": target.get("match_cmdline"),
            "match_executable": target.get("match_executable"),
            "supervisor_match_cmdline": target.get("supervisor_match_cmdline"),
            "supervisor_match_executable": target.get("supervisor_match_executable"),
            "lock_path": str(lock_path) if lock_path else None,
            "launcher": launcher_state,
        },
        "enforcement": {
            "supervisor_stop": sup_stop,
            "worker_stop": wrk_stop,
            "lock_holder": holder,
        },
        "verification": {
            "flock_probe": flock_probe,
            "launcher_non_executable": launcher_state is not None,
        },
    }


def _verify_supervised_process(frozen_entry: dict[str, Any]) -> dict[str, Any]:
    pre = frozen_entry["pre_freeze_state"]
    enf = frozen_entry["enforcement"]
    failures: list[str] = []

    for role in ("supervisor", "worker"):
        orig = pre.get(role)
        if orig:
            cur = _inspect_process(int(orig["pid"]))
            if cur is not None and cur["lstart"] == orig["lstart"]:
                failures.append(f"{role} PID {orig['pid']} is still alive")

    # Check pid_file for any replacement writer!
    for pf_key, cmd_key, exe_key, role in (
        ("supervisor_pid_file", "supervisor_match_cmdline", "supervisor_match_executable", "supervisor"),
        ("pid_file", "match_cmdline", "match_executable", "worker"),
    ):
        pf_str = pre.get(pf_key)
        if pf_str:
            pf = _validate_path(pf_str, name=pf_key, must_exist=False, expect_dir=False, allow_missing_leaf=True)
            pid = _read_pid_file(pf)
            if pid is not None:
                info = _inspect_process(pid)
                if info is not None and _process_matches_identity(
                    info,
                    expected_uid=os.geteuid(),
                    match_cmdline=pre.get(cmd_key),
                    match_executable=pre.get(exe_key),
                ):
                    failures.append(f"replacement {role} PID {pid} detected via {pf_str}")

    holder = enf.get("lock_holder")
    if pre.get("lock_path"):
        lp = _validate_path(pre["lock_path"], name="lock_path", must_exist=True, expect_dir=False)
        if not holder:
            failures.append("lock_holder missing from freeze receipt")
        else:
            live_h = _inspect_process(int(holder["pid"]))
            if live_h is None or live_h["lstart"] != holder["lstart"] or holder["token"] not in live_h["args"]:
                failures.append("flock lock_holder process is no longer running")
        fp = _probe_flock_held(lp)
        if not fp.get("lock_held"):
            failures.append(f"exclusive flock is no longer held on {lp}")

    launcher = pre.get("launcher")
    if launcher:
        lp = _validate_path(launcher["path"], name="launcher_path", must_exist=True, expect_dir=False)
        st = os.lstat(lp)
        if (st.st_dev, st.st_ino) != (launcher["dev"], launcher["ino"]):
            failures.append(f"launcher inode changed while frozen: {lp}")
        if os.access(lp, os.X_OK) or (stat.S_IMODE(st.st_mode) & 0o111):
            failures.append(f"launcher regained execute permission while frozen: {lp}")
        if launcher.get("immutable_applied") and not (_get_file_flags(st) & getattr(stat, "UF_IMMUTABLE", 0)):
            failures.append(f"launcher UF_IMMUTABLE flag cleared: {lp}")

    return {
        "target_id": frozen_entry["target_id"],
        "kind": "supervised_process",
        "passed": len(failures) == 0,
        "failures": failures,
    }


def _thaw_supervised_process(frozen_entry: dict[str, Any]) -> dict[str, Any]:
    pre = frozen_entry["pre_freeze_state"]
    enf = frozen_entry["enforcement"]

    launcher = pre.get("launcher")
    if launcher:
        lp = _validate_path(launcher["path"], name="launcher_path", must_exist=True, expect_dir=False)
        st = os.lstat(lp)
        if (st.st_dev, st.st_ino) != (launcher["dev"], launcher["ino"]):
            raise FenceError(f"refusing to thaw launcher {lp}: inode changed since freeze")
        _restore_file_flags(lp, int(launcher["orig_flags"]))
        os.chmod(lp, int(launcher["orig_mode"]))

    holder_stop = None
    holder = enf.get("lock_holder")
    if holder:
        holder_stop = _stop_lock_holder(holder)
        if pre.get("lock_path"):
            lp = _validate_path(pre["lock_path"], name="lock_path", must_exist=True, expect_dir=False)
            fp = _probe_flock_held(lp)
            if fp.get("lock_held"):
                raise FenceError(f"lockfile {lp} remained exclusively locked after thaw")

    return {
        "target_id": frozen_entry["target_id"],
        "kind": "supervised_process",
        "status": "thawed",
        "launcher_restored": launcher is not None,
        "holder_stop": holder_stop,
    }


# ---------------------------------------------------------------------------
# Cron schedule file target
# ---------------------------------------------------------------------------


def _cron_line_matches(line: str, patterns: list[str]) -> bool:
    stripped = line.strip()
    if not stripped or stripped.startswith("#"):
        return False
    return any(pat in line for pat in patterns)


def _preflight_cron(target: dict[str, Any]) -> dict[str, Any]:
    cron_path = _validate_path(target.get("cron_path"), name="cron_file.cron_path", must_exist=True, expect_dir=False)
    patterns = target.get("match_entries")
    blockers: list[str] = []
    if not isinstance(patterns, list) or not patterns or not all(isinstance(p, str) and p.strip() for p in patterns):
        blockers.append("cron_file.match_entries must be a non-empty list of non-empty entry substrings")
        patterns = []

    raw = cron_path.read_bytes()
    text = raw.decode("utf-8")
    matched = [ln for ln in text.splitlines() if _cron_line_matches(ln, patterns)]
    st = os.lstat(cron_path)
    return {
        "target_id": target["target_id"],
        "kind": "cron_file",
        "status": "blocked" if blockers else "ready",
        "blockers": blockers,
        "inspection": {
            "cron_path": str(cron_path),
            "dev": st.st_dev,
            "ino": st.st_ino,
            "sha256": _sha256_bytes(raw),
            "active_matching_lines": len(matched),
        },
    }


def _freeze_cron(target: dict[str, Any], freeze_id: str) -> dict[str, Any]:
    cron_path = _validate_path(target.get("cron_path"), name="cron_file.cron_path", must_exist=True, expect_dir=False)
    patterns = target.get("match_entries")
    if not isinstance(patterns, list) or not patterns or not all(isinstance(p, str) and p.strip() for p in patterns):
        raise FenceError("cron_file.match_entries must be a non-empty list of strings")

    st = os.lstat(cron_path)
    orig_mode = stat.S_IMODE(st.st_mode)
    orig_flags = _get_file_flags(st)
    orig_bytes = cron_path.read_bytes()
    orig_sha = _sha256_bytes(orig_bytes)
    orig_text = orig_bytes.decode("utf-8")

    tag = f"{_CRON_TAG_PREFIX}{freeze_id}: "
    new_lines: list[str] = []
    commented = 0
    for line in orig_text.splitlines(keepends=True):
        if _cron_line_matches(line, patterns):
            new_lines.append(tag + line)
            commented += 1
        else:
            new_lines.append(line)
    frozen_bytes = "".join(new_lines).encode("utf-8")
    frozen_sha = _sha256_bytes(frozen_bytes)

    # Write in place via O_NOFOLLOW to preserve inode identity cleanly, then chmod + uchg.
    fd = os.open(cron_path, os.O_WRONLY | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0))
    try:
        _write_all(fd, frozen_bytes)
        os.fsync(fd)
    finally:
        os.close(fd)
    os.chmod(cron_path, 0o400)
    imm = _set_file_immutable(cron_path, orig_flags)

    # Live verify zero active matching lines remain.
    after_text = cron_path.read_text(encoding="utf-8")
    remaining = [ln for ln in after_text.splitlines() if _cron_line_matches(ln, patterns)]
    if remaining:
        raise FenceError(f"cron_file {cron_path} still has active matching lines after freeze")

    return {
        "target_id": target["target_id"],
        "kind": "cron_file",
        "mechanism": "cron_comment_lines+chmod_0400" + ("+darwin_uchg" if imm else ""),
        "status": "frozen",
        "pre_freeze_state": {
            "cron_path": str(cron_path),
            "dev": st.st_dev,
            "ino": st.st_ino,
            "orig_mode": orig_mode,
            "orig_flags": orig_flags,
            "immutable_applied": imm,
            "original_sha256": orig_sha,
            "original_text": orig_text,
            "match_entries": list(patterns),
        },
        "enforcement": {"commented_lines": commented, "frozen_sha256": frozen_sha},
        "verification": {"active_matching_lines": 0, "frozen_sha256_verified": _sha256_file(cron_path) == frozen_sha},
    }


def _verify_cron(frozen_entry: dict[str, Any]) -> dict[str, Any]:
    pre = frozen_entry["pre_freeze_state"]
    enf = frozen_entry["enforcement"]
    cron_path = _validate_path(pre["cron_path"], name="cron_file.cron_path", must_exist=True, expect_dir=False)
    failures: list[str] = []
    st = os.lstat(cron_path)
    if (st.st_dev, st.st_ino) != (pre["dev"], pre["ino"]):
        failures.append("cron_file inode changed while frozen")
    if pre.get("immutable_applied") and not (_get_file_flags(st) & getattr(stat, "UF_IMMUTABLE", 0)):
        failures.append("cron_file UF_IMMUTABLE flag cleared")
    cur_sha = _sha256_file(cron_path)
    if not hmac.compare_digest(cur_sha, enf["frozen_sha256"]):
        failures.append("cron_file content changed while frozen")
    active = [ln for ln in cron_path.read_text(encoding="utf-8").splitlines() if _cron_line_matches(ln, pre["match_entries"])]
    if active:
        failures.append(f"cron_file has {len(active)} active matching schedule line(s)")
    return {
        "target_id": frozen_entry["target_id"],
        "kind": "cron_file",
        "passed": len(failures) == 0,
        "failures": failures,
    }


def _thaw_cron(frozen_entry: dict[str, Any]) -> dict[str, Any]:
    pre = frozen_entry["pre_freeze_state"]
    cron_path = _validate_path(pre["cron_path"], name="cron_file.cron_path", must_exist=True, expect_dir=False)
    st = os.lstat(cron_path)
    if (st.st_dev, st.st_ino) != (pre["dev"], pre["ino"]):
        raise FenceError(f"refusing to thaw cron_file {cron_path}: inode changed since freeze")
    orig_bytes = pre["original_text"].encode("utf-8")
    if not hmac.compare_digest(_sha256_bytes(orig_bytes), pre["original_sha256"]):
        raise FenceError("cron_file recorded pre-freeze content digest mismatch")

    _restore_file_flags(cron_path, int(pre["orig_flags"]))
    os.chmod(cron_path, 0o600)
    fd = os.open(cron_path, os.O_WRONLY | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0))
    try:
        _write_all(fd, orig_bytes)
        os.fsync(fd)
    finally:
        os.close(fd)
    os.chmod(cron_path, int(pre["orig_mode"]))
    if not hmac.compare_digest(_sha256_file(cron_path), pre["original_sha256"]):
        raise FenceError("cron_file restored SHA-256 verification failed")
    return {
        "target_id": frozen_entry["target_id"],
        "kind": "cron_file",
        "status": "thawed",
        "restored_sha256": pre["original_sha256"],
    }


# ---------------------------------------------------------------------------
# Cloud HTTP control endpoint target
# ---------------------------------------------------------------------------


def _cloud_urls(target: dict[str, Any]) -> dict[str, str]:
    base = _require_nonempty_str(target.get("endpoint_url"), "cloud_endpoint.endpoint_url")
    _validate_cloud_url(base)
    if not base.endswith("/"):
        base_slash = base + "/"
    else:
        base_slash = base
    status_p = str(target.get("status_path", "/fence/status")).lstrip("/")
    freeze_p = str(target.get("freeze_path", "/fence/freeze")).lstrip("/")
    thaw_p = str(target.get("thaw_path", "/fence/thaw")).lstrip("/")
    probe_p = str(target.get("write_probe_path", "/write")).lstrip("/")
    urls = {
        "status": urljoin(base_slash, status_p),
        "freeze": urljoin(base_slash, freeze_p),
        "thaw": urljoin(base_slash, thaw_p),
        "write_probe": urljoin(base_slash, probe_p),
    }
    for u in urls.values():
        _validate_cloud_url(u)
    return urls


def _preflight_cloud(target: dict[str, Any], http_client: CloudHttpClient) -> dict[str, Any]:
    urls = _cloud_urls(target)
    try:
        resp = http_client.request("GET", urls["status"])
    except Exception as exc:
        return {
            "target_id": target["target_id"],
            "kind": "cloud_endpoint",
            "status": "blocked",
            "blockers": [f"cloud endpoint unreachable at {urls['status']}: {exc}"],
        }
    if resp.status != 200:
        return {
            "target_id": target["target_id"],
            "kind": "cloud_endpoint",
            "status": "blocked",
            "blockers": [f"cloud endpoint status returned HTTP {resp.status}"],
        }
    data = resp.json()
    if data.get("supports_freeze") is not True:
        return {
            "target_id": target["target_id"],
            "kind": "cloud_endpoint",
            "status": "held_unsupported",
            "reason": "cloud endpoint does not advertise enforceable freeze/thaw support (supports_freeze != true)",
            "blockers": [],
            "inspection": {"status_url": urls["status"], "response": data},
        }
    blockers: list[str] = []
    in_flight = data.get("in_flight_writes", 0)
    if type(in_flight) is not int or in_flight != 0:
        blockers.append(f"cloud endpoint has unsettled in_flight_writes={in_flight!r}")
    return {
        "target_id": target["target_id"],
        "kind": "cloud_endpoint",
        "status": "blocked" if blockers else "ready",
        "blockers": blockers,
        "inspection": {
            "urls": urls,
            "mode": data.get("mode"),
            "writable": data.get("writable"),
            "etag": resp.headers.get("etag") or data.get("etag"),
            "generation": data.get("generation"),
            "in_flight_writes": in_flight,
        },
    }


def _cloud_write_probe(urls: dict[str, str], http_client: CloudHttpClient, freeze_id: str) -> dict[str, Any]:
    resp = http_client.request(
        "POST",
        urls["write_probe"],
        headers={"X-Maven-Fence-Probe": "1"},
        json_body={"probe": True, "freeze_id": freeze_id, "op": "fence_write_probe"},
    )
    rejected = resp.status in _CLOUD_REJECT_STATUSES
    return {
        "status_code": resp.status,
        "write_rejected": rejected,
    }


def _freeze_cloud(
    target: dict[str, Any],
    freeze_id: str,
    scope_digest: str,
    http_client: CloudHttpClient,
) -> dict[str, Any]:
    urls = _cloud_urls(target)
    pre_resp = http_client.request("GET", urls["status"])
    if pre_resp.status != 200:
        raise FenceError(f"cloud status pre-check failed with HTTP {pre_resp.status}")
    pre_data = pre_resp.json()
    if pre_data.get("supports_freeze") is not True:
        raise FenceError("cloud endpoint does not support enforceable freeze")
    if pre_data.get("in_flight_writes", 0) != 0:
        raise FenceError(f"cloud endpoint has in-flight writes: {pre_data.get('in_flight_writes')}")
    pre_etag = pre_resp.headers.get("etag") or pre_data.get("etag")

    headers: dict[str, str] = {}
    if pre_etag:
        headers["If-Match"] = str(pre_etag)
    fr_resp = http_client.request(
        "POST",
        urls["freeze"],
        headers=headers,
        json_body={
            "freeze_id": freeze_id,
            "scope_digest": scope_digest,
            "expected_etag": pre_etag,
        },
    )
    if fr_resp.status not in (200, 202):
        raise FenceError(f"cloud endpoint freeze request failed with HTTP {fr_resp.status}")
    fr_data = fr_resp.json()
    frozen_etag = fr_resp.headers.get("etag") or fr_data.get("etag")

    # Live verify: re-read status AND run real write-rejection probe!
    st_resp = http_client.request("GET", urls["status"])
    if st_resp.status != 200:
        raise FenceError(f"cloud status post-freeze check failed with HTTP {st_resp.status}")
    st_data = st_resp.json()
    if st_data.get("writable") is not False or st_data.get("freeze_id") != freeze_id:
        raise FenceError(f"cloud endpoint did not verify as frozen for freeze_id={freeze_id!r}: {st_data}")

    probe = _cloud_write_probe(urls, http_client, freeze_id)
    if not probe["write_rejected"]:
        raise FenceError(
            f"cloud endpoint write probe was NOT rejected after freeze (HTTP {probe['status_code']})"
        )

    return {
        "target_id": target["target_id"],
        "kind": "cloud_endpoint",
        "mechanism": "cloud_control_freeze+live_write_probe",
        "status": "frozen",
        "pre_freeze_state": {
            "urls": urls,
            "mode": pre_data.get("mode", "ready"),
            "writable": bool(pre_data.get("writable", True)),
            "etag": pre_etag,
            "generation": pre_data.get("generation"),
        },
        "enforcement": {
            "freeze_id": freeze_id,
            "frozen_etag": frozen_etag,
            "mode": st_data.get("mode"),
            "generation": st_data.get("generation"),
        },
        "verification": {
            "status_writable": st_data.get("writable"),
            "write_probe": probe,
        },
    }


def _verify_cloud(frozen_entry: dict[str, Any], http_client: CloudHttpClient) -> dict[str, Any]:
    pre = frozen_entry["pre_freeze_state"]
    enf = frozen_entry["enforcement"]
    urls = pre["urls"]
    freeze_id = enf["freeze_id"]
    failures: list[str] = []

    try:
        st_resp = http_client.request("GET", urls["status"])
        if st_resp.status != 200:
            failures.append(f"cloud status returned HTTP {st_resp.status}")
        else:
            st_data = st_resp.json()
            if st_data.get("writable") is not False:
                failures.append("cloud endpoint reports writable != False while frozen")
            if st_data.get("freeze_id") != freeze_id:
                failures.append(f"cloud endpoint freeze_id mismatch (got {st_data.get('freeze_id')!r})")
    except Exception as exc:
        failures.append(f"cloud status check error: {exc}")

    probe: dict[str, Any] | None = None
    try:
        probe = _cloud_write_probe(urls, http_client, freeze_id)
        if not probe["write_rejected"]:
            failures.append(f"cloud write probe was NOT rejected (HTTP {probe['status_code']})")
    except Exception as exc:
        failures.append(f"cloud write probe error: {exc}")

    return {
        "target_id": frozen_entry["target_id"],
        "kind": "cloud_endpoint",
        "passed": len(failures) == 0,
        "failures": failures,
        "write_probe": probe,
    }


def _thaw_cloud(frozen_entry: dict[str, Any], scope_digest: str, http_client: CloudHttpClient) -> dict[str, Any]:
    pre = frozen_entry["pre_freeze_state"]
    enf = frozen_entry["enforcement"]
    urls = pre["urls"]
    headers: dict[str, str] = {}
    if enf.get("frozen_etag"):
        headers["If-Match"] = str(enf["frozen_etag"])
    resp = http_client.request(
        "POST",
        urls["thaw"],
        headers=headers,
        json_body={
            "freeze_id": enf["freeze_id"],
            "scope_digest": scope_digest,
            "restore_mode": pre.get("mode", "ready"),
            "restore_writable": pre.get("writable", True),
            "expected_etag": enf.get("frozen_etag"),
        },
    )
    if resp.status not in (200, 202):
        raise FenceError(f"cloud endpoint thaw failed with HTTP {resp.status}")

    st_resp = http_client.request("GET", urls["status"])
    if st_resp.status != 200:
        raise FenceError(f"cloud status post-thaw check failed with HTTP {st_resp.status}")
    st_data = st_resp.json()
    if bool(st_data.get("writable")) != bool(pre.get("writable", True)):
        raise FenceError(
            f"cloud endpoint writable state did not return to {pre.get('writable')!r} (got {st_data.get('writable')!r})"
        )
    return {
        "target_id": frozen_entry["target_id"],
        "kind": "cloud_endpoint",
        "status": "thawed",
        "restored_mode": st_data.get("mode"),
        "restored_writable": st_data.get("writable"),
    }


# ---------------------------------------------------------------------------
# Public Orchestration API: preflight, freeze, verify, thaw, status
# ---------------------------------------------------------------------------


def _order_targets(targets: list[dict[str, Any]], order: tuple[str, ...]) -> list[dict[str, Any]]:
    rank = {kind: idx for idx, kind in enumerate(order)}
    return sorted(targets, key=lambda t: (rank.get(t["kind"], len(order)), t["target_id"]))


def preflight(
    scope: dict[str, Any],
    state_dir: str | Path,
    *,
    approval_key: bytes | None = None,
    runner: CommandRunner | None = None,
    http_client: CloudHttpClient | None = None,
    platform_name: str | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Perform verified read-only preflight inspection of every target in an exact approved scope."""
    sdir = _ensure_private_state_dir(state_dir)
    approval = verify_owner_approval(scope, approval_key=approval_key, now=now)
    body = _scope_body(scope)
    cmd_runner = runner or SubprocessRunner()
    cloud_client = http_client or StdlibCloudHttpClient()
    plat = platform_name or sys.platform

    results: list[dict[str, Any]] = []
    blockers: list[dict[str, Any]] = []
    held_unsupported: list[dict[str, Any]] = []
    bound = _bound_services(body["targets"], approval_key)
    service_pids: dict[str, set[int]] = {}

    for target in _order_targets(body["targets"], FREEZE_ORDER):
        tid = target["target_id"]
        kind = target["kind"]
        if kind not in SUPPORTED_TARGET_KINDS:
            entry = {
                "target_id": tid,
                "kind": kind,
                "status": "held_unsupported",
                "reason": f"unsupported writer target kind {kind!r}",
                "blockers": [],
            }
            results.append(entry)
            held_unsupported.append({"target_id": tid, "kind": kind, "reason": entry["reason"]})
            continue

        try:
            if tid in bound:
                inspection = _bound_inspection(target, cmd_runner, plat)
                for database in target["sqlite_targets"]:
                    service_pids.setdefault(database, set()).add(inspection["process"]["pid"])
                entry = dict(target_id=tid, kind=kind, inspection=inspection, status="ready", blockers=[])
            elif kind == "sqlite_db":
                entry = _preflight_sqlite(target, body["targets"], service_pids.get(tid, set()))
            elif kind == "launchd_service":
                entry = _preflight_launchd(target, cmd_runner, plat)
            elif kind == "systemd_service":
                entry = _preflight_systemd(target, cmd_runner, plat)
            elif kind == "supervised_process":
                entry = _preflight_supervised_process(target)
            elif kind == "cron_file":
                entry = _preflight_cron(target)
            elif kind == "cloud_endpoint":
                entry = _preflight_cloud(target, cloud_client)
            else:
                entry = {
                    "target_id": tid,
                    "kind": kind,
                    "status": "held_unsupported",
                    "reason": f"unsupported target kind {kind!r}",
                    "blockers": [],
                }
        except SymlinkError as exc:
            entry = {
                "target_id": tid,
                "kind": kind,
                "status": "blocked",
                "blockers": [f"symlink_forbidden: {exc}"],
            }
        except (FenceError, OSError, subprocess.TimeoutExpired) as exc:
            entry = {
                "target_id": tid,
                "kind": kind,
                "status": "blocked",
                "blockers": [str(exc)],
            }

        results.append(entry)
        if entry["status"] == "held_unsupported":
            held_unsupported.append({"target_id": tid, "kind": kind, "reason": entry.get("reason", "unsupported")})
        for b in entry.get("blockers") or []:
            blockers.append({"target_id": tid, "kind": kind, "blocker": b})

    passed = len(blockers) == 0 and len(held_unsupported) == 0
    preflight_id = f"pf-{uuid4().hex[:16]}"
    receipt = _seal_receipt({
        "schema_version": SCHEMA_VERSION,
        "receipt_type": "preflight",
        "preflight_id": preflight_id,
        "scope_id": approval["scope_id"],
        "scope_digest": approval["scope_digest"],
        "approved_by": approval["approved_by"],
        "approved_at": approval["approved_at"],
        "platform": plat,
        "checked_at": _now_iso(now),
        "passed": passed,
        "status": "ready" if passed else ("held_unsupported" if held_unsupported and not blockers else "blocked"),
        "blockers": blockers,
        "held_unsupported": held_unsupported,
        "targets": results,
    })
    if bound:
        receipt = _seal_receipt(dict(receipt, service_mac=_service_mac(receipt, approval_key)))
    receipt_path = sdir / f"preflight-{preflight_id}.json"
    _atomic_write_json(receipt_path, receipt)
    return {**receipt, "receipt_path": str(receipt_path)}


def freeze(
    scope: dict[str, Any],
    state_dir: str | Path,
    *,
    preflight_id: str,
    approval_key: bytes | None = None,
    runner: CommandRunner | None = None,
    http_client: CloudHttpClient | None = None,
    platform_name: str | None = None,
    rollback_on_failure: bool = False,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Execute enforceable, verified freeze for an exact approved scope after passed preflight."""
    sdir = _ensure_private_state_dir(state_dir)
    approval = verify_owner_approval(scope, approval_key=approval_key, now=now)
    pf_id = _require_safe_id(preflight_id, "preflight_id")
    pf_path = sdir / f"preflight-{pf_id}.json"
    pf = _verify_receipt_digest(_read_json_nofollow(pf_path, name="preflight_receipt"), name="preflight_receipt")
    if pf.get("receipt_type") != "preflight" or pf.get("preflight_id") != pf_id:
        raise PreflightError("invalid preflight receipt identity")
    if not hmac.compare_digest(str(pf.get("scope_digest", "")), approval["scope_digest"]):
        raise PreflightError("preflight receipt scope_digest does not match current scope; re-run preflight")
    if pf.get("passed") is not True or pf.get("blockers") or pf.get("held_unsupported"):
        raise PreflightError("cannot freeze: preflight did not pass cleanly")

    body = _scope_body(scope)
    cmd_runner = runner or SubprocessRunner()
    cloud_client = http_client or StdlibCloudHttpClient()
    plat = platform_name or sys.platform
    freeze_id = f"frz-{uuid4().hex[:16]}"

    ordered_targets = _order_targets(body["targets"], FREEZE_ORDER)
    frozen_entries: list[dict[str, Any]] = []
    failed_entries: list[dict[str, Any]] = []

    bound = _bound_services(body["targets"], approval_key)
    inspected = {e["target_id"]: e["inspection"] for e in pf["targets"] if "inspection" in e}
    if bound:
        _check_service_mac(pf, approval_key)
    receipt_path = sdir / f"freeze-{freeze_id}.json"
    pending = None

    def checkpoint(intent=None, *, final=False):
        nonlocal pending
        pending = intent
        passed = final and not failed_entries and len(frozen_entries) == len(ordered_targets)
        entries = frozen_entries if intent is None else [*frozen_entries, intent]
        state = dict(schema_version=SCHEMA_VERSION, receipt_type="freeze", freeze_id=freeze_id,
                     preflight_id=pf_id, scope_id=approval["scope_id"], scope_digest=approval["scope_digest"],
                     approved_by=approval["approved_by"], approved_at=approval["approved_at"],
                     platform=plat, frozen_at=_now_iso(now), passed=passed,
                     status="frozen" if passed else ("partial_freeze" if entries else "freeze_failed"),
                     frozen_targets=entries, failed_targets=failed_entries)
        if bound:
            state["service_mac"] = _service_mac(state, approval_key)
        sealed = _seal_receipt(state)
        _atomic_write_json(receipt_path, sealed)
        return sealed

    for target in ordered_targets:
        tid = target["target_id"]
        kind = target["kind"]
        try:
            if tid in bound:
                entry = _freeze_bound_service(target, inspected[tid], cmd_runner, plat, checkpoint)
            elif kind == "sqlite_db":
                if bound:
                    db = _validate_path(target["db_path"], name="sqlite_db.db_path").stat()
                    if (db.st_dev, db.st_ino) != (inspected[tid]["dev"], inspected[tid]["ino"]):
                        raise FenceError("SQLite identity changed after preflight")
                entry = _freeze_sqlite(target, freeze_id)
            elif kind == "launchd_service":
                entry = _freeze_launchd(target, cmd_runner, plat)
            elif kind == "systemd_service":
                entry = _freeze_systemd(target, cmd_runner, plat)
            elif kind == "supervised_process":
                entry = _freeze_supervised_process(target, freeze_id)
            elif kind == "cron_file":
                entry = _freeze_cron(target, freeze_id)
            elif kind == "cloud_endpoint":
                entry = _freeze_cloud(target, freeze_id, approval["scope_digest"], cloud_client)
            else:
                raise FenceError(f"unsupported target kind {kind!r}")
            frozen_entries.append(entry)
            if bound:
                checkpoint()
        except Exception as exc:
            failed_entries.append({
                "target_id": tid,
                "kind": kind,
                "status": "freeze_failed",
                "error": str(exc),
            })
            break  # Stop immediately on first target failure.

    receipt = checkpoint(pending, final=True)
    out = {**receipt, "receipt_path": str(receipt_path)}
    if not receipt["passed"] and rollback_on_failure and receipt["frozen_targets"]:
        rb = thaw(
            scope,
            sdir,
            freeze_id,
            approval_key=approval_key,
            runner=cmd_runner,
            http_client=cloud_client,
            platform_name=plat,
            now=now,
        )
        out["rollback"] = rb
    return out


def verify(
    state_dir: str | Path,
    freeze_id: str,
    *,
    scope: dict[str, Any] | None = None,
    runner: CommandRunner | None = None,
    http_client: CloudHttpClient | None = None,
    platform_name: str | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Perform live, independent verification of every frozen target (never trusts receipts/markers)."""
    sdir = _ensure_private_state_dir(state_dir)
    frz_id = _require_safe_id(freeze_id, "freeze_id")
    frz_path = sdir / f"freeze-{frz_id}.json"
    frz = _verify_receipt_digest(_read_json_nofollow(frz_path, name="freeze_receipt"), name="freeze_receipt")
    if frz.get("receipt_type") != "freeze" or frz.get("freeze_id") != frz_id:
        raise FenceError("invalid freeze receipt identity")
    if scope is not None:
        expected_digest = compute_scope_digest(scope)
        if not hmac.compare_digest(expected_digest, str(frz.get("scope_digest", ""))):
            raise ScopeApprovalError("provided scope does not match freeze receipt scope_digest")

    cmd_runner = runner or SubprocessRunner()
    cloud_client = http_client or StdlibCloudHttpClient()
    plat = platform_name or sys.platform

    results: list[dict[str, Any]] = []
    drifted: list[dict[str, Any]] = []
    if not frz.get("passed"):
        drifted.append({"target_id": "_freeze", "failures": [f"original freeze did not pass (status={frz.get('status')})"]})

    for entry in frz.get("frozen_targets") or []:
        kind = entry["kind"]
        try:
            if "target" in entry.get("pre_freeze_state", {}) and kind in ("launchd_service", "systemd_service"):
                res = _verify_bound_service(entry, cmd_runner, plat)
            elif kind == "sqlite_db":
                res = _verify_sqlite(entry)
            elif kind == "launchd_service":
                res = _verify_launchd(entry, cmd_runner, plat)
            elif kind == "systemd_service":
                res = _verify_systemd(entry, cmd_runner, plat)
            elif kind == "supervised_process":
                res = _verify_supervised_process(entry)
            elif kind == "cron_file":
                res = _verify_cron(entry)
            elif kind == "cloud_endpoint":
                res = _verify_cloud(entry, cloud_client)
            else:
                res = {"target_id": entry["target_id"], "kind": kind, "passed": False, "failures": [f"unsupported kind {kind!r}"]}
        except Exception as exc:
            res = {"target_id": entry["target_id"], "kind": kind, "passed": False, "failures": [str(exc)]}
        results.append(res)
        if not res.get("passed"):
            drifted.append({"target_id": entry["target_id"], "kind": kind, "failures": res.get("failures", [])})

    passed = (not drifted and bool(frz.get("frozen_targets")) and frz.get("passed") is True
              and frz.get("status") == "frozen" and not _load_thawed_set(sdir, frz_id))
    verify_id = f"ver-{uuid4().hex[:16]}"
    receipt = _seal_receipt({
        "schema_version": SCHEMA_VERSION,
        "receipt_type": "verify",
        "verify_id": verify_id,
        "freeze_id": frz_id,
        "scope_id": frz["scope_id"],
        "scope_digest": frz["scope_digest"],
        "platform": plat,
        "verified_at": _now_iso(now),
        "live_verified": True,
        "passed": passed,
        "status": "verified_frozen" if passed else "drift_detected",
        "drifted_targets": drifted,
        "targets": results,
    })
    receipt_path = sdir / f"verify-{frz_id}-{verify_id}.json"
    _atomic_write_json(receipt_path, receipt)
    return {**receipt, "receipt_path": str(receipt_path)}


def _load_thawed_set(state_dir: Path, freeze_id: str, service_key=None) -> dict[str, dict[str, Any]]:
    progress_path = state_dir / f"thaw-progress-{freeze_id}.json"
    if not os.path.lexists(progress_path):
        return {}
    doc = _verify_receipt_digest(_read_json_nofollow(progress_path, name="thaw_progress"), name="thaw_progress")
    if doc.get("freeze_id") != freeze_id:
        raise FenceError("thaw_progress freeze_id mismatch")
    if service_key is not None:
        _check_service_mac(doc, service_key)
    return dict(doc.get("thawed_by_target") or {})


def _save_thawed_set(state_dir: Path, freeze_id: str, scope_digest: str, thawed_by_target: dict[str, dict[str, Any]],
                     service_key=None) -> None:
    progress_path = state_dir / f"thaw-progress-{freeze_id}.json"
    doc = _seal_receipt({
        "schema_version": SCHEMA_VERSION,
        "receipt_type": "thaw_progress",
        "freeze_id": freeze_id,
        "scope_digest": scope_digest,
        "updated_at": _now_iso(),
        "thawed_by_target": thawed_by_target,
    })
    if service_key is not None:
        doc = _seal_receipt(dict(doc, service_mac=_service_mac(doc, service_key)))
    _atomic_write_json(progress_path, doc)


def thaw(
    scope: dict[str, Any],
    state_dir: str | Path,
    freeze_id: str,
    *,
    approval_key: bytes | None = None,
    runner: CommandRunner | None = None,
    http_client: CloudHttpClient | None = None,
    platform_name: str | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Reversibly thaw all targets in a freeze, tracking partial failures for safe idempotent retry."""
    sdir = _ensure_private_state_dir(state_dir)
    approval = verify_owner_approval(scope, approval_key=approval_key, now=now)
    frz_id = _require_safe_id(freeze_id, "freeze_id")
    frz_path = sdir / f"freeze-{frz_id}.json"
    frz = _verify_receipt_digest(_read_json_nofollow(frz_path, name="freeze_receipt"), name="freeze_receipt")
    if frz.get("receipt_type") != "freeze" or frz.get("freeze_id") != frz_id:
        raise FenceError("invalid freeze receipt identity")
    if not hmac.compare_digest(approval["scope_digest"], str(frz.get("scope_digest", ""))):
        raise ScopeApprovalError("thaw scope does not match the exact frozen scope_digest")

    cmd_runner = runner or SubprocessRunner()
    cloud_client = http_client or StdlibCloudHttpClient()
    plat = platform_name or sys.platform

    bound = _bound_services(_scope_body(scope)["targets"], approval_key)
    service_key = approval_key if bound else None
    if bound:
        _check_service_mac(frz, service_key)
    prior_thawed = _load_thawed_set(sdir, frz_id, service_key)
    frozen_targets = list(frz.get("frozen_targets") or [])
    ordered_frozen = _order_targets(frozen_targets, THAW_ORDER)
    # Do not release a database lock under an already drifted service fence.
    for entry in ordered_frozen:
        if entry["target_id"] in bound and entry["target_id"] not in prior_thawed and entry["status"] == "frozen":
            _verify_bound_service(entry, cmd_runner, plat)

    thawed_this_run: list[dict[str, Any]] = []
    already_thawed: list[str] = []
    failed_targets: list[dict[str, Any]] = []

    for entry in ordered_frozen:
        tid = entry["target_id"]
        kind = entry["kind"]
        resume = prior_thawed.get(tid, {}).get("status") == "thawing"
        if tid in prior_thawed and not resume:
            already_thawed.append(tid)
            continue
        try:
            if tid in bound:
                if failed_targets:
                    raise FenceError("keep service stopped until previous thaw failures are resolved")
                if not resume:
                    if entry["status"] == "frozen":
                        _verify_bound_service(entry, cmd_runner, plat)
                    prior_thawed[tid] = {"status": "thawing"}
                    _save_thawed_set(sdir, frz_id, approval["scope_digest"], prior_thawed, service_key)
                res = _thaw_bound_service(entry, cmd_runner, plat, resume)
            elif kind == "sqlite_db":
                res = _thaw_sqlite(entry)
            elif kind == "launchd_service":
                res = _thaw_launchd(entry, cmd_runner, plat)
            elif kind == "systemd_service":
                res = _thaw_systemd(entry, cmd_runner, plat)
            elif kind == "supervised_process":
                res = _thaw_supervised_process(entry)
            elif kind == "cron_file":
                res = _thaw_cron(entry)
            elif kind == "cloud_endpoint":
                res = _thaw_cloud(entry, approval["scope_digest"], cloud_client)
            else:
                raise FenceError(f"unsupported target kind {kind!r}")
            prior_thawed[tid] = res
            thawed_this_run.append(res)
            # Persist progress immediately after each target so partial failures never lose state.
            _save_thawed_set(sdir, frz_id, approval["scope_digest"], prior_thawed, service_key)
        except Exception as exc:
            failed_targets.append({
                "target_id": tid,
                "kind": kind,
                "status": "thaw_failed",
                "error": str(exc),
            })

    all_ids = [e["target_id"] for e in ordered_frozen]
    thawed_ids = sorted(tid for tid, item in prior_thawed.items() if item.get("status") != "thawing")
    remaining_fenced = sorted(set(all_ids) - set(thawed_ids))

    if not remaining_fenced and not failed_targets:
        status_val = "thawed"
        passed = True
    elif thawed_ids and remaining_fenced:
        status_val = "partial_failure"
        passed = False
    else:
        status_val = "thaw_failed"
        passed = False

    thaw_id = f"thw-{uuid4().hex[:16]}"
    receipt = _seal_receipt({
        "schema_version": SCHEMA_VERSION,
        "receipt_type": "thaw",
        "thaw_id": thaw_id,
        "freeze_id": frz_id,
        "scope_id": approval["scope_id"],
        "scope_digest": approval["scope_digest"],
        "approved_by": approval["approved_by"],
        "platform": plat,
        "thawed_at": _now_iso(now),
        "passed": passed,
        "status": status_val,
        "thawed_target_ids": thawed_ids,
        "already_thawed_target_ids": sorted(already_thawed),
        "remaining_fenced_target_ids": remaining_fenced,
        "thawed_this_run": thawed_this_run,
        "failed_targets": failed_targets,
    })
    receipt_path = sdir / f"thaw-{frz_id}-{thaw_id}.json"
    _atomic_write_json(receipt_path, receipt)
    return {**receipt, "receipt_path": str(receipt_path)}


def status(state_dir: str | Path, *, freeze_id: str | None = None) -> dict[str, Any]:
    """Read recorded receipts from state_dir. Explicitly does NOT constitute live freeze proof."""
    sdir = _ensure_private_state_dir(state_dir)
    if freeze_id is not None:
        frz_id = _require_safe_id(freeze_id, "freeze_id")
        frz = _verify_receipt_digest(_read_json_nofollow(sdir / f"freeze-{frz_id}.json", name="freeze_receipt"))
        verifies = [
            _verify_receipt_digest(_read_json_nofollow(p, name="verify_receipt"))
            for p in sorted(sdir.glob(f"verify-{frz_id}-*.json"))
        ]
        thaws = [
            _verify_receipt_digest(_read_json_nofollow(p, name="thaw_receipt"))
            for p in sorted(sdir.glob(f"thaw-{frz_id}-*.json"))
        ]
        progress = _load_thawed_set(sdir, frz_id)
        return {
            "freeze_id": frz_id,
            "live_verified": False,
            "notice": "Recorded receipts only; run verify for live enforcement proof.",
            "freeze": frz,
            "verify_count": len(verifies),
            "latest_verify": verifies[-1] if verifies else None,
            "thaw_count": len(thaws),
            "latest_thaw": thaws[-1] if thaws else None,
            "thawed_target_ids": sorted(tid for tid, item in progress.items() if item.get("status") != "thawing"),
        }

    preflights = sorted(p.name for p in sdir.glob("preflight-*.json"))
    freezes = sorted(p.name for p in sdir.glob("freeze-*.json"))
    return {
        "state_dir": str(sdir),
        "live_verified": False,
        "notice": "Recorded receipts only; run verify for live enforcement proof.",
        "preflight_receipts": preflights,
        "freeze_receipts": freezes,
    }


# ---------------------------------------------------------------------------
# Signed Host Readiness Attestation (on-host) & Independent Off-Device Validation
# ---------------------------------------------------------------------------

_ATTESTATION_REQUIRED_KEYS = frozenset({
    "schema_version",
    "attestation_type",
    "attestation_id",
    "run_id",
    "manifest",
    "device_id",
    "freeze_id",
    "freeze_receipt_digest",
    "frozen_at",
    "verify_id",
    "verify_receipt_digest",
    "scope_id",
    "scope_digest",
    "approved_by",
    "approved_at",
    "operator",
    "rollback_decision_maker",
    "rollback_limit",
    "change_window",
    "platform",
    "issued_at",
    "expires_at",
    "ttl_seconds",
    "live_verified",
    "approved_target_ids",
    "verified_target_ids",
    "verified_targets",
    "sqlite_target_ids",
    "process_stop_authority_target_ids",
    "readonly_snapshots",
    "signature_alg",
    "signature_domain",
    "signature",
})


def _sign_host_attestation(body: dict[str, Any], approval_key: bytes) -> str:
    domain = (_ATTESTATION_SIG_DOMAIN + ":").encode("ascii")
    return hmac.new(approval_key, domain + _canonical_bytes(body), hashlib.sha256).hexdigest()


def _has_actual_process_stop_authority(
    scope_target: dict[str, Any],
    frozen_entry: dict[str, Any],
) -> bool:
    kind = scope_target["kind"]
    enf = frozen_entry.get("enforcement") or {}
    ver = frozen_entry.get("verification") or {}
    if kind == "launchd_service":
        return (
            enf.get("disabled") is True
            and ver.get("disabled_verified") is True
            and ver.get("unloaded_verified") is True
        )
    if kind == "systemd_service":
        mask = "fragment_masked" if "sqlite_targets" in scope_target else "masked_runtime"
        return enf.get(mask) is True and enf.get("stopped") is True
    if kind == "supervised_process":
        has_proc_selector = bool(
            (scope_target.get("pid") is not None or scope_target.get("pid_file") is not None)
            and (scope_target.get("match_cmdline") or scope_target.get("match_executable"))
        ) or bool(
            (scope_target.get("supervisor_pid") is not None or scope_target.get("supervisor_pid_file") is not None)
            and (scope_target.get("supervisor_match_cmdline") or scope_target.get("supervisor_match_executable"))
        )
        has_replacement_block = bool(
            (enf.get("lock_holder") and (ver.get("flock_probe") or {}).get("lock_held") is True)
            or ver.get("launcher_non_executable") is True
        )
        return has_proc_selector and has_replacement_block
    return False


def attest_host(
    scope: dict[str, Any],
    state_dir: str | Path,
    freeze_id: str,
    *,
    run_id: str,
    manifest: str,
    device_id: str,
    approval_key: bytes,
    ttl_seconds: int = MAX_ATTESTATION_TTL_SECONDS,
    runner: CommandRunner | None = None,
    http_client: CloudHttpClient | None = None,
    platform_name: str | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Produce a short-lived HMAC-SHA256 signed host readiness attestation.

    Requires:
    - Operator HMAC secret ``approval_key`` (>= 32 bytes) authenticating both
      the exact owner approval and the emitted attestation.
    - Valid ``change_window``, ``rollback_decision_maker``, and ``rollback_limit``
      bound inside the approved scope.
    - Fresh live independent ``verify()`` with exact 1-to-1 target completeness
      across approved scope, freeze receipt, and live verification (zero omissions).
    - At least one verified ``sqlite_db`` target with preserved read-only snapshot
      evidence AND at least one verified target with actual process stop authority.
    - Expiry strictly <= 180 seconds (3 minutes) and never beyond ``change_window``.
    """
    key = _require_approval_key(approval_key)
    rid = _require_safe_id(run_id, "run_id")
    man = _require_hex64(manifest, "manifest")
    did = _require_safe_id(device_id, "device_id")
    frz_id = _require_safe_id(freeze_id, "freeze_id")

    if type(ttl_seconds) is not int or ttl_seconds <= 0 or ttl_seconds > MAX_ATTESTATION_TTL_SECONDS:
        raise HostAttestationError(
            f"ttl_seconds must be an integer in 1..{MAX_ATTESTATION_TTL_SECONDS} (got {ttl_seconds!r})"
        )

    current = _now_utc(now)
    sdir = _ensure_private_state_dir(state_dir)

    # 1. Verify exact owner approval authenticated with the operator key.
    approval = verify_owner_approval(scope, approval_key=key, now=current)
    body = _scope_body(scope)

    # 2. Enforce mandatory production cutover governance fields in approved scope.
    if "change_window" not in body:
        raise HostAttestationError("scope.change_window is required for host readiness attestation")
    if "rollback_decision_maker" not in body:
        raise HostAttestationError("scope.rollback_decision_maker is required for host readiness attestation")
    if "rollback_limit" not in body:
        raise HostAttestationError("scope.rollback_limit is required for host readiness attestation")

    cw = body["change_window"]
    cw_start = _parse_iso(cw["not_before"], "scope.change_window.not_before")
    cw_end = _parse_iso(cw["not_after"], "scope.change_window.not_after")
    if current < cw_start or current >= cw_end:
        raise HostAttestationError("current time is outside scope.change_window")

    rb_limit = body["rollback_limit"]
    if "rollback_deadline" in rb_limit:
        rb_deadline = _parse_iso(rb_limit["rollback_deadline"], "scope.rollback_limit.rollback_deadline")
        if current >= rb_deadline:
            raise HostAttestationError("scope.rollback_limit.rollback_deadline has already passed")

    # 3. Verify intact freeze receipt and confirm zero targets have been thawed.
    frz_path = sdir / f"freeze-{frz_id}.json"
    frz = _verify_receipt_digest(_read_json_nofollow(frz_path, name="freeze_receipt"), name="freeze_receipt")
    if frz.get("receipt_type") != "freeze" or frz.get("freeze_id") != frz_id:
        raise HostAttestationError("invalid freeze receipt identity")
    if frz.get("passed") is not True or frz.get("status") != "frozen" or frz.get("failed_targets"):
        raise HostAttestationError(f"freeze {frz_id} is not cleanly frozen (status={frz.get('status')!r})")
    if not hmac.compare_digest(str(frz.get("scope_digest", "")), approval["scope_digest"]):
        raise HostAttestationError("freeze receipt scope_digest does not match approved scope")
    if frz.get("scope_id") != approval["scope_id"]:
        raise HostAttestationError("freeze receipt scope_id does not match approved scope")
    if _bound_services(body["targets"], key):
        _check_service_mac(frz, key)
    thawed_so_far = _load_thawed_set(sdir, frz_id)
    if thawed_so_far:
        raise HostAttestationError(
            f"cannot attest host: freeze {frz_id} already has thawed target(s): {sorted(thawed_so_far)}"
        )

    # 4. Run live independent verification probes right now (never trust markers/receipts).
    ver = verify(
        sdir,
        frz_id,
        scope=scope,
        runner=runner,
        http_client=http_client,
        platform_name=platform_name,
        now=current,
    )
    if ver.get("live_verified") is not True or ver.get("passed") is not True or ver.get("drifted_targets"):
        raise HostAttestationError(
            f"live verification failed for freeze {frz_id}: {ver.get('drifted_targets')}"
        )

    # 5. Enforce exact target completeness (zero omissions, zero extras, matching kinds).
    scope_by_id = {t["target_id"]: t for t in body["targets"]}
    frozen_by_id = {e["target_id"]: e for e in (frz.get("frozen_targets") or [])}
    ver_by_id = {t["target_id"]: t for t in (ver.get("targets") or [])}

    approved_ids = sorted(approval["approved_target_ids"])
    scope_ids = sorted(scope_by_id.keys())
    frozen_ids = sorted(frozen_by_id.keys())
    verified_ids = sorted(tid for tid, vt in ver_by_id.items() if vt.get("passed") is True)

    if not (approved_ids and approved_ids == scope_ids == frozen_ids == verified_ids):
        raise HostAttestationError(
            "target completeness check failed: approved, frozen, and live-verified target IDs must match identically"
        )
    if len(ver_by_id) != len(ver.get("targets") or []) or len(frozen_by_id) != len(frz.get("frozen_targets") or []):
        raise HostAttestationError("duplicate target_id detected in freeze or verification receipts")

    verified_targets_summary: list[dict[str, Any]] = []
    sqlite_ids: list[str] = []
    process_stop_ids: list[str] = []
    readonly_snapshots: list[dict[str, Any]] = []

    for tid in verified_ids:
        stgt = scope_by_id[tid]
        fent = frozen_by_id[tid]
        vent = ver_by_id[tid]
        kind = stgt["kind"]
        if fent.get("kind") != kind or vent.get("kind") != kind:
            raise HostAttestationError(f"target {tid!r} kind mismatch across scope, freeze, and verify")

        verified_targets_summary.append({
            "target_id": tid,
            "kind": kind,
            "mechanism": str(fent.get("mechanism") or ""),
            "passed": True,
        })

        if kind == "sqlite_db":
            ro = vent.get("readonly_export") or {}
            wp = vent.get("write_probe") or {}
            snap_sha = vent.get("sha256")
            if ro.get("readonly_export_ok") is not True:
                raise HostAttestationError(f"sqlite_db target {tid!r} did not preserve read-only snapshot access")
            if wp.get("write_blocked") is not True:
                raise HostAttestationError(f"sqlite_db target {tid!r} write-rejection probe did not prove blocked")
            _require_hex64(snap_sha, f"sqlite_db[{tid}].sha256")
            sqlite_ids.append(tid)
            readonly_snapshots.append({
                "target_id": tid,
                "path_sha256": _sha256_bytes(os.fsencode(stgt["db_path"])),
                "sha256": snap_sha,
                "data_version": int(ro["data_version"]),
                "schema_version": int(ro["schema_version"]),
                "journal_mode": str(ro["journal_mode"]),
                "table_count": int(ro["table_count"]),
                "readonly_export_ok": True,
                "write_blocked": True,
            })

        if kind in PROCESS_STOP_AUTHORITY_KINDS and _has_actual_process_stop_authority(stgt, fent):
            process_stop_ids.append(tid)

    # 6. Enforce at least one sqlite_db AND actual process stop authority.
    if not sqlite_ids:
        raise HostAttestationError("host readiness requires at least one verified sqlite_db target")
    if not process_stop_ids:
        raise HostAttestationError(
            "host readiness requires at least one verified target with actual process stop authority "
            "(launchd_service, systemd_service, or supervised_process with verified PID targeting)"
        )

    # 7. Bind short-lived expiry (<= 180s and never beyond approved change_window).
    expires_at = min(current + timedelta(seconds=ttl_seconds), cw_end)
    if expires_at <= current:
        raise HostAttestationError("remaining change_window is insufficient to issue a valid attestation")
    effective_ttl = int((expires_at - current).total_seconds())
    if effective_ttl <= 0 or effective_ttl > MAX_ATTESTATION_TTL_SECONDS:
        raise HostAttestationError("computed attestation expiry exceeds 3-minute maximum")

    attestation_id = f"hatt-{uuid4().hex[:16]}"
    unsigned_body: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "attestation_type": _ATTESTATION_TYPE,
        "attestation_id": attestation_id,
        "run_id": rid,
        "manifest": man,
        "device_id": did,
        "freeze_id": frz_id,
        "freeze_receipt_digest": _require_hex64(frz["receipt_digest"], "freeze.receipt_digest"),
        "frozen_at": frz["frozen_at"],
        "verify_id": _require_safe_id(ver["verify_id"], "verify.verify_id"),
        "verify_receipt_digest": _require_hex64(ver["receipt_digest"], "verify.receipt_digest"),
        "scope_id": approval["scope_id"],
        "scope_digest": _require_hex64(approval["scope_digest"], "scope_digest"),
        "approved_by": approval["approved_by"],
        "approved_at": approval["approved_at"],
        "operator": body["operator"],
        "rollback_decision_maker": body["rollback_decision_maker"],
        "rollback_limit": rb_limit,
        "change_window": cw,
        "platform": str(ver["platform"]),
        "issued_at": current.isoformat(),
        "expires_at": expires_at.isoformat(),
        "ttl_seconds": effective_ttl,
        "live_verified": True,
        "approved_target_ids": approved_ids,
        "verified_target_ids": verified_ids,
        "verified_targets": verified_targets_summary,
        "sqlite_target_ids": sorted(sqlite_ids),
        "process_stop_authority_target_ids": sorted(process_stop_ids),
        "readonly_snapshots": readonly_snapshots,
        "signature_alg": _ATTESTATION_SIG_ALG,
        "signature_domain": _ATTESTATION_SIG_DOMAIN,
    }
    signature = _sign_host_attestation(unsigned_body, key)
    signed = {**unsigned_body, "signature": signature}

    # Persist an audit copy inside state_dir without mutating the signed return dict.
    _atomic_write_json(sdir / f"attest-{frz_id}-{attestation_id}.json", signed)
    return signed


def validate_host(
    attestation: dict[str, Any],
    *,
    run_id: str,
    manifest: str,
    device_id: str,
    approval_key: bytes,
    expected_scope_digest: str | None = None,
    expected_freeze_id: str | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Independently validate a signed host readiness attestation off-device.

    Performs zero local filesystem or host OS queries. Raises
    ``HostAttestationError`` (or ``ScopeApprovalError`` / ``FenceError``) on
    any signature, binding, completeness, authority, snapshot, or expiry failure.
    """
    key = _require_approval_key(approval_key)
    rid = _require_safe_id(run_id, "run_id")
    man = _require_hex64(manifest, "manifest")
    did = _require_safe_id(device_id, "device_id")

    if not isinstance(attestation, dict):
        raise HostAttestationError("attestation must be a JSON object")
    _check_no_secrets_or_caller_booleans(attestation, context="attestation")

    missing = _ATTESTATION_REQUIRED_KEYS - set(attestation.keys())
    extra = set(attestation.keys()) - _ATTESTATION_REQUIRED_KEYS
    if missing:
        raise HostAttestationError(f"attestation missing required fields: {sorted(missing)}")
    if extra:
        raise HostAttestationError(f"attestation contains unexpected fields: {sorted(extra)}")

    if attestation.get("schema_version") != SCHEMA_VERSION:
        raise HostAttestationError(f"unsupported attestation schema_version: {attestation.get('schema_version')!r}")
    if attestation.get("attestation_type") != _ATTESTATION_TYPE:
        raise HostAttestationError(f"unexpected attestation_type: {attestation.get('attestation_type')!r}")
    if attestation.get("signature_alg") != _ATTESTATION_SIG_ALG:
        raise HostAttestationError(f"unsupported signature_alg: {attestation.get('signature_alg')!r}")
    if attestation.get("signature_domain") != _ATTESTATION_SIG_DOMAIN:
        raise HostAttestationError(f"unexpected signature_domain: {attestation.get('signature_domain')!r}")

    claimed_sig = attestation.get("signature")
    if not isinstance(claimed_sig, str) or not _HEX64_RE.match(claimed_sig):
        raise HostAttestationError("attestation signature must be a 64-character lowercase hex digest")

    # 1. Verify HMAC-SHA256 signature BEFORE trusting any payload field.
    unsigned_body = {k: v for k, v in attestation.items() if k != "signature"}
    expected_sig = _sign_host_attestation(unsigned_body, key)
    if not hmac.compare_digest(claimed_sig, expected_sig):
        raise HostAttestationError("attestation HMAC-SHA256 signature verification failed")

    # 2. Verify exact bindings (run_id, 64-hex manifest, device_id, freeze_id, digests).
    _require_safe_id(attestation["attestation_id"], "attestation.attestation_id")
    frz_id = _require_safe_id(attestation["freeze_id"], "attestation.freeze_id")
    _require_safe_id(attestation["verify_id"], "attestation.verify_id")
    _require_safe_id(attestation["scope_id"], "attestation.scope_id")
    scope_digest = _require_hex64(attestation["scope_digest"], "attestation.scope_digest")
    _require_hex64(attestation["freeze_receipt_digest"], "attestation.freeze_receipt_digest")
    _require_hex64(attestation["verify_receipt_digest"], "attestation.verify_receipt_digest")

    if not hmac.compare_digest(str(attestation["run_id"]), rid):
        raise HostAttestationError("attestation run_id does not match expected run_id")
    if not hmac.compare_digest(_require_hex64(attestation["manifest"], "attestation.manifest"), man):
        raise HostAttestationError("attestation manifest does not match expected candidate manifest")
    if not hmac.compare_digest(str(attestation["device_id"]), did):
        raise HostAttestationError("attestation device_id does not match expected device_id")
    if expected_scope_digest is not None:
        exp_sd = _require_hex64(expected_scope_digest, "expected_scope_digest")
        if not hmac.compare_digest(scope_digest, exp_sd):
            raise HostAttestationError("attestation scope_digest does not match expected_scope_digest")
    if expected_freeze_id is not None:
        exp_fid = _require_safe_id(expected_freeze_id, "expected_freeze_id")
        if not hmac.compare_digest(frz_id, exp_fid):
            raise HostAttestationError("attestation freeze_id does not match expected_freeze_id")

    # 3. Verify expiry (<= 3 minutes), clock bounds, change_window, and rollback governance.
    current = _now_utc(now)
    issued_at = _parse_iso(attestation["issued_at"], "attestation.issued_at")
    expires_at = _parse_iso(attestation["expires_at"], "attestation.expires_at")
    if expires_at <= issued_at:
        raise HostAttestationError("attestation expires_at must be after issued_at")
    ttl_val = attestation["ttl_seconds"]
    if type(ttl_val) is not int or ttl_val <= 0 or ttl_val > MAX_ATTESTATION_TTL_SECONDS:
        raise HostAttestationError(f"attestation ttl_seconds exceeds {MAX_ATTESTATION_TTL_SECONDS}s limit")
    if (expires_at - issued_at) > timedelta(seconds=MAX_ATTESTATION_TTL_SECONDS):
        raise HostAttestationError("attestation validity window exceeds 3-minute maximum")
    if issued_at > current + timedelta(seconds=_ATTESTATION_CLOCK_SKEW_SECONDS):
        raise HostAttestationError("attestation issued_at is in the future")
    if current > expires_at:
        raise HostAttestationError("attestation has expired")

    cw = _require_dict(attestation["change_window"], "attestation.change_window")
    if set(cw.keys()) != {"not_before", "not_after"}:
        raise HostAttestationError("attestation.change_window must contain exact not_before and not_after")
    cw_start = _parse_iso(cw["not_before"], "attestation.change_window.not_before")
    cw_end = _parse_iso(cw["not_after"], "attestation.change_window.not_after")
    if cw_end <= cw_start:
        raise HostAttestationError("attestation.change_window is inverted")
    if current < cw_start or current > cw_end:
        raise HostAttestationError("current time is outside attested change_window")
    if expires_at > cw_end:
        raise HostAttestationError("attestation expires_at exceeds approved change_window.not_after")

    approved_by = _require_nonempty_str(attestation["approved_by"], "attestation.approved_by")
    _parse_iso(attestation["approved_at"], "attestation.approved_at")
    _require_nonempty_str(attestation["operator"], "attestation.operator")
    rb_maker = _require_nonempty_str(attestation["rollback_decision_maker"], "attestation.rollback_decision_maker")
    rb_limit = _normalize_rollback_limit(attestation["rollback_limit"], name="attestation.rollback_limit")
    if "rollback_deadline" in rb_limit:
        rb_deadline = _parse_iso(rb_limit["rollback_deadline"], "attestation.rollback_limit.rollback_deadline")
        if current >= rb_deadline:
            raise HostAttestationError("attested rollback_deadline has passed")

    # 4. Verify live verification flag, exact target completeness, and required authorities.
    if attestation["live_verified"] is not True:
        raise HostAttestationError("attestation does not confirm live independent verification")

    approved_ids = attestation["approved_target_ids"]
    verified_ids = attestation["verified_target_ids"]
    if (
        not isinstance(approved_ids, list)
        or not isinstance(verified_ids, list)
        or not approved_ids
        or not all(isinstance(x, str) and _SAFE_ID_RE.match(x) for x in approved_ids)
        or len(approved_ids) != len(set(approved_ids))
        or sorted(approved_ids) != approved_ids
        or approved_ids != verified_ids
    ):
        raise HostAttestationError("attestation target completeness check failed")

    verified_targets = attestation["verified_targets"]
    if not isinstance(verified_targets, list) or len(verified_targets) != len(verified_ids):
        raise HostAttestationError("attestation verified_targets count does not match verified_target_ids")

    vt_by_id: dict[str, dict[str, Any]] = {}
    for idx, item in enumerate(verified_targets):
        _require_dict(item, f"attestation.verified_targets[{idx}]")
        if set(item.keys()) != {"target_id", "kind", "mechanism", "passed"}:
            raise HostAttestationError(f"unexpected fields in verified_targets[{idx}]")
        tid = _require_safe_id(item["target_id"], f"verified_targets[{idx}].target_id")
        if tid in vt_by_id:
            raise HostAttestationError(f"duplicate target_id {tid!r} in verified_targets")
        if item["kind"] not in SUPPORTED_TARGET_KINDS:
            raise HostAttestationError(f"unsupported target kind {item['kind']!r} in attestation")
        if item["passed"] is not True:
            raise HostAttestationError(f"target {tid!r} did not pass live verification")
        _require_nonempty_str(item["mechanism"], f"verified_targets[{idx}].mechanism")
        vt_by_id[tid] = item

    if sorted(vt_by_id.keys()) != verified_ids:
        raise HostAttestationError("verified_targets IDs do not identically match verified_target_ids")

    sqlite_ids = attestation["sqlite_target_ids"]
    expected_sqlite_ids = sorted(tid for tid, vt in vt_by_id.items() if vt["kind"] == "sqlite_db")
    if not expected_sqlite_ids or sqlite_ids != expected_sqlite_ids:
        raise HostAttestationError("attestation must include at least one verified sqlite_db target matching verified_targets")

    proc_ids = attestation["process_stop_authority_target_ids"]
    if (
        not isinstance(proc_ids, list)
        or not proc_ids
        or len(proc_ids) != len(set(proc_ids))
        or sorted(proc_ids) != proc_ids
        or not all(tid in vt_by_id and vt_by_id[tid]["kind"] in PROCESS_STOP_AUTHORITY_KINDS for tid in proc_ids)
    ):
        raise HostAttestationError("attestation lacks verified process stop authority target(s)")

    # 5. Verify preserved read-only snapshots cover every sqlite_db target cleanly.
    snapshots = attestation["readonly_snapshots"]
    if not isinstance(snapshots, list) or len(snapshots) != len(expected_sqlite_ids):
        raise HostAttestationError("readonly_snapshots must cover every verified sqlite_db target")
    snap_ids: list[str] = []
    for idx, snap in enumerate(snapshots):
        _require_dict(snap, f"attestation.readonly_snapshots[{idx}]")
        req_snap_keys = {
            "target_id",
            "path_sha256",
            "sha256",
            "data_version",
            "schema_version",
            "journal_mode",
            "table_count",
            "readonly_export_ok",
            "write_blocked",
        }
        if set(snap.keys()) != req_snap_keys:
            raise HostAttestationError(f"invalid readonly_snapshots[{idx}] schema")
        tid = _require_safe_id(snap["target_id"], f"readonly_snapshots[{idx}].target_id")
        _require_hex64(snap["sha256"], f"readonly_snapshots[{idx}].sha256")
        _require_hex64(snap["path_sha256"], f"readonly_snapshots[{idx}].path_sha256")
        if snap["readonly_export_ok"] is not True or snap["write_blocked"] is not True:
            raise HostAttestationError(f"sqlite_db snapshot {tid!r} did not preserve read-only access with write block")
        snap_ids.append(tid)
    if sorted(snap_ids) != expected_sqlite_ids:
        raise HostAttestationError("readonly_snapshots target IDs do not match verified sqlite_db targets")

    return {
        "valid": True,
        "attestation_id": attestation["attestation_id"],
        "run_id": rid,
        "manifest": man,
        "device_id": did,
        "freeze_id": frz_id,
        "freeze_receipt_digest": attestation["freeze_receipt_digest"],
        "verify_id": attestation["verify_id"],
        "verify_receipt_digest": attestation["verify_receipt_digest"],
        "scope_id": attestation["scope_id"],
        "scope_digest": scope_digest,
        "approved_by": approved_by,
        "rollback_decision_maker": rb_maker,
        "rollback_limit": rb_limit,
        "change_window": cw,
        "platform": attestation["platform"],
        "issued_at": attestation["issued_at"],
        "expires_at": attestation["expires_at"],
        "verified_target_ids": list(verified_ids),
        "sqlite_target_ids": list(expected_sqlite_ids),
        "process_stop_authority_target_ids": list(proc_ids),
        "readonly_snapshots": list(snapshots),
    }


# ---------------------------------------------------------------------------
# Internal helper subprocess entrypoints (_hold-lock, _probe-sqlite, _probe-flock)
# ---------------------------------------------------------------------------


def _run_hold_lock(sqlite_db: str | None, lock_files: list[str], token: str) -> int:
    stop = False

    def _on_sig(_signum: int, _frame: Any) -> None:
        nonlocal stop
        stop = True

    signal.signal(signal.SIGTERM, _on_sig)
    signal.signal(signal.SIGINT, _on_sig)

    conn: sqlite3.Connection | None = None
    open_fds: list[int] = []
    meta: dict[str, Any] = {"ready": True, "pid": os.getpid(), "token": token}
    try:
        for lf in lock_files:
            lp = _validate_path(lf, name="lock_file", must_exist=False, expect_dir=False, allow_missing_leaf=True)
            fd = os.open(lp, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
            open_fds.append(fd)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise FenceError(f"lock_file already held by another writer: {lp}") from exc

        if sqlite_db is not None:
            dbp = _validate_path(sqlite_db, name="sqlite_db", must_exist=True, expect_dir=False)
            st = os.lstat(dbp)
            conn = sqlite3.connect(str(dbp), isolation_level=None, timeout=1.0)
            jm = str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
            if jm == "wal":
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            conn.execute("BEGIN IMMEDIATE")
            meta.update({
                "db_path": str(dbp),
                "dev": st.st_dev,
                "ino": st.st_ino,
                "journal_mode": jm,
            })

        sys.stdout.write(json.dumps(meta, sort_keys=True) + "\n")
        sys.stdout.flush()

        # Detach stdio so parent reading one readiness line never blocks waiting on EOF.
        devnull = os.open(os.devnull, os.O_RDWR)
        try:
            for fd_std in (0, 1, 2):
                os.dup2(devnull, fd_std)
        finally:
            os.close(devnull)

        while not stop:
            time.sleep(0.05)
        return 0
    except Exception as exc:
        try:
            sys.stdout.write(json.dumps({"ready": False, "error": str(exc)}) + "\n")
            sys.stdout.flush()
        except Exception:
            pass
        return 2
    finally:
        if conn is not None:
            try:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
            except Exception:
                pass
            try:
                conn.close()
            except Exception:
                pass
        for fd in open_fds:
            try:
                os.close(fd)
            except OSError:
                pass


def _run_probe_sqlite(db_path_str: str) -> int:
    dbp = _validate_path(db_path_str, name="db_path", must_exist=True, expect_dir=False)
    conn = sqlite3.connect(str(dbp), isolation_level=None, timeout=0.15)
    try:
        uv = int(conn.execute("PRAGMA user_version").fetchone()[0])
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(f"PRAGMA user_version = {uv}")
        conn.execute("ROLLBACK")
        out = {"write_blocked": False, "reason": "BEGIN IMMEDIATE and write succeeded"}
    except sqlite3.OperationalError as exc:
        out = {"write_blocked": True, "error": str(exc)}
    finally:
        try:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
        except Exception:
            pass
        conn.close()
    print(json.dumps(out, sort_keys=True), flush=True)
    return 0


def _run_probe_flock(lock_path_str: str) -> int:
    lp = _validate_path(lock_path_str, name="lock_path", must_exist=True, expect_dir=False)
    fd = os.open(lp, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(fd, fcntl.LOCK_UN)
            out = {"lock_held": False}
        except BlockingIOError:
            out = {"lock_held": True}
    finally:
        os.close(fd)
    print(json.dumps(out, sort_keys=True), flush=True)
    return 0


# ---------------------------------------------------------------------------
# Operator Module CLI
# ---------------------------------------------------------------------------


def _emit(payload: dict[str, Any]) -> None:
    print(json.dumps(payload, sort_keys=True, ensure_ascii=False, allow_nan=False), flush=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -B -m tools.maven.fence",
        description="Real, enforceable, reversible writer freeze for MAVEN cutover.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_dig = sub.add_parser("scope-digest", help="Compute canonical scope_digest for owner approval")
    p_dig.add_argument("--scope", required=True, help="Absolute path to scope JSON file")

    p_pf = sub.add_parser("preflight", help="Run verified read-only preflight inspection")
    p_pf.add_argument("--scope", required=True, help="Absolute path to approved scope JSON file")
    p_pf.add_argument("--state-dir", required=True, help="Private (0700) receipt/state directory")

    p_frz = sub.add_parser("freeze", help="Execute enforceable writer freeze after passed preflight")
    p_frz.add_argument("--scope", required=True, help="Absolute path to approved scope JSON file")
    p_frz.add_argument("--state-dir", required=True, help="Private (0700) receipt/state directory")
    p_frz.add_argument("--preflight-id", required=True, help="Passed preflight_id matching exact scope_digest")
    p_frz.add_argument("--rollback-on-failure", action="store_true", help="Automatically thaw already-frozen targets on partial freeze failure")

    p_ver = sub.add_parser("verify", help="Run live independent freeze verification probes")
    p_ver.add_argument("--state-dir", required=True, help="Private (0700) receipt/state directory")
    p_ver.add_argument("--freeze-id", required=True, help="Freeze ID to verify live")
    p_ver.add_argument("--scope", help="Optional approved scope JSON to cross-check scope_digest")

    p_thw = sub.add_parser("thaw", help="Reversibly thaw all targets (supports idempotent retry after partial failure)")
    p_thw.add_argument("--scope", required=True, help="Absolute path to approved scope JSON file")
    p_thw.add_argument("--state-dir", required=True, help="Private (0700) receipt/state directory")
    p_thw.add_argument("--freeze-id", required=True, help="Freeze ID to thaw")

    p_st = sub.add_parser("status", help="Inspect recorded receipts (not live verification proof)")
    p_st.add_argument("--state-dir", required=True, help="Private (0700) receipt/state directory")
    p_st.add_argument("--freeze-id", help="Optional freeze ID")

    # Internal narrow helper subcommands used by fence itself.
    p_hold = sub.add_parser("_hold-lock")
    p_hold.add_argument("--sqlite-db")
    p_hold.add_argument("--lock-file", action="append", default=[])
    p_hold.add_argument("--token", required=True)

    p_psql = sub.add_parser("_probe-sqlite")
    p_psql.add_argument("--db", required=True)

    p_pflk = sub.add_parser("_probe-flock")
    p_pflk.add_argument("--lock-file", required=True)

    args = parser.parse_args(argv)
    try:
        if args.command == "_hold-lock":
            return _run_hold_lock(args.sqlite_db, args.lock_file, args.token)
        if args.command == "_probe-sqlite":
            return _run_probe_sqlite(args.db)
        if args.command == "_probe-flock":
            return _run_probe_flock(args.lock_file)

        if args.command == "scope-digest":
            scope = _read_json_nofollow(Path(args.scope), name="scope")
            body = _scope_body(scope)
            _emit({
                "scope_id": body["scope_id"],
                "scope_digest": _sha256_bytes(_canonical_bytes(body)),
                "target_ids": [t["target_id"] for t in body["targets"]],
                "target_count": len(body["targets"]),
            })
            return 0

        if args.command == "preflight":
            scope = _read_json_nofollow(Path(args.scope), name="scope")
            res = preflight(scope, args.state_dir)
            _emit(res)
            return 0 if res["passed"] else 2

        if args.command == "freeze":
            scope = _read_json_nofollow(Path(args.scope), name="scope")
            res = freeze(
                scope,
                args.state_dir,
                preflight_id=args.preflight_id,
                rollback_on_failure=args.rollback_on_failure,
            )
            _emit(res)
            return 0 if res["passed"] else 2

        if args.command == "verify":
            scope = _read_json_nofollow(Path(args.scope), name="scope") if args.scope else None
            res = verify(args.state_dir, args.freeze_id, scope=scope)
            _emit(res)
            return 0 if res["passed"] else 2

        if args.command == "thaw":
            scope = _read_json_nofollow(Path(args.scope), name="scope")
            res = thaw(scope, args.state_dir, args.freeze_id)
            _emit(res)
            return 0 if res["passed"] else 2

        if args.command == "status":
            res = status(args.state_dir, freeze_id=args.freeze_id)
            _emit(res)
            return 0

        raise FenceError(f"unknown command: {args.command}")
    except (FenceError, OSError, sqlite3.Error, json.JSONDecodeError) as exc:
        _emit({"status": "error", "error_type": type(exc).__name__, "error": str(exc)})
        return 2


if __name__ == "__main__":
    sys.exit(main())
