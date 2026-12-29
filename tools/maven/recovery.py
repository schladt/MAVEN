"""Verified encrypted backups, independent control coverage, fresh-profile restore
with unresolved-tail quarantine, fresh authority generation, durable recovery hold,
and isolated restore drills against the real MAVEN Store.

Public exports:
- ``held(store, *, capability=None) -> bool``: True while a post-restore recovery
  hold is active or a requested execution capability (``'jobs'`` or ``'network'``)
  remains disabled until explicitly approved ``recovery.authority.release``.
- ``handle(store, op, args) -> dict``: dispatches ``recovery.*`` operations,
  returning JSON-safe dicts and raising ``ValueError`` on rejection.

Design invariants (Format v3):
- Backups capture ``Store.export_records(destination='backup')`` (exact revisions,
  full ancestry, conflict heads, filtered by real destination denials),
  ``Store.controls()``, and profile-pinned ``hm_copies`` for backup-eligible
  ``inventory.asset``, ``vault_message``, and ``vault_message_version`` records verified via
  ``Store.bound_object`` and revision rechecks. Arbitrary ``object_paths`` and
  ``destination_name`` overrides are rejected.
- Human passphrases derive keys via maintained ``scrypt`` with separate domain
  separation for backup encryption and independent control logs (never HKDF
  directly on passwords).
- Controls use ``Store.erase`` / ``Store.restrict`` (and ``peer_identity.revoke`` /
  ``effects`` grant revocation where applicable) — no parallel shadow policy.
- Restore and drills run exclusively on real ``Store`` instances: apply verified
  controls first via ``Store.apply_controls``, then import exact unmodified history
  via ``Store.restore_records``, then install verified pinned bytes to
  ``store.root / 'objects' / <digest>`` and call ``Store.track_object`` inside a
  guarded transaction. Quarantined or excluded records never expose bytes to
  ``objects/``.
- Local state lives in ``recovery_*`` tables in ``store.db`` inside
  ``store.transaction()`` (no raw ``db.commit()``).
"""
from __future__ import annotations

import base64
from collections.abc import Iterator, Mapping
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import shutil
import stat
import tempfile
import time
from typing import Any
from uuid import uuid4

FORMAT_VERSION = 3

_STREAM_CHUNK_SIZE = 64 * 1024

_SCRYPT_N = 2 ** 14
_SCRYPT_MIN_N = 2 ** 14
_SCRYPT_R = 8
_SCRYPT_P = 1
_BACKUP_KDF_DOMAIN = b"maven-recovery-v3:backup-scrypt:"
_CONTROL_KDF_DOMAIN = b"maven-recovery-v3:control-log-scrypt:"

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")

_EFFECTS_PROJECT_ID = "nexus"
_KIND_EFFECT_GENERATION = "effect_generation"
_KIND_EFFECT_GRANT = "effect_grant"
_KIND_EFFECT_OP = "effect_operation"
_KIND_JOB_WORKFLOW = "job_workflow"

_MANAGED_OBJECT_KINDS = frozenset({"inventory.asset", "vault_message", "vault_message_version"})

_CONTROL_TYPES = frozenset({
    "erasure",
    "scope_restriction",
    "device_revocation",
    "grant_invalidation",
})
_RESTORE_MODES = frozenset({
    "total_loss",
    "machine_rebuild",
})
_FORBIDDEN_SECRET_KEYS = frozenset({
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
    "service_account_token",
})
_PEM_RE = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _canonical_bytes(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _require_nonempty_str(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string")
    return value


def _require_dict(value: Any, name: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"{name} must be a dict")
    return value


def _is_sha256(value: Any) -> bool:
    return isinstance(value, str) and bool(_SHA256_RE.fullmatch(value))


def _check_no_secrets(value: Any, *, context: str = "payload") -> None:
    if isinstance(value, dict):
        for k, v in value.items():
            if str(k).lower() in _FORBIDDEN_SECRET_KEYS:
                raise ValueError(f"forbidden sensitive field '{k}' in {context}")
            _check_no_secrets(v, context=context)
    elif isinstance(value, list):
        for item in value:
            _check_no_secrets(item, context=context)
    elif isinstance(value, str):
        if _PEM_RE.search(value):
            raise ValueError(f"private key material is forbidden in {context}")


def _new_scrypt_kdf() -> dict[str, Any]:
    return {
        "alg": "scrypt",
        "n": _SCRYPT_N,
        "r": _SCRYPT_R,
        "p": _SCRYPT_P,
        "salt_b64": base64.b64encode(os.urandom(16)).decode("ascii"),
    }


def _derive_scrypt_key(passphrase: str, kdf: dict[str, Any], *, domain: bytes, key_name: str = "key") -> bytes:
    from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

    raw = _require_nonempty_str(passphrase, key_name).encode("utf-8")
    if not isinstance(kdf, dict) or kdf.get("alg") != "scrypt":
        raise ValueError("unsupported or tampered KDF header; format v3 requires scrypt")
    n = kdf.get("n")
    r = kdf.get("r")
    p = kdf.get("p")
    if (
        type(n) is not int or n < _SCRYPT_MIN_N or (n & (n - 1)) != 0
        or type(r) is not int or r < 8
        or type(p) is not int or p < 1
    ):
        raise ValueError("weak or invalid scrypt parameters")
    try:
        salt = base64.b64decode(str(kdf["salt_b64"]), validate=True)
    except Exception as exc:
        raise ValueError(f"corrupt scrypt salt: {exc}") from exc
    if len(salt) != 16:
        raise ValueError("corrupt scrypt salt length")
    return Scrypt(salt=domain + salt, length=32, n=n, r=r, p=p).derive(raw)


def _derive_subkey(master_key: bytes, salt: bytes, purpose: bytes) -> bytes:
    """Expand a 256-bit scrypt master key into a per-blob AEAD key (never called on raw passwords)."""
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF

    return HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=salt,
        info=b"maven-recovery-v3:subkey:" + purpose,
    ).derive(master_key)


def _encrypt_blob_with_master(plaintext: bytes, master_key: bytes, aad: bytes, purpose: bytes) -> dict[str, str]:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    salt = os.urandom(16)
    nonce = os.urandom(12)
    key = _derive_subkey(master_key, salt, purpose)
    ct = AESGCM(key).encrypt(nonce, plaintext, aad)
    ct_b64 = base64.b64encode(ct).decode("ascii")
    del ct
    return {
        "alg": "AES-256-GCM",
        "salt_b64": base64.b64encode(salt).decode("ascii"),
        "nonce_b64": base64.b64encode(nonce).decode("ascii"),
        "ciphertext_b64": ct_b64,
    }


def _decrypt_blob_with_master(envelope: dict[str, Any], master_key: bytes, aad: bytes, purpose: bytes) -> bytes:
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    if not isinstance(envelope, dict) or envelope.get("alg") != "AES-256-GCM":
        raise ValueError("tampered or unsupported encrypted envelope")
    try:
        salt = base64.b64decode(envelope["salt_b64"], validate=True)
        nonce = base64.b64decode(envelope["nonce_b64"], validate=True)
        ct = base64.b64decode(envelope["ciphertext_b64"], validate=True)
    except Exception as exc:
        raise ValueError(f"corrupt encrypted envelope encoding: {exc}") from exc
    if len(salt) != 16 or len(nonce) != 12:
        raise ValueError("corrupt encrypted envelope parameters")
    key = _derive_subkey(master_key, salt, purpose)
    try:
        return AESGCM(key).decrypt(nonce, ct, aad)
    except InvalidTag as exc:
        raise ValueError("backup integrity check failed: invalid key or tampered data") from exc
    finally:
        del ct


def _fsync_dir(directory: Path) -> None:
    dir_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def _atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.{uuid4().hex}.tmp"
    try:
        with tmp.open("w", encoding="utf-8", newline="\n") as fh:
            json.dump(data, fh, sort_keys=True, indent=2, ensure_ascii=True)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


def _copy_staged_backup_tree(src_dir: Path, dst_dir: Path) -> None:
    """Stream-copy a staged backup directory tree into an empty staging dir with per-file fsync."""
    src_objects = src_dir / "objects"
    dst_objects = dst_dir / "objects"
    dst_objects.mkdir(parents=True, exist_ok=True)

    def _copy_regular_file(src_file: Path, dst_file: Path) -> None:
        with (
            os.fdopen(os.open(src_file, os.O_RDONLY | os.O_NOFOLLOW), "rb") as src_fh,
            dst_file.open("wb") as dst_fh,
        ):
            shutil.copyfileobj(src_fh, dst_fh, length=_STREAM_CHUNK_SIZE)
            dst_fh.flush()
            os.fsync(dst_fh.fileno())

    for entry in sorted(src_objects.iterdir(), key=lambda p: p.name):
        if entry.is_symlink() or not entry.is_file():
            raise ValueError(f"unsafe staged backup object entry: {entry.name}")
        _copy_regular_file(entry, dst_objects / entry.name)
    _fsync_dir(dst_objects)

    for top_name in ("snapshot.enc", "manifest.json"):
        _copy_regular_file(src_dir / top_name, dst_dir / top_name)
    _fsync_dir(dst_dir)


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.{uuid4().hex}.tmp"
    try:
        with tmp.open("wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


def _ensure_schema(store: Any) -> None:
    with store.transaction():
        db = store.db
        db.execute(
            """
            CREATE TABLE IF NOT EXISTS recovery_backups (
                backup_id TEXT PRIMARY KEY,
                backup_dir TEXT NOT NULL,
                second_destination TEXT,
                destination_name TEXT NOT NULL,
                created_at TEXT NOT NULL,
                device_id TEXT NOT NULL,
                revision_count INTEGER NOT NULL,
                control_count INTEGER NOT NULL,
                objects_verified INTEGER NOT NULL,
                objects_missing INTEGER NOT NULL,
                status TEXT NOT NULL,
                shared_account_warning INTEGER NOT NULL DEFAULT 0,
                independent_copy INTEGER NOT NULL DEFAULT 0,
                retention_days INTEGER,
                snapshot_sha256 TEXT NOT NULL,
                manifest_sha256 TEXT NOT NULL,
                last_verified_at TEXT,
                last_drill_at TEXT
            )
            """
        )
        db.execute(
            """
            CREATE TABLE IF NOT EXISTS recovery_controls_local (
                control_id TEXT PRIMARY KEY,
                control_type TEXT NOT NULL,
                origin_device_id TEXT NOT NULL,
                target_json TEXT NOT NULL,
                store_rules_json TEXT NOT NULL,
                independently_protected INTEGER NOT NULL DEFAULT 0,
                control_log_path TEXT,
                control_seq INTEGER,
                entry_hash TEXT,
                created_at TEXT NOT NULL
            )
            """
        )
        db.execute(
            """
            CREATE TABLE IF NOT EXISTS recovery_authority_generations (
                generation_id TEXT PRIMARY KEY,
                generation_num INTEGER NOT NULL,
                effect_generation INTEGER NOT NULL,
                mode TEXT NOT NULL,
                source_backup_id TEXT NOT NULL,
                created_at TEXT NOT NULL,
                owner_released INTEGER NOT NULL DEFAULT 0,
                owner_released_at TEXT,
                release_preview_digest TEXT NOT NULL,
                fenced_external_providers INTEGER NOT NULL DEFAULT 0,
                network_effects_enabled INTEGER NOT NULL DEFAULT 0,
                jobs_enabled INTEGER NOT NULL DEFAULT 0,
                revoked_devices_json TEXT NOT NULL DEFAULT '[]',
                invalidated_grants_json TEXT NOT NULL DEFAULT '[]',
                neutralized_effects_json TEXT NOT NULL DEFAULT '[]',
                neutralized_workflows_json TEXT NOT NULL DEFAULT '[]'
            )
            """
        )
        db.execute(
            """
            CREATE TABLE IF NOT EXISTS recovery_quarantine (
                quarantine_id TEXT PRIMARY KEY,
                authority_generation TEXT NOT NULL,
                backup_id TEXT NOT NULL,
                doc_key TEXT NOT NULL,
                project_id TEXT NOT NULL,
                kind TEXT NOT NULL,
                record_id TEXT NOT NULL,
                origins_json TEXT NOT NULL,
                revisions_json TEXT NOT NULL,
                reason TEXT NOT NULL,
                required_coverage_json TEXT NOT NULL,
                status TEXT NOT NULL,
                created_at TEXT NOT NULL,
                resolved_at TEXT
            )
            """
        )
        db.execute(
            """
            CREATE TABLE IF NOT EXISTS recovery_quarantine_objects (
                quarantine_obj_id TEXT PRIMARY KEY,
                authority_generation TEXT NOT NULL,
                backup_id TEXT NOT NULL,
                doc_key TEXT NOT NULL,
                project_id TEXT NOT NULL,
                kind TEXT NOT NULL,
                record_id TEXT NOT NULL,
                expected_revision TEXT NOT NULL,
                sha256 TEXT NOT NULL,
                size INTEGER NOT NULL,
                kdf_json TEXT NOT NULL,
                envelope_json TEXT NOT NULL,
                status TEXT NOT NULL,
                created_at TEXT NOT NULL,
                resolved_at TEXT
            )
            """
        )
        db.execute(
            """
            CREATE TABLE IF NOT EXISTS recovery_drills (
                drill_id TEXT PRIMARY KEY,
                backup_id TEXT,
                backup_dir TEXT NOT NULL,
                status TEXT NOT NULL,
                certified_all_devices INTEGER NOT NULL,
                partial_coverage INTEGER NOT NULL,
                elapsed_ms REAL NOT NULL,
                revisions_verified INTEGER NOT NULL,
                conflicts_preserved INTEGER NOT NULL,
                objects_verified INTEGER NOT NULL,
                missing_originals_json TEXT NOT NULL,
                failures_json TEXT NOT NULL,
                untested_areas_json TEXT NOT NULL,
                ran_at TEXT NOT NULL
            )
            """
        )
        db.execute(
            """
            CREATE TABLE IF NOT EXISTS recovery_drill_schedule (
                schedule_id TEXT PRIMARY KEY,
                cadence_hours INTEGER NOT NULL,
                enabled INTEGER NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        db.execute(
            """
            CREATE TABLE IF NOT EXISTS recovery_retention_policy (
                policy_id TEXT PRIMARY KEY,
                backups_days INTEGER NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )


def held(store: Any, *, capability: str | None = None) -> bool:
    """Check both profile release and the independently enabled execution capability.

    Read-only and safe to call before recovery tables exist. Remains True after
    any restore until an explicitly approved ``recovery.authority.release``.
    """
    tables = {row[0] for row in store.db.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name IN "
        "('migration_manifests', 'recovery_authority_generations', 'maven_rehearsal', "
        "'hm_transition', 'hm_activation', 'hm_authority', 'portfolio_import_runs', 'vault_import_runs', 'ops_import_runs')"
    )}
    # A migration decision is evidence, never permission to activate a rehearsal.
    if 'maven_rehearsal' in tables or ('migration_manifests' in tables and store.db.execute(
            'SELECT 1 FROM migration_manifests LIMIT 1').fetchone()):
        return True
    if tables.intersection(('hm_transition', 'hm_activation', 'hm_authority',
                            'portfolio_import_runs', 'vault_import_runs', 'ops_import_runs')):
        from .activation import held as activation_held
        return activation_held(store, capability)
    if 'recovery_authority_generations' not in tables:
        return False
    latest = store.db.execute(
        "SELECT owner_released, network_effects_enabled, jobs_enabled "
        "FROM recovery_authority_generations ORDER BY generation_num DESC LIMIT 1"
    ).fetchone()
    if latest is None:
        return False
    if capability not in (None, "jobs", "network"):
        raise ValueError("Select jobs or network for the recovery capability.")
    return (not latest["owner_released"]
            or (capability == "network" and not latest["network_effects_enabled"])
            or (capability == "jobs" and not latest["jobs_enabled"]))


def _manifest_aad(manifest_core: dict[str, Any]) -> bytes:
    return b"maven-backup-v3:" + _canonical_bytes(manifest_core)


def _object_aad(backup_id: str, digest: str, size: int) -> bytes:
    return b"maven-backup-obj-v3:" + _canonical_bytes({
        "format_version": FORMAT_VERSION,
        "backup_id": backup_id,
        "sha256": digest,
        "size": size,
    })


def _dedup_store_controls(rules: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen: dict[str, dict[str, Any]] = {}
    for rule in rules:
        if not isinstance(rule, dict):
            continue
        key = _sha256_bytes(_canonical_bytes(rule))
        seen[key] = rule
    return [seen[k] for k in sorted(seen)]


def _extract_managed_object_refs(
    store: Any,
    project_id: str,
    kind: str,
    record_id: str,
    data: Any,
) -> list[tuple[str, int]]:
    """Extract authenticated (sha256, size) object refs from inventory.asset, vault_message, or vault_message_version."""
    if not isinstance(data, dict):
        return []
    refs: list[tuple[str, int]] = []
    seen: set[tuple[str, int]] = set()

    if kind == "inventory.asset":
        if data.get("status") != "active":
            return []
        pol = data.get("policy") or {}
        if isinstance(pol, dict) and pol.get("excluded") is True:
            return []
        proj_pol = store.get(project_id, "inventory.policy", f"project:{project_id}")
        if proj_pol and isinstance(proj_pol.get("data"), dict) and proj_pol["data"].get("excluded") is True:
            return []
        for loc in data.get("locations") or []:
            if not isinstance(loc, dict):
                continue
            if loc.get("is_git") or loc.get("provider_managed_sync"):
                continue
            dig = loc.get("digest")
            sz = loc.get("size")
            if _is_sha256(dig) and type(sz) is int and sz >= 0:
                pair = (dig, sz)
                if pair not in seen:
                    seen.add(pair)
                    refs.append(pair)
    elif kind in ("vault_message", "vault_message_version"):
        if data.get("erased") is True:
            return []
        raw = data.get("raw")
        if isinstance(raw, dict):
            dig = raw.get("sha256")
            sz = raw.get("size")
            if _is_sha256(dig) and type(sz) is int and sz >= 0:
                refs.append((dig, sz))
    return refs


def _private_objects_dir(store: Any, *, create: bool = False) -> Path:
    directory = store.root / "objects"
    if create:
        directory.mkdir(mode=0o700, exist_ok=True)
    if not directory.exists():
        raise FileNotFoundError(str(directory))
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise ValueError("profile objects directory must be owner-private (0700)")
    return directory


def _verify_profile_object_streaming(store: Any, digest: str, expected_size: int) -> os.stat_result:
    """Stream-verify an owner-private profile object in bounded chunks without retaining it in RAM."""
    if not _is_sha256(digest):
        raise ValueError(f"invalid object digest: {digest!r}")
    obj_dir = _private_objects_dir(store, create=False)
    obj_path = obj_dir / digest
    if obj_path.is_symlink():
        raise ValueError(f"refusing symlinked profile object: {digest}")
    with os.fdopen(os.open(obj_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        before = os.fstat(stream.fileno())
        if (
            not stat.S_ISREG(before.st_mode)
            or before.st_uid != os.geteuid()
            or before.st_mode & 0o077
            or before.st_nlink != 1
            or before.st_size != expected_size
        ):
            raise ValueError(f"unsafe or size-mismatched profile object: {digest}")
        hasher = hashlib.sha256()
        total = 0
        while True:
            chunk = stream.read(_STREAM_CHUNK_SIZE)
            if not chunk:
                break
            total += len(chunk)
            if total > expected_size:
                raise ValueError(f"profile object size changed during read: {digest}")
            hasher.update(chunk)
        if total != expected_size:
            raise ValueError(f"profile object size changed during read: {digest}")
        if not hmac.compare_digest(hasher.hexdigest(), digest):
            raise ValueError(f"profile object digest mismatch (tampered bytes): {digest}")
        after = obj_path.lstat()
        if not os.path.samestat(before, after) or before.st_ctime_ns != after.st_ctime_ns:
            raise ValueError(f"profile object changed during verification: {digest}")
    return before


def _read_verified_profile_object(store: Any, digest: str, expected_size: int) -> tuple[bytes, os.stat_result]:
    if not _is_sha256(digest):
        raise ValueError(f"invalid object digest: {digest!r}")
    obj_dir = _private_objects_dir(store, create=False)
    obj_path = obj_dir / digest
    if obj_path.is_symlink():
        raise ValueError(f"refusing symlinked profile object: {digest}")
    with os.fdopen(os.open(obj_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        before = os.fstat(stream.fileno())
        if (
            not stat.S_ISREG(before.st_mode)
            or before.st_uid != os.geteuid()
            or before.st_mode & 0o077
            or before.st_nlink != 1
            or before.st_size != expected_size
        ):
            raise ValueError(f"unsafe or size-mismatched profile object: {digest}")
        raw = stream.read(expected_size + 1)
        if len(raw) != expected_size:
            raise ValueError(f"profile object size changed during read: {digest}")
        if not hmac.compare_digest(_sha256_bytes(raw), digest):
            raise ValueError(f"profile object digest mismatch (tampered bytes): {digest}")
        after = obj_path.lstat()
        if not os.path.samestat(before, after) or before.st_ctime_ns != after.st_ctime_ns:
            raise ValueError(f"profile object changed during verification: {digest}")
    return raw, before


def _encrypt_and_stage_profile_object(
    store: Any,
    *,
    digest: str,
    expected_size: int,
    backup_id: str,
    master_key: bytes,
    staging_objects_dir: Path,
) -> os.stat_result:
    """Read, verify, encrypt, and atomically stage one pinned profile object, keeping only one blob in RAM."""
    raw_obj, stat_info = _read_verified_profile_object(store, digest, expected_size)
    obj_aad = _object_aad(backup_id, digest, expected_size)
    enc_obj = _encrypt_blob_with_master(raw_obj, master_key, obj_aad, purpose=b"object")
    del raw_obj
    _atomic_write_json(staging_objects_dir / f"{digest}.enc", enc_obj)
    del enc_obj
    return stat_info


def _is_binding_eligible_in_store(
    store: Any,
    *,
    project_id: str,
    kind: str,
    record_id: str,
    expected_revision: str,
    digest: str,
    size: int,
) -> bool:
    if kind not in _MANAGED_OBJECT_KINDS or not _is_sha256(digest):
        return False
    row = store.db.execute(
        "SELECT body FROM hm_revisions WHERE project_id=? AND kind=? AND id=? AND revision=? AND visible=1",
        (project_id, kind, record_id, expected_revision),
    ).fetchone()
    if row is None:
        return False
    rec = json.loads(row[0])
    data = rec.get("data")
    if not store.permitted(project_id, kind, record_id, data=data):
        return False
    declared = _extract_managed_object_refs(store, project_id, kind, record_id, data)
    return (digest, size) in declared


def _bind_existing_verified_object(
    store: Any,
    *,
    project_id: str,
    kind: str,
    record_id: str,
    expected_revision: str,
    digest: str,
    size: int,
) -> dict[str, Any] | None:
    """Bind an already-installed profile object after streaming verification inside a guarded transaction."""
    with store.transaction():
        if not _is_binding_eligible_in_store(
            store,
            project_id=project_id,
            kind=kind,
            record_id=record_id,
            expected_revision=expected_revision,
            digest=digest,
            size=size,
        ):
            return None
        obj_dir = _private_objects_dir(store, create=True)
        dest = obj_dir / digest
        if dest.is_symlink():
            raise ValueError(f"refusing symlink at object destination {digest}")
        if not dest.exists():
            return None
        _verify_profile_object_streaming(store, digest, size)
        store.track_object(project_id, kind, record_id, digest)
        _fsync_dir(obj_dir)
    return {
        "project_id": project_id,
        "kind": kind,
        "id": record_id,
        "revision": expected_revision,
        "sha256": digest,
        "size": size,
        "path": str(dest),
    }


def _install_verified_object(
    store: Any,
    *,
    project_id: str,
    kind: str,
    record_id: str,
    expected_revision: str,
    digest: str,
    size: int,
    raw_bytes: bytes,
) -> dict[str, Any] | None:
    """Install verified object bytes into store.root/objects/<digest> and bind via Store.track_object.

    Runs inside a guarded transaction after rechecking visible revision, Store.permitted,
    and managed metadata declaration. Returns None (writing nothing) if record is absent or excluded.
    """
    if kind not in _MANAGED_OBJECT_KINDS or not _is_sha256(digest):
        return None
    if len(raw_bytes) != size or not hmac.compare_digest(_sha256_bytes(raw_bytes), digest):
        raise ValueError(f"refusing to install tampered object bytes for {digest}")

    partial_dir = store.root / "partial"
    partial_dir.mkdir(mode=0o700, exist_ok=True)
    pinfo = partial_dir.lstat()
    if not stat.S_ISDIR(pinfo.st_mode) or pinfo.st_uid != os.geteuid() or pinfo.st_mode & 0o077:
        raise ValueError("profile partial staging directory must be owner-private (0700)")

    staged_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(dir=partial_dir, prefix=".restore-", suffix=".part", delete=False) as tmp:
            staged_path = Path(tmp.name)
            os.fchmod(tmp.fileno(), 0o600)
            tmp.write(raw_bytes)
            tmp.flush()
            os.fsync(tmp.fileno())
            os.fchmod(tmp.fileno(), 0o400)
            stage_info = os.fstat(tmp.fileno())
        del raw_bytes

        with store.transaction():
            if not _is_binding_eligible_in_store(
                store,
                project_id=project_id,
                kind=kind,
                record_id=record_id,
                expected_revision=expected_revision,
                digest=digest,
                size=size,
            ):
                return None

            obj_dir = _private_objects_dir(store, create=True)
            dest = obj_dir / digest
            if dest.is_symlink():
                raise ValueError(f"refusing symlink at object destination {digest}")

            cur_stage = staged_path.lstat()
            if not os.path.samestat(stage_info, cur_stage) or stage_info.st_ctime_ns != cur_stage.st_ctime_ns:
                raise ValueError("staged object changed before guarded publish")

            if dest.exists():
                _verify_profile_object_streaming(store, digest, size)
            else:
                os.link(staged_path, dest, follow_symlinks=False)

            staged_path.unlink()
            staged_path = None
            store.track_object(project_id, kind, record_id, digest)
            _fsync_dir(obj_dir)

        return {
            "project_id": project_id,
            "kind": kind,
            "id": record_id,
            "revision": expected_revision,
            "sha256": digest,
            "size": size,
            "path": str(dest),
        }
    finally:
        if staged_path is not None and staged_path.exists():
            staged_path.unlink(missing_ok=True)


def _read_and_verify_control_log(
    control_log_path: Path,
    control_key: str,
    *,
    expected_min_seq: int | None = None,
    expected_tip_hash: str | None = None,
    expected_genesis_hash: str | None = None,
    required_origins: dict[str, int] | None = None,
) -> dict[str, Any]:
    _require_nonempty_str(control_key, "control_key")
    if expected_genesis_hash is not None and not _is_sha256(expected_genesis_hash):
        raise ValueError("expected_genesis_hash must be a valid sha256 hex digest")
    if control_log_path.is_symlink():
        raise ValueError("refusing symlinked independent control log")
    if not control_log_path.exists():
        return {
            "valid": True,
            "exists": False,
            "entry_count": 0,
            "tip_seq": 0,
            "tip_hash": "0" * 64,
            "genesis_hash": None,
            "kdf": None,
            "origin_coverage": {},
            "entries": [],
            "coverage_complete": False,
            "prefix_only": True,
            "missing_coverage": ["independent control log missing"],
        }

    raw_text = control_log_path.read_text(encoding="utf-8")
    lines = [ln for ln in raw_text.splitlines() if ln.strip()]
    entries: list[dict[str, Any]] = []
    prev_hash = "0" * 64
    expected_seq = 1
    origin_coverage: dict[str, int] = {}
    log_kdf: dict[str, Any] | None = None
    hmac_key: bytes | None = None

    for idx, line in enumerate(lines, start=1):
        try:
            entry = json.loads(line)
        except json.JSONDecodeError as exc:
            raise ValueError(f"control log line {idx} is malformed JSON: {exc}") from exc
        if not isinstance(entry, dict):
            raise ValueError(f"control log line {idx} must be a JSON object")
        if entry.get("format_version") != FORMAT_VERSION:
            raise ValueError(f"control log line {idx} has unsupported format_version: {entry.get('format_version')!r}")
        if entry.get("seq") != expected_seq:
            raise ValueError(
                f"control log sequence discontinuity at line {idx}: expected {expected_seq}, got {entry.get('seq')}"
            )
        if entry.get("prev_hash") != prev_hash:
            raise ValueError(f"control log hash chain broken at seq {expected_seq}")
        ctype = entry.get("control_type")
        if ctype not in _CONTROL_TYPES:
            raise ValueError(f"control log unknown control_type at seq {expected_seq}")
        target = entry.get("target")
        store_rules = entry.get("store_rules")
        entry_kdf = entry.get("kdf")
        if not isinstance(target, dict) or not isinstance(store_rules, list) or not isinstance(entry_kdf, dict):
            raise ValueError(f"control log invalid target/store_rules/kdf at seq {expected_seq}")
        _check_no_secrets(target, context="control log target")
        _check_no_secrets(store_rules, context="control log store_rules")

        if log_kdf is None:
            log_kdf = entry_kdf
            hmac_key = _derive_scrypt_key(
                control_key,
                log_kdf,
                domain=_CONTROL_KDF_DOMAIN,
                key_name="control_key",
            )
        elif entry_kdf != log_kdf:
            raise ValueError(f"control log KDF mismatch at seq {expected_seq}")

        body_for_hash = {
            "format_version": FORMAT_VERSION,
            "seq": entry["seq"],
            "control_id": entry.get("control_id"),
            "control_type": ctype,
            "origin_device_id": entry.get("origin_device_id"),
            "created_at": entry.get("created_at"),
            "target": target,
            "store_rules": store_rules,
            "kdf": entry_kdf,
            "prev_hash": prev_hash,
        }
        computed_hash = _sha256_bytes(_canonical_bytes(body_for_hash))
        if not hmac.compare_digest(computed_hash, str(entry.get("entry_hash", ""))):
            raise ValueError(f"control log entry_hash tampered at seq {expected_seq}")
        assert hmac_key is not None
        expected_mac = hmac.new(hmac_key, computed_hash.encode("ascii"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected_mac, str(entry.get("mac", ""))):
            raise ValueError(f"control log MAC verification failed at seq {expected_seq}")

        origin = str(entry.get("origin_device_id") or "")
        if origin:
            origin_coverage[origin] = max(origin_coverage.get(origin, 0), expected_seq)
        prev_hash = computed_hash
        expected_seq += 1
        entries.append(entry)

    tip_seq = len(entries)
    tip_hash = prev_hash
    genesis_hash = entries[0]["entry_hash"] if entries else None
    if expected_genesis_hash is not None and genesis_hash is not None:
        if not hmac.compare_digest(genesis_hash, expected_genesis_hash):
            raise ValueError("control log genesis_hash mismatch: independent control log was replaced or forked")
    missing_coverage: list[str] = []
    if expected_min_seq is not None and tip_seq < expected_min_seq:
        missing_coverage.append(f"tip_seq {tip_seq} < expected_min_seq {expected_min_seq}")
    # An intact prefix authenticates its entries, not the absence of later
    # erasures. Only an independently retained tip can establish completeness.
    if expected_tip_hash is None:
        missing_coverage.append("independent expected tip_hash not supplied")
    elif not _is_sha256(expected_tip_hash) or not hmac.compare_digest(tip_hash, expected_tip_hash):
        missing_coverage.append("tip_hash does not match expected latest coverage")
    if required_origins:
        for dev_id, req_seq in sorted(required_origins.items()):
            obs = origin_coverage.get(dev_id, 0)
            if obs < int(req_seq):
                missing_coverage.append(f"origin '{dev_id}' coverage {obs} < required {req_seq}")

    coverage_complete = not missing_coverage
    return {
        "valid": True,
        "exists": True,
        "entry_count": tip_seq,
        "tip_seq": tip_seq,
        "tip_hash": tip_hash,
        "genesis_hash": genesis_hash,
        "kdf": log_kdf,
        "origin_coverage": origin_coverage,
        "entries": entries,
        "coverage_complete": coverage_complete,
        "prefix_only": not coverage_complete,
        "missing_coverage": missing_coverage,
    }


def _op_control_record(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    _ensure_schema(store)
    ctype = _require_nonempty_str(args.get("control_type"), "control_type")
    if ctype not in _CONTROL_TYPES:
        raise ValueError(f"unsupported control_type: {ctype}")
    target = _require_dict(args.get("target"), "target")
    _check_no_secrets(target, context="control target")

    before_rules = {_sha256_bytes(_canonical_bytes(r)): r for r in store.controls()}
    store_result: dict[str, Any] = {}

    if ctype == "erasure":
        pid = _require_nonempty_str(target.get("project_id"), "target.project_id")
        kind = _require_nonempty_str(target.get("kind"), "target.kind")
        rid = _require_nonempty_str(target.get("record_id"), "target.record_id")
        store_result = store.erase(pid, kind, rid)
    elif ctype == "scope_restriction":
        scope = _require_nonempty_str(target.get("scope"), "target.scope")
        value = target.get("value")
        if value is None:
            raise ValueError("target.value is required for scope_restriction")
        devices = tuple(target.get("devices") or ())
        destinations = tuple(target.get("destinations") or ())
        store_result = store.restrict(scope, value, devices=devices, destinations=destinations)
    elif ctype == "device_revocation":
        revoked_id = _require_nonempty_str(
            target.get("revoked_device_id") or target.get("device_id"),
            "target.revoked_device_id",
        )
        from . import peer_identity
        known_peers = {p["device_id"] for p in peer_identity.peers(store)}
        if revoked_id in known_peers:
            with store.transaction():
                store_result = peer_identity.revoke(store, revoked_id)
        else:
            store_result = {"device_id": revoked_id, "revoked": True, "enrolled_locally": False}
    elif ctype == "grant_invalidation":
        gid = _require_nonempty_str(target.get("grant_id"), "target.grant_id")
        pid = str(target.get("project_id") or _EFFECTS_PROJECT_ID)
        reason = str(target.get("reason") or "recovery_control_invalidated")
        existing_grant = store.get(pid, _KIND_EFFECT_GRANT, gid)
        if existing_grant is not None:
            from . import effects
            store_result = effects.handle(
                store,
                "effect.grant.revoke",
                {"project_id": pid, "grant_id": gid, "reason": reason},
            )
        else:
            store_result = {"grant_id": gid, "project_id": pid, "revoked": True, "present_locally": False}

    after_rules = {_sha256_bytes(_canonical_bytes(r)): r for r in store.controls()}
    new_rules = [after_rules[k] for k in sorted(set(after_rules) - set(before_rules))]
    if not new_rules and ctype in ("erasure", "scope_restriction") and store_result.get("rule"):
        from .peer_revision import digest as rev_digest
        for r in after_rules.values():
            if rev_digest(r) == store_result["rule"]:
                new_rules.append(r)

    control_id = str(args.get("control_id") or f"ctrl-{uuid4().hex}")
    created_at = _now_iso()
    control_log_path_arg = args.get("control_log_path")
    control_key = args.get("control_key")
    independently_protected = False
    control_seq: int | None = None
    entry_hash: str | None = None
    log_path_str: str | None = None

    if control_log_path_arg is not None:
        if not isinstance(control_log_path_arg, str) or not control_log_path_arg.strip():
            raise ValueError("control_log_path must be a non-empty string")
        _require_nonempty_str(control_key, "control_key")
        log_path = Path(control_log_path_arg).resolve()
        if log_path == store.root.resolve() or store.root.resolve() in log_path.parents:
            raise ValueError("independent control_log_path must be outside store.root")
        verified = _read_and_verify_control_log(log_path, control_key)
        seq = verified["tip_seq"] + 1
        prev_hash = verified["tip_hash"]
        log_kdf = verified["kdf"] if verified["kdf"] is not None else _new_scrypt_kdf()
        body_for_hash = {
            "format_version": FORMAT_VERSION,
            "seq": seq,
            "control_id": control_id,
            "control_type": ctype,
            "origin_device_id": store.device_id,
            "created_at": created_at,
            "target": target,
            "store_rules": new_rules,
            "kdf": log_kdf,
            "prev_hash": prev_hash,
        }
        entry_hash = _sha256_bytes(_canonical_bytes(body_for_hash))
        hmac_key = _derive_scrypt_key(
            control_key,
            log_kdf,
            domain=_CONTROL_KDF_DOMAIN,
            key_name="control_key",
        )
        mac = hmac.new(hmac_key, entry_hash.encode("ascii"), hashlib.sha256).hexdigest()
        full_entry = {**body_for_hash, "entry_hash": entry_hash, "mac": mac}

        log_path.parent.mkdir(parents=True, exist_ok=True)
        existing_bytes = log_path.read_bytes() if log_path.exists() else b""
        new_line = (json.dumps(full_entry, sort_keys=True, separators=(",", ":"), ensure_ascii=True) + "\n").encode("utf-8")
        _atomic_write_bytes(log_path, existing_bytes + new_line)

        independently_protected = True
        control_seq = seq
        log_path_str = str(log_path)

    with store.transaction():
        store.db.execute(
            """
            INSERT INTO recovery_controls_local (
                control_id, control_type, origin_device_id, target_json, store_rules_json,
                independently_protected, control_log_path, control_seq, entry_hash, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(control_id) DO UPDATE SET control_type=excluded.control_type,
                origin_device_id=excluded.origin_device_id,target_json=excluded.target_json,
                store_rules_json=excluded.store_rules_json,independently_protected=excluded.independently_protected,
                control_log_path=excluded.control_log_path,control_seq=excluded.control_seq,
                entry_hash=excluded.entry_hash,created_at=excluded.created_at
            """,
            (
                control_id,
                ctype,
                store.device_id,
                json.dumps(target, sort_keys=True),
                json.dumps(new_rules, sort_keys=True),
                1 if independently_protected else 0,
                log_path_str,
                control_seq,
                entry_hash,
                created_at,
            ),
        )

    return {
        "control_id": control_id,
        "control_type": ctype,
        "origin_device_id": store.device_id,
        "store_result": store_result,
        "store_rules_count": len(new_rules),
        "local_applied": True,
        "independently_protected": independently_protected,
        "local_only": not independently_protected,
        "control_seq": control_seq,
        "entry_hash": entry_hash,
        "created_at": created_at,
    }


def _op_control_verify(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    _ensure_schema(store)
    log_path = Path(_require_nonempty_str(args.get("control_log_path"), "control_log_path")).resolve()
    control_key = _require_nonempty_str(args.get("control_key"), "control_key")
    expected_min_seq = args.get("expected_min_seq")
    if expected_min_seq is not None and (not isinstance(expected_min_seq, int) or expected_min_seq < 0):
        raise ValueError("expected_min_seq must be a non-negative integer")
    expected_tip_hash = args.get("expected_tip_hash")
    if expected_tip_hash is not None and not isinstance(expected_tip_hash, str):
        raise ValueError("expected_tip_hash must be a string")
    expected_genesis_hash = args.get("expected_genesis_hash")
    if expected_genesis_hash is not None and not isinstance(expected_genesis_hash, str):
        raise ValueError("expected_genesis_hash must be a string")
    required_origins = args.get("required_origins")
    if required_origins is not None and not isinstance(required_origins, dict):
        raise ValueError("required_origins must be a dict mapping device_id to seq")

    res = _read_and_verify_control_log(
        log_path,
        control_key,
        expected_min_seq=expected_min_seq,
        expected_tip_hash=expected_tip_hash,
        expected_genesis_hash=expected_genesis_hash,
        required_origins=required_origins,
    )
    return {
        "valid": res["valid"],
        "exists": res["exists"],
        "entry_count": res["entry_count"],
        "tip_seq": res["tip_seq"],
        "tip_hash": res["tip_hash"],
        "genesis_hash": res["genesis_hash"],
        "origin_coverage": res["origin_coverage"],
        "coverage_complete": res["coverage_complete"],
        "prefix_only": res["prefix_only"],
        "missing_coverage": res["missing_coverage"],
    }


def _op_backup_create(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    _ensure_schema(store)
    # Enforce service boundary: reject arbitrary object_paths and destination_name overrides.
    if "object_paths" in args:
        raise ValueError("arbitrary object_paths are rejected; backup auto-includes managed pinned objects only")
    if args.get("destination_name", "backup") != "backup":
        raise ValueError("destination_name override is rejected; backups always use 'backup' policy scope")

    dest_root = Path(_require_nonempty_str(args.get("destination"), "destination")).resolve()
    key = _require_nonempty_str(args.get("key"), "key")
    destination_name = "backup"

    if dest_root == store.root.resolve() or store.root.resolve() in dest_root.parents:
        raise ValueError("backup destination must be independent of store.root")

    min_free_bytes = args.get("min_free_bytes")
    if min_free_bytes is not None:
        if not isinstance(min_free_bytes, int) or min_free_bytes < 0:
            raise ValueError("min_free_bytes must be a non-negative integer")
        dest_root.mkdir(parents=True, exist_ok=True)
        free_bytes = shutil.disk_usage(dest_root).free
        if free_bytes < min_free_bytes:
            raise ValueError(
                f"protection gap: insufficient free space at backup destination "
                f"({free_bytes} < required {min_free_bytes}); free space or select another destination"
            )

    backup_id = str(args.get("backup_id") or f"bkp-{uuid4().hex}")
    if "/" in backup_id or "\\" in backup_id or ".." in backup_id:
        raise ValueError("backup_id contains illegal path characters")

    destination_account = args.get("destination_account")
    exchange_account = args.get("exchange_account")
    second_destination_account = args.get("second_destination_account")
    second_copy_same_account = bool(
        destination_account
        and second_destination_account
        and str(destination_account) == str(second_destination_account)
    )
    shared_account_warning = bool(
        (destination_account and exchange_account and str(destination_account) == str(exchange_account))
        or second_copy_same_account
    )
    second_dest_arg = args.get("second_destination")
    independent_copy = (
        False
        if second_copy_same_account
        else (bool(args.get("independent_copy", False)) or bool(second_dest_arg))
    )
    retention_days = args.get("retention_days")
    if retention_days is not None and (not isinstance(retention_days, int) or retention_days <= 0):
        raise ValueError("retention_days must be a positive integer")

    backup_dir = dest_root / backup_id
    if backup_dir.exists() or backup_dir.is_symlink():
        raise ValueError(f"backup directory already exists: {backup_dir}")

    second_root: Path | None = None
    second_dir: Path | None = None
    if second_dest_arg is not None:
        second_root = Path(_require_nonempty_str(second_dest_arg, "second_destination")).resolve()
        if second_root == dest_root or second_root == store.root.resolve() or store.root.resolve() in second_root.parents:
            raise ValueError("second_destination must be distinct from primary destination and store.root")
        second_dir = second_root / backup_id
        if second_dir.exists() or second_dir.is_symlink():
            raise ValueError(f"second backup directory already exists: {second_dir}")

    created_at = _now_iso()
    from .peer_revision import key as rev_key

    # Pass 1: Consistent atomic snapshot of records, controls, and candidate pinned hm_copies.
    candidate_bindings: list[dict[str, Any]] = []
    unpinned_references: list[dict[str, Any]] = []
    with store.transaction():
        history = store.export_records(destination=destination_name)
        controls = store.controls()
        cursor = store.db.execute(
            "SELECT body FROM hm_revisions WHERE visible=1 AND kind IN ('inventory.asset', 'vault_message', 'vault_message_version') ORDER BY seq"
        )
        for r in cursor:
            rec = json.loads(r[0])
            pid = rec["project_id"]
            kind = rec["kind"]
            rid = rec["id"]
            rev = rec["revision"]
            data = rec.get("data")
            if not store.permitted(pid, kind, rid, destination=destination_name, data=data):
                continue
            refs = _extract_managed_object_refs(store, pid, kind, rid, data)
            if not refs:
                continue
            doc = rev_key(pid, kind, rid)
            for dig, sz in refs:
                has_copy = store.db.execute(
                    "SELECT 1 FROM hm_copies WHERE doc=? AND name=? AND peer IS NULL",
                    (doc, dig),
                ).fetchone()
                if has_copy is None:
                    unpinned_references.append({
                        "project_id": pid,
                        "kind": kind,
                        "id": rid,
                        "sha256": dig,
                        "size": sz,
                        "reason": "not_pinned_in_profile",
                    })
                else:
                    candidate_bindings.append({
                        "project_id": pid,
                        "kind": kind,
                        "id": rid,
                        "revision": rev,
                        "sha256": dig,
                        "size": sz,
                    })

    # Deduplicate expected object digests and detect conflicting sizes before reading disk.
    unique_expected: dict[str, int] = {}
    for b in candidate_bindings:
        dig, sz = b["sha256"], b["size"]
        if dig in unique_expected and unique_expected[dig] != sz:
            raise ValueError(f"conflicting sizes for pinned object digest {dig}")
        unique_expected[dig] = sz

    # Derive backup master key via maintained scrypt with backup domain separation.
    backup_kdf = _new_scrypt_kdf()
    master_key = _derive_scrypt_key(key, backup_kdf, domain=_BACKUP_KDF_DOMAIN, key_name="key")

    dest_root.mkdir(parents=True, exist_ok=True)
    staging_dir: Path | None = None
    second_staging_dir: Path | None = None
    second_backup_dir_str: str | None = None

    try:
        staging_dir = Path(tempfile.mkdtemp(prefix=f".{backup_id}.", suffix=".staging", dir=dest_root))
        staging_objects_dir = staging_dir / "objects"
        staging_objects_dir.mkdir(parents=True, exist_ok=True)

        # Pass 2: Read, verify, encrypt, and stage ONE unique pinned object at a time outside the DB lock.
        verified_stats: dict[str, tuple[int, os.stat_result]] = {}
        missing_originals: list[dict[str, Any]] = []
        missing_digests: set[str] = set()
        object_manifest: list[dict[str, Any]] = []

        for dig, sz in sorted(unique_expected.items()):
            obj_path = store.root / "objects" / dig
            if obj_path.is_symlink():
                raise ValueError(f"refusing symlinked profile object: {dig}")
            if not obj_path.exists():
                missing_digests.add(dig)
                continue
            stat_info = _encrypt_and_stage_profile_object(
                store,
                digest=dig,
                expected_size=sz,
                backup_id=backup_id,
                master_key=master_key,
                staging_objects_dir=staging_objects_dir,
            )
            verified_stats[dig] = (sz, stat_info)
            object_manifest.append({
                "sha256": dig,
                "size": sz,
                "filename": f"{dig}.enc",
            })

        for b in candidate_bindings:
            if b["sha256"] in missing_digests:
                missing_originals.append({
                    "project_id": b["project_id"],
                    "kind": b["kind"],
                    "id": b["id"],
                    "sha256": b["sha256"],
                    "size": b["size"],
                    "reason": "pinned_copy_missing_on_disk",
                })

        # Pass 3: Recheck visible revision, Store.permitted('backup'), metadata, and Store.bound_object inside transaction.
        verified_bindings: list[dict[str, Any]] = []
        with store.transaction():
            for b in candidate_bindings:
                dig = b["sha256"]
                if dig not in verified_stats:
                    continue
                pid, kind, rid, exp_rev, sz = b["project_id"], b["kind"], b["id"], b["revision"], b["size"]
                row = store.db.execute(
                    "SELECT body FROM hm_revisions WHERE project_id=? AND kind=? AND id=? AND revision=? AND visible=1",
                    (pid, kind, rid, exp_rev),
                ).fetchone()
                if row is None:
                    raise ValueError(f"managed record '{pid}/{kind}/{rid}' changed or withdrawn during backup")
                cur_data = json.loads(row[0]).get("data")
                if not store.permitted(pid, kind, rid, destination=destination_name, data=cur_data):
                    raise ValueError(f"managed record '{pid}/{kind}/{rid}' became ineligible for backup")
                if (dig, sz) not in _extract_managed_object_refs(store, pid, kind, rid, cur_data):
                    raise ValueError(f"managed object metadata changed during backup for '{pid}/{kind}/{rid}'")
                _, stat_info = verified_stats[dig]
                if not store.bound_object(pid, kind, rid, dig, stat_info):
                    raise ValueError(f"pinned object binding changed during backup for '{pid}/{kind}/{rid}'")
                verified_bindings.append(b)

        active_digests = sorted({b["sha256"] for b in verified_bindings})
        if active_digests != [entry["sha256"] for entry in object_manifest]:
            raise ValueError("backup integrity check failed: staged objects disagree with verified bindings")

        origins_seen: set[str] = {store.device_id}
        for item in history:
            if isinstance(item.get("origin"), str) and item["origin"]:
                origins_seen.add(item["origin"])

        snapshot_payload = {
            "format_version": FORMAT_VERSION,
            "backup_id": backup_id,
            "created_at": created_at,
            "source_device_id": store.device_id,
            "destination_name": destination_name,
            "history": history,
            "controls": controls,
            "object_bindings": verified_bindings,
            "unpinned_references": unpinned_references,
        }
        snapshot_bytes = _canonical_bytes(snapshot_payload)
        snapshot_sha256 = _sha256_bytes(snapshot_bytes)

        manifest_core = {
            "format_version": FORMAT_VERSION,
            "kdf": backup_kdf,
            "backup_id": backup_id,
            "created_at": created_at,
            "source_device_id": store.device_id,
            "destination_name": destination_name,
            "origins": sorted(origins_seen),
            "revision_count": len(history),
            "control_count": len(controls),
            "snapshot_sha256": snapshot_sha256,
            "objects": object_manifest,
            "object_bindings_count": len(verified_bindings),
            "missing_originals_count": len(missing_originals),
            "unpinned_references_count": len(unpinned_references),
            "shared_account_warning": shared_account_warning,
            "independent_copy": independent_copy,
            "retention_days": retention_days,
            "key_embedded": False,
        }
        aad = _manifest_aad(manifest_core)
        enc_snapshot = _encrypt_blob_with_master(snapshot_bytes, master_key, aad, purpose=b"snapshot")
        del snapshot_bytes
        _atomic_write_json(staging_dir / "snapshot.enc", enc_snapshot)
        del enc_snapshot

        manifest = dict(manifest_core)
        manifest["manifest_sha256"] = _sha256_bytes(_canonical_bytes(manifest_core))
        _atomic_write_json(staging_dir / "manifest.json", manifest)
        _fsync_dir(staging_objects_dir)
        _fsync_dir(staging_dir)

        if second_root is not None and second_dir is not None:
            second_root.mkdir(parents=True, exist_ok=True)
            second_staging_dir = Path(tempfile.mkdtemp(prefix=f".{backup_id}.", suffix=".staging", dir=second_root))
            _copy_staged_backup_tree(staging_dir, second_staging_dir)

        if backup_dir.exists() or backup_dir.is_symlink():
            raise ValueError(f"backup directory already exists: {backup_dir}")
        if second_dir is not None and (second_dir.exists() or second_dir.is_symlink()):
            raise ValueError(f"second backup directory already exists: {second_dir}")

        os.rename(staging_dir, backup_dir)
        staging_dir = None
        _fsync_dir(dest_root)

        if second_staging_dir is not None and second_dir is not None and second_root is not None:
            os.rename(second_staging_dir, second_dir)
            second_staging_dir = None
            _fsync_dir(second_root)
            second_backup_dir_str = str(second_dir)
    finally:
        if staging_dir is not None and staging_dir.exists():
            shutil.rmtree(staging_dir, ignore_errors=True)
        if second_staging_dir is not None and second_staging_dir.exists():
            shutil.rmtree(second_staging_dir, ignore_errors=True)

    with store.transaction():
        store.db.execute(
            """
            INSERT INTO recovery_backups (
                backup_id, backup_dir, second_destination, destination_name, created_at, device_id,
                revision_count, control_count, objects_verified, objects_missing, status,
                shared_account_warning, independent_copy, retention_days,
                snapshot_sha256, manifest_sha256, last_verified_at, last_drill_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                backup_id,
                str(backup_dir),
                second_backup_dir_str,
                destination_name,
                created_at,
                store.device_id,
                len(history),
                len(controls),
                len(object_manifest),
                len(missing_originals),
                "written",
                1 if shared_account_warning else 0,
                1 if independent_copy else 0,
                retention_days,
                snapshot_sha256,
                manifest["manifest_sha256"],
                None,
                None,
            ),
        )

    return {
        "backup_id": backup_id,
        "backup_dir": str(backup_dir),
        "second_destination": second_backup_dir_str,
        "destination_name": destination_name,
        "format_version": FORMAT_VERSION,
        "created_at": created_at,
        "status": "written",
        "integrity_verified": False,
        "restore_tested": False,
        "revision_count": len(history),
        "control_count": len(controls),
        "origins": sorted(origins_seen),
        "objects_verified": len(object_manifest),
        "object_bindings_count": len(verified_bindings),
        "missing_originals": missing_originals,
        "unpinned_references": unpinned_references,
        "snapshot_sha256": snapshot_sha256,
        "manifest_sha256": manifest["manifest_sha256"],
        "shared_account_warning": shared_account_warning,
        "independent_copy": independent_copy,
        "key_embedded": False,
    }


def _read_json_regular_file(path: Path, *, label: str) -> Any:
    if path.is_symlink():
        raise ValueError(f"refusing symlinked {label}")
    if not path.exists():
        raise ValueError(f"backup integrity check failed: missing {label}")
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f"backup integrity check failed: {label} is not a regular file")
    try:
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "r", encoding="utf-8") as fh:
            return json.load(fh)
    except Exception as exc:
        raise ValueError(f"corrupt {label}: {exc}") from exc


def _read_backup_object_envelope_file(backup_dir: Path, digest: str) -> dict[str, Any]:
    if not _is_sha256(digest):
        raise ValueError(f"corrupt object manifest entry: {digest!r}")
    objects_dir = backup_dir / "objects"
    if objects_dir.is_symlink():
        raise ValueError("refusing symlinked backup objects directory")
    if not objects_dir.exists() or not objects_dir.is_dir():
        raise ValueError("incomplete backup package: missing objects directory")
    obj_file = objects_dir / f"{digest}.enc"
    if obj_file.is_symlink():
        raise ValueError(f"refusing symlinked encrypted object {digest}")
    if not obj_file.exists():
        raise ValueError(f"backup integrity check failed: missing encrypted object {digest}")
    env = _read_json_regular_file(obj_file, label=f"encrypted object {digest}")
    if not isinstance(env, dict):
        raise ValueError(f"corrupt encrypted object {digest}: envelope must be a JSON object")
    return env


def _read_decrypted_backup_object(
    backup_dir: Path,
    backup_id: str,
    master_key: bytes,
    digest: str,
    expected_size: int,
) -> bytes:
    enc_obj = _read_backup_object_envelope_file(backup_dir, digest)
    obj_aad = _object_aad(backup_id, digest, expected_size)
    raw_obj = _decrypt_blob_with_master(enc_obj, master_key, obj_aad, purpose=b"object")
    del enc_obj
    if len(raw_obj) != expected_size or not hmac.compare_digest(_sha256_bytes(raw_obj), digest):
        raise ValueError(f"backup integrity check failed: object {digest} size or digest mismatch")
    return raw_obj


def _verify_backup_object(
    backup_dir: Path,
    backup_id: str,
    master_key: bytes,
    digest: str,
    expected_size: int,
) -> None:
    raw_obj = _read_decrypted_backup_object(backup_dir, backup_id, master_key, digest, expected_size)
    del raw_obj


def _read_verified_backup_object_envelope(
    backup_dir: Path,
    backup_id: str,
    master_key: bytes,
    digest: str,
    expected_size: int,
) -> dict[str, Any]:
    enc_obj = _read_backup_object_envelope_file(backup_dir, digest)
    obj_aad = _object_aad(backup_id, digest, expected_size)
    raw_obj = _decrypt_blob_with_master(enc_obj, master_key, obj_aad, purpose=b"object")
    if len(raw_obj) != expected_size or not hmac.compare_digest(_sha256_bytes(raw_obj), digest):
        raise ValueError(f"backup integrity check failed: object {digest} size or digest mismatch")
    del raw_obj
    return enc_obj


def _install_verified_object_from_backup(
    store: Any,
    *,
    backup_dir: Path,
    backup_id: str,
    master_key: bytes,
    project_id: str,
    kind: str,
    record_id: str,
    expected_revision: str,
    digest: str,
    size: int,
) -> dict[str, Any] | None:
    """Install or bind one verified backup object into store.root/objects/<digest>, holding at most one blob in RAM."""
    if not _is_binding_eligible_in_store(
        store,
        project_id=project_id,
        kind=kind,
        record_id=record_id,
        expected_revision=expected_revision,
        digest=digest,
        size=size,
    ):
        return None
    dest = store.root / "objects" / digest
    if dest.is_symlink():
        raise ValueError(f"refusing symlink at object destination {digest}")
    if dest.exists():
        bound = _bind_existing_verified_object(
            store,
            project_id=project_id,
            kind=kind,
            record_id=record_id,
            expected_revision=expected_revision,
            digest=digest,
            size=size,
        )
        if bound is not None:
            return bound
        if not _is_binding_eligible_in_store(
            store,
            project_id=project_id,
            kind=kind,
            record_id=record_id,
            expected_revision=expected_revision,
            digest=digest,
            size=size,
        ):
            return None
    raw_bytes = _read_decrypted_backup_object(backup_dir, backup_id, master_key, digest, size)
    return _install_verified_object(
        store,
        project_id=project_id,
        kind=kind,
        record_id=record_id,
        expected_revision=expected_revision,
        digest=digest,
        size=size,
        raw_bytes=raw_bytes,
    )


class _LazyBackupObjects(Mapping[str, bytes]):
    """Read-only mapping of verified backup objects that decrypts one blob on demand without caching."""

    def __init__(self, backup_dir: Path, backup_id: str, master_key: bytes, sizes: dict[str, int]) -> None:
        self._backup_dir = backup_dir
        self._backup_id = backup_id
        self._master_key = master_key
        self._sizes = dict(sizes)

    def __getitem__(self, digest: str) -> bytes:
        if digest not in self._sizes:
            raise KeyError(digest)
        return _read_decrypted_backup_object(
            self._backup_dir,
            self._backup_id,
            self._master_key,
            digest,
            self._sizes[digest],
        )

    def __iter__(self) -> Iterator[str]:
        return iter(self._sizes)

    def __len__(self) -> int:
        return len(self._sizes)

    def __contains__(self, digest: object) -> bool:
        return digest in self._sizes


class _LazyBackupEnvelopes(Mapping[str, dict[str, Any]]):
    """Read-only mapping of verified backup object envelopes read one at a time on demand without caching."""

    def __init__(self, backup_dir: Path, backup_id: str, master_key: bytes, sizes: dict[str, int]) -> None:
        self._backup_dir = backup_dir
        self._backup_id = backup_id
        self._master_key = master_key
        self._sizes = dict(sizes)

    def __getitem__(self, digest: str) -> dict[str, Any]:
        if digest not in self._sizes:
            raise KeyError(digest)
        return _read_verified_backup_object_envelope(
            self._backup_dir,
            self._backup_id,
            self._master_key,
            digest,
            self._sizes[digest],
        )

    def __iter__(self) -> Iterator[str]:
        return iter(self._sizes)

    def __len__(self) -> int:
        return len(self._sizes)

    def __contains__(self, digest: object) -> bool:
        return digest in self._sizes


def _verify_backup_package(
    backup_dir: Path,
    key: str,
) -> tuple[dict[str, Any], dict[str, Any], bytes, dict[str, int]]:
    """Verify full Format v3 backup package integrity while holding at most one object blob in RAM."""
    if backup_dir.is_symlink() or not backup_dir.exists() or not backup_dir.is_dir():
        raise ValueError(f"backup directory not found or unsafe symlink: {backup_dir}")
    manifest_path = backup_dir / "manifest.json"
    snapshot_path = backup_dir / "snapshot.enc"
    if manifest_path.is_symlink() or snapshot_path.is_symlink():
        raise ValueError("refusing symlinked backup manifest or snapshot")
    if not manifest_path.exists() or not snapshot_path.exists():
        raise ValueError("incomplete backup package: missing manifest.json or snapshot.enc")
    for entry in backup_dir.iterdir():
        if entry.name.endswith(".tmp") or entry.name.endswith(".staging"):
            raise ValueError(f"incomplete backup package: unexpected partial artifact {entry.name!r}")

    manifest = _read_json_regular_file(manifest_path, label="backup manifest")
    enc_snapshot = _read_json_regular_file(snapshot_path, label="backup snapshot")

    if not isinstance(manifest, dict):
        raise ValueError("corrupt backup manifest")
    if manifest.get("format_version") != FORMAT_VERSION:
        raise ValueError(f"unsupported backup format_version: {manifest.get('format_version')!r} (expected {FORMAT_VERSION})")
    _check_no_secrets(manifest, context="backup manifest")

    claimed_manifest_sha = manifest.get("manifest_sha256")
    manifest_core = {k: v for k, v in manifest.items() if k != "manifest_sha256"}
    computed_manifest_sha = _sha256_bytes(_canonical_bytes(manifest_core))
    if not isinstance(claimed_manifest_sha, str) or not hmac.compare_digest(computed_manifest_sha, claimed_manifest_sha):
        raise ValueError("backup integrity check failed: manifest digest mismatch (tampered manifest)")

    master_key = _derive_scrypt_key(key, manifest_core.get("kdf"), domain=_BACKUP_KDF_DOMAIN, key_name="key")
    aad = _manifest_aad(manifest_core)
    plaintext = _decrypt_blob_with_master(enc_snapshot, master_key, aad, purpose=b"snapshot")
    del enc_snapshot
    computed_snap_sha = _sha256_bytes(plaintext)
    if not hmac.compare_digest(computed_snap_sha, str(manifest_core.get("snapshot_sha256", ""))):
        raise ValueError("backup integrity check failed: snapshot digest mismatch")

    try:
        snapshot = json.loads(plaintext.decode("utf-8"))
    except Exception as exc:
        raise ValueError(f"corrupt decrypted snapshot: {exc}") from exc
    del plaintext

    if (
        not isinstance(snapshot, dict)
        or snapshot.get("format_version") != FORMAT_VERSION
        or not isinstance(snapshot.get("history"), list)
        or not isinstance(snapshot.get("controls"), list)
        or not isinstance(snapshot.get("object_bindings"), list)
        or not isinstance(snapshot.get("unpinned_references"), list)
    ):
        raise ValueError("corrupt decrypted snapshot structure")

    backup_id = _require_nonempty_str(manifest_core.get("backup_id"), "manifest.backup_id")
    if (
        snapshot.get("backup_id") != backup_id
        or snapshot.get("created_at") != manifest_core.get("created_at")
        or snapshot.get("source_device_id") != manifest_core.get("source_device_id")
        or manifest_core.get("destination_name") != "backup"
        or snapshot.get("destination_name") != "backup"
    ):
        raise ValueError("backup integrity check failed: manifest metadata disagrees with decrypted snapshot")
    if (
        manifest_core.get("revision_count") != len(snapshot["history"])
        or manifest_core.get("control_count") != len(snapshot["controls"])
        or manifest_core.get("object_bindings_count") != len(snapshot["object_bindings"])
        or manifest_core.get("unpinned_references_count") != len(snapshot["unpinned_references"])
        or type(manifest_core.get("missing_originals_count")) is not int
        or manifest_core["missing_originals_count"] < 0
    ):
        raise ValueError("backup integrity check failed: manifest counts disagree with decrypted snapshot")

    objects_dir = backup_dir / "objects"
    if objects_dir.is_symlink():
        raise ValueError("refusing symlinked backup objects directory")
    if not objects_dir.exists() or not objects_dir.is_dir():
        raise ValueError("incomplete backup package: missing objects directory")

    manifest_objects = manifest_core.get("objects")
    if not isinstance(manifest_objects, list):
        raise ValueError("corrupt backup manifest: objects must be a list")

    expected_object_sizes: dict[str, int] = {}
    for obj_entry in manifest_objects:
        if not isinstance(obj_entry, dict):
            raise ValueError("corrupt object manifest entry")
        obj_sha = obj_entry.get("sha256")
        obj_size = obj_entry.get("size")
        obj_filename = obj_entry.get("filename")
        if (
            not _is_sha256(obj_sha)
            or type(obj_size) is not int
            or obj_size < 0
            or obj_filename != f"{obj_sha}.enc"
        ):
            raise ValueError(f"corrupt object manifest entry: {obj_sha!r}")
        if obj_sha in expected_object_sizes:
            raise ValueError(f"backup integrity check failed: duplicate object manifest entry {obj_sha}")
        expected_object_sizes[obj_sha] = obj_size

    actual_obj_names: set[str] = set()
    for entry in objects_dir.iterdir():
        if entry.is_symlink():
            raise ValueError(f"refusing symlinked encrypted object {entry.name}")
        if not stat.S_ISREG(entry.lstat().st_mode):
            raise ValueError(f"backup integrity check failed: non-regular entry in objects directory: {entry.name}")
        actual_obj_names.add(entry.name)

    expected_obj_names = {f"{sha}.enc" for sha in expected_object_sizes}
    missing_obj_names = sorted(expected_obj_names - actual_obj_names)
    if missing_obj_names:
        raise ValueError(f"backup integrity check failed: missing encrypted object {missing_obj_names[0].removesuffix('.enc')}")
    extra_obj_names = sorted(actual_obj_names - expected_obj_names)
    if extra_obj_names:
        raise ValueError(f"backup integrity check failed: unexpected file in objects directory: {extra_obj_names[0]}")

    # Verify EVERY encrypted object one at a time (decrypt, check AEAD + size + sha256, discard plaintext).
    for obj_sha, obj_size in expected_object_sizes.items():
        _verify_backup_object(backup_dir, backup_id, master_key, obj_sha, obj_size)

    # Verify every binding references a verified object blob, and no unreferenced orphan objects exist.
    referenced_digests: set[str] = set()
    for b in snapshot["object_bindings"]:
        if not isinstance(b, dict):
            raise ValueError("backup integrity check failed: malformed object binding")
        b_sha = b.get("sha256")
        b_sz = b.get("size")
        if not isinstance(b_sha, str) or b_sha not in expected_object_sizes or type(b_sz) is not int or expected_object_sizes[b_sha] != b_sz:
            raise ValueError(f"backup integrity check failed: binding {b_sha} missing or size mismatch")
        referenced_digests.add(b_sha)

    if referenced_digests != set(expected_object_sizes.keys()):
        raise ValueError("backup integrity check failed: manifest contains unreferenced object blob(s)")

    return manifest, snapshot, master_key, expected_object_sizes


def _load_and_verify_backup(
    backup_dir: Path,
    key: str,
) -> tuple[dict[str, Any], dict[str, Any], Mapping[str, bytes], Mapping[str, dict[str, Any]]]:
    manifest, snapshot, master_key, sizes = _verify_backup_package(backup_dir, key)
    backup_id = str(manifest["backup_id"])
    return (
        manifest,
        snapshot,
        _LazyBackupObjects(backup_dir, backup_id, master_key, sizes),
        _LazyBackupEnvelopes(backup_dir, backup_id, master_key, sizes),
    )


def _op_backup_verify(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    _ensure_schema(store)
    backup_dir = Path(_require_nonempty_str(args.get("backup_dir"), "backup_dir")).resolve()
    key = _require_nonempty_str(args.get("key"), "key")
    manifest, snapshot, _, verified_object_sizes = _verify_backup_package(backup_dir, key)
    verified_at = _now_iso()
    backup_id = str(manifest["backup_id"])

    with store.transaction():
        store.db.execute(
            """
            UPDATE recovery_backups
            SET status = CASE WHEN status = 'restore_tested' THEN 'restore_tested' ELSE 'integrity_verified' END,
                last_verified_at = ?
            WHERE backup_id = ?
            """,
            (verified_at, backup_id),
        )

    return {
        "verified": True,
        "format_version": FORMAT_VERSION,
        "backup_id": backup_id,
        "backup_dir": str(backup_dir),
        "revision_count": len(snapshot["history"]),
        "control_count": len(snapshot["controls"]),
        "objects_verified": len(verified_object_sizes),
        "object_bindings_count": len(snapshot["object_bindings"]),
        "missing_originals_count": manifest["missing_originals_count"],
        "unpinned_references": snapshot.get("unpinned_references") or [],
        "snapshot_sha256": manifest["snapshot_sha256"],
        "manifest_sha256": manifest["manifest_sha256"],
        "verified_at": verified_at,
    }


def _op_backup_list(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    _ensure_schema(store)
    rows = store.db.execute("SELECT * FROM recovery_backups ORDER BY created_at DESC").fetchall()
    items = [
        {
            "backup_id": row["backup_id"],
            "backup_dir": row["backup_dir"],
            "second_destination": row["second_destination"],
            "destination_name": row["destination_name"],
            "created_at": row["created_at"],
            "device_id": row["device_id"],
            "revision_count": row["revision_count"],
            "control_count": row["control_count"],
            "objects_verified": row["objects_verified"],
            "objects_missing": row["objects_missing"],
            "status": row["status"],
            "integrity_verified": row["last_verified_at"] is not None,
            "restore_tested": row["last_drill_at"] is not None,
            "shared_account_warning": bool(row["shared_account_warning"]),
            "independent_copy": bool(row["independent_copy"]),
            "retention_days": row["retention_days"],
            "snapshot_sha256": row["snapshot_sha256"],
            "last_verified_at": row["last_verified_at"],
            "last_drill_at": row["last_drill_at"],
        }
        for row in rows
    ]
    return {"backups": items, "count": len(items)}


def _extract_independent_log_controls(
    entries: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], set[str], set[str]]:
    store_rules: list[dict[str, Any]] = []
    revoked_devices: set[str] = set()
    invalidated_grants: set[str] = set()

    for entry in entries:
        ctype = entry["control_type"]
        target = entry["target"]
        for rule in entry.get("store_rules") or []:
            if isinstance(rule, dict):
                store_rules.append(rule)
        if ctype == "device_revocation":
            dev = target.get("revoked_device_id") or target.get("device_id")
            if isinstance(dev, str) and dev:
                revoked_devices.add(dev)
        elif ctype == "grant_invalidation":
            gid = target.get("grant_id")
            if isinstance(gid, str) and gid:
                invalidated_grants.add(gid)

    return _dedup_store_controls(store_rules), revoked_devices, invalidated_grants


def _inspect_authority_artifacts(
    history: list[dict[str, Any]],
) -> tuple[int, set[str], set[str], set[str]]:
    max_gen = 1
    grant_ids: set[str] = set()
    queued_effects: set[str] = set()
    active_workflows: set[str] = set()

    for item in history:
        kind = item.get("kind")
        data = item.get("data") or {}
        if not isinstance(data, dict):
            continue
        if kind == _KIND_EFFECT_GENERATION and isinstance(data.get("generation"), int):
            max_gen = max(max_gen, data["generation"])
        if isinstance(data.get("recovery_generation"), int):
            max_gen = max(max_gen, data["recovery_generation"])
        if kind == _KIND_EFFECT_GRANT:
            grant_ids.add(str(data.get("grant_id") or item.get("id")))
        elif kind == _KIND_EFFECT_OP:
            if data.get("status") not in ("verified", "cancelled", "failed", "superseded"):
                queued_effects.add(str(data.get("operation_id") or item.get("id")))
        elif kind == _KIND_JOB_WORKFLOW:
            if data.get("status") == "active":
                active_workflows.add(str(data.get("workflow_id") or item.get("id")))

    return max_gen, grant_ids, queued_effects, active_workflows


def _advance_effect_generation(
    store: Any,
    min_new_generation: int,
    authority_generation: str,
    request_id: str,
) -> int:
    now = _now_iso()
    conflicts = [
        c for c in store.conflicts(_EFFECTS_PROJECT_ID)
        if c["kind"] == _KIND_EFFECT_GENERATION and c["id"] == "current"
    ]
    if conflicts:
        heads = conflicts[0]["heads"]
        prev_gen = max((int((h.get("data") or {}).get("generation", 1)) for h in heads), default=1)
        new_gen = max(prev_gen + 1, min_new_generation)
        store.resolve(
            _EFFECTS_PROJECT_ID,
            _KIND_EFFECT_GENERATION,
            "current",
            {
                "generation": new_gen,
                "previous_generation": prev_gen,
                "reason": f"recovery:{authority_generation}",
                "advanced_by_device": store.device_id,
                "updated_at": now,
            },
            heads=[h["revision"] for h in heads],
            request_id=request_id,
        )
        return new_gen

    cur = store.get(_EFFECTS_PROJECT_ID, _KIND_EFFECT_GENERATION, "current")
    prev_gen = int((cur["data"] or {}).get("generation", 1)) if cur else 1
    new_gen = max(prev_gen + 1, min_new_generation)
    store.put(
        _EFFECTS_PROJECT_ID,
        _KIND_EFFECT_GENERATION,
        "current",
        {
            "generation": new_gen,
            "previous_generation": prev_gen,
            "reason": f"recovery:{authority_generation}",
            "advanced_by_device": store.device_id,
            "updated_at": now,
        },
        expected=cur["revision"] if cur else None,
        request_id=request_id,
    )
    return new_gen


def _op_restore(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    _ensure_schema(store)
    if "restore_objects_dir" in args:
        raise ValueError("restore_objects_dir override is rejected; restored objects always install to profile objects/<digest>")

    backup_dir = Path(_require_nonempty_str(args.get("backup_dir"), "backup_dir")).resolve()
    key = _require_nonempty_str(args.get("key"), "key")
    mode = str(args.get("mode") or "total_loss")
    if mode not in _RESTORE_MODES:
        raise ValueError(f"unsupported restore mode: {mode}")

    # Fresh-profile invariant: never restore onto a populated profile or clone peer trust.
    existing_rev_count = int(store.db.execute("SELECT COUNT(*) FROM hm_revisions").fetchone()[0])
    if existing_rev_count > 0:
        raise ValueError("restore requires a fresh empty Store profile; create a clean profile before restoring")
    existing_peers = int(store.db.execute("SELECT COUNT(*) FROM hm_identities").fetchone()[0])
    if existing_peers > 0:
        raise ValueError("restore requires a fresh profile with no pre-existing peer trust")

    allow_quarantine = bool(args.get("allow_quarantine", True))
    request_id_base = str(args.get("request_id") or f"restore-{uuid4().hex}")

    manifest, snapshot, master_key, _ = _verify_backup_package(backup_dir, key)
    backup_id = str(manifest["backup_id"])
    backup_history: list[dict[str, Any]] = snapshot["history"]
    backup_controls: list[dict[str, Any]] = snapshot["controls"]
    backup_bindings: list[dict[str, Any]] = snapshot["object_bindings"]
    backup_origins = set(manifest.get("origins") or [])

    expected_cov = args.get("expected_control_coverage") or {}
    if not isinstance(expected_cov, dict):
        raise ValueError("expected_control_coverage must be a dict")
    expected_min_seq = expected_cov.get("min_seq")
    expected_tip_hash = expected_cov.get("tip_hash")
    expected_genesis_hash = expected_cov.get("genesis_hash")
    required_origins = expected_cov.get("origins")
    if required_origins is not None and not isinstance(required_origins, dict):
        raise ValueError("expected_control_coverage.origins must be a dict")

    control_log_path_arg = args.get("control_log_path")
    control_key = args.get("control_key")
    if control_log_path_arg is not None:
        _require_nonempty_str(control_key, "control_key")
        control_verification = _read_and_verify_control_log(
            Path(str(control_log_path_arg)).resolve(),
            control_key,
            expected_min_seq=expected_min_seq,
            expected_tip_hash=expected_tip_hash,
            expected_genesis_hash=expected_genesis_hash,
            required_origins=required_origins,
        )
    else:
        control_verification = {
            "valid": True,
            "exists": False,
            "entry_count": 0,
            "tip_seq": 0,
            "tip_hash": "0" * 64,
            "kdf": None,
            "origin_coverage": {},
            "entries": [],
            "coverage_complete": False,
            "prefix_only": True,
            "missing_coverage": ["no independent control log supplied"],
        }

    ind_store_rules, revoked_devices, invalidated_grants = _extract_independent_log_controls(
        control_verification["entries"]
    )
    all_controls = _dedup_store_controls([*backup_controls, *ind_store_rules])

    unbounded_gap = (
        not control_verification["exists"]
        or (expected_min_seq is not None and control_verification["tip_seq"] < expected_min_seq)
        or expected_tip_hash is None
        or control_verification["tip_hash"] != expected_tip_hash
    )
    uncovered_origins: set[str] = set()
    if required_origins:
        for dev_id, req_seq in required_origins.items():
            if control_verification["origin_coverage"].get(dev_id, 0) < int(req_seq):
                uncovered_origins.add(str(dev_id))
    for dev_id in args.get("known_origins") or []:
        if str(dev_id) not in control_verification["origin_coverage"]:
            uncovered_origins.add(str(dev_id))

    coverage_complete = (
        control_verification["coverage_complete"]
        and not unbounded_gap
        and len(uncovered_origins) == 0
    )
    prefix_only = not coverage_complete

    if prefix_only and not allow_quarantine:
        raise ValueError(
            "control coverage incomplete and allow_quarantine is False: "
            + "; ".join(control_verification["missing_coverage"] or ["uncovered origins"])
        )

    from .peer_revision import key as rev_key, key_of as rev_key_of

    docs_revisions: dict[str, list[dict[str, Any]]] = {}
    doc_order: list[str] = []
    for item in backup_history:
        dk = rev_key_of(item)
        if dk not in docs_revisions:
            docs_revisions[dk] = []
            doc_order.append(dk)
        docs_revisions[dk].append(item)

    eligible_history: list[dict[str, Any]] = []
    quarantine_entries: list[dict[str, Any]] = []
    quarantined_doc_keys: set[str] = set()

    for dk in doc_order:
        revs = docs_revisions[dk]
        doc_origins = sorted({str(r.get("origin")) for r in revs if isinstance(r.get("origin"), str) and r.get("origin")})
        needs_quarantine = False
        q_reason = ""
        if unbounded_gap:
            needs_quarantine = True
            q_reason = "incomplete_independent_control_coverage_unbounded"
        elif any(o in uncovered_origins for o in doc_origins):
            bad = sorted(o for o in doc_origins if o in uncovered_origins)
            needs_quarantine = True
            q_reason = f"incomplete_control_coverage_for_origin:{','.join(bad)}"
        elif not uncovered_origins and not control_verification["coverage_complete"]:
            needs_quarantine = True
            q_reason = "control_coverage_not_proven"

        if needs_quarantine:
            quarantined_doc_keys.add(dk)
            sample = revs[0]
            quarantine_entries.append({
                "doc_key": dk,
                "project_id": sample["project_id"],
                "kind": sample["kind"],
                "record_id": sample["id"],
                "origins": doc_origins,
                "revisions": revs,
                "reason": q_reason,
            })
        else:
            eligible_history.extend(revs)

    # 1) Apply ALL verified real Store controls FIRST.
    store.apply_controls(all_controls)

    # 2) Import exact unmodified eligible history via Store.restore_records.
    if eligible_history:
        store.restore_records(eligible_history)

    restored_rev_count = int(store.db.execute("SELECT COUNT(*) FROM hm_revisions WHERE ready=1").fetchone()[0])
    filtered_by_controls_count = len(eligible_history) - restored_rev_count

    # 3) Restore verified pinned objects ONE AT A TIME ONLY for non-quarantined, permitted records after controls are applied.
    restored_objects: list[dict[str, Any]] = []
    excluded_objects: list[dict[str, Any]] = []
    quarantined_object_bindings: list[dict[str, Any]] = []

    for b in backup_bindings:
        pid, kind, rid = b["project_id"], b["kind"], b["id"]
        exp_rev, dig, sz = b["revision"], b["sha256"], b["size"]
        dk = rev_key(pid, kind, rid)
        if dk in quarantined_doc_keys:
            # Never expose quarantined bytes into store.root/objects; defer reading encrypted envelope one at a time!
            quarantined_object_bindings.append({
                "doc_key": dk,
                "project_id": pid,
                "kind": kind,
                "record_id": rid,
                "expected_revision": exp_rev,
                "sha256": dig,
                "size": sz,
            })
            continue
        installed = _install_verified_object_from_backup(
            store,
            backup_dir=backup_dir,
            backup_id=backup_id,
            master_key=master_key,
            project_id=pid,
            kind=kind,
            record_id=rid,
            expected_revision=exp_rev,
            digest=dig,
            size=sz,
        )
        if installed is None:
            excluded_objects.append({"project_id": pid, "kind": kind, "id": rid, "sha256": dig})
        else:
            restored_objects.append(installed)

    # 4) Inspect pre-loss authority across ALL backup history and advance effect_generation.
    max_pre_gen, pre_grants, queued_effects, active_workflows = _inspect_authority_artifacts(backup_history)
    all_invalidated_grants = sorted(invalidated_grants | pre_grants)

    now = _now_iso()
    row_gen = store.db.execute(
        "SELECT COALESCE(MAX(generation_num), 0) AS max_num FROM recovery_authority_generations"
    ).fetchone()
    gen_num = int(row_gen["max_num"]) + 1
    authority_generation = f"gen-{gen_num}-{uuid4().hex[:12]}"

    new_effect_gen = _advance_effect_generation(
        store,
        min_new_generation=max_pre_gen + 1,
        authority_generation=authority_generation,
        request_id=f"{request_id_base}:effect-gen",
    )

    conflicts_preserved = store.conflicts()
    release_preview = {
        "authority_generation": authority_generation,
        "effect_generation": new_effect_gen,
        "backup_id": backup_id,
        "mode": mode,
        "restored_revisions": restored_rev_count,
        "quarantined_docs": len(quarantine_entries),
        "revoked_devices": sorted(revoked_devices),
        "invalidated_grants": all_invalidated_grants,
        "neutralized_effects": sorted(queued_effects),
        "neutralized_workflows": sorted(active_workflows),
    }
    release_preview_digest = _sha256_bytes(_canonical_bytes(release_preview))

    # 5) Persist durable recovery hold & quarantined docs/encrypted object envelopes atomically.
    quarantined_summary: list[dict[str, Any]] = []
    with store.transaction():
        store.db.execute(
            """
            INSERT INTO recovery_authority_generations (
                generation_id, generation_num, effect_generation, mode, source_backup_id, created_at,
                owner_released, owner_released_at, release_preview_digest,
                fenced_external_providers, network_effects_enabled, jobs_enabled,
                revoked_devices_json, invalidated_grants_json, neutralized_effects_json, neutralized_workflows_json
            ) VALUES (?, ?, ?, ?, ?, ?, 0, NULL, ?, 0, 0, 0, ?, ?, ?, ?)
            """,
            (
                authority_generation,
                gen_num,
                new_effect_gen,
                mode,
                backup_id,
                now,
                release_preview_digest,
                json.dumps(sorted(revoked_devices)),
                json.dumps(all_invalidated_grants),
                json.dumps(sorted(queued_effects)),
                json.dumps(sorted(active_workflows)),
            ),
        )
        for q in quarantine_entries:
            qid = f"q-{uuid4().hex}"
            store.db.execute(
                """
                INSERT INTO recovery_quarantine (
                    quarantine_id, authority_generation, backup_id, doc_key,
                    project_id, kind, record_id, origins_json, revisions_json,
                    reason, required_coverage_json, status, created_at, resolved_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'quarantined', ?, NULL)
                """,
                (
                    qid,
                    authority_generation,
                    backup_id,
                    q["doc_key"],
                    q["project_id"],
                    q["kind"],
                    q["record_id"],
                    json.dumps(q["origins"]),
                    json.dumps(q["revisions"], sort_keys=True),
                    q["reason"],
                    json.dumps(expected_cov, sort_keys=True),
                    now,
                ),
            )
            quarantined_summary.append({
                "quarantine_id": qid,
                "project_id": q["project_id"],
                "kind": q["kind"],
                "id": q["record_id"],
                "revision_count": len(q["revisions"]),
                "reason": q["reason"],
            })
        kdf_json = json.dumps(manifest["kdf"], sort_keys=True)
        for qo in quarantined_object_bindings:
            enc_obj = _read_verified_backup_object_envelope(
                backup_dir,
                backup_id,
                master_key,
                qo["sha256"],
                qo["size"],
            )
            env_json = json.dumps(enc_obj, sort_keys=True)
            del enc_obj
            store.db.execute(
                """
                INSERT INTO recovery_quarantine_objects (
                    quarantine_obj_id, authority_generation, backup_id, doc_key,
                    project_id, kind, record_id, expected_revision, sha256, size,
                    kdf_json, envelope_json, status, created_at, resolved_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'quarantined', ?, NULL)
                """,
                (
                    f"qo-{uuid4().hex}",
                    authority_generation,
                    backup_id,
                    qo["doc_key"],
                    qo["project_id"],
                    qo["kind"],
                    qo["record_id"],
                    qo["expected_revision"],
                    qo["sha256"],
                    qo["size"],
                    kdf_json,
                    env_json,
                    now,
                ),
            )
            del env_json

    return {
        "authority_generation": authority_generation,
        "generation_num": gen_num,
        "effect_generation": new_effect_gen,
        "mode": mode,
        "backup_id": backup_id,
        "backup_origins": sorted(backup_origins),
        "coverage_complete": coverage_complete,
        "prefix_only": prefix_only,
        "missing_coverage": control_verification["missing_coverage"],
        "controls_applied": len(all_controls),
        "restored_revisions": restored_rev_count,
        "filtered_by_controls": filtered_by_controls_count,
        "conflicts_preserved": len(conflicts_preserved),
        "quarantined_count": len(quarantined_summary),
        "quarantined_docs": quarantined_summary,
        "invalidated_grants_count": len(all_invalidated_grants),
        "invalidated_grants": all_invalidated_grants,
        "neutralized_effects": sorted(queued_effects),
        "neutralized_workflows": sorted(active_workflows),
        "revoked_devices": sorted(revoked_devices),
        "restored_objects": restored_objects,
        "excluded_objects": excluded_objects,
        "quarantined_objects": [qo["sha256"] for qo in quarantined_object_bindings],
        "missing_originals_count": manifest["missing_originals_count"],
        "unpinned_references": snapshot.get("unpinned_references") or [],
        "held": True,
        "network_effects_enabled": False,
        "jobs_enabled": False,
        "owner_release_required": True,
        "release_preview_digest": release_preview_digest,
        "predecessor_fence_note": (
            "fresh local authority generation cannot fence a disconnected predecessor; "
            "fence external providers and revoke old identities independently"
        ),
    }


def _op_quarantine_list(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    _ensure_schema(store)
    status_filter = args.get("status")
    if status_filter is not None:
        rows = store.db.execute(
            "SELECT * FROM recovery_quarantine WHERE status = ? ORDER BY created_at ASC",
            (str(status_filter),),
        ).fetchall()
    else:
        rows = store.db.execute("SELECT * FROM recovery_quarantine ORDER BY created_at ASC").fetchall()
    items = [
        {
            "quarantine_id": r["quarantine_id"],
            "authority_generation": r["authority_generation"],
            "backup_id": r["backup_id"],
            "project_id": r["project_id"],
            "kind": r["kind"],
            "record_id": r["record_id"],
            "origins": json.loads(r["origins_json"]),
            "reason": r["reason"],
            "status": r["status"],
            "created_at": r["created_at"],
            "resolved_at": r["resolved_at"],
        }
        for r in rows
    ]
    return {"items": items, "count": len(items)}


def _op_quarantine_release(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    _ensure_schema(store)
    control_log_path = Path(_require_nonempty_str(args.get("control_log_path"), "control_log_path")).resolve()
    control_key = _require_nonempty_str(args.get("control_key"), "control_key")
    expected_cov = _require_dict(args.get("expected_control_coverage") or {}, "expected_control_coverage")
    backup_key = args.get("key")

    verification = _read_and_verify_control_log(
        control_log_path,
        control_key,
        expected_min_seq=expected_cov.get("min_seq"),
        expected_tip_hash=expected_cov.get("tip_hash"),
        expected_genesis_hash=expected_cov.get("genesis_hash"),
        required_origins=expected_cov.get("origins"),
    )
    if not verification["coverage_complete"]:
        raise ValueError(
            "cannot release quarantined records: independent control coverage still incomplete: "
            + "; ".join(verification["missing_coverage"])
        )

    ind_store_rules, revoked_devices, invalidated_grants = _extract_independent_log_controls(
        verification["entries"]
    )
    store.apply_controls(ind_store_rules)

    rows = store.db.execute(
        "SELECT * FROM recovery_quarantine WHERE status = 'quarantined' ORDER BY created_at ASC"
    ).fetchall()

    now = _now_iso()
    to_restore: list[dict[str, Any]] = []
    row_meta: list[tuple[str, str, str, str, list[dict[str, Any]]]] = []
    for row in rows:
        revs = json.loads(row["revisions_json"])
        row_meta.append((row["quarantine_id"], row["project_id"], row["kind"], row["record_id"], revs))
        to_restore.extend(revs)

    if to_restore:
        store.restore_records(to_restore)

    released: list[dict[str, str]] = []
    purged_by_controls: list[dict[str, str]] = []
    with store.transaction():
        for qid, pid, kind, rid, revs in row_meta:
            permitted = store.permitted(pid, kind, rid, data=(revs[-1].get("data") if revs else None))
            if not permitted:
                store.db.execute(
                    "UPDATE recovery_quarantine SET status = 'purged_by_control', revisions_json = '[]', resolved_at = ? WHERE quarantine_id = ?",
                    (now, qid),
                )
                purged_by_controls.append({"project_id": pid, "kind": kind, "id": rid})
            else:
                store.db.execute(
                    "UPDATE recovery_quarantine SET status = 'released', resolved_at = ? WHERE quarantine_id = ?",
                    (now, qid),
                )
                released.append({"project_id": pid, "kind": kind, "id": rid})

        latest_gen = store.db.execute(
            "SELECT * FROM recovery_authority_generations ORDER BY generation_num DESC LIMIT 1"
        ).fetchone()
        if latest_gen is not None:
            merged_revoked = sorted(set(json.loads(latest_gen["revoked_devices_json"])) | revoked_devices)
            merged_grants = sorted(set(json.loads(latest_gen["invalidated_grants_json"])) | invalidated_grants)
            store.db.execute(
                "UPDATE recovery_authority_generations SET revoked_devices_json = ?, invalidated_grants_json = ? WHERE generation_id = ?",
                (json.dumps(merged_revoked), json.dumps(merged_grants), latest_gen["generation_id"]),
            )

    # Release or purge quarantined encrypted objects ONE AT A TIME (never load all envelope_json at once, never install excluded/erased bytes!).
    q_obj_rows = store.db.execute(
        """
        SELECT quarantine_obj_id, backup_id, project_id, kind, record_id,
               expected_revision, sha256, size, kdf_json
        FROM recovery_quarantine_objects
        WHERE status = 'quarantined'
        ORDER BY created_at ASC
        """
    ).fetchall()
    released_objects: list[dict[str, Any]] = []
    purged_objects: list[dict[str, Any]] = []
    derived_masters: dict[str, bytes] = {}

    for qo in q_obj_rows:
        qoid = qo["quarantine_obj_id"]
        pid, kind, rid = qo["project_id"], qo["kind"], qo["record_id"]
        exp_rev, dig, sz = qo["expected_revision"], qo["sha256"], int(qo["size"])
        if not _is_binding_eligible_in_store(
            store,
            project_id=pid,
            kind=kind,
            record_id=rid,
            expected_revision=exp_rev,
            digest=dig,
            size=sz,
        ):
            with store.transaction():
                store.db.execute(
                    "UPDATE recovery_quarantine_objects SET status = 'purged_by_control', envelope_json = '{}', resolved_at = ? WHERE quarantine_obj_id = ?",
                    (now, qoid),
                )
            purged_objects.append({"project_id": pid, "kind": kind, "id": rid, "sha256": dig})
            continue
        if not backup_key:
            raise ValueError("backup recovery key is required to release quarantined encrypted objects")
        kdf_key = qo["kdf_json"]
        if kdf_key not in derived_masters:
            derived_masters[kdf_key] = _derive_scrypt_key(
                str(backup_key),
                json.loads(kdf_key),
                domain=_BACKUP_KDF_DOMAIN,
                key_name="key",
            )
        env_row = store.db.execute(
            "SELECT envelope_json FROM recovery_quarantine_objects WHERE quarantine_obj_id = ?",
            (qoid,),
        ).fetchone()
        if env_row is None:
            continue
        enc_envelope = json.loads(env_row["envelope_json"])
        del env_row
        raw_bytes = _decrypt_blob_with_master(
            enc_envelope,
            derived_masters[kdf_key],
            _object_aad(qo["backup_id"], dig, sz),
            purpose=b"object",
        )
        del enc_envelope
        installed = _install_verified_object(
            store,
            project_id=pid,
            kind=kind,
            record_id=rid,
            expected_revision=exp_rev,
            digest=dig,
            size=sz,
            raw_bytes=raw_bytes,
        )
        del raw_bytes
        with store.transaction():
            if installed is None:
                store.db.execute(
                    "UPDATE recovery_quarantine_objects SET status = 'purged_by_control', envelope_json = '{}', resolved_at = ? WHERE quarantine_obj_id = ?",
                    (now, qoid),
                )
                purged_objects.append({"project_id": pid, "kind": kind, "id": rid, "sha256": dig})
            else:
                store.db.execute(
                    "UPDATE recovery_quarantine_objects SET status = 'released', envelope_json = '{}', resolved_at = ? WHERE quarantine_obj_id = ?",
                    (now, qoid),
                )
                released_objects.append(installed)

    if to_restore:
        max_rel_gen, _, _, _ = _inspect_authority_artifacts(to_restore)
        cur_eff = store.get(_EFFECTS_PROJECT_ID, _KIND_EFFECT_GENERATION, "current")
        cur_gen_val = int((cur_eff["data"] or {}).get("generation", 1)) if cur_eff else 1
        if cur_gen_val <= max_rel_gen:
            latest_gen = store.db.execute(
                "SELECT generation_id FROM recovery_authority_generations ORDER BY generation_num DESC LIMIT 1"
            ).fetchone()
            gen_id = latest_gen["generation_id"] if latest_gen else f"qrel-{uuid4().hex[:8]}"
            _advance_effect_generation(
                store,
                min_new_generation=max_rel_gen + 1,
                authority_generation=gen_id,
                request_id=f"qrel-gen-{uuid4().hex}",
            )

    return {
        "released_count": len(released),
        "released": released,
        "purged_by_controls_count": len(purged_by_controls),
        "purged_by_controls": purged_by_controls,
        "released_objects": released_objects,
        "purged_objects": purged_objects,
        "revoked_devices": sorted(revoked_devices),
        "invalidated_grants": sorted(invalidated_grants),
        "coverage_tip_seq": verification["tip_seq"],
        "coverage_tip_hash": verification["tip_hash"],
        "held": held(store),
    }


def _get_latest_generation(store: Any) -> Any:
    return store.db.execute(
        "SELECT * FROM recovery_authority_generations ORDER BY generation_num DESC LIMIT 1"
    ).fetchone()


def _op_authority_status(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    _ensure_schema(store)
    row = _get_latest_generation(store)
    eff_rec = store.get(_EFFECTS_PROJECT_ID, _KIND_EFFECT_GENERATION, "current")
    eff_gen = int((eff_rec["data"] or {}).get("generation", 1)) if eff_rec else 1

    from . import peer_identity
    revoked_peers = {p["device_id"] for p in peer_identity.peers(store) if p.get("revoked")}

    if row is None:
        return {
            "has_recovery_generation": False,
            "authority_generation": None,
            "generation_num": 0,
            "effect_generation": eff_gen,
            "held": False,
            "network_effects_enabled": False,
            "jobs_enabled": False,
            "owner_released": False,
            "revoked_devices": sorted(revoked_peers),
            "invalidated_grants": [],
            "neutralized_effects": [],
            "neutralized_workflows": [],
        }

    return {
        "has_recovery_generation": True,
        "authority_generation": row["generation_id"],
        "generation_num": row["generation_num"],
        "effect_generation": eff_gen,
        "mode": row["mode"],
        "source_backup_id": row["source_backup_id"],
        "created_at": row["created_at"],
        "held": not bool(row["owner_released"]),
        "network_effects_enabled": bool(row["network_effects_enabled"]),
        "jobs_enabled": bool(row["jobs_enabled"]),
        "owner_released": bool(row["owner_released"]),
        "owner_released_at": row["owner_released_at"],
        "fenced_external_providers": bool(row["fenced_external_providers"]),
        "release_preview_digest": row["release_preview_digest"],
        "revoked_devices": sorted(set(json.loads(row["revoked_devices_json"])) | revoked_peers),
        "invalidated_grants": json.loads(row["invalidated_grants_json"]),
        "neutralized_effects": json.loads(row["neutralized_effects_json"]),
        "neutralized_workflows": json.loads(row["neutralized_workflows_json"]),
    }


def _op_authority_check(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    _ensure_schema(store)
    status = _op_authority_status(store, {})
    enforce = bool(args.get("enforce", False))
    reasons: list[str] = []

    if status["held"] and bool(args.get("require_released", False)):
        reasons.append("store is under active recovery hold until approved recovery.authority.release")

    device_id = args.get("device_id")
    if device_id is not None and str(device_id) in status["revoked_devices"]:
        reasons.append(f"device '{device_id}' is revoked")

    grant_id = args.get("grant_id")
    if grant_id is not None:
        if str(grant_id) in status["invalidated_grants"]:
            reasons.append(f"grant '{grant_id}' is invalidated")
        if status["has_recovery_generation"]:
            grant_eff_gen = args.get("grant_effect_generation")
            if grant_eff_gen is None or int(grant_eff_gen) < status["effect_generation"]:
                reasons.append(
                    f"pre-loss execution grant (gen={grant_eff_gen}) cannot be used in generation {status['effect_generation']}"
                )

    effect_id = args.get("operation_id")
    if effect_id is not None and str(effect_id) in status["neutralized_effects"]:
        reasons.append(f"pre-loss queued effect '{effect_id}' was neutralized on restore")

    claimed_gen = args.get("authority_generation")
    if claimed_gen is not None and status["has_recovery_generation"]:
        if str(claimed_gen) != status["authority_generation"]:
            reasons.append(f"stale authority generation '{claimed_gen}' != active '{status['authority_generation']}'")

    allowed = len(reasons) == 0
    if enforce and not allowed:
        raise ValueError("authority check rejected: " + "; ".join(reasons))
    return {
        "allowed": allowed,
        "held": status["held"],
        "reasons": reasons,
        "active_generation": status["authority_generation"],
        "effect_generation": status["effect_generation"],
    }


def _op_authority_release(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    _ensure_schema(store)
    row = _get_latest_generation(store)
    if row is None:
        raise ValueError("no recovery authority generation pending release")
    if args.get("owner_confirmed") is not True:
        raise ValueError("owner_confirmed must be True to release recovered authority")
    if args.get("fenced_external_providers") is not True:
        raise ValueError("fenced_external_providers must be True before releasing recovered authority")
    preview_digest = _require_nonempty_str(args.get("release_preview_digest"), "release_preview_digest")
    if not hmac.compare_digest(preview_digest, row["release_preview_digest"]):
        raise ValueError("release_preview_digest does not match pending recovery release preview")

    remaining_q = int(
        store.db.execute(
            "SELECT COUNT(*) FROM recovery_quarantine WHERE authority_generation = ? AND status = 'quarantined'",
            (row["generation_id"],),
        ).fetchone()[0]
    )
    if remaining_q > 0 and not bool(args.get("allow_with_quarantined", False)):
        raise ValueError(
            f"cannot release while {remaining_q} document(s) remain quarantined "
            "(release quarantine with verified controls first, or pass allow_with_quarantined=True)"
        )

    now = _now_iso()
    enable_network = bool(args.get("enable_network_effects", False))
    enable_jobs = bool(args.get("enable_jobs", False))
    with store.transaction():
        store.db.execute(
            """
            UPDATE recovery_authority_generations
            SET owner_released = 1, owner_released_at = ?, fenced_external_providers = 1,
                network_effects_enabled = ?, jobs_enabled = ?
            WHERE generation_id = ?
            """,
            (now, 1 if enable_network else 0, 1 if enable_jobs else 0, row["generation_id"]),
        )
    return {
        "authority_generation": row["generation_id"],
        "effect_generation": row["effect_generation"],
        "held": False,
        "owner_released": True,
        "owner_released_at": now,
        "network_effects_enabled": enable_network,
        "jobs_enabled": enable_jobs,
        "remaining_quarantined": remaining_q,
        "pre_loss_grants_revived": False,
    }


def _op_drill_run(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    _ensure_schema(store)
    from .store import Store

    backup_dir = Path(_require_nonempty_str(args.get("backup_dir"), "backup_dir")).resolve()
    key = _require_nonempty_str(args.get("key"), "key")
    control_log_path_arg = args.get("control_log_path")
    control_key = args.get("control_key")
    expected_cov = args.get("expected_control_coverage") or {}
    simulate_missing_tail = bool(args.get("simulate_missing_control_tail", False))
    expected_object_digests = set(args.get("expected_object_digests") or [])

    drill_id = f"drill-{uuid4().hex}"
    t0 = time.monotonic()
    failures: list[str] = []
    untested_areas: list[str] = []
    backup_id: str | None = None
    revisions_verified = 0
    conflicts_preserved = 0
    objects_verified = 0
    missing_originals: list[Any] = []
    quarantined_count = 0
    partial_coverage = False

    with tempfile.TemporaryDirectory(prefix="maven_recovery_drill_") as tmpdir:
        tmp_root = Path(tmpdir)
        drill_profile = tmp_root / "drill_profile"
        with closing(Store(drill_profile)) as drill_store:
            try:
                drill_control_log: str | None = str(control_log_path_arg) if control_log_path_arg else None
                if simulate_missing_tail and control_log_path_arg is not None:
                    src_log = Path(str(control_log_path_arg)).resolve()
                    if src_log.exists():
                        lines = [ln for ln in src_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
                        truncated_log = tmp_root / "truncated_controls.jsonl"
                        truncated_log.write_text(
                            "\n".join(lines[:-1]) + ("\n" if len(lines) > 1 else ""),
                            encoding="utf-8",
                        )
                        drill_control_log = str(truncated_log)

                restore_args: dict[str, Any] = {
                    "backup_dir": str(backup_dir),
                    "key": key,
                    "mode": "total_loss",
                    "expected_control_coverage": expected_cov,
                }
                if drill_control_log is not None:
                    restore_args["control_log_path"] = drill_control_log
                    restore_args["control_key"] = control_key
                else:
                    untested_areas.append("independent_control_log")

                res = _op_restore(drill_store, restore_args)
                backup_id = res["backup_id"]
                revisions_verified = res["restored_revisions"]
                conflicts_preserved = res["conflicts_preserved"]
                objects_verified = len(res["restored_objects"])
                quarantined_count = res["quarantined_count"]

                if not held(drill_store):
                    failures.append("isolation violation: recovery.held(drill_store) was not True after restore")
                if res["network_effects_enabled"] or res["jobs_enabled"]:
                    failures.append("isolation violation: effects or jobs enabled during drill")

                if res["missing_originals_count"]:
                    partial_coverage = True
                    failures.append(f"{res['missing_originals_count']} pinned original(s) missing at backup time")
                if res["unpinned_references"]:
                    partial_coverage = True
                    untested_areas.append("unpinned_references")
                restored_digests = {o["sha256"] for o in res["restored_objects"]}
                for req_dig in sorted(expected_object_digests):
                    if req_dig not in restored_digests:
                        missing_originals.append({"sha256": req_dig, "reason": "not_recovered_in_drill"})

                if missing_originals:
                    partial_coverage = True
                    failures.append(f"{len(missing_originals)} expected pinned object(s) not recovered")
                if res["prefix_only"]:
                    partial_coverage = True
                    if simulate_missing_tail:
                        if quarantined_count == 0 and revisions_verified > 0:
                            failures.append("simulated missing control tail failed to quarantine records")
                    else:
                        untested_areas.append("full_control_coverage")
            except ValueError as exc:
                failures.append(str(exc))
                partial_coverage = True

    elapsed_ms = round((time.monotonic() - t0) * 1000.0, 3)
    if failures:
        is_hard_fail = any("integrity" in f or "tampered" in f or "isolation" in f for f in failures)
        status = "failed" if is_hard_fail or (revisions_verified == 0 and quarantined_count == 0) else "partial"
    elif partial_coverage:
        status = "partial"
    else:
        status = "passed"
    certified_all_devices = status == "passed" and not partial_coverage and not untested_areas and not simulate_missing_tail
    ran_at = _now_iso()

    with store.transaction():
        store.db.execute(
            """
            INSERT INTO recovery_drills (
                drill_id, backup_id, backup_dir, status, certified_all_devices, partial_coverage,
                elapsed_ms, revisions_verified, conflicts_preserved, objects_verified,
                missing_originals_json, failures_json, untested_areas_json, ran_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                drill_id,
                backup_id,
                str(backup_dir),
                status,
                1 if certified_all_devices else 0,
                1 if partial_coverage else 0,
                elapsed_ms,
                revisions_verified,
                conflicts_preserved,
                objects_verified,
                json.dumps(missing_originals),
                json.dumps(failures),
                json.dumps(untested_areas),
                ran_at,
            ),
        )
        if backup_id and status == "passed":
            store.db.execute(
                "UPDATE recovery_backups SET status = 'restore_tested', last_drill_at = ? WHERE backup_id = ?",
                (ran_at, backup_id),
            )

    return {
        "drill_id": drill_id,
        "backup_id": backup_id,
        "status": status,
        "certified_all_devices": certified_all_devices,
        "partial_coverage": partial_coverage,
        "elapsed_ms": elapsed_ms,
        "revisions_verified": revisions_verified,
        "conflicts_preserved": conflicts_preserved,
        "objects_verified": objects_verified,
        "missing_originals": missing_originals,
        "quarantined_count": quarantined_count,
        "failures": failures,
        "untested_areas": untested_areas,
        "production_untouched": True,
        "ran_at": ran_at,
    }


def _op_drill_schedule(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    _ensure_schema(store)
    cadence_hours = args.get("cadence_hours")
    if not isinstance(cadence_hours, int) or cadence_hours <= 0:
        raise ValueError("cadence_hours must be a positive integer")
    enabled = bool(args.get("enabled", True))
    now = _now_iso()
    with store.transaction():
        store.db.execute(
            """
            INSERT INTO recovery_drill_schedule (schedule_id, cadence_hours, enabled, updated_at)
            VALUES ('default', ?, ?, ?)
            ON CONFLICT(schedule_id) DO UPDATE SET cadence_hours=excluded.cadence_hours,
                enabled=excluded.enabled,updated_at=excluded.updated_at
            """,
            (cadence_hours, 1 if enabled else 0, now),
        )
    return {"schedule_id": "default", "cadence_hours": cadence_hours, "enabled": enabled, "updated_at": now}


def _op_drill_list(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    _ensure_schema(store)
    rows = store.db.execute("SELECT * FROM recovery_drills ORDER BY ran_at DESC").fetchall()
    sched = store.db.execute("SELECT * FROM recovery_drill_schedule WHERE schedule_id = 'default'").fetchone()
    drills = [
        {
            "drill_id": r["drill_id"],
            "backup_id": r["backup_id"],
            "backup_dir": r["backup_dir"],
            "status": r["status"],
            "certified_all_devices": bool(r["certified_all_devices"]),
            "partial_coverage": bool(r["partial_coverage"]),
            "elapsed_ms": r["elapsed_ms"],
            "revisions_verified": r["revisions_verified"],
            "conflicts_preserved": r["conflicts_preserved"],
            "objects_verified": r["objects_verified"],
            "missing_originals": json.loads(r["missing_originals_json"]),
            "failures": json.loads(r["failures_json"]),
            "untested_areas": json.loads(r["untested_areas_json"]),
            "ran_at": r["ran_at"],
        }
        for r in rows
    ]
    return {
        "drills": drills,
        "count": len(drills),
        "schedule": {
            "cadence_hours": sched["cadence_hours"],
            "enabled": bool(sched["enabled"]),
            "updated_at": sched["updated_at"],
        } if sched else None,
    }


def _op_protection_check(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    _ensure_schema(store)
    required_free_bytes = args.get("required_free_bytes", 0)
    if not isinstance(required_free_bytes, int) or required_free_bytes < 0:
        raise ValueError("required_free_bytes must be a non-negative integer")
    require_verified_backup = bool(args.get("require_verified_backup", True))
    target_dir = Path(str(args.get("target_dir") or store.root)).resolve()
    target_dir.mkdir(parents=True, exist_ok=True)

    gaps: list[str] = []
    free_bytes = shutil.disk_usage(target_dir).free
    if free_bytes < required_free_bytes:
        gaps.append(f"insufficient disk space ({free_bytes} bytes free < {required_free_bytes} required)")

    latest_bkp = store.db.execute(
        "SELECT * FROM recovery_backups ORDER BY created_at DESC LIMIT 1"
    ).fetchone()
    if require_verified_backup:
        if latest_bkp is None:
            gaps.append("no verified backup exists before protected operation")
        elif latest_bkp["objects_missing"]:
            gaps.append(f"latest backup '{latest_bkp['backup_id']}' is missing pinned originals")
        elif latest_bkp["last_verified_at"] is None and latest_bkp["last_drill_at"] is None:
            gaps.append(f"latest backup '{latest_bkp['backup_id']}' has not been integrity-verified")

    if gaps and bool(args.get("enforce", True)):
        raise ValueError(
            "prior-state protection check failed: " + "; ".join(gaps)
            + "; next_safe_action: create and verify an independent backup with sufficient free space"
        )
    return {
        "protected": len(gaps) == 0,
        "gaps": gaps,
        "free_bytes": free_bytes,
        "required_free_bytes": required_free_bytes,
        "latest_backup_id": latest_bkp["backup_id"] if latest_bkp else None,
        "next_safe_action": None if not gaps else "create and verify an independent backup with sufficient free space",
    }


def _op_retention_policy(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    _ensure_schema(store)
    backups_days = args.get("backups_days")
    if not isinstance(backups_days, int) or backups_days <= 0:
        raise ValueError("backups_days must be a positive integer")
    now = _now_iso()
    with store.transaction():
        store.db.execute(
            "INSERT INTO recovery_retention_policy (policy_id, backups_days, updated_at) VALUES ('default', ?, ?) ON CONFLICT(policy_id) DO UPDATE SET backups_days=excluded.backups_days,updated_at=excluded.updated_at",
            (backups_days, now),
        )
    return {"backups_days": backups_days, "updated_at": now}


def _op_retention_preview(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    _ensure_schema(store)
    pol = store.db.execute("SELECT * FROM recovery_retention_policy WHERE policy_id = 'default'").fetchone()
    if pol is None:
        raise ValueError("no retention policy configured")
    as_of_str = str(args.get("as_of") or _now_iso())
    as_of = datetime.fromisoformat(as_of_str.replace("Z", "+00:00"))

    expiring_backups: list[str] = []
    for row in store.db.execute("SELECT backup_id, created_at, retention_days FROM recovery_backups").fetchall():
        created = datetime.fromisoformat(row["created_at"].replace("Z", "+00:00"))
        limit_days = row["retention_days"] or pol["backups_days"]
        if (as_of - created).total_seconds() >= limit_days * 86400:
            expiring_backups.append(row["backup_id"])

    return {
        "as_of": as_of_str,
        "policy": {"backups_days": pol["backups_days"]},
        "expiring_backups": expiring_backups,
        "deleted_anything": False,
    }


_HANDLERS = {
    "recovery.backup.create": _op_backup_create,
    "recovery.backup.verify": _op_backup_verify,
    "recovery.backup.list": _op_backup_list,
    "recovery.control.record": _op_control_record,
    "recovery.control.verify": _op_control_verify,
    "recovery.restore": _op_restore,
    "recovery.quarantine.list": _op_quarantine_list,
    "recovery.quarantine.release": _op_quarantine_release,
    "recovery.authority.status": _op_authority_status,
    "recovery.authority.check": _op_authority_check,
    "recovery.authority.release": _op_authority_release,
    "recovery.drill.run": _op_drill_run,
    "recovery.drill.schedule": _op_drill_schedule,
    "recovery.drill.list": _op_drill_list,
    "recovery.protection.check": _op_protection_check,
    "recovery.retention.policy": _op_retention_policy,
    "recovery.retention.preview": _op_retention_preview,
}


def handle(store: Any, op: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
    """Dispatch a ``recovery.*`` operation against ``store`` and return a JSON-safe dict."""
    if not isinstance(op, str) or not op.startswith("recovery."):
        raise ValueError(f"unsupported recovery operation: {op!r}")
    fn = _HANDLERS.get(op)
    if fn is None:
        raise ValueError(f"unknown recovery operation: {op}")
    if args is None:
        payload: dict[str, Any] = {}
    elif isinstance(args, dict):
        payload = dict(args)
    else:
        raise ValueError("args must be a dict or None")
    return fn(store, payload)
