"""Production independent backup, external control witness pin, and clean-machine
restore built directly on ``tools.maven.recovery`` and ``tools.maven.store.Store``.

Design invariants:
- Delegates all backup encryption (Format v3, scrypt + AES-256-GCM), independent
  control logging, restore, quarantine, authority hold, and drills to
  ``tools.maven.recovery`` against real ``Store`` profiles.
- Resolves backup and control keys strictly through validated 1Password CLI
  references (``op://<vault>/<item>/<field>``) via fixed-argv ``subprocess.run``
  (``shell=False``) — never raw secret flags on argv, never auto-signin, and
  never logging or persisting secret material.
- Requires explicit independent storage paths (such as a designated Google Drive
  for Desktop path or external volume) outside the local profile, project repos,
  peer pickup/exchange folders, and local keychain/credential directories.
- Maintains an authenticated external control witness pin (scrypt + HMAC-SHA256
  with dedicated domain separation, genesis anchor, tip seq/hash, origin coverage,
  and optional latest backup manifest pin) independent of the local profile and
  OS keychain.
- Enforces rollback protection with safe failure: tampered/forked logs or witness
  pins always fail closed; rolled-back or unwitnessed logs fail closed by default
  (zero partial target profile left behind) and only quarantine under explicit
  ``allow_quarantine=True`` with zero unverified records/objects exposed.
- Keeps post-restore authority held (``recovery.held(store) is True``,
  ``network_effects_enabled=False``, ``jobs_enabled=False``) until separate
  owner-confirmed ``recovery.authority.release``.
- Performs no live cloud API uploads, no live credential discovery, and never
  bypasses rehearsal/synthetic profile guards or trusts caller claims.

Operator CLI:
    python -m tools.maven.independent_backup <subcommand> [options]
"""
from __future__ import annotations

import argparse
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
from typing import Any, Callable, Iterable
from uuid import uuid4

from . import recovery
from .store import Store

WITNESS_FORMAT_VERSION = 1
# The initial 1Password witness predates the rename. Its authenticated
# format and derivation domain are immutable; only read that format.
_INITIAL_PIN = "hivemind_control_pin"
_INITIAL_PIN_DOMAIN = b"maven-hivemind-recovery-v3:control-witness-scrypt:"
_WITNESS_TYPE = "maven_control_pin"
_WITNESS_KDF_DOMAIN = b"maven-recovery-v3:control-witness-scrypt:"

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_OP_SEGMENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _.-]{0,127}$")
_OP_ACCOUNT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@-]{0,127}$")
_SHELL_META_RE = re.compile(r"[;&|`$<>\\'\n\r\t\x00]")
_FORBIDDEN_SERVICE_VAULTS = frozenset({"personal", "private", "employee", "shared"})

_FORBIDDEN_CREDENTIAL_MARKERS = (
    "/.ssh",
    "/.aws",
    "/.config/1password",
    "/library/keychains",
    "/.gnupg",
    "/.maven/profiles",
)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _canonical_bytes(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _is_sha256(value: Any) -> bool:
    return isinstance(value, str) and bool(_SHA256_RE.fullmatch(value))


def _require_nonempty_str(value: Any, name: str, max_len: int = 400) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string")
    if len(value) > max_len or "\x00" in value:
        raise ValueError(f"{name} is invalid or exceeds max length {max_len}")
    return value


def _scrub_text(text: str, secrets_in_use: Iterable[str]) -> str:
    scrubbed = text
    for secret in secrets_in_use:
        if isinstance(secret, str) and secret:
            scrubbed = scrubbed.replace(secret, "[REDACTED]")
    return scrubbed


def _assert_no_secrets_in_output(obj: Any, secrets_in_use: Iterable[str]) -> Any:
    active = [s for s in secrets_in_use if isinstance(s, str) and len(s) >= 4]
    if not active:
        return obj
    encoded = json.dumps(obj, ensure_ascii=False, sort_keys=True, allow_nan=False)
    for secret in active:
        if secret in encoded:
            raise RuntimeError("internal safety check blocked secret leakage in output")
    return obj


def _atomic_write_private_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink():
        raise ValueError(f"refusing to write through symlink: {path}")
    encoded = (json.dumps(data, sort_keys=True, indent=2, ensure_ascii=True) + "\n").encode("utf-8")
    tmp = path.parent / f".{path.name}.{uuid4().hex}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(encoded)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
        dir_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# 1Password CLI reference parsing and zero-argv-secret resolution
# ---------------------------------------------------------------------------

def parse_op_ref(reference: Any) -> dict[str, str]:
    """Validate a strict ``op://<vault>/<item>/<field>`` 1Password CLI reference."""
    ref = _require_nonempty_str(reference, "1Password reference", max_len=400)
    if _SHELL_META_RE.search(ref):
        raise ValueError("1Password reference contains forbidden shell or control characters")
    if not ref.startswith("op://"):
        raise ValueError("1Password reference must start with 'op://' (never pass raw secrets)")
    body = ref[len("op://"):]
    parts = body.split("/")
    if len(parts) not in (3, 4):
        raise ValueError(
            "1Password reference must have form op://<vault>/<item>/<field> "
            "or op://<vault>/<item>/<section>/<field>"
        )
    for part in parts:
        if not part or part.startswith("-") or ".." in part or not _OP_SEGMENT_RE.match(part):
            raise ValueError(f"invalid 1Password reference segment: {part!r}")
    vault, item = parts[0], parts[1]
    field = "/".join(parts[2:])
    return {"reference": ref, "vault": vault, "item": item, "field": field}


def _validate_op_account(account: str | None) -> str | None:
    if account is None:
        return None
    acct = _require_nonempty_str(account, "op_account", max_len=128)
    if acct.startswith("-") or _SHELL_META_RE.search(acct) or not _OP_ACCOUNT_RE.match(acct):
        raise ValueError("invalid 1Password account identifier")
    return acct


def _service_token(allow_service_account: bool, account: str | None) -> str | None:
    """Opt-in selects a required credential source, never a fallback order."""
    if type(allow_service_account) is not bool:
        raise ValueError("allow_service_account must be a boolean")
    if not allow_service_account:
        return None
    if account is not None:
        raise ValueError("service-account mode forbids an op_account selector")
    token = os.environ.get("OP_SERVICE_ACCOUNT_TOKEN")
    if not token or any(c.isspace() for c in token):
        raise ValueError("1password_service_token_missing: require OP_SERVICE_ACCOUNT_TOKEN in the environment")
    return token


def resolve_op_ref(
    reference: str,
    *,
    op_bin: str | None = None,
    account: str | None = None,
    allow_service_account: bool = False,
    runner: Callable[..., Any] | None = None,
    timeout: int = 15,
) -> str:
    """Resolve a 1Password CLI reference via ``op read --no-newline`` without secrets in argv."""
    parsed = parse_op_ref(reference)
    if allow_service_account is True and parsed["vault"].casefold() in _FORBIDDEN_SERVICE_VAULTS:
        raise ValueError(
            f"1Password service-account mode forbids built-in vault {parsed['vault']!r}; "
            "use a dedicated recovery vault"
        )

    token = _service_token(allow_service_account, account)
    if token is not None and (op_bin is not None or runner is not None):
        raise ValueError("service-account mode forbids alternate op_bin and runner")
    acct = _validate_op_account(account)
    if op_bin is not None:
        exe = _require_nonempty_str(op_bin, "op_bin", max_len=300)
        if _SHELL_META_RE.search(exe):
            raise ValueError("invalid op_bin path")
    else:
        exe = shutil.which("op") or ""
        if not exe:
            raise ValueError(
                "1password_cli_unavailable: 1Password CLI ('op') is not installed or not on PATH"
            )

    env: dict[str, str] = {"PATH": os.environ.get("PATH", "/usr/bin:/bin")}
    for key in ("HOME", "USER", "TMPDIR", "XDG_CONFIG_HOME", "OP_CONFIG_DIR", "OP_BIOMETRIC_UNLOCK_ENABLED"):
        if key in os.environ:
            env[key] = os.environ[key]

    if token is not None:
        env["OP_SERVICE_ACCOUNT_TOKEN"] = token
        env["OP_BIOMETRIC_UNLOCK_ENABLED"] = "false"

    cmd = [exe, "read", "--no-newline", parsed["reference"]]
    if acct is not None:
        cmd.extend(["--account", acct])

    exec_fn = runner if runner is not None else subprocess.run
    try:
        proc = exec_fn(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            timeout=timeout,
            check=False,
        )
    except OSError as exc:
        raise ValueError("1password_cli_unavailable: failed to execute 1Password CLI ('op')") from exc
    except subprocess.TimeoutExpired as exc:
        raise ValueError("1password_cli_timeout: 1Password CLI timed out waiting for unlock or response") from exc

    if proc.returncode != 0:
        if token is not None:
            raise ValueError("1password_service_read_failed: verify the service token and recovery vault access")
        err = (proc.stderr or b"").decode("utf-8", errors="ignore").lower()
        if "lock" in err or "not signed in" in err or "biometric" in err or "sign in" in err:
            raise ValueError(
                "1password_locked_or_signed_out: sign in or unlock 1Password interactively; "
                "automatic sign-in is disabled"
            )
        if "not found" in err or "isn't an item" in err or "doesn't exist" in err:
            raise ValueError(f"1password_ref_not_found: {parsed['reference']}")
        raise ValueError(f"1password_read_failed: could not read {parsed['reference']} via 1Password CLI")

    raw_out = proc.stdout
    if isinstance(raw_out, bytes):
        value = raw_out.decode("utf-8")
    elif isinstance(raw_out, str):
        value = raw_out
    else:
        raise ValueError("1password_read_failed: unexpected CLI output type")

    if not value or not value.strip():
        raise ValueError(f"1password_empty_secret: reference {parsed['reference']} resolved to an empty value")
    return value


def _resolve_secret(
    reference: str,
    *,
    label: str,
    key_resolver: Callable[[str], str] | None = None,
    op_bin: str | None = None,
    op_account: str | None = None,
    allow_service_account: bool = False,
) -> tuple[str, dict[str, str]]:
    parsed = parse_op_ref(reference)
    if key_resolver is not None:
        if allow_service_account is not False:
            raise ValueError("key_resolver requires interactive mode (allow_service_account=False)")
        val = key_resolver(parsed["reference"])
        if not isinstance(val, str) or not val.strip():
            raise ValueError(f"{label} reference {parsed['reference']} resolved to an empty value")
        return val, parsed
    val = resolve_op_ref(
        parsed["reference"],
        op_bin=op_bin,
        account=op_account,
        allow_service_account=allow_service_account,
    )
    return val, parsed


# ---------------------------------------------------------------------------
# Explicit independent storage & path safety validation
# ---------------------------------------------------------------------------

def _explicit_absolute_path(raw: str | Path, label: str) -> Path:
    if isinstance(raw, Path):
        p = raw
    elif isinstance(raw, str) and raw.strip():
        p = Path(raw)
    else:
        raise ValueError(f"{label} must be an explicit absolute path")
    if "\x00" in str(p) or ".." in p.parts:
        raise ValueError(f"{label} must not contain '..' or NUL characters")
    if not p.is_absolute():
        raise ValueError(f"{label} must be an explicit absolute path")
    if p.is_symlink():
        raise ValueError(f"{label} must not be a symlink: {p}")
    # Resolve parent directory (handles OS links like /var -> /private/var on macOS)
    # without following a symlink at the final component.
    resolved_parent = p.parent.resolve()
    return resolved_parent / p.name


def _is_relative_to(path: Path, other: Path) -> bool:
    try:
        path.relative_to(other)
        return True
    except ValueError:
        return False


def _paths_overlap(a: Path, b: Path) -> bool:
    return a == b or _is_relative_to(a, b) or _is_relative_to(b, a)


def _check_not_credential_or_profile_path(path: Path, label: str, *, profile_root: Path | None = None) -> None:
    norm = str(path).replace("\\", "/").casefold()
    for marker in _FORBIDDEN_CREDENTIAL_MARKERS:
        if marker in norm:
            raise ValueError(
                f"{label} must be independent of local profiles, keychains, and credential directories ({marker})"
            )
    if profile_root is not None:
        prof = profile_root.resolve()
        if _paths_overlap(path, prof):
            raise ValueError(f"{label} must be strictly outside local profile_root")
    for ancestor in (path, *path.parents):
        if (ancestor / "maven.sqlite3").exists():
            raise ValueError(f"{label} must not be inside a MAVEN SQLite profile directory")


def _looks_like_pickup_exchange_dir(path: Path) -> bool:
    if not path.exists() or not path.is_dir():
        return False
    try:
        for entry in path.iterdir():
            if entry.is_dir() and not entry.is_symlink() and entry.name.startswith("hm-"):
                for sub in entry.iterdir():
                    if sub.name.endswith(".hm"):
                        return True
    except OSError:
        return False
    return False


def classify_storage_path(path: Path) -> dict[str, Any]:
    """Classify an explicit independent storage path (e.g. designated Drive folder vs local/external FS)."""
    parts = path.parts
    lowered = [p.casefold() for p in parts]

    for idx, part in enumerate(parts):
        low = lowered[idx]
        if low.startswith("googledrive-"):
            acct_root = str(Path(*parts[: idx + 1]))
            return {
                "provider": "google_drive",
                "cloud_synced": True,
                "account_root": acct_root,
                "clean_machine_dependency": (
                    "requires independent Google Drive account access and MFA outside lost laptops"
                ),
            }
        if low == "google drive":
            acct_root = str(Path(*parts[: idx + 1]))
            return {
                "provider": "google_drive",
                "cloud_synced": True,
                "account_root": acct_root,
                "clean_machine_dependency": (
                    "requires independent Google Drive account access and MFA outside lost laptops"
                ),
            }
        if low == "dropbox":
            acct_root = str(Path(*parts[: idx + 1]))
            return {
                "provider": "dropbox",
                "cloud_synced": True,
                "account_root": acct_root,
                "clean_machine_dependency": "requires independent Dropbox account access outside lost laptops",
            }
        if low.startswith("onedrive"):
            acct_root = str(Path(*parts[: idx + 1]))
            return {
                "provider": "onedrive",
                "cloud_synced": True,
                "account_root": acct_root,
                "clean_machine_dependency": "requires independent OneDrive account access outside lost laptops",
            }
        if low == "mobile documents":
            acct_root = str(Path(*parts[: idx + 1]))
            return {
                "provider": "icloud",
                "cloud_synced": True,
                "account_root": acct_root,
                "clean_machine_dependency": "requires independent iCloud account access outside lost laptops",
            }

    return {
        "provider": "local_or_external_fs",
        "cloud_synced": False,
        "account_root": None,
        "clean_machine_dependency": (
            "local/mounted filesystem path; confirm external durability or off-device copy before relying on it"
        ),
    }


def validate_independent_storage(
    raw_path: str | Path,
    *,
    profile_root: Path | None = None,
    exchange_dir: str | Path | None = None,
    label: str = "storage_root",
) -> tuple[Path, dict[str, Any]]:
    """Validate an explicit independent storage path (e.g., designated Drive backup folder)."""
    path = _explicit_absolute_path(raw_path, label)
    _check_not_credential_or_profile_path(path, label, profile_root=profile_root)

    for ancestor in (path, *path.parents):
        if (ancestor / ".git").exists() or (ancestor / ".maven" / "project.json").exists():
            raise ValueError(f"{label} must not be inside a project workspace or Git repository")

    if exchange_dir is not None:
        exch = _explicit_absolute_path(exchange_dir, "exchange_dir")
        if _paths_overlap(path, exch):
            raise ValueError(
                f"{label} must be separate from peer pickup/exchange directory ({exch})"
            )

    if _looks_like_pickup_exchange_dir(path):
        raise ValueError(
            f"{label} appears to contain MAVEN peer exchange batches (*.hm); "
            "keep independent backups separate from exchange folders"
        )

    return path, classify_storage_path(path)


def validate_witness_path(
    raw_path: str | Path,
    *,
    profile_root: Path | None = None,
    storage_root: Path | None = None,
    control_log_path: Path | None = None,
    require_separate_medium: bool = False,
) -> tuple[Path, list[str], bool]:
    """Validate an external control witness pin path independent of local profile and keychain."""
    path = _explicit_absolute_path(raw_path, "witness_path")
    _check_not_credential_or_profile_path(path, "witness_path", profile_root=profile_root)

    if control_log_path is not None and path == control_log_path:
        raise ValueError("witness_path must be distinct from control_log_path")

    # Never place a witness pin inside a backup package directory itself.
    for ancestor in (path.parent, *path.parent.parents):
        if (ancestor / "manifest.json").exists() and (ancestor / "snapshot.enc").exists():
            raise ValueError("witness_path must not be placed inside a backup package directory")

    warnings: list[str] = []
    independent_of_storage = True
    w_class = classify_storage_path(path)

    for other_label, other_dir in (
        ("storage_root", storage_root),
        ("control_log_path", control_log_path.parent if control_log_path is not None else None),
    ):
        if other_dir is None:
            continue
        o_class = classify_storage_path(other_dir)
        same_subtree = _paths_overlap(path, other_dir) or path.parent == other_dir
        same_cloud_account = (
            w_class["account_root"] is not None
            and o_class["account_root"] is not None
            and w_class["account_root"] == o_class["account_root"]
        )
        if same_subtree or same_cloud_account:
            independent_of_storage = False
            warnings.append(
                f"witness_shares_storage_medium: witness_path shares storage root/account with {other_label}; "
                "store witness pin on a separately controlled medium or 1Password item to defend against storage rollback"
            )
            break

    if require_separate_medium and not independent_of_storage:
        raise ValueError(
            "external witness pin must reside on a storage root/account separate from backup storage "
            "and control log when require_separate_witness_medium=True"
        )

    return path, warnings, independent_of_storage


def _validate_existing_profile(raw_path: str | Path) -> Path:
    path = _explicit_absolute_path(raw_path, "profile_root")
    if not path.exists() or not path.is_dir():
        raise ValueError(f"profile_root does not exist: {path}")
    if not (path / "maven.sqlite3").exists():
        raise ValueError(f"profile_root is not an initialized MAVEN profile (missing maven.sqlite3): {path}")
    return path


def _validate_new_target_profile(raw_path: str | Path) -> Path:
    path = _explicit_absolute_path(raw_path, "target_profile")
    if path.exists() or path.is_symlink():
        raise ValueError(
            f"target_profile already exists ({path}); choose a new path for clean-machine restore"
        )
    # Mirror Store._database's cloud/project rejection early before any staging work.
    for anc in (path, *path.parents):
        if anc.name.casefold() in {"cloudstorage", "dropbox", "onedrive", "google drive", "mobile documents"}:
            raise ValueError("target_profile must be an unsynchronized local path outside cloud sync folders")
        if (anc / ".git").exists() or (anc / ".maven" / "project.json").exists():
            raise ValueError("target_profile must be outside project workspaces and Git repositories")
    return path


def _assert_not_rehearsal_profile(store: Store) -> None:
    """Hard non-bypassable guard: never promote or back up a synthetic rehearsal profile as production."""
    tables = {
        row[0]
        for row in store.db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('maven_rehearsal', 'migration_manifests')"
        )
    }
    if "maven_rehearsal" in tables:
        raise ValueError("refusing production independent backup on a synthetic rehearsal profile (maven_rehearsal)")
    if "migration_manifests" in tables and store.db.execute("SELECT 1 FROM migration_manifests LIMIT 1").fetchone():
        raise ValueError(
            "refusing production independent backup on a rehearsal/migration candidate profile (migration_manifests)"
        )


# ---------------------------------------------------------------------------
# External control witness pin (scrypt + HMAC-SHA256, anti-rollback)
# ---------------------------------------------------------------------------

def _validate_latest_backup_pin(latest_backup: Any) -> dict[str, Any] | None:
    if latest_backup is None:
        return None
    if not isinstance(latest_backup, dict):
        raise ValueError("latest_backup witness pin must be a dict or None")
    backup_id = _require_nonempty_str(latest_backup.get("backup_id"), "latest_backup.backup_id", max_len=128)
    manifest_sha = latest_backup.get("manifest_sha256")
    snapshot_sha = latest_backup.get("snapshot_sha256")
    created_at = _require_nonempty_str(latest_backup.get("created_at"), "latest_backup.created_at", max_len=64)
    if not _is_sha256(manifest_sha) or not _is_sha256(snapshot_sha):
        raise ValueError("latest_backup witness pin requires valid sha256 manifest_sha256 and snapshot_sha256")
    return {
        "backup_id": backup_id,
        "manifest_sha256": manifest_sha,
        "snapshot_sha256": snapshot_sha,
        "created_at": created_at,
    }


def create_witness_pin(
    control_verification: dict[str, Any],
    control_key: str,
    *,
    updated_by_device: str,
    latest_backup: dict[str, Any] | None = None,
    kdf: dict[str, Any] | None = None,
    empty_baseline: bool = False,
) -> dict[str, Any]:
    """Create a cryptographically authenticated external control witness pin."""
    _require_nonempty_str(control_key, "control_key", max_len=1024)
    device = _require_nonempty_str(updated_by_device, "updated_by_device", max_len=200)
    if type(empty_baseline) is not bool:
        raise ValueError("empty_baseline must be a boolean")
    tip_seq = control_verification.get("tip_seq")
    if type(tip_seq) is not int or tip_seq < 0:
        raise ValueError("control_verification.tip_seq must be a non-negative integer")
    tip_hash = control_verification.get("tip_hash")
    if not _is_sha256(tip_hash):
        raise ValueError("control_verification.tip_hash must be a valid sha256 hex digest")
    genesis_hash = control_verification.get("genesis_hash")
    if tip_seq == 0:
        if genesis_hash is not None or tip_hash != "0" * 64:
            raise ValueError("empty control log witness must have genesis_hash=None and zero tip_hash")
        if empty_baseline and control_verification.get("exists") is not True:
            raise ValueError("empty_baseline witness requires an existing physical empty control log")
    else:
        if empty_baseline:
            raise ValueError("empty_baseline cannot be True when tip_seq > 0")
        if not _is_sha256(genesis_hash):
            raise ValueError("non-empty control log witness requires a valid sha256 genesis_hash")

    raw_origins = control_verification.get("origin_coverage") or {}
    if not isinstance(raw_origins, dict):
        raise ValueError("origin_coverage must be a dict")
    origin_coverage: dict[str, int] = {}
    for k, v in sorted(raw_origins.items()):
        if not isinstance(k, str) or not k.strip() or type(v) is not int or v < 0:
            raise ValueError("invalid origin_coverage entry")
        origin_coverage[k] = v
    if empty_baseline and origin_coverage:
        raise ValueError("empty_baseline witness must have empty origin_coverage")

    backup_pin = _validate_latest_backup_pin(latest_backup)
    pin_kdf = dict(kdf) if kdf is not None else recovery._new_scrypt_kdf()
    mac_key = recovery._derive_scrypt_key(
        control_key,
        pin_kdf,
        domain=_WITNESS_KDF_DOMAIN,
        key_name="control_key",
    )
    core: dict[str, Any] = {
        "format_version": WITNESS_FORMAT_VERSION,
        "witness_type": _WITNESS_TYPE,
        "control_log_id": genesis_hash,
        "tip_seq": tip_seq,
        "tip_hash": tip_hash,
        "origin_coverage": origin_coverage,
        "latest_backup": backup_pin,
        "recorded_at": _now_iso(),
        "updated_by_device": device,
        "kdf": pin_kdf,
    }
    if empty_baseline:
        core["empty_baseline"] = True
    recovery._check_no_secrets(core, context="control witness pin")
    pin_hash = _sha256_bytes(_canonical_bytes(core))
    mac = hmac.new(mac_key, pin_hash.encode("ascii"), hashlib.sha256).hexdigest()
    return {**core, "pin_hash": pin_hash, "mac": mac}


def verify_witness_pin_doc(pin_doc: Any, control_key: str) -> dict[str, Any]:
    """Cryptographically authenticate a parsed external witness pin JSON document."""
    _require_nonempty_str(control_key, "control_key", max_len=1024)
    if not isinstance(pin_doc, dict):
        raise ValueError("external control witness pin must be a JSON object")
    if pin_doc.get("format_version") != WITNESS_FORMAT_VERSION:
        raise ValueError(
            f"unsupported witness pin format_version: {pin_doc.get('format_version')!r} "
            f"(expected {WITNESS_FORMAT_VERSION})"
        )
    if pin_doc.get("witness_type") not in (_WITNESS_TYPE, _INITIAL_PIN):
        raise ValueError("invalid witness_type in external control witness pin")
    recovery._check_no_secrets(pin_doc, context="control witness pin")

    tip_seq = pin_doc.get("tip_seq")
    tip_hash = pin_doc.get("tip_hash")
    control_log_id = pin_doc.get("control_log_id")
    origin_coverage = pin_doc.get("origin_coverage")
    pin_kdf = pin_doc.get("kdf")
    has_empty_baseline = "empty_baseline" in pin_doc
    empty_baseline = pin_doc.get("empty_baseline")
    if has_empty_baseline and type(empty_baseline) is not bool:
        raise ValueError("corrupt witness pin empty_baseline")
    if type(tip_seq) is not int or tip_seq < 0 or not _is_sha256(tip_hash):
        raise ValueError("corrupt witness pin tip_seq or tip_hash")
    if tip_seq == 0:
        if control_log_id is not None or tip_hash != "0" * 64:
            raise ValueError("corrupt empty witness pin genesis/tip")
    else:
        if empty_baseline is True:
            raise ValueError("corrupt witness pin empty_baseline with non-zero tip_seq")
        if not _is_sha256(control_log_id):
            raise ValueError("corrupt witness pin control_log_id")
    if not isinstance(origin_coverage, dict) or any(
        not isinstance(k, str) or not k.strip() or type(v) is not int or v < 0
        for k, v in origin_coverage.items()
    ):
        raise ValueError("corrupt witness pin origin_coverage")
    if empty_baseline is True and origin_coverage:
        raise ValueError("corrupt empty_baseline witness pin with non-empty origin_coverage")
    _validate_latest_backup_pin(pin_doc.get("latest_backup"))

    core: dict[str, Any] = {
        "format_version": pin_doc["format_version"],
        "witness_type": pin_doc["witness_type"],
        "control_log_id": control_log_id,
        "tip_seq": tip_seq,
        "tip_hash": tip_hash,
        "origin_coverage": origin_coverage,
        "latest_backup": pin_doc.get("latest_backup"),
        "recorded_at": pin_doc.get("recorded_at"),
        "updated_by_device": pin_doc.get("updated_by_device"),
        "kdf": pin_kdf,
    }
    if has_empty_baseline:
        core["empty_baseline"] = empty_baseline
    computed_hash = _sha256_bytes(_canonical_bytes(core))
    if not hmac.compare_digest(computed_hash, str(pin_doc.get("pin_hash", ""))):
        raise ValueError("external control witness pin integrity failed: pin_hash mismatch (tampered)")
    mac_key = recovery._derive_scrypt_key(
        control_key,
        pin_kdf,
        domain=_INITIAL_PIN_DOMAIN if pin_doc["witness_type"] == _INITIAL_PIN else _WITNESS_KDF_DOMAIN,
        key_name="control_key",
    )
    expected_mac = hmac.new(mac_key, computed_hash.encode("ascii"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected_mac, str(pin_doc.get("mac", ""))):
        raise ValueError("external control witness pin authentication failed: wrong control key or tampered witness")
    return dict(pin_doc)


def _read_witness_file(path: Path, control_key: str) -> dict[str, Any]:
    if path.is_symlink():
        raise ValueError(f"refusing symlinked witness pin file: {path}")
    if not path.exists() or not path.is_file():
        raise ValueError(f"external control witness pin file not found: {path}")
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise ValueError(f"corrupt witness pin JSON in {path}: {exc}") from exc
    return verify_witness_pin_doc(doc, control_key)


def load_witness_pin(
    *,
    control_key: str,
    witness_path: str | Path | None = None,
    witness_ref: str | None = None,
    key_resolver: Callable[[str], str] | None = None,
    op_bin: str | None = None,
    op_account: str | None = None,
    allow_service_account: bool = False,
    profile_root: Path | None = None,
    storage_root: Path | None = None,
    control_log_path: Path | None = None,
) -> dict[str, Any]:
    """Load and authenticate external control witness pin from file and/or 1Password CLI ref."""
    if witness_path is None and witness_ref is None:
        raise ValueError("provide witness_path and/or witness_ref for external control witness verification")

    pins: list[tuple[str, dict[str, Any]]] = []
    warnings: list[str] = []
    independent_of_storage = True

    if witness_path is not None:
        wpath, w_warnings, indep = validate_witness_path(
            witness_path,
            profile_root=profile_root,
            storage_root=storage_root,
            control_log_path=control_log_path,
        )
        warnings.extend(w_warnings)
        independent_of_storage = independent_of_storage and indep
        pins.append((f"file:{wpath}", _read_witness_file(wpath, control_key)))

    if witness_ref is not None:
        raw_json, parsed_ref = _resolve_secret(
            witness_ref,
            label="witness_ref",
            key_resolver=key_resolver,
            op_bin=op_bin,
            op_account=op_account,
            allow_service_account=allow_service_account,
        )
        try:
            ref_doc = json.loads(raw_json)
        except Exception as exc:
            raise ValueError(f"corrupt witness pin JSON at {parsed_ref['reference']}: {exc}") from exc
        pins.append((f"op:{parsed_ref['reference']}", verify_witness_pin_doc(ref_doc, control_key)))

    primary_src, primary_pin = pins[0]
    for other_src, other_pin in pins[1:]:
        if (
            primary_pin["control_log_id"] != other_pin["control_log_id"]
            or primary_pin["tip_seq"] != other_pin["tip_seq"]
            or primary_pin["tip_hash"] != other_pin["tip_hash"]
            or primary_pin["origin_coverage"] != other_pin["origin_coverage"]
            or bool(primary_pin.get("empty_baseline", False)) != bool(other_pin.get("empty_baseline", False))
        ):
            raise ValueError(
                f"external witness disagreement between {primary_src} and {other_src}: "
                "possible rollback or split witness state"
            )

    return {
        "pin": primary_pin,
        "sources": [src for src, _ in pins],
        "warnings": warnings,
        "independent_of_profile_and_keychain": True,
        "independent_of_storage": independent_of_storage,
    }


def compare_control_log_with_witness(
    log_verification: dict[str, Any],
    witness_pin: dict[str, Any],
) -> dict[str, Any]:
    """Compare a cryptographically verified control log against an authenticated external witness pin."""
    w_seq = int(witness_pin["tip_seq"])
    w_tip = str(witness_pin["tip_hash"])
    w_genesis = witness_pin["control_log_id"]
    w_origins = dict(witness_pin["origin_coverage"])

    log_exists = bool(log_verification["exists"])
    l_seq = int(log_verification["tip_seq"])
    l_tip = str(log_verification["tip_hash"])
    l_genesis = log_verification.get("genesis_hash")
    l_origins = dict(log_verification.get("origin_coverage") or {})
    entries = list(log_verification.get("entries") or [])

    expected_cov: dict[str, Any] = {
        "min_seq": w_seq,
        "tip_hash": w_tip,
        "origins": w_origins,
    }
    if w_genesis is not None:
        expected_cov["genesis_hash"] = w_genesis

    reasons: list[str] = []

    if w_seq > 0 and not log_exists:
        return {
            "status": "missing_control_log",
            "rollback_detected": True,
            "tamper_or_fork_detected": False,
            "coverage_complete": False,
            "expected_control_coverage": expected_cov,
            "reasons": [f"independent control log missing; external witness requires tip_seq={w_seq}"],
        }

    if w_seq == 0:
        if witness_pin.get("empty_baseline") is True:
            if not log_exists:
                return {
                    "status": "missing_control_log",
                    "rollback_detected": True,
                    "tamper_or_fork_detected": False,
                    "coverage_complete": False,
                    "expected_control_coverage": expected_cov,
                    "reasons": ["independent control log missing; external witness requires bootstrapped empty control log"],
                }
            if l_seq == 0:
                return {
                    "status": "matched",
                    "rollback_detected": False,
                    "tamper_or_fork_detected": False,
                    "coverage_complete": True,
                    "expected_control_coverage": expected_cov,
                    "reasons": [],
                }
            return {
                "status": "log_ahead_of_witness",
                "rollback_detected": False,
                "tamper_or_fork_detected": False,
                "coverage_complete": False,
                "expected_control_coverage": expected_cov,
                "reasons": [f"control log advanced to tip_seq={l_seq} while external witness is at tip_seq=0"],
            }
        if l_seq == 0:
            return {
                "status": "empty_unwitnessed_controls",
                "rollback_detected": False,
                "tamper_or_fork_detected": False,
                "coverage_complete": False,
                "expected_control_coverage": {},
                "reasons": ["no control entries recorded yet; record at least one independent control to anchor coverage"],
            }
        return {
            "status": "log_ahead_of_witness",
            "rollback_detected": False,
            "tamper_or_fork_detected": False,
            "coverage_complete": False,
            "expected_control_coverage": expected_cov,
            "reasons": [f"control log advanced to tip_seq={l_seq} while external witness is at tip_seq=0"],
        }

    # w_seq > 0 and log_exists
    if l_seq > 0 and w_genesis is not None and l_genesis != w_genesis:
        return {
            "status": "forked_or_replaced",
            "rollback_detected": True,
            "tamper_or_fork_detected": True,
            "coverage_complete": False,
            "expected_control_coverage": expected_cov,
            "reasons": ["control log genesis anchor does not match external witness (log replaced or forked)"],
        }

    if l_seq < w_seq:
        reasons.append(f"control log rollback detected: tip_seq {l_seq} < external witness tip_seq {w_seq}")
        for dev, req in sorted(w_origins.items()):
            obs = l_origins.get(dev, 0)
            if obs < req:
                reasons.append(f"origin '{dev}' regressed: {obs} < witness {req}")
        return {
            "status": "rolled_back_prefix",
            "rollback_detected": True,
            "tamper_or_fork_detected": False,
            "coverage_complete": False,
            "expected_control_coverage": expected_cov,
            "reasons": reasons,
        }

    if l_seq == w_seq:
        if not hmac.compare_digest(l_tip, w_tip):
            return {
                "status": "forked_or_replaced",
                "rollback_detected": True,
                "tamper_or_fork_detected": True,
                "coverage_complete": False,
                "expected_control_coverage": expected_cov,
                "reasons": [f"control log equivocation at tip_seq={l_seq}: tip_hash differs from external witness"],
            }
        for dev, req in sorted(w_origins.items()):
            obs = l_origins.get(dev, 0)
            if obs < req:
                return {
                    "status": "forked_or_replaced",
                    "rollback_detected": True,
                    "tamper_or_fork_detected": True,
                    "coverage_complete": False,
                    "expected_control_coverage": expected_cov,
                    "reasons": [f"origin '{dev}' coverage {obs} < witness {req} at matching seq"],
                }
        return {
            "status": "matched",
            "rollback_detected": False,
            "tamper_or_fork_detected": False,
            "coverage_complete": True,
            "expected_control_coverage": expected_cov,
            "reasons": [],
        }

    # l_seq > w_seq: verify continuity at witness's tip_seq
    ancestor = entries[w_seq - 1]
    if not hmac.compare_digest(str(ancestor.get("entry_hash", "")), w_tip):
        return {
            "status": "forked_or_replaced",
            "rollback_detected": True,
            "tamper_or_fork_detected": True,
            "coverage_complete": False,
            "expected_control_coverage": expected_cov,
            "reasons": [f"control log forked before witness tip_seq={w_seq}"],
        }
    return {
        "status": "log_ahead_of_witness",
        "rollback_detected": False,
        "tamper_or_fork_detected": False,
        "coverage_complete": False,
        "expected_control_coverage": expected_cov,
        "reasons": [
            f"control log tip_seq={l_seq} is ahead of external witness tip_seq={w_seq}; "
            "update the external witness pin before relying on full coverage"
        ],
    }


def advance_witness_pin(
    witness_path: str | Path,
    control_log_path: str | Path,
    control_key: str,
    *,
    updated_by_device: str,
    latest_backup: dict[str, Any] | None = None,
    profile_root: Path | None = None,
    storage_root: Path | None = None,
    require_separate_medium: bool = False,
) -> dict[str, Any]:
    """Verify the control log and monotonically advance the external witness pin (fails on rollback/fork)."""
    log_path = _explicit_absolute_path(control_log_path, "control_log_path")
    wpath, warnings, indep_storage = validate_witness_path(
        witness_path,
        profile_root=profile_root,
        storage_root=storage_root,
        control_log_path=log_path,
        require_separate_medium=require_separate_medium,
    )
    log_ver = recovery._read_and_verify_control_log(log_path, control_key)

    existing_pin: dict[str, Any] | None = None
    if wpath.exists():
        existing_pin = _read_witness_file(wpath, control_key)
        cmp = compare_control_log_with_witness(log_ver, existing_pin)
        if cmp["status"] in ("missing_control_log", "rolled_back_prefix", "forked_or_replaced"):
            raise ValueError(
                "rollback protection refused witness update: " + "; ".join(cmp["reasons"])
            )

    preserved_backup = latest_backup if latest_backup is not None else (
        existing_pin.get("latest_backup") if existing_pin is not None else None
    )
    preserve_empty_baseline = bool(
        existing_pin is not None
        and existing_pin.get("empty_baseline") is True
        and log_ver["exists"]
        and log_ver["tip_seq"] == 0
    )
    new_pin = create_witness_pin(
        log_ver,
        control_key,
        updated_by_device=updated_by_device,
        latest_backup=preserved_backup,
        kdf=(existing_pin.get("kdf") if existing_pin is not None else None),
        empty_baseline=preserve_empty_baseline,
    )
    _atomic_write_private_json(wpath, new_pin)
    return {
        "witness_path": str(wpath),
        "pin": new_pin,
        "warnings": warnings,
        "independent_of_profile_and_keychain": True,
        "independent_of_storage": indep_storage,
    }


def _summarize_witness_pin(pin: dict[str, Any]) -> dict[str, Any]:
    return {
        "format_version": pin["format_version"],
        "control_log_id": pin["control_log_id"],
        "tip_seq": pin["tip_seq"],
        "tip_hash": pin["tip_hash"],
        "origin_coverage": pin["origin_coverage"],
        "latest_backup": pin.get("latest_backup"),
        "recorded_at": pin["recorded_at"],
        "updated_by_device": pin["updated_by_device"],
        "pin_hash": pin["pin_hash"],
        "empty_baseline": bool(pin.get("empty_baseline", False)),
    }


# ---------------------------------------------------------------------------
# Operator dependencies, limits, and safe invocation report
# ---------------------------------------------------------------------------

def dependencies_and_limits(*, op_bin: str | None = None) -> dict[str, Any]:
    """Read-only report of runtime dependencies, limits, and safe CLI invocations."""
    op_found = shutil.which(op_bin) if op_bin else shutil.which("op")
    try:
        import cryptography  # noqa: F401
        crypto_ok = True
    except ImportError:
        crypto_ok = False

    return {
        "module": "tools.maven.independent_backup",
        "recovery_format_version": recovery.FORMAT_VERSION,
        "witness_format_version": WITNESS_FORMAT_VERSION,
        "environment": {
            "python_version": sys.version.split()[0],
            "cryptography_available": crypto_ok,
            "op_cli_available": bool(op_found),
            "op_cli_path": op_found,
        },
        "dependencies": [
            "Python 3.11+ with cryptography (scrypt + AES-256-GCM + HKDF)",
            "1Password CLI ('op') installed and independently unlocked/signed in by the operator (no auto-signin)",
            "Distinct 1Password references (op://<vault>/<item>/<field>) for backup key and control log key",
            "Explicit independent storage directory outside profile/repos/exchange (e.g. designated Google Drive for Desktop folder or external volume)",
            "External control witness pin stored outside local profile and OS keychain (preferably on a separate medium or 1Password item)",
        ],
        "limits": [
            "No direct cloud/Drive REST API uploads or live OAuth credential access; writes encrypted packages atomically to an explicit local/mounted storage path.",
            "Two folders under one Google Drive login do not protect against losing that account; a separately controlled second copy is required for account independence.",
            "Clean-machine recovery requires independent access to the 1Password account (including required MFA factors, not only an Emergency Kit) and independent access to the designated storage destination without either laptop or its local keychain.",
            "Local-only erasures that never reached the independent control log before total loss cannot be proven by an older backup or witness pin.",
            "Clean-machine restore always starts in a new authority generation with held=True, network_effects_enabled=False, and jobs_enabled=False; external providers and lost devices must be fenced independently before recovery.authority.release.",
            "Rehearsal/migration profiles (maven_rehearsal or migration_manifests) cannot be backed up as production profiles by this tool.",
        ],
        "safe_invocations": {
            "info": "python -B -m tools.maven.independent_backup info",
            "control_record": (
                "python -B -m tools.maven.independent_backup control-record "
                "--profile /abs/path/to/profile --control-type erasure "
                "--target-json '{\"project_id\":\"p\",\"kind\":\"task\",\"record_id\":\"t1\"}' "
                "--control-log /abs/path/to/independent-drive/controls.jsonl "
                "--control-key-ref 'op://MAVEN/MAVEN Control Key/password' "
                "--witness-path /abs/path/to/separate-medium/control-witness.json"
            ),
            "backup": (
                "python -B -m tools.maven.independent_backup backup "
                "--profile /abs/path/to/profile "
                "--storage-root /abs/path/to/independent-drive/backups "
                "--control-log /abs/path/to/independent-drive/controls.jsonl "
                "--backup-key-ref 'op://MAVEN/MAVEN Backup Key/password' "
                "--control-key-ref 'op://MAVEN/MAVEN Control Key/password' "
                "--witness-path /abs/path/to/separate-medium/control-witness.json"
            ),
            "verify": (
                "python -B -m tools.maven.independent_backup verify "
                "--backup-dir /abs/path/to/independent-drive/backups/bkp-... "
                "--control-log /abs/path/to/independent-drive/controls.jsonl "
                "--backup-key-ref 'op://MAVEN/MAVEN Backup Key/password' "
                "--control-key-ref 'op://MAVEN/MAVEN Control Key/password' "
                "--witness-path /abs/path/to/separate-medium/control-witness.json"
            ),
            "restore": (
                "python -B -m tools.maven.independent_backup restore "
                "--backup-dir /abs/path/to/independent-drive/backups/bkp-... "
                "--target-profile /abs/path/to/fresh-clean-profile "
                "--control-log /abs/path/to/independent-drive/controls.jsonl "
                "--backup-key-ref 'op://MAVEN/MAVEN Backup Key/password' "
                "--control-key-ref 'op://MAVEN/MAVEN Control Key/password' "
                "--witness-path /abs/path/to/separate-medium/control-witness.json"
            ),
            "drill": (
                "python -B -m tools.maven.independent_backup drill "
                "--backup-dir /abs/path/to/independent-drive/backups/bkp-... "
                "--control-log /abs/path/to/independent-drive/controls.jsonl "
                "--backup-key-ref 'op://MAVEN/MAVEN Backup Key/password' "
                "--control-key-ref 'op://MAVEN/MAVEN Control Key/password' "
                "--witness-path /abs/path/to/separate-medium/control-witness.json"
            ),
        },
    }


# ---------------------------------------------------------------------------
# High-level production workflows (composing recovery.py & Store)
# ---------------------------------------------------------------------------

def _write_new_private_bytes(path: Path, data: bytes) -> None:
    """Create a brand-new owner-private regular file without overwriting or following symlinks."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if os.path.lexists(path):
        raise ValueError(f"refusing to overwrite existing file: {path}")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "wb") as fh:
            if data:
                fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        dir_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except BaseException:
        if os.path.lexists(path):
            path.unlink(missing_ok=True)
        raise


def bootstrap_control_log(
    *,
    profile_root: str | Path,
    control_log_path: str | Path,
    control_key_ref: str,
    witness_path: str | Path,
    exchange_dir: str | Path | None = None,
    require_separate_witness_medium: bool = False,
    key_resolver: Callable[[str], str] | None = None,
    op_bin: str | None = None,
    op_account: str | None = None,
    allow_service_account: bool = False,
) -> dict[str, Any]:
    """Read-only bootstrap of a new independent control log and witness pin from a frozen Store's exact controls.

    Never mutates ``profile_root`` (no ``hm_log``, ``hm_rules``, or ``recovery_*`` writes),
    never fabricates fake heartbeat controls, and fails closed if either ``control_log_path``
    or ``witness_path`` already exists. When the Store has real controls, every canonical rule
    is written into ``control_log_path`` in Format v3. When the Store legitimately has zero
    controls, an empty physical control log (0 bytes) is created and authenticated with an
    explicit ``empty_baseline=True`` external witness pin.
    """
    from . import peer_policy

    prof = _validate_existing_profile(profile_root)
    log_path = _explicit_absolute_path(control_log_path, "control_log_path")
    _, log_storage = validate_independent_storage(
        log_path.parent,
        profile_root=prof,
        exchange_dir=exchange_dir,
        label="control_log_path",
    )
    wpath, w_warnings, w_indep_storage = validate_witness_path(
        witness_path,
        profile_root=prof,
        control_log_path=log_path,
        require_separate_medium=require_separate_witness_medium,
    )
    if os.path.lexists(log_path):
        raise ValueError(
            "control_log_path already exists; refuse to overwrite or reset an existing independent control log"
        )
    if os.path.lexists(wpath):
        raise ValueError(
            "witness_path already exists; refuse to overwrite or reset an existing external witness pin"
        )

    control_key, ctrl_ref_meta = _resolve_secret(
        control_key_ref,
        label="control_key_ref",
        key_resolver=key_resolver,
        op_bin=op_bin,
        op_account=op_account,
        allow_service_account=allow_service_account,
    )
    secrets_used = (control_key,)

    try:
        with closing(Store(prof)) as store:
            _assert_not_rehearsal_profile(store)
            with store.transaction(write=False):
                has_transition = store.db.execute(
                    "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='hm_transition'"
                ).fetchone() is not None
                if has_transition:
                    trow = store.db.execute(
                        "SELECT role, stage FROM hm_transition WHERE singleton=1"
                    ).fetchone()
                    if not trow or trow["role"] != "primary" or trow["stage"] not in ("compared", "verified"):
                        raise ValueError(
                            "control-log bootstrap requires a compared primary or a released backup-capable primary"
                        )
                    if trow["stage"] == "verified":
                        # An offline release may start without a cloud-era backup log.
                        # Recheck the signed activation state, not just the transition label.
                        from . import activation
                        activation.guard(store, "recovery.backup.create", {})
                device_id = store.device_id
                controls = recovery._dedup_store_controls(store.controls())

        lines: list[bytes] = []
        if controls:
            log_kdf = recovery._new_scrypt_kdf()
            hmac_key = recovery._derive_scrypt_key(
                control_key,
                log_kdf,
                domain=recovery._CONTROL_KDF_DOMAIN,
                key_name="control_key",
            )
            prev_hash = "0" * 64
            created_at = _now_iso()
            for seq, rule in enumerate(controls, start=1):
                peer_policy.validate_control(rule)
                ctype = (
                    "erasure"
                    if rule["deny"] == ["*"] and not rule.get("revocation")
                    else "scope_restriction"
                )
                origin = str(rule.get("origin") or device_id)
                body_for_hash = {
                    "format_version": recovery.FORMAT_VERSION,
                    "seq": seq,
                    "control_id": f"ctrl-bootstrap-{uuid4().hex}",
                    "control_type": ctype,
                    "origin_device_id": origin,
                    "created_at": created_at,
                    "target": {
                        "bootstrap": "store_control",
                        "tag": rule["tag"],
                        "deny": rule["deny"],
                    },
                    "store_rules": [rule],
                    "kdf": log_kdf,
                    "prev_hash": prev_hash,
                }
                entry_hash = _sha256_bytes(_canonical_bytes(body_for_hash))
                mac = hmac.new(hmac_key, entry_hash.encode("ascii"), hashlib.sha256).hexdigest()
                full_entry = {**body_for_hash, "entry_hash": entry_hash, "mac": mac}
                lines.append(
                    (json.dumps(full_entry, sort_keys=True, separators=(",", ":"), ensure_ascii=True) + "\n").encode("utf-8")
                )
                prev_hash = entry_hash

        _write_new_private_bytes(log_path, b"".join(lines))
        try:
            log_ver = recovery._read_and_verify_control_log(log_path, control_key)
            ind_rules, _, _ = recovery._extract_independent_log_controls(log_ver["entries"])
            expected_hashes = {_sha256_bytes(_canonical_bytes(r)) for r in controls}
            actual_hashes = {_sha256_bytes(_canonical_bytes(r)) for r in ind_rules}
            if log_ver["tip_seq"] != len(controls) or actual_hashes != expected_hashes:
                raise ValueError("bootstrapped independent control log failed exact read-back verification")
            pin = create_witness_pin(
                log_ver,
                control_key,
                updated_by_device=device_id,
                empty_baseline=(len(controls) == 0),
            )
            _atomic_write_private_json(wpath, pin)
        except BaseException:
            if os.path.lexists(log_path):
                log_path.unlink(missing_ok=True)
            raise

        result = {
            "bootstrapped": True,
            "profile_root": str(prof),
            "device_id": device_id,
            "control_count": len(controls),
            "empty_baseline": len(controls) == 0,
            "control_log_path": str(log_path),
            "control_log_storage": log_storage,
            "control_key_ref": ctrl_ref_meta["reference"],
            "tip_seq": log_ver["tip_seq"],
            "tip_hash": log_ver["tip_hash"],
            "genesis_hash": log_ver["genesis_hash"],
            "witness": {
                "witness_path": str(wpath),
                "witness_updated": True,
                "independent_of_profile_and_keychain": True,
                "independent_of_storage": w_indep_storage,
                "warnings": w_warnings,
                "summary": _summarize_witness_pin(pin),
                "pin": pin,
            },
        }
        return _assert_no_secrets_in_output(result, secrets_used)
    except ValueError as exc:
        raise ValueError(_scrub_text(str(exc), secrets_used)) from None


def record_control(
    *,
    profile_root: str | Path,
    control_type: str,
    target: dict[str, Any],
    control_log_path: str | Path,
    control_key_ref: str,
    witness_path: str | Path | None = None,
    require_separate_witness_medium: bool = False,
    exchange_dir: str | Path | None = None,
    key_resolver: Callable[[str], str] | None = None,
    op_bin: str | None = None,
    op_account: str | None = None,
    allow_service_account: bool = False,
) -> dict[str, Any]:
    """Apply a real Store control, append to the independent control log, and advance the witness pin."""
    prof = _validate_existing_profile(profile_root)
    log_path = _explicit_absolute_path(control_log_path, "control_log_path")
    _, log_storage = validate_independent_storage(
        log_path.parent,
        profile_root=prof,
        exchange_dir=exchange_dir,
        label="control_log_path",
    )

    wpath: Path | None = None
    w_warnings: list[str] = []
    w_indep_storage = True
    if witness_path is not None:
        wpath, w_warnings, w_indep_storage = validate_witness_path(
            witness_path,
            profile_root=prof,
            control_log_path=log_path,
            require_separate_medium=require_separate_witness_medium,
        )

    control_key, ctrl_ref_meta = _resolve_secret(
        control_key_ref,
        label="control_key_ref",
        key_resolver=key_resolver,
        op_bin=op_bin,
        op_account=op_account,
        allow_service_account=allow_service_account,
    )
    secrets_used = (control_key,)

    try:
        # Fail closed BEFORE mutating store or appending if an existing external witness shows rollback/fork.
        if wpath is not None and wpath.exists():
            existing_pin = _read_witness_file(wpath, control_key)
            current_log = recovery._read_and_verify_control_log(log_path, control_key)
            cmp = compare_control_log_with_witness(current_log, existing_pin)
            if cmp["status"] in ("missing_control_log", "rolled_back_prefix", "forked_or_replaced"):
                raise ValueError(
                    "rollback protection refused control append: " + "; ".join(cmp["reasons"])
                )

        with closing(Store(prof)) as store:
            _assert_not_rehearsal_profile(store)
            rec_res = recovery.handle(
                store,
                "recovery.control.record",
                {
                    "control_type": control_type,
                    "target": target,
                    "control_log_path": str(log_path),
                    "control_key": control_key,
                },
            )
            device_id = store.device_id

        witness_out: dict[str, Any]
        if wpath is not None:
            adv = advance_witness_pin(
                wpath,
                log_path,
                control_key,
                updated_by_device=device_id,
                profile_root=prof,
                require_separate_medium=require_separate_witness_medium,
            )
            witness_out = {
                "witness_path": adv["witness_path"],
                "witness_updated": True,
                "independent_of_profile_and_keychain": True,
                "independent_of_storage": adv["independent_of_storage"],
                "warnings": adv["warnings"],
                "pin": adv["pin"],
                "summary": _summarize_witness_pin(adv["pin"]),
            }
        else:
            updated_log = recovery._read_and_verify_control_log(log_path, control_key)
            ephemeral_pin = create_witness_pin(updated_log, control_key, updated_by_device=device_id)
            witness_out = {
                "witness_path": None,
                "witness_updated": False,
                "independent_of_profile_and_keychain": True,
                "independent_of_storage": w_indep_storage,
                "warnings": [
                    *w_warnings,
                    "no witness_path updated; store the emitted witness pin JSON externally (e.g. in 1Password)",
                ],
                "pin": ephemeral_pin,
                "summary": _summarize_witness_pin(ephemeral_pin),
            }

        result = {
            "control": rec_res,
            "control_log_path": str(log_path),
            "control_log_storage": log_storage,
            "control_key_ref": ctrl_ref_meta["reference"],
            "witness": witness_out,
        }
        return _assert_no_secrets_in_output(result, secrets_used)
    except ValueError as exc:
        raise ValueError(_scrub_text(str(exc), secrets_used)) from None


def update_witness(
    *,
    control_log_path: str | Path,
    control_key_ref: str,
    witness_path: str | Path,
    updated_by_device: str = "operator",
    backup_dir: str | Path | None = None,
    backup_key_ref: str | None = None,
    profile_root: str | Path | None = None,
    storage_root: str | Path | None = None,
    require_separate_witness_medium: bool = False,
    key_resolver: Callable[[str], str] | None = None,
    op_bin: str | None = None,
    op_account: str | None = None,
    allow_service_account: bool = False,
) -> dict[str, Any]:
    """Verify the independent control log (and optional backup) and monotonically advance witness_path."""
    prof = _explicit_absolute_path(profile_root, "profile_root") if profile_root is not None else None
    sroot = _explicit_absolute_path(storage_root, "storage_root") if storage_root is not None else None
    log_path = _explicit_absolute_path(control_log_path, "control_log_path")

    control_key, ctrl_ref_meta = _resolve_secret(
        control_key_ref,
        label="control_key_ref",
        key_resolver=key_resolver,
        op_bin=op_bin,
        op_account=op_account,
        allow_service_account=allow_service_account,
    )
    secrets_used: list[str] = [control_key]

    try:
        latest_backup: dict[str, Any] | None = None
        if backup_dir is not None:
            if backup_key_ref is None:
                raise ValueError("backup_key_ref is required when pinning backup_dir in witness")
            backup_key, _ = _resolve_secret(
                backup_key_ref,
                label="backup_key_ref",
                key_resolver=key_resolver,
                op_bin=op_bin,
                op_account=op_account,
                allow_service_account=allow_service_account,
            )
            secrets_used.append(backup_key)
            if hmac.compare_digest(backup_key, control_key):
                raise ValueError("backup_key and control_key must be distinct secrets")
            bdir = _explicit_absolute_path(backup_dir, "backup_dir")
            manifest, _, _, _ = recovery._load_and_verify_backup(bdir, backup_key)
            latest_backup = {
                "backup_id": manifest["backup_id"],
                "manifest_sha256": manifest["manifest_sha256"],
                "snapshot_sha256": manifest["snapshot_sha256"],
                "created_at": manifest["created_at"],
            }

        adv = advance_witness_pin(
            witness_path,
            log_path,
            control_key,
            updated_by_device=updated_by_device,
            latest_backup=latest_backup,
            profile_root=prof,
            storage_root=sroot,
            require_separate_medium=require_separate_witness_medium,
        )
        result = {
            "witness_path": adv["witness_path"],
            "control_log_path": str(log_path),
            "control_key_ref": ctrl_ref_meta["reference"],
            "independent_of_profile_and_keychain": adv["independent_of_profile_and_keychain"],
            "independent_of_storage": adv["independent_of_storage"],
            "warnings": adv["warnings"],
            "summary": _summarize_witness_pin(adv["pin"]),
            "pin": adv["pin"],
        }
        return _assert_no_secrets_in_output(result, secrets_used)
    except ValueError as exc:
        raise ValueError(_scrub_text(str(exc), secrets_used)) from None


def verify_witness(
    *,
    control_log_path: str | Path,
    control_key_ref: str,
    witness_path: str | Path | None = None,
    witness_ref: str | None = None,
    backup_dir: str | Path | None = None,
    backup_key_ref: str | None = None,
    key_resolver: Callable[[str], str] | None = None,
    op_bin: str | None = None,
    op_account: str | None = None,
    allow_service_account: bool = False,
) -> dict[str, Any]:
    """Clean-machine verification of the independent control log against external witness pin(s)."""
    log_path = _explicit_absolute_path(control_log_path, "control_log_path")
    control_key, ctrl_ref_meta = _resolve_secret(
        control_key_ref,
        label="control_key_ref",
        key_resolver=key_resolver,
        op_bin=op_bin,
        op_account=op_account,
        allow_service_account=allow_service_account,
    )
    secrets_used: list[str] = [control_key]

    try:
        loaded = load_witness_pin(
            control_key=control_key,
            witness_path=witness_path,
            witness_ref=witness_ref,
            key_resolver=key_resolver,
            op_bin=op_bin,
            op_account=op_account,
            allow_service_account=allow_service_account,
            control_log_path=log_path,
        )
        pin = loaded["pin"]
        log_ver = recovery._read_and_verify_control_log(log_path, control_key)
        cmp = compare_control_log_with_witness(log_ver, pin)

        backup_pin_match: bool | None = None
        if backup_dir is not None:
            if backup_key_ref is None:
                raise ValueError("backup_key_ref is required when verifying backup_dir")
            backup_key, _ = _resolve_secret(
                backup_key_ref,
                label="backup_key_ref",
                key_resolver=key_resolver,
                op_bin=op_bin,
                op_account=op_account,
                allow_service_account=allow_service_account,
            )
            secrets_used.append(backup_key)
            if hmac.compare_digest(backup_key, control_key):
                raise ValueError("backup_key and control_key must be distinct secrets")
            bdir = _explicit_absolute_path(backup_dir, "backup_dir")
            manifest, _, _, _ = recovery._load_and_verify_backup(bdir, backup_key)
            pinned = pin.get("latest_backup")
            if pinned is not None:
                backup_pin_match = (
                    manifest["backup_id"] == pinned["backup_id"]
                    and hmac.compare_digest(manifest["manifest_sha256"], pinned["manifest_sha256"])
                    and hmac.compare_digest(manifest["snapshot_sha256"], pinned["snapshot_sha256"])
                )

        result = {
            "witness_sources": loaded["sources"],
            "control_log_path": str(log_path),
            "control_key_ref": ctrl_ref_meta["reference"],
            "independent_of_profile_and_keychain": loaded["independent_of_profile_and_keychain"],
            "independent_of_storage": loaded["independent_of_storage"],
            "warnings": loaded["warnings"],
            "status": cmp["status"],
            "rollback_detected": cmp["rollback_detected"],
            "tamper_or_fork_detected": cmp["tamper_or_fork_detected"],
            "coverage_complete": cmp["coverage_complete"],
            "reasons": cmp["reasons"],
            "backup_matches_latest_witness_pin": backup_pin_match,
            "control_log_tip_seq": log_ver["tip_seq"],
            "control_log_tip_hash": log_ver["tip_hash"],
            "witness_summary": _summarize_witness_pin(pin),
        }
        return _assert_no_secrets_in_output(result, secrets_used)
    except ValueError as exc:
        raise ValueError(_scrub_text(str(exc), secrets_used)) from None


def create_independent_backup(
    *,
    profile_root: str | Path,
    storage_root: str | Path,
    backup_key_ref: str,
    control_key_ref: str,
    control_log_path: str | Path,
    witness_path: str | Path | None = None,
    witness_ref: str | None = None,
    second_storage_root: str | Path | None = None,
    destination_account: str | None = None,
    second_destination_account: str | None = None,
    exchange_account: str | None = None,
    exchange_dir: str | Path | None = None,
    retention_days: int | None = None,
    min_free_bytes: int | None = None,
    backup_id: str | None = None,
    verify_restore_drill: bool = True,
    require_separate_witness_medium: bool = False,
    key_resolver: Callable[[str], str] | None = None,
    op_bin: str | None = None,
    op_account: str | None = None,
    allow_service_account: bool = False,
) -> dict[str, Any]:
    """Create a verified Format v3 encrypted backup in explicit independent storage."""
    prof = _validate_existing_profile(profile_root)
    primary_root, primary_class = validate_independent_storage(
        storage_root,
        profile_root=prof,
        exchange_dir=exchange_dir,
        label="storage_root",
    )
    log_path = _explicit_absolute_path(control_log_path, "control_log_path")
    _, log_class = validate_independent_storage(
        log_path.parent,
        profile_root=prof,
        exchange_dir=exchange_dir,
        label="control_log_path",
    )

    second_root: Path | None = None
    second_class: dict[str, Any] | None = None
    warnings: list[str] = []
    same_storage_account = False

    if second_storage_root is not None:
        second_root, second_class = validate_independent_storage(
            second_storage_root,
            profile_root=prof,
            exchange_dir=exchange_dir,
            label="second_storage_root",
        )
        if _paths_overlap(primary_root, second_root):
            raise ValueError("second_storage_root must not overlap primary storage_root")
        if (
            primary_class["account_root"] is not None
            and second_class["account_root"] is not None
            and primary_class["account_root"] == second_class["account_root"]
        ):
            same_storage_account = True
            warnings.append(
                "same_cloud_account_second_copy: primary and second storage paths share the same cloud account root; "
                "two folders under one login do not protect against account loss"
            )
        if destination_account and second_destination_account and destination_account == second_destination_account:
            same_storage_account = True
            warnings.append(
                "same_account_second_copy: destination_account equals second_destination_account"
            )

    wpath: Path | None = None
    w_indep_storage = True
    if witness_path is not None:
        wpath, w_warn, w_indep_storage = validate_witness_path(
            witness_path,
            profile_root=prof,
            storage_root=primary_root,
            control_log_path=log_path,
            require_separate_medium=require_separate_witness_medium,
        )
        warnings.extend(w_warn)

    backup_key, bkp_ref_meta = _resolve_secret(
        backup_key_ref,
        label="backup_key_ref",
        key_resolver=key_resolver,
        op_bin=op_bin,
        op_account=op_account,
        allow_service_account=allow_service_account,
    )
    control_key, ctrl_ref_meta = _resolve_secret(
        control_key_ref,
        label="control_key_ref",
        key_resolver=key_resolver,
        op_bin=op_bin,
        op_account=op_account,
        allow_service_account=allow_service_account,
    )
    secrets_used = (backup_key, control_key)

    try:
        if hmac.compare_digest(backup_key, control_key):
            raise ValueError(
                "backup_key and control_key must be distinct secrets; use separate 1Password items/fields"
            )

        # Pre-backup rollback check against existing external witness pin (if present).
        log_ver = recovery._read_and_verify_control_log(log_path, control_key)
        existing_witness_pin: dict[str, Any] | None = None
        if (wpath is not None and wpath.exists()) or witness_ref is not None:
            loaded = load_witness_pin(
                control_key=control_key,
                witness_path=wpath if (wpath is not None and wpath.exists()) else None,
                witness_ref=witness_ref,
                key_resolver=key_resolver,
                op_bin=op_bin,
                op_account=op_account,
                allow_service_account=allow_service_account,
                profile_root=prof,
                storage_root=primary_root,
                control_log_path=log_path,
            )
            existing_witness_pin = loaded["pin"]
            cmp = compare_control_log_with_witness(log_ver, existing_witness_pin)
            if cmp["status"] in ("missing_control_log", "rolled_back_prefix", "forked_or_replaced"):
                raise ValueError(
                    "rollback protection aborted backup: " + "; ".join(cmp["reasons"])
                )

        eff_dest_acct = destination_account or primary_class["account_root"]
        eff_second_acct = second_destination_account or (
            second_class["account_root"] if second_class is not None else None
        )

        create_args: dict[str, Any] = {
            "destination": str(primary_root),
            "key": backup_key,
        }
        if second_root is not None:
            create_args["second_destination"] = str(second_root)
        if eff_dest_acct is not None:
            create_args["destination_account"] = eff_dest_acct
        if eff_second_acct is not None:
            create_args["second_destination_account"] = eff_second_acct
        if exchange_account is not None:
            create_args["exchange_account"] = exchange_account
        if retention_days is not None:
            create_args["retention_days"] = retention_days
        if min_free_bytes is not None:
            create_args["min_free_bytes"] = min_free_bytes
        if backup_id is not None:
            create_args["backup_id"] = backup_id

        with closing(Store(prof)) as store:
            _assert_not_rehearsal_profile(store)
            device_id = store.device_id
            bkp_res = recovery.handle(store, "recovery.backup.create", create_args)
            verify_primary = recovery.handle(
                store,
                "recovery.backup.verify",
                {"backup_dir": bkp_res["backup_dir"], "key": backup_key},
            )
            verify_second: dict[str, Any] | None = None
            if bkp_res.get("second_destination"):
                verify_second = recovery.handle(
                    store,
                    "recovery.backup.verify",
                    {"backup_dir": bkp_res["second_destination"], "key": backup_key},
                )

            latest_backup_pin = {
                "backup_id": bkp_res["backup_id"],
                "manifest_sha256": bkp_res["manifest_sha256"],
                "snapshot_sha256": bkp_res["snapshot_sha256"],
                "created_at": bkp_res["created_at"],
            }
            if (
                existing_witness_pin is not None
                and existing_witness_pin.get("empty_baseline") is True
                and bkp_res["control_count"] > 0
            ):
                raise ValueError(
                    "cannot pin empty_baseline witness to a backup containing store controls; "
                    "bootstrap or record all store controls in the independent control log"
                )

            witness_result: dict[str, Any]
            expected_cov_for_drill: dict[str, Any] = {}
            if wpath is not None:
                adv = advance_witness_pin(
                    wpath,
                    log_path,
                    control_key,
                    updated_by_device=device_id,
                    latest_backup=latest_backup_pin,
                    profile_root=prof,
                    storage_root=primary_root,
                    require_separate_medium=require_separate_witness_medium,
                )
                pin = adv["pin"]
                witness_result = {
                    "witness_path": adv["witness_path"],
                    "witness_updated": True,
                    "independent_of_profile_and_keychain": True,
                    "independent_of_storage": adv["independent_of_storage"],
                    "summary": _summarize_witness_pin(pin),
                    "pin": pin,
                }
            else:
                preserve_empty = bool(
                    existing_witness_pin is not None
                    and existing_witness_pin.get("empty_baseline") is True
                    and log_ver["exists"]
                    and log_ver["tip_seq"] == 0
                )
                pin = create_witness_pin(
                    log_ver,
                    control_key,
                    updated_by_device=device_id,
                    latest_backup=latest_backup_pin,
                    kdf=(existing_witness_pin.get("kdf") if existing_witness_pin is not None else None),
                    empty_baseline=preserve_empty,
                )
                witness_result = {
                    "witness_path": None,
                    "witness_updated": False,
                    "independent_of_profile_and_keychain": True,
                    "independent_of_storage": w_indep_storage,
                    "summary": _summarize_witness_pin(pin),
                    "pin": pin,
                }
                warnings.append(
                    "external witness_path not provided; persist the emitted witness pin externally "
                    "(e.g. separate medium or 1Password item) for rollback-protected clean-machine restore"
                )

            if log_ver["exists"] and pin["tip_seq"] > 0:
                expected_cov_for_drill = {
                    "min_seq": pin["tip_seq"],
                    "tip_hash": pin["tip_hash"],
                    "origins": pin["origin_coverage"],
                    "genesis_hash": pin["control_log_id"],
                }
            elif log_ver["exists"] and pin.get("empty_baseline") is True:
                expected_cov_for_drill = {
                    "min_seq": 0,
                    "tip_hash": "0" * 64,
                    "origins": {},
                }
            else:
                warnings.append(
                    "independent control log has no entries yet; restore drill cannot certify all-device control coverage"
                )

            drill_res: dict[str, Any] | None = None
            if verify_restore_drill:
                drill_args: dict[str, Any] = {
                    "backup_dir": bkp_res["backup_dir"],
                    "key": backup_key,
                    "expected_control_coverage": expected_cov_for_drill,
                }
                if log_ver["exists"]:
                    drill_args["control_log_path"] = str(log_path)
                    drill_args["control_key"] = control_key
                drill_res = recovery.handle(store, "recovery.drill.run", drill_args)

        independently_controlled_second_copy = bool(second_root is not None and not same_storage_account)
        result = {
            "backup": bkp_res,
            "verified_primary": verify_primary,
            "verified_second": verify_second,
            "drill": drill_res,
            "storage": {
                "primary": {"path": str(primary_root), **primary_class},
                "second": ({"path": str(second_root), **second_class} if second_root and second_class else None),
                "control_log": {"path": str(log_path), **log_class},
                "independently_controlled_second_copy": independently_controlled_second_copy,
                "shared_account_warning": bool(bkp_res["shared_account_warning"] or same_storage_account),
            },
            "key_refs": {
                "backup_key_ref": bkp_ref_meta["reference"],
                "control_key_ref": ctrl_ref_meta["reference"],
            },
            "witness": witness_result,
            "warnings": warnings,
            "uploads_performed": False,
        }
        return _assert_no_secrets_in_output(result, secrets_used)
    except ValueError as exc:
        raise ValueError(_scrub_text(str(exc), secrets_used)) from None


def verify_independent_backup(
    *,
    backup_dir: str | Path,
    backup_key_ref: str,
    control_log_path: str | Path | None = None,
    control_key_ref: str | None = None,
    witness_path: str | Path | None = None,
    witness_ref: str | None = None,
    key_resolver: Callable[[str], str] | None = None,
    op_bin: str | None = None,
    op_account: str | None = None,
    allow_service_account: bool = False,
) -> dict[str, Any]:
    """Verify an encrypted backup package (and optional control log + external witness) without a source profile."""
    bdir = _explicit_absolute_path(backup_dir, "backup_dir")
    backup_key, bkp_ref_meta = _resolve_secret(
        backup_key_ref,
        label="backup_key_ref",
        key_resolver=key_resolver,
        op_bin=op_bin,
        op_account=op_account,
        allow_service_account=allow_service_account,
    )
    secrets_used: list[str] = [backup_key]

    try:
        manifest, snapshot, objects, _ = recovery._load_and_verify_backup(bdir, backup_key)

        witness_check: dict[str, Any] | None = None
        coverage_complete = False
        rollback_detected = False
        tamper_or_fork_detected = False
        backup_pin_match: bool | None = None

        if control_log_path is not None or witness_path is not None or witness_ref is not None:
            if control_key_ref is None:
                raise ValueError("control_key_ref is required when verifying control_log_path or external witness")
            control_key, _ = _resolve_secret(
                control_key_ref,
                label="control_key_ref",
                key_resolver=key_resolver,
                op_bin=op_bin,
                op_account=op_account,
                allow_service_account=allow_service_account,
            )
            secrets_used.append(control_key)
            if hmac.compare_digest(backup_key, control_key):
                raise ValueError("backup_key and control_key must be distinct secrets")

            if control_log_path is None:
                raise ValueError("control_log_path is required when verifying against an external witness pin")
            log_path = _explicit_absolute_path(control_log_path, "control_log_path")
            log_ver = recovery._read_and_verify_control_log(log_path, control_key)

            if witness_path is not None or witness_ref is not None:
                loaded = load_witness_pin(
                    control_key=control_key,
                    witness_path=witness_path,
                    witness_ref=witness_ref,
                    key_resolver=key_resolver,
                    op_bin=op_bin,
                    op_account=op_account,
                    allow_service_account=allow_service_account,
                    storage_root=bdir.parent,
                    control_log_path=log_path,
                )
                pin = loaded["pin"]
                cmp = compare_control_log_with_witness(log_ver, pin)
                coverage_complete = cmp["coverage_complete"]
                rollback_detected = cmp["rollback_detected"]
                tamper_or_fork_detected = cmp["tamper_or_fork_detected"]
                pinned = pin.get("latest_backup")
                if pinned is not None:
                    backup_pin_match = (
                        manifest["backup_id"] == pinned["backup_id"]
                        and hmac.compare_digest(manifest["manifest_sha256"], pinned["manifest_sha256"])
                        and hmac.compare_digest(manifest["snapshot_sha256"], pinned["snapshot_sha256"])
                    )
                witness_check = {
                    "sources": loaded["sources"],
                    "status": cmp["status"],
                    "rollback_detected": rollback_detected,
                    "tamper_or_fork_detected": tamper_or_fork_detected,
                    "coverage_complete": coverage_complete,
                    "reasons": cmp["reasons"],
                    "warnings": loaded["warnings"],
                    "independent_of_profile_and_keychain": loaded["independent_of_profile_and_keychain"],
                    "independent_of_storage": loaded["independent_of_storage"],
                    "summary": _summarize_witness_pin(pin),
                }
                if tamper_or_fork_detected or rollback_detected:
                    raise ValueError(
                        "rollback/tamper protection failed verification: " + "; ".join(cmp["reasons"])
                    )
                if coverage_complete:
                    ind_rules, _, _ = recovery._extract_independent_log_controls(log_ver["entries"])
                    ind_hashes = {_sha256_bytes(_canonical_bytes(r)) for r in ind_rules}
                    bkp_hashes = {_sha256_bytes(_canonical_bytes(r)) for r in recovery._dedup_store_controls(snapshot["controls"])}
                    if not bkp_hashes <= ind_hashes:
                        raise ValueError(
                            "control coverage incomplete: backup contains store controls missing from independent control log"
                        )
            else:
                witness_check = {
                    "sources": [],
                    "status": "unwitnessed_prefix_only",
                    "rollback_detected": False,
                    "tamper_or_fork_detected": False,
                    "coverage_complete": False,
                    "reasons": ["no external witness pin supplied; control log freshness is unproven"],
                    "warnings": [],
                    "independent_of_profile_and_keychain": False,
                    "independent_of_storage": False,
                    "summary": None,
                }

        result = {
            "verified": True,
            "format_version": recovery.FORMAT_VERSION,
            "backup_id": manifest["backup_id"],
            "backup_dir": str(bdir),
            "backup_key_ref": bkp_ref_meta["reference"],
            "revision_count": len(snapshot["history"]),
            "control_count": len(snapshot["controls"]),
            "objects_verified": len(objects),
            "object_bindings_count": len(snapshot["object_bindings"]),
            "missing_originals_count": manifest["missing_originals_count"],
            "unpinned_references_count": manifest["unpinned_references_count"],
            "snapshot_sha256": manifest["snapshot_sha256"],
            "manifest_sha256": manifest["manifest_sha256"],
            "coverage_complete": coverage_complete,
            "backup_matches_latest_witness_pin": backup_pin_match,
            "witness": witness_check,
        }
        return _assert_no_secrets_in_output(result, secrets_used)
    except ValueError as exc:
        raise ValueError(_scrub_text(str(exc), secrets_used)) from None


_VAULT_KINDS = frozenset({"vault_message", "vault_message_version"})


def _require_pinned_vault(references: list[dict[str, Any]]) -> None:
    # Inventory locations may intentionally remain external; archived messages may not.
    if any(ref["kind"] in _VAULT_KINDS for ref in references):
        raise ValueError("unpinned Vault raw reference; bind every eligible message and version before backup")


def verify_candidate_backup(
    store: Any,
    *,
    backup_dir: str | Path,
    backup_key_ref: str,
    control_log_path: str | Path,
    control_key_ref: str,
    witness_path: str | Path | None = None,
    witness_ref: str | None = None,
    op_account: str | None = None,
    allow_service_account: bool = False,
    key_resolver: Callable[[str], str] | None = None,
    op_bin: str | None = None,
) -> dict[str, Any]:
    """Verify an independent backup matches the CURRENT frozen candidate Store and latest external witness.

    Invokes ``verify_independent_backup``, requires exact latest external witness
    coverage, zero missing originals and no unpinned Vault raw references, and compares decrypted eligible revisions,
    eligible pinned object bindings, and controls against ``store`` (never requiring
    backup of disallowed/excluded objects). Returns ``verified=True``,
    ``manifest_sha256``, and ``backup_id`` only on success; raises ``ValueError`` on
    any mismatch or incomplete proof.
    """
    if store is None or not hasattr(store, "db") or not hasattr(store, "export_records"):
        raise ValueError("store must be an initialized MAVEN Store")
    if witness_path is None and witness_ref is None:
        raise ValueError(
            "verify_candidate_backup requires an external control witness pin (witness_path or witness_ref)"
        )

    bdir = _explicit_absolute_path(backup_dir, "backup_dir")
    log_path = _explicit_absolute_path(control_log_path, "control_log_path")

    resolved_cache: dict[str, str] = {}

    def _cached_resolver(ref: str) -> str:
        if ref not in resolved_cache:
            val, _ = _resolve_secret(
                ref,
                label="1Password reference",
                key_resolver=key_resolver,
                op_bin=op_bin,
                op_account=op_account,
                allow_service_account=allow_service_account,
            )
            resolved_cache[ref] = val
        return resolved_cache[ref]

    try:
        ver = verify_independent_backup(
            backup_dir=bdir,
            backup_key_ref=backup_key_ref,
            control_log_path=log_path,
            control_key_ref=control_key_ref,
            witness_path=witness_path,
            witness_ref=witness_ref,
            # This private cache routes every miss through the selected mode
            # above, including witness refs. Never mix it with a second route.
            key_resolver=_cached_resolver,
        )
        if not ver.get("verified"):
            raise ValueError("independent backup verification failed")

        witness_info = ver.get("witness") or {}
        if not ver.get("coverage_complete") or witness_info.get("status") != "matched":
            reasons = witness_info.get("reasons") or ["incomplete control coverage or witness mismatch"]
            raise ValueError("external control witness coverage incomplete: " + "; ".join(reasons))
        if ver.get("backup_matches_latest_witness_pin") is not True:
            raise ValueError(
                "backup does not match external witness latest_backup pin; "
                "update witness pin for the current frozen backup before cutover"
            )
        if int(ver.get("missing_originals_count", 0)) != 0:
            raise ValueError(
                f"backup has {ver['missing_originals_count']} missing pinned original(s); cannot certify candidate"
            )

        backup_key = _cached_resolver(parse_op_ref(backup_key_ref)["reference"])
        control_key = _cached_resolver(parse_op_ref(control_key_ref)["reference"])

        manifest, snapshot, decrypted_objects, _ = recovery._load_and_verify_backup(bdir, backup_key)
        _require_pinned_vault(snapshot["unpinned_references"])
        log_ver = recovery._read_and_verify_control_log(log_path, control_key)
        ind_store_rules, _, _ = recovery._extract_independent_log_controls(log_ver["entries"])

        from .peer_revision import key as rev_key

        # Snapshot current frozen candidate eligible revisions, controls, and eligible pinned bindings atomically.
        current_bindings: list[dict[str, Any]] = []
        with store.transaction():
            current_history = store.export_records(destination="backup")
            current_controls = store.controls()
            visible_rows = store.db.execute(
                "SELECT body FROM hm_revisions WHERE visible=1 AND kind IN ('inventory.asset', 'vault_message', 'vault_message_version') ORDER BY seq"
            ).fetchall()
            for row in visible_rows:
                rec = json.loads(row[0])
                pid = rec["project_id"]
                kind = rec["kind"]
                rid = rec["id"]
                rev = rec["revision"]
                data = rec.get("data")
                if not store.permitted(pid, kind, rid, destination="backup", data=data):
                    continue
                refs = recovery._extract_managed_object_refs(store, pid, kind, rid, data)
                if not refs:
                    if kind in _VAULT_KINDS and data.get("raw") is not None and data.get("erased") is not True:
                        raise ValueError("invalid Vault raw reference; cannot certify candidate")
                    continue
                doc = rev_key(pid, kind, rid)
                for dig, sz in refs:
                    has_copy = store.db.execute(
                        "SELECT 1 FROM hm_copies WHERE doc=? AND name=? AND peer IS NULL",
                        (doc, dig),
                    ).fetchone()
                    if has_copy is None and kind in _VAULT_KINDS:
                        raise ValueError("unpinned Vault raw reference on current candidate")
                    if has_copy is not None:
                        current_bindings.append({
                            "project_id": pid,
                            "kind": kind,
                            "id": rid,
                            "revision": rev,
                            "sha256": dig,
                            "size": sz,
                        })

        # Verify current candidate's eligible pinned objects exist, are intact, and remain bound.
        unique_checked: dict[str, os.stat_result] = {}
        for b in current_bindings:
            dig, sz = b["sha256"], b["size"]
            if dig not in unique_checked:
                obj_path = store.root / "objects" / dig
                if not obj_path.exists():
                    raise ValueError(f"current candidate is missing pinned original on disk: {dig}")
                _, stat_info = recovery._read_verified_profile_object(store, dig, sz)
                unique_checked[dig] = stat_info
            if not store.bound_object(b["project_id"], b["kind"], b["id"], dig, unique_checked[dig]):
                raise ValueError(
                    f"current candidate pinned object binding invalid for {b['project_id']}/{b['kind']}/{b['id']}"
                )

        # 1) Compare eligible revisions (exact revision IDs and canonical bodies).
        backup_rev_map = {item["revision"]: _canonical_bytes(item) for item in snapshot["history"]}
        current_rev_map = {item["revision"]: _canonical_bytes(item) for item in current_history}
        if len(backup_rev_map) != len(snapshot["history"]) or backup_rev_map != current_rev_map:
            missing = len(set(current_rev_map) - set(backup_rev_map))
            extra = len(set(backup_rev_map) - set(current_rev_map))
            raise ValueError(
                f"backup eligible revisions do not match current frozen candidate "
                f"(missing={missing}, extra={extra}); backup is stale or from a different candidate"
            )

        # 2) Compare controls (backup controls == current controls, and all logged store rules applied).
        backup_ctrl_hashes = {_sha256_bytes(_canonical_bytes(r)) for r in recovery._dedup_store_controls(snapshot["controls"])}
        current_ctrl_hashes = {_sha256_bytes(_canonical_bytes(r)) for r in recovery._dedup_store_controls(current_controls)}
        if backup_ctrl_hashes != current_ctrl_hashes:
            raise ValueError(
                "backup controls do not match current frozen candidate; backup is stale or from a different candidate"
            )
        ind_rule_hashes = {_sha256_bytes(_canonical_bytes(r)) for r in ind_store_rules}
        if ind_rule_hashes != current_ctrl_hashes:
            missing_c = len(current_ctrl_hashes - ind_rule_hashes)
            extra_c = len(ind_rule_hashes - current_ctrl_hashes)
            raise ValueError(
                "independent control log does not match current frozen candidate controls "
                f"(missing={missing_c}, extra={extra_c})"
            )

        # 3) Compare eligible pinned object bindings (excluding disallowed objects).
        def _binding_key(b: dict[str, Any]) -> tuple[str, str, str, str, str, int]:
            return (
                str(b["project_id"]),
                str(b["kind"]),
                str(b["id"]),
                str(b["revision"]),
                str(b["sha256"]),
                int(b["size"]),
            )

        backup_binding_set = {_binding_key(b) for b in snapshot["object_bindings"]}
        current_binding_set = {_binding_key(b) for b in current_bindings}
        if len(backup_binding_set) != len(snapshot["object_bindings"]) or backup_binding_set != current_binding_set:
            missing_b = len(current_binding_set - backup_binding_set)
            extra_b = len(backup_binding_set - current_binding_set)
            raise ValueError(
                f"backup object bindings do not match current frozen candidate "
                f"(missing={missing_b}, extra={extra_b}); backup is stale or incomplete"
            )
        for _, _, _, _, dig, sz in current_binding_set:
            if dig not in decrypted_objects or len(decrypted_objects[dig]) != sz:
                raise ValueError(f"backup missing decrypted bytes for bound object {dig}")

        result = {
            "verified": True,
            "backup_id": str(manifest["backup_id"]),
            "manifest_sha256": str(manifest["manifest_sha256"]),
            "snapshot_sha256": str(manifest["snapshot_sha256"]),
            "backup_dir": str(bdir),
            "format_version": recovery.FORMAT_VERSION,
            "revision_count": len(current_rev_map),
            "control_count": len(current_ctrl_hashes),
            "object_bindings_count": len(current_binding_set),
            "objects_verified": len(decrypted_objects),
            "missing_originals_count": 0,
            "coverage_complete": True,
            "backup_matches_latest_witness_pin": True,
            "witness": witness_info,
        }
        return _assert_no_secrets_in_output(result, resolved_cache.values())
    except ValueError as exc:
        raise ValueError(_scrub_text(str(exc), resolved_cache.values())) from None


def clean_machine_restore(
    *,
    backup_dir: str | Path,
    target_profile: str | Path,
    backup_key_ref: str,
    control_log_path: str | Path,
    control_key_ref: str,
    witness_path: str | Path | None = None,
    witness_ref: str | None = None,
    mode: str = "total_loss",
    allow_quarantine: bool = False,
    allow_older_backup: bool = False,
    key_resolver: Callable[[str], str] | None = None,
    op_bin: str | None = None,
    op_account: str | None = None,
    allow_service_account: bool = False,
) -> dict[str, Any]:
    """Clean-machine restore with external witness rollback protection, atomic staged publish, and held authority."""
    if mode not in recovery._RESTORE_MODES:
        raise ValueError(f"unsupported restore mode: {mode!r}")
    bdir = _explicit_absolute_path(backup_dir, "backup_dir")
    tprof = _validate_new_target_profile(target_profile)
    log_path = _explicit_absolute_path(control_log_path, "control_log_path")

    backup_key, bkp_ref_meta = _resolve_secret(
        backup_key_ref,
        label="backup_key_ref",
        key_resolver=key_resolver,
        op_bin=op_bin,
        op_account=op_account,
        allow_service_account=allow_service_account,
    )
    control_key, ctrl_ref_meta = _resolve_secret(
        control_key_ref,
        label="control_key_ref",
        key_resolver=key_resolver,
        op_bin=op_bin,
        op_account=op_account,
        allow_service_account=allow_service_account,
    )
    secrets_used = (backup_key, control_key)

    try:
        if hmac.compare_digest(backup_key, control_key):
            raise ValueError("backup_key and control_key must be distinct secrets")

        # 1) Pre-flight verify backup package BEFORE touching target_profile filesystem.
        manifest, snapshot, _, _ = recovery._load_and_verify_backup(bdir, backup_key)
        log_ver = recovery._read_and_verify_control_log(log_path, control_key)

        expected_cov: dict[str, Any] = {}
        witness_status = "missing_external_witness"
        witness_sources: list[str] = []
        witness_warnings: list[str] = []
        witness_summary: dict[str, Any] | None = None
        witness_indep_storage = False
        backup_pin_match: bool | None = None

        if witness_path is None and witness_ref is None:
            if not allow_quarantine:
                raise ValueError(
                    "rollback protection requires an external control witness pin (witness_path or witness_ref); "
                    "pass allow_quarantine=True only for quarantined inspection with zero exposed records"
                )
        else:
            loaded = load_witness_pin(
                control_key=control_key,
                witness_path=witness_path,
                witness_ref=witness_ref,
                key_resolver=key_resolver,
                op_bin=op_bin,
                op_account=op_account,
                allow_service_account=allow_service_account,
                profile_root=tprof,
                storage_root=bdir.parent,
                control_log_path=log_path,
            )
            pin = loaded["pin"]
            witness_sources = loaded["sources"]
            witness_warnings = loaded["warnings"]
            witness_summary = _summarize_witness_pin(pin)
            witness_indep_storage = loaded["independent_of_storage"]

            cmp = compare_control_log_with_witness(log_ver, pin)
            witness_status = cmp["status"]
            expected_cov = cmp["expected_control_coverage"]

            # Forked or replaced control log is ALWAYS a hard failure (never quarantine tampered history).
            if cmp["tamper_or_fork_detected"]:
                raise ValueError(
                    "rollback/tamper protection rejected restore: " + "; ".join(cmp["reasons"])
                )
            if not cmp["coverage_complete"] and not allow_quarantine:
                raise ValueError(
                    "rollback protection rejected restore: "
                    + "; ".join(cmp["reasons"])
                    + " (pass allow_quarantine=True only for quarantined recovery with zero exposed records)"
                )
            if cmp["coverage_complete"]:
                ind_rules, _, _ = recovery._extract_independent_log_controls(log_ver["entries"])
                ind_hashes = {_sha256_bytes(_canonical_bytes(r)) for r in ind_rules}
                bkp_hashes = {_sha256_bytes(_canonical_bytes(r)) for r in recovery._dedup_store_controls(snapshot["controls"])}
                if not bkp_hashes <= ind_hashes:
                    raise ValueError(
                        "control coverage incomplete: backup contains store controls missing from independent control log"
                    )

            pinned_backup = pin.get("latest_backup")
            if pinned_backup is not None:
                backup_pin_match = (
                    manifest["backup_id"] == pinned_backup["backup_id"]
                    and hmac.compare_digest(manifest["manifest_sha256"], pinned_backup["manifest_sha256"])
                    and hmac.compare_digest(manifest["snapshot_sha256"], pinned_backup["snapshot_sha256"])
                )
                if not backup_pin_match and not allow_older_backup:
                    raise ValueError(
                        "backup rollback protection rejected restore: backup package does not match external witness "
                        f"latest_backup pin ({pinned_backup['backup_id']}); pass allow_older_backup=True only when "
                        "deliberately restoring an earlier verified snapshot under full latest controls"
                    )

        # 2) Stage clean-machine restore in a private sibling directory; atomic publish on success only!
        tprof.parent.mkdir(parents=True, exist_ok=True)
        staging_dir = Path(tempfile.mkdtemp(prefix=".hm-restore-stage-", dir=tprof.parent))
        os.chmod(staging_dir, 0o700)
        published = False
        try:
            with closing(Store(staging_dir)) as clean_store:
                restore_args: dict[str, Any] = {
                    "backup_dir": str(bdir),
                    "key": backup_key,
                    "mode": mode,
                    "allow_quarantine": allow_quarantine,
                    "expected_control_coverage": expected_cov,
                }
                if log_ver["exists"]:
                    restore_args["control_log_path"] = str(log_path)
                    restore_args["control_key"] = control_key
                restore_res = recovery.handle(clean_store, "recovery.restore", restore_args)

                # Enforce strict post-restore authority hold invariants before publishing.
                if (
                    not recovery.held(clean_store)
                    or not recovery.held(clean_store, capability="jobs")
                    or not recovery.held(clean_store, capability="network")
                ):
                    raise ValueError("internal safety invariant failed: restored profile was not held")
                if restore_res.get("network_effects_enabled") or restore_res.get("jobs_enabled"):
                    raise ValueError("internal safety invariant failed: effects or jobs enabled after restore")

                # This new Store indexed accepted heads during restore. Check the
                # full projection without securely deleting and rewriting every term.
                indexed = clean_store.db.execute("SELECT rowid FROM hm_search ORDER BY rowid")
                expected = clean_store.db.execute(
                    "SELECT min(seq) FROM hm_revisions WHERE visible=1 "
                    "GROUP BY doc HAVING count(*)=1 ORDER BY min(seq)"
                )
                if not all(a[0] == b[0] for a, b in zip(indexed, expected, strict=True)):
                    raise ValueError("restored search projection does not match visible heads")

            if tprof.exists() or tprof.is_symlink():
                raise ValueError(f"target_profile appeared during staged restore: {tprof}")
            os.rename(staging_dir, tprof)
            published = True
            dir_fd = os.open(tprof.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        finally:
            if not published and staging_dir.exists():
                shutil.rmtree(staging_dir, ignore_errors=True)

        # 3) Post-publish verification at final target_profile path (inode bindings & hold intact).
        final_objects: list[dict[str, Any]] = []
        with closing(Store(tprof)) as verify_store:
            if (
                not recovery.held(verify_store)
                or not recovery.held(verify_store, capability="jobs")
                or not recovery.held(verify_store, capability="network")
            ):
                raise ValueError("post-publish check failed: target profile is not held")
            for obj in restore_res["restored_objects"]:
                final_path = tprof / "objects" / obj["sha256"]
                if not final_path.exists():
                    raise ValueError(f"post-publish check failed: missing restored object {obj['sha256']}")
                if not verify_store.bound_object(
                    obj["project_id"], obj["kind"], obj["id"], obj["sha256"], final_path.lstat()
                ):
                    raise ValueError(f"post-publish check failed: object binding broken for {obj['sha256']}")
                final_objects.append({**obj, "path": str(final_path)})
            authority_status = recovery.handle(verify_store, "recovery.authority.status", {})

        restore_res = {**restore_res, "restored_objects": final_objects}
        result = {
            "target_profile": str(tprof),
            "restore": restore_res,
            "authority_status": authority_status,
            "held": True,
            "jobs_held": True,
            "network_held": True,
            "witness": {
                "sources": witness_sources,
                "status": witness_status,
                "independent_of_profile_and_keychain": bool(witness_sources),
                "independent_of_storage": witness_indep_storage,
                "warnings": witness_warnings,
                "backup_matches_latest_witness_pin": backup_pin_match,
                "summary": witness_summary,
            },
            "key_refs": {
                "backup_key_ref": bkp_ref_meta["reference"],
                "control_key_ref": ctrl_ref_meta["reference"],
            },
            "next_steps": [
                "Inspect restored records, quarantine list, and authority status in isolation.",
                "Fence old devices and external provider grants independently before enabling effects.",
                "Run owner-confirmed recovery.authority.release with the exact release_preview_digest only when ready.",
            ],
        }
        return _assert_no_secrets_in_output(result, secrets_used)
    except ValueError as exc:
        raise ValueError(_scrub_text(str(exc), secrets_used)) from None


def release_quarantine(
    *,
    profile_root: str | Path,
    control_log_path: str | Path,
    control_key_ref: str,
    backup_key_ref: str,
    witness_path: str | Path | None = None,
    witness_ref: str | None = None,
    key_resolver: Callable[[str], str] | None = None,
    op_bin: str | None = None,
    op_account: str | None = None,
    allow_service_account: bool = False,
) -> dict[str, Any]:
    """Release quarantined records/objects once the full control log matches the external witness pin."""
    prof = _validate_existing_profile(profile_root)
    log_path = _explicit_absolute_path(control_log_path, "control_log_path")

    control_key, ctrl_ref_meta = _resolve_secret(
        control_key_ref,
        label="control_key_ref",
        key_resolver=key_resolver,
        op_bin=op_bin,
        op_account=op_account,
        allow_service_account=allow_service_account,
    )
    backup_key, bkp_ref_meta = _resolve_secret(
        backup_key_ref,
        label="backup_key_ref",
        key_resolver=key_resolver,
        op_bin=op_bin,
        op_account=op_account,
        allow_service_account=allow_service_account,
    )
    secrets_used = (control_key, backup_key)

    try:
        if hmac.compare_digest(backup_key, control_key):
            raise ValueError("backup_key and control_key must be distinct secrets")

        loaded = load_witness_pin(
            control_key=control_key,
            witness_path=witness_path,
            witness_ref=witness_ref,
            key_resolver=key_resolver,
            op_bin=op_bin,
            op_account=op_account,
            allow_service_account=allow_service_account,
            profile_root=prof,
            control_log_path=log_path,
        )
        pin = loaded["pin"]
        log_ver = recovery._read_and_verify_control_log(log_path, control_key)
        cmp = compare_control_log_with_witness(log_ver, pin)
        if not cmp["coverage_complete"]:
            raise ValueError(
                "cannot release quarantine; control log does not satisfy external witness pin: "
                + "; ".join(cmp["reasons"])
            )

        with closing(Store(prof)) as store:
            rel = recovery.handle(
                store,
                "recovery.quarantine.release",
                {
                    "control_log_path": str(log_path),
                    "control_key": control_key,
                    "expected_control_coverage": cmp["expected_control_coverage"],
                    "key": backup_key,
                },
            )
            store.rebuild_search()
            still_held = recovery.held(store)
            jobs_held = recovery.held(store, capability="jobs")
            network_held = recovery.held(store, capability="network")

        result = {
            "profile_root": str(prof),
            "quarantine_release": rel,
            "held": still_held,
            "jobs_held": jobs_held,
            "network_held": network_held,
            "witness": {
                "sources": loaded["sources"],
                "status": cmp["status"],
                "summary": _summarize_witness_pin(pin),
            },
            "key_refs": {
                "backup_key_ref": bkp_ref_meta["reference"],
                "control_key_ref": ctrl_ref_meta["reference"],
            },
        }
        return _assert_no_secrets_in_output(result, secrets_used)
    except ValueError as exc:
        raise ValueError(_scrub_text(str(exc), secrets_used)) from None


def run_isolated_drill(
    *,
    backup_dir: str | Path,
    backup_key_ref: str,
    control_log_path: str | Path | None = None,
    control_key_ref: str | None = None,
    witness_path: str | Path | None = None,
    witness_ref: str | None = None,
    simulate_missing_control_tail: bool = False,
    expected_object_digests: list[str] | None = None,
    host_profile_root: str | Path | None = None,
    key_resolver: Callable[[str], str] | None = None,
    op_bin: str | None = None,
    op_account: str | None = None,
    allow_service_account: bool = False,
) -> dict[str, Any]:
    """Run an isolated clean-machine restore drill without touching any live or target profile."""
    bdir = _explicit_absolute_path(backup_dir, "backup_dir")
    backup_key, bkp_ref_meta = _resolve_secret(
        backup_key_ref,
        label="backup_key_ref",
        key_resolver=key_resolver,
        op_bin=op_bin,
        op_account=op_account,
        allow_service_account=allow_service_account,
    )
    secrets_used: list[str] = [backup_key]

    try:
        control_key: str | None = None
        ctrl_ref_str: str | None = None
        log_path: Path | None = None
        expected_cov: dict[str, Any] = {}
        witness_meta: dict[str, Any] | None = None

        if control_log_path is not None or witness_path is not None or witness_ref is not None:
            if control_key_ref is None:
                raise ValueError("control_key_ref is required when drilling with a control log or witness pin")
            control_key, ctrl_meta = _resolve_secret(
                control_key_ref,
                label="control_key_ref",
                key_resolver=key_resolver,
                op_bin=op_bin,
                op_account=op_account,
                allow_service_account=allow_service_account,
            )
            ctrl_ref_str = ctrl_meta["reference"]
            secrets_used.append(control_key)
            if hmac.compare_digest(backup_key, control_key):
                raise ValueError("backup_key and control_key must be distinct secrets")

            if control_log_path is not None:
                log_path = _explicit_absolute_path(control_log_path, "control_log_path")

            if witness_path is not None or witness_ref is not None:
                loaded = load_witness_pin(
                    control_key=control_key,
                    witness_path=witness_path,
                    witness_ref=witness_ref,
                    key_resolver=key_resolver,
                    op_bin=op_bin,
                    op_account=op_account,
                    allow_service_account=allow_service_account,
                    storage_root=bdir.parent,
                    control_log_path=log_path,
                )
                pin = loaded["pin"]
                expected_cov = {
                    "min_seq": pin["tip_seq"],
                    "tip_hash": pin["tip_hash"],
                    "origins": pin["origin_coverage"],
                }
                if pin["control_log_id"] is not None:
                    expected_cov["genesis_hash"] = pin["control_log_id"]
                witness_meta = {
                    "sources": loaded["sources"],
                    "independent_of_profile_and_keychain": loaded["independent_of_profile_and_keychain"],
                    "independent_of_storage": loaded["independent_of_storage"],
                    "warnings": loaded["warnings"],
                    "summary": _summarize_witness_pin(pin),
                }

        drill_args: dict[str, Any] = {
            "backup_dir": str(bdir),
            "key": backup_key,
            "expected_control_coverage": expected_cov,
            "simulate_missing_control_tail": bool(simulate_missing_control_tail),
        }
        if log_path is not None:
            drill_args["control_log_path"] = str(log_path)
            drill_args["control_key"] = control_key
        if expected_object_digests:
            drill_args["expected_object_digests"] = list(expected_object_digests)

        if host_profile_root is not None:
            hprof = _validate_existing_profile(host_profile_root)
            with closing(Store(hprof)) as host_store:
                _assert_not_rehearsal_profile(host_store)
                drill_res = recovery.handle(host_store, "recovery.drill.run", drill_args)
        else:
            with tempfile.TemporaryDirectory(prefix="hm_standalone_drill_") as tmpdir:
                with closing(Store(Path(tmpdir) / "ephemeral_host")) as host_store:
                    drill_res = recovery.handle(host_store, "recovery.drill.run", drill_args)

        result = {
            "drill": drill_res,
            "backup_dir": str(bdir),
            "control_log_path": str(log_path) if log_path is not None else None,
            "witness": witness_meta,
            "key_refs": {
                "backup_key_ref": bkp_ref_meta["reference"],
                "control_key_ref": ctrl_ref_str,
            },
        }
        return _assert_no_secrets_in_output(result, secrets_used)
    except ValueError as exc:
        raise ValueError(_scrub_text(str(exc), secrets_used)) from None


def inspect_authority(*, profile_root: str | Path) -> dict[str, Any]:
    """Read-only inspection of recovery hold, authority generation, and quarantine state."""
    prof = _validate_existing_profile(profile_root)
    with closing(Store(prof)) as store:
        status = recovery.handle(store, "recovery.authority.status", {})
        quarantine = recovery.handle(store, "recovery.quarantine.list", {})
        return {
            "profile_root": str(prof),
            "held": recovery.held(store),
            "jobs_held": recovery.held(store, capability="jobs"),
            "network_held": recovery.held(store, capability="network"),
            "authority_status": status,
            "quarantine": quarantine,
        }


# ---------------------------------------------------------------------------
# Operator module CLI (no raw secret flags on argv; JSON output only)
# ---------------------------------------------------------------------------

def _emit(payload: dict[str, Any]) -> None:
    print(json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False), flush=True)


def _add_op_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--op-bin", help="Explicit path to 1Password CLI ('op'); defaults to PATH lookup")
    parser.add_argument("--op-account", help="Optional 1Password account shorthand/UUID")
    parser.add_argument(
        "--allow-service-account",
        action="store_true",
        help="Require OP_SERVICE_ACCOUNT_TOKEN only (no desktop, --op-account, --op-bin or built-in vaults)",
    )


def _add_witness_read_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--witness-path", help="Path to external control witness pin JSON file")
    parser.add_argument("--witness-ref", help="1Password CLI reference (op://...) containing witness pin JSON")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m tools.maven.independent_backup",
        description=(
            "Production MAVEN independent backup, external control witness pin, and clean-machine restore. "
            "Never pass raw secret values on argv; use 1Password CLI references (op://...)."
        ),
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_info = sub.add_parser("info", help="Report dependencies, hard limits, and safe operator invocations")
    p_info.add_argument("--op-bin", help="Optional 1Password CLI path to inspect")

    p_ctrl = sub.add_parser("control-record", help="Record a Store control to independent log and advance witness pin")
    p_ctrl.add_argument("--profile", required=True, help="Absolute path to initialized MAVEN profile")
    p_ctrl.add_argument("--control-type", required=True, choices=sorted(recovery._CONTROL_TYPES))
    p_ctrl.add_argument("--target-json", required=True, help="JSON object describing the control target")
    p_ctrl.add_argument("--control-log", required=True, help="Explicit independent control log path")
    p_ctrl.add_argument("--control-key-ref", required=True, help="1Password CLI ref (op://...) for control key")
    p_ctrl.add_argument("--witness-path", help="External control witness pin file path to update")
    p_ctrl.add_argument("--exchange-dir", help="Optional peer pickup/exchange folder to guard against overlap")
    p_ctrl.add_argument("--require-separate-witness-medium", action="store_true")
    _add_op_flags(p_ctrl)

    p_wupd = sub.add_parser("witness-update", help="Monotonically advance an external control witness pin")
    p_wupd.add_argument("--control-log", required=True, help="Explicit independent control log path")
    p_wupd.add_argument("--control-key-ref", required=True, help="1Password CLI ref (op://...) for control key")
    p_wupd.add_argument("--witness-path", required=True, help="External control witness pin file path")
    p_wupd.add_argument("--updated-by-device", default="operator", help="Device/operator label for witness metadata")
    p_wupd.add_argument("--backup-dir", help="Optional verified backup directory to pin as latest_backup")
    p_wupd.add_argument("--backup-key-ref", help="1Password CLI ref (op://...) for backup key (with --backup-dir)")
    p_wupd.add_argument("--storage-root", help="Optional backup storage root for independence check")
    p_wupd.add_argument("--require-separate-witness-medium", action="store_true")
    _add_op_flags(p_wupd)

    p_wver = sub.add_parser("witness-verify", help="Verify independent control log against external witness pin")
    p_wver.add_argument("--control-log", required=True, help="Explicit independent control log path")
    p_wver.add_argument("--control-key-ref", required=True, help="1Password CLI ref (op://...) for control key")
    p_wver.add_argument("--backup-dir", help="Optional backup directory to verify against witness latest_backup pin")
    p_wver.add_argument("--backup-key-ref", help="1Password CLI ref (op://...) for backup key")
    _add_witness_read_flags(p_wver)
    _add_op_flags(p_wver)

    p_bkp = sub.add_parser("backup", help="Create verified encrypted backup in explicit independent storage")
    p_bkp.add_argument("--profile", required=True, help="Absolute path to initialized MAVEN profile")
    p_bkp.add_argument("--storage-root", required=True, help="Explicit independent backup directory (e.g. Drive path)")
    p_bkp.add_argument("--second-storage-root", help="Optional separately controlled second backup destination")
    p_bkp.add_argument("--control-log", required=True, help="Explicit independent control log path")
    p_bkp.add_argument("--backup-key-ref", required=True, help="1Password CLI ref (op://...) for backup key")
    p_bkp.add_argument("--control-key-ref", required=True, help="1Password CLI ref (op://...) for control key")
    p_bkp.add_argument("--destination-account", help="Optional account label for primary storage")
    p_bkp.add_argument("--second-destination-account", help="Optional account label for second storage")
    p_bkp.add_argument("--exchange-account", help="Optional account label for peer exchange to flag shared accounts")
    p_bkp.add_argument("--exchange-dir", help="Optional peer exchange directory to guard against overlap")
    p_bkp.add_argument("--retention-days", type=int, help="Optional retention policy days")
    p_bkp.add_argument("--min-free-bytes", type=int, help="Optional minimum free bytes required before backup")
    p_bkp.add_argument("--backup-id", help="Optional explicit backup ID")
    p_bkp.add_argument("--skip-drill", action="store_true", help="Skip immediate isolated restore drill")
    p_bkp.add_argument("--require-separate-witness-medium", action="store_true")
    _add_witness_read_flags(p_bkp)
    _add_op_flags(p_bkp)

    p_ver = sub.add_parser("verify", help="Verify encrypted backup package, control log, and witness on clean machine")
    p_ver.add_argument("--backup-dir", required=True, help="Path to encrypted backup directory (bkp-...)")
    p_ver.add_argument("--backup-key-ref", required=True, help="1Password CLI ref (op://...) for backup key")
    p_ver.add_argument("--control-log", help="Optional independent control log path")
    p_ver.add_argument("--control-key-ref", help="1Password CLI ref (op://...) for control key")
    _add_witness_read_flags(p_ver)
    _add_op_flags(p_ver)

    p_res = sub.add_parser("restore", help="Clean-machine restore with rollback protection and held authority")
    p_res.add_argument("--backup-dir", required=True, help="Path to encrypted backup directory (bkp-...)")
    p_res.add_argument("--target-profile", required=True, help="New non-existent path for restored clean profile")
    p_res.add_argument("--backup-key-ref", required=True, help="1Password CLI ref (op://...) for backup key")
    p_res.add_argument("--control-log", required=True, help="Explicit independent control log path")
    p_res.add_argument("--control-key-ref", required=True, help="1Password CLI ref (op://...) for control key")
    p_res.add_argument("--mode", default="total_loss", choices=sorted(recovery._RESTORE_MODES))
    p_res.add_argument(
        "--allow-quarantine",
        action="store_true",
        help="Allow quarantined recovery (zero exposed unverified records/objects) when control tail is incomplete",
    )
    p_res.add_argument(
        "--allow-older-backup",
        action="store_true",
        help="Allow restoring an earlier verified backup snapshot while still requiring full latest witness controls",
    )
    _add_witness_read_flags(p_res)
    _add_op_flags(p_res)

    p_qrel = sub.add_parser("quarantine-release", help="Release quarantined records once witnessed control log is complete")
    p_qrel.add_argument("--profile", required=True, help="Absolute path to restored MAVEN profile")
    p_qrel.add_argument("--control-log", required=True, help="Explicit independent control log path")
    p_qrel.add_argument("--control-key-ref", required=True, help="1Password CLI ref (op://...) for control key")
    p_qrel.add_argument("--backup-key-ref", required=True, help="1Password CLI ref (op://...) for backup key")
    _add_witness_read_flags(p_qrel)
    _add_op_flags(p_qrel)

    p_drill = sub.add_parser("drill", help="Run an isolated clean-machine restore drill")
    p_drill.add_argument("--backup-dir", required=True, help="Path to encrypted backup directory")
    p_drill.add_argument("--backup-key-ref", required=True, help="1Password CLI ref (op://...) for backup key")
    p_drill.add_argument("--control-log", help="Optional independent control log path")
    p_drill.add_argument("--control-key-ref", help="1Password CLI ref (op://...) for control key")
    p_drill.add_argument("--host-profile", help="Optional existing profile to record drill history in")
    p_drill.add_argument("--simulate-missing-control-tail", action="store_true")
    p_drill.add_argument("--expect-object", action="append", default=[], help="Expected pinned object sha256")
    _add_witness_read_flags(p_drill)
    _add_op_flags(p_drill)

    p_auth = sub.add_parser("authority-status", help="Inspect recovery hold, authority generation, and quarantine")
    p_auth.add_argument("--profile", required=True, help="Absolute path to MAVEN profile")

    return parser


def main(
    argv: list[str] | None = None,
    *,
    key_resolver: Callable[[str], str] | None = None,
) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "info":
            _emit(dependencies_and_limits(op_bin=args.op_bin))
            return 0
        if args.command == "authority-status":
            _emit(inspect_authority(profile_root=args.profile))
            return 0

        op_kwargs = {
            "key_resolver": key_resolver,
            "op_bin": args.op_bin,
            "op_account": args.op_account,
            "allow_service_account": args.allow_service_account,
        }

        if args.command == "control-record":
            try:
                target = json.loads(args.target_json)
            except json.JSONDecodeError as exc:
                raise ValueError(f"invalid --target-json: {exc}") from exc
            if not isinstance(target, dict):
                raise ValueError("--target-json must decode to a JSON object")
            _emit(
                record_control(
                    profile_root=args.profile,
                    control_type=args.control_type,
                    target=target,
                    control_log_path=args.control_log,
                    control_key_ref=args.control_key_ref,
                    witness_path=args.witness_path,
                    require_separate_witness_medium=args.require_separate_witness_medium,
                    exchange_dir=args.exchange_dir,
                    **op_kwargs,
                )
            )
            return 0

        if args.command == "witness-update":
            _emit(
                update_witness(
                    control_log_path=args.control_log,
                    control_key_ref=args.control_key_ref,
                    witness_path=args.witness_path,
                    updated_by_device=args.updated_by_device,
                    backup_dir=args.backup_dir,
                    backup_key_ref=args.backup_key_ref,
                    storage_root=args.storage_root,
                    require_separate_witness_medium=args.require_separate_witness_medium,
                    **op_kwargs,
                )
            )
            return 0

        if args.command == "witness-verify":
            _emit(
                verify_witness(
                    control_log_path=args.control_log,
                    control_key_ref=args.control_key_ref,
                    witness_path=args.witness_path,
                    witness_ref=args.witness_ref,
                    backup_dir=args.backup_dir,
                    backup_key_ref=args.backup_key_ref,
                    **op_kwargs,
                )
            )
            return 0

        if args.command == "backup":
            _emit(
                create_independent_backup(
                    profile_root=args.profile,
                    storage_root=args.storage_root,
                    backup_key_ref=args.backup_key_ref,
                    control_key_ref=args.control_key_ref,
                    control_log_path=args.control_log,
                    witness_path=args.witness_path,
                    witness_ref=args.witness_ref,
                    second_storage_root=args.second_storage_root,
                    destination_account=args.destination_account,
                    second_destination_account=args.second_destination_account,
                    exchange_account=args.exchange_account,
                    exchange_dir=args.exchange_dir,
                    retention_days=args.retention_days,
                    min_free_bytes=args.min_free_bytes,
                    backup_id=args.backup_id,
                    verify_restore_drill=not args.skip_drill,
                    require_separate_witness_medium=args.require_separate_witness_medium,
                    **op_kwargs,
                )
            )
            return 0

        if args.command == "verify":
            _emit(
                verify_independent_backup(
                    backup_dir=args.backup_dir,
                    backup_key_ref=args.backup_key_ref,
                    control_log_path=args.control_log,
                    control_key_ref=args.control_key_ref,
                    witness_path=args.witness_path,
                    witness_ref=args.witness_ref,
                    **op_kwargs,
                )
            )
            return 0

        if args.command == "restore":
            _emit(
                clean_machine_restore(
                    backup_dir=args.backup_dir,
                    target_profile=args.target_profile,
                    backup_key_ref=args.backup_key_ref,
                    control_log_path=args.control_log,
                    control_key_ref=args.control_key_ref,
                    witness_path=args.witness_path,
                    witness_ref=args.witness_ref,
                    mode=args.mode,
                    allow_quarantine=args.allow_quarantine,
                    allow_older_backup=args.allow_older_backup,
                    **op_kwargs,
                )
            )
            return 0

        if args.command == "quarantine-release":
            _emit(
                release_quarantine(
                    profile_root=args.profile,
                    control_log_path=args.control_log,
                    control_key_ref=args.control_key_ref,
                    backup_key_ref=args.backup_key_ref,
                    witness_path=args.witness_path,
                    witness_ref=args.witness_ref,
                    **op_kwargs,
                )
            )
            return 0

        if args.command == "drill":
            _emit(
                run_isolated_drill(
                    backup_dir=args.backup_dir,
                    backup_key_ref=args.backup_key_ref,
                    control_log_path=args.control_log,
                    control_key_ref=args.control_key_ref,
                    witness_path=args.witness_path,
                    witness_ref=args.witness_ref,
                    simulate_missing_control_tail=args.simulate_missing_control_tail,
                    expected_object_digests=args.expect_object or None,
                    host_profile_root=args.host_profile,
                    **op_kwargs,
                )
            )
            return 0

        raise ValueError(f"unsupported command: {args.command}")
    except ValueError as exc:
        _emit({"status": "error", "error": str(exc)})
        return 2
    except (OSError, sqlite3.Error) as exc:
        _emit({"status": "error", "error": f"runtime I/O or database error: {type(exc).__name__}"})
        return 2


if __name__ == "__main__":
    sys.exit(main())
