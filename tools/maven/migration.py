"""Isolated synthetic migration rehearsal, independent comparison, freeze checks,
durable authority decisions, deterministic rollback with AES-256-GCM encrypted
lossless supplement, and G9 local latency measurement.

Public module exporting ``handle(store, op, args) -> dict`` for ``migration.*`` ops.
Replicates via ``store.put`` only; uses ``store.db`` (``migration_*`` tables) for
strictly local state. Synthetic migration only; never copies live keys, executes
production commands, or revives execution grants.
"""
from __future__ import annotations

import base64
from datetime import datetime, timezone
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import time
from typing import Any
from uuid import uuid4

MIGRATION_PROJECT_ID = "_migration"
FORMAT_VERSION = 1

# Exact bidirectional 5-state task mapping (Migration Plan: Reconstruct history).
LEGACY_TO_MAVEN_STATE: dict[str, str] = {
    "open": "Not started",
    "in_progress": "In progress",
    "blocked": "Blocked",
    "completed": "Completed",
    "cancelled": "Dropped",
}
MAVEN_TO_LEGACY_STATE: dict[str, str] = {v: k for k, v in LEGACY_TO_MAVEN_STATE.items()}

_MAVEN_ONLY_KINDS = frozenset({
    "maven.turn",
    "maven.plan",
    "maven.run",
    "maven.branch",
    "maven.session",
    "turn",
    "branch",
    "session",
    "briefing",
    "workspace_pending",
    "job_workflow",
    "job_run",
    "job_pause_ack",
    "job_condition_state",
    "effect_operation",
    "effect_occurrence",
    "effect_generation",
    "focus",
    "container",
    "inventory",
    "machine_sample",
})

_MAVEN_ONLY_PROJECT_PREFIXES = ("nexus:",)
_MAVEN_ONLY_KIND_PREFIXES = (
    "maven.",
    "vault_",
    "cal_",
    "inbox_",
    "ops_",
    "plan_",
    "job_",
    "effect_",
)

_PRIORITY_STR_MAP = {
    "p1": 1,
    "p2": 2,
    "p3": 3,
    "p4": 4,
    "urgent": 1,
    "high": 2,
    "medium": 3,
    "not specified": 3,
    "low": 4,
}
_PORTFOLIO_PROJECT_STATES = frozenset({"proposed", "active", "paused", "completed", "archived"})
_PORTFOLIO_KNOWLEDGE_STATES = frozenset({"proposed", "accepted", "superseded", "historical"})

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
    "oauth_token",
    "aws_secret_access_key",
    "service_account_token",
})
_PEM_RE = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")
_ROLLBACK_CREDENTIAL_KEY_NAMES = _FORBIDDEN_SECRET_KEYS | frozenset({
    "secret_access_key",
    "id_token",
    "client_secret",
    "authorization",
    "session_token",
    "aws_session_token",
    "plaintext_secret",
    "secret_value",
})
_ROLLBACK_CREDENTIAL_VALUE_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----|"
    r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b|"
    r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})|"
    r"\bBearer\s+[A-Za-z0-9._~+/-]{16,}|"
    r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"
)
_LIVE_PATH_MARKERS = ("/.ssh", "/.aws", "/.maven/profiles", "/.config/1password")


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


def _check_synthetic_guard(args: dict[str, Any]) -> None:
    if args.get("production") is True or args.get("live") is True or str(args.get("environment", "")).lower() == "production":
        raise ValueError("production or live migration is prohibited; synthetic isolated rehearsal only")
    if args.get("effects_enabled") is True:
        raise ValueError("live effects must remain disabled during isolated migration")
    for key in ("legacy_target_path", "supplement_path", "source_path"):
        val = args.get(key)
        if isinstance(val, str):
            norm = val.replace("\\", "/")
            for marker in _LIVE_PATH_MARKERS:
                if marker in norm:
                    raise ValueError(f"path '{val}' appears to target a live credential/profile location")


def _is_maven_only_record(pid: str, kind: str, data: Any) -> bool:
    """Return True for MAVEN-only scopes and typed records (never exported to legacy_delta)."""
    if isinstance(pid, str) and pid.startswith(_MAVEN_ONLY_PROJECT_PREFIXES):
        return True
    if kind in _MAVEN_ONLY_KINDS or kind.startswith(_MAVEN_ONLY_KIND_PREFIXES):
        return True
    if isinstance(data, dict) and data.get("maven_only") is True:
        return True
    return False


def _is_export_restricted(store: Any, pid: str, kind: str, rid: str, data: Any) -> bool:
    """Return True when a locally visible record is restricted from export or backup destinations."""
    return (
        not store.permitted(pid, kind, rid, destination="export", data=data)
        or not store.permitted(pid, kind, rid, destination="backup", data=data)
    )


def _scan_rollback_credentials(value: Any) -> tuple[list[str], bool]:
    """Detect forbidden credential field names or actual credential values without crashing or echoing values.

    Everyday email/note prose mentioning words like 'password' or 'api key' does not trigger;
    explicit credential field names and credential-shaped strings (PEM, AWS keys, GitHub PATs,
    Bearer tokens, JWTs) are flagged so rollback never writes raw credentials.
    """
    found_keys: set[str] = set()
    has_cred_value = False

    def _walk(node: Any) -> None:
        nonlocal has_cred_value
        if isinstance(node, dict):
            for k, v in node.items():
                norm_k = re.sub(r"[- ]", "_", str(k).lower())
                if norm_k in _ROLLBACK_CREDENTIAL_KEY_NAMES:
                    found_keys.add(norm_k)
                _walk(v)
        elif isinstance(node, list):
            for item in node:
                _walk(item)
        elif isinstance(node, str):
            if _ROLLBACK_CREDENTIAL_VALUE_RE.search(node):
                has_cred_value = True

    _walk(value)
    return sorted(found_keys), has_cred_value


def _scan_no_secrets(value: Any) -> tuple[list[str], bool]:
    """Return ``(sorted_forbidden_keys, has_pem_material)`` without exposing raw values."""
    found_keys: set[str] = set()
    has_pem = False

    def _walk(node: Any) -> None:
        nonlocal has_pem
        if isinstance(node, dict):
            for k, v in node.items():
                if str(k).lower() in _FORBIDDEN_SECRET_KEYS:
                    found_keys.add(str(k).lower())
                _walk(v)
        elif isinstance(node, list):
            for item in node:
                _walk(item)
        elif isinstance(node, str):
            if _PEM_RE.search(node):
                has_pem = True

    _walk(value)
    return sorted(found_keys), has_pem


def _check_no_secrets(value: Any, *, context: str = "migration payload") -> None:
    if isinstance(value, dict):
        for k, v in value.items():
            if str(k).lower() in _FORBIDDEN_SECRET_KEYS:
                raise ValueError(f"forbidden live credential/secret field '{k}' in {context}")
            _check_no_secrets(v, context=context)
    elif isinstance(value, list):
        for item in value:
            _check_no_secrets(item, context=context)
    elif isinstance(value, str):
        if _PEM_RE.search(value):
            raise ValueError(f"private key material is forbidden in {context}")


def _is_secret_record(kind: str) -> bool:
    return kind.startswith("secret_") or kind in ("secret_entry", "secret_recipient", "secret_revocation")


def _normalize_priority(raw_priority: Any) -> tuple[int, str | None]:
    """Normalize legacy priority (urgent/high/medium/low, P1..P4, or 1..4) to portfolio integer 1..4.

    Preserves the original string label when converted from text; raises ValueError on unknown
    priorities so importers hold the record instead of silently coercing it.
    """
    if raw_priority is None:
        return 3, None
    if type(raw_priority) is int:
        if 1 <= raw_priority <= 4:
            return raw_priority, None
        raise ValueError(f"unsupported task priority integer: {raw_priority!r}")
    if isinstance(raw_priority, str):
        key = raw_priority.strip().lower()
        if key in _PRIORITY_STR_MAP:
            return _PRIORITY_STR_MAP[key], raw_priority
        if key.isdigit() and 1 <= int(key) <= 4:
            return int(key), raw_priority
    raise ValueError(f"unsupported task priority: {raw_priority!r}")


def _erasure_spec(target: dict[str, Any]) -> tuple[str, str, str]:
    pid = str(target.get("project_id") or "*")
    kind = str(target.get("kind") or "*")
    rid = str(target.get("record_id") or target.get("id") or "*")
    return (pid, kind, rid)


def _matches_erasure(pid: str, kind: str, rid: str, specs: set[tuple[str, str, str]]) -> bool:
    for ep, ek, er in specs:
        if ep in ("*", pid) and ek in ("*", kind) and er in ("*", rid):
            return True
    return False


def _enforce_store_erasure(store: Any, spec: tuple[str, str, str]) -> None:
    """Install Store-level erasure/restriction control BEFORE importing records."""
    ep, ek, er = spec
    if ep != "*" and ek != "*" and er != "*":
        store.erase(ep, ek, er)
    elif ep != "*" and ek == "*" and er == "*":
        store.restrict("project", ep, devices=(store.device_id,))
    elif ep != "*" and ek == "*" and er != "*":
        for common_kind in ("task", "knowledge", "project", "workspace_pending"):
            store.erase(ep, common_kind, er)


def _is_grant_record(kind: str, data: Any) -> bool:
    kl = kind.lower()
    if any(tok in kl for tok in ("grant", "lease", "approval_grant", "execution_authority")):
        return True
    if isinstance(data, dict) and (data.get("grant_id") or data.get("execution_grant") or data.get("lease_id")):
        return True
    return False


def _derive_supplement_key(key_material: str, salt: bytes) -> bytes:
    from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

    raw = _require_nonempty_str(key_material, "supplement_key").encode("utf-8")
    return Scrypt(salt=b"maven-migration-supplement-v1:" + salt,
                  length=32, n=2**15, r=8, p=1).derive(raw)


def _encrypt_supplement(plaintext: bytes, key_material: str, aad: bytes) -> dict[str, str]:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    salt = os.urandom(16)
    nonce = os.urandom(12)
    key = _derive_supplement_key(key_material, salt)
    ct = AESGCM(key).encrypt(nonce, plaintext, aad)
    return {
        "alg": "AES-256-GCM",
        "salt_b64": base64.b64encode(salt).decode("ascii"),
        "nonce_b64": base64.b64encode(nonce).decode("ascii"),
        "ciphertext_b64": base64.b64encode(ct).decode("ascii"),
    }


def _decrypt_supplement(envelope: dict[str, Any], key_material: str, aad: bytes) -> bytes:
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    if not isinstance(envelope, dict) or envelope.get("alg") != "AES-256-GCM":
        raise ValueError("corrupt or unsupported encrypted supplement format")
    try:
        salt = base64.b64decode(envelope["salt_b64"], validate=True)
        nonce = base64.b64decode(envelope["nonce_b64"], validate=True)
        ct = base64.b64decode(envelope["ciphertext_b64"], validate=True)
    except Exception as exc:
        raise ValueError(f"corrupt encrypted supplement encoding: {exc}") from exc
    if len(salt) != 16 or len(nonce) != 12:
        raise ValueError("corrupt encrypted supplement parameters")
    key = _derive_supplement_key(key_material, salt)
    try:
        return AESGCM(key).decrypt(nonce, ct, aad)
    except InvalidTag as exc:
        raise ValueError("supplement integrity check failed: invalid key or tampered data") from exc


def _atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.{uuid4().hex}.tmp"
    encoded = json.dumps(data, sort_keys=True, indent=2, ensure_ascii=True).encode("utf-8")
    try:
        with tmp.open("wb") as fh:
            fh.write(encoded)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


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
    db = store.db
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS migration_manifests (
            manifest_id TEXT PRIMARY KEY,
            rehearsal_id TEXT NOT NULL,
            manifest_digest TEXT NOT NULL,
            manifest_json TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
        """
    )
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS migration_imported_segments (
            rehearsal_id TEXT NOT NULL,
            legacy_key TEXT NOT NULL,
            segment_id TEXT NOT NULL,
            legacy_digest TEXT NOT NULL,
            dest_project_id TEXT NOT NULL,
            dest_kind TEXT NOT NULL,
            dest_record_id TEXT NOT NULL,
            imported_at TEXT NOT NULL,
            PRIMARY KEY (rehearsal_id, legacy_key)
        )
        """
    )
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS migration_holds (
            hold_id TEXT PRIMARY KEY,
            rehearsal_id TEXT NOT NULL,
            legacy_key TEXT NOT NULL,
            reason TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
        """
    )
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS migration_objects (
            rehearsal_id TEXT NOT NULL,
            object_id TEXT NOT NULL,
            sha256 TEXT NOT NULL,
            size INTEGER NOT NULL,
            staged_path TEXT NOT NULL,
            verified_at TEXT NOT NULL,
            PRIMARY KEY (rehearsal_id, object_id)
        )
        """
    )
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS migration_freeze_checks (
            freeze_token TEXT PRIMARY KEY,
            rehearsal_id TEXT NOT NULL,
            freeze_passed INTEGER NOT NULL,
            blockers_json TEXT NOT NULL,
            held_uncertain_json TEXT NOT NULL,
            writers_json TEXT NOT NULL,
            checked_at TEXT NOT NULL
        )
        """
    )
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS migration_authority_decisions (
            decision_id TEXT PRIMARY KEY,
            rehearsal_id TEXT NOT NULL,
            freeze_token TEXT NOT NULL,
            manifest_digest TEXT NOT NULL,
            device_ids_json TEXT NOT NULL,
            target_authority TEXT NOT NULL,
            generation TEXT NOT NULL,
            status TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
        """
    )
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS migration_rollbacks (
            rollback_id TEXT PRIMARY KEY,
            rehearsal_id TEXT NOT NULL,
            freeze_token TEXT NOT NULL,
            legacy_delta_json TEXT NOT NULL,
            supplement_path TEXT NOT NULL,
            supplement_id TEXT NOT NULL,
            supplement_sha256 TEXT NOT NULL,
            held_actions_json TEXT NOT NULL,
            safe_to_reopen_legacy INTEGER NOT NULL,
            hold_reasons_json TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
        """
    )
    db.commit()


def _legacy_record_digest(rec: dict[str, Any]) -> str:
    if isinstance(rec.get("legacy_digest"), str) and rec["legacy_digest"].strip():
        return rec["legacy_digest"]
    body = {
        "project_id": rec.get("project_id"),
        "kind": rec.get("kind"),
        "id": rec.get("id"),
        "data": rec.get("data"),
        "parent_revision": rec.get("parent_revision"),
    }
    return _sha256_bytes(_canonical_bytes(body))


def _op_manifest_create(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    _ensure_schema(store)
    _check_synthetic_guard(args)
    rehearsal_id = _require_nonempty_str(args.get("rehearsal_id"), "rehearsal_id")
    sources = args.get("sources")
    if not isinstance(sources, list) or not sources:
        raise ValueError("sources must be a non-empty list of synthetic source descriptors")

    expected_scopes = set(args.get("expected_scopes") or [])
    seen_scopes: set[str] = set()
    normalized_sources: list[dict[str, Any]] = []
    known_omissions: list[dict[str, Any]] = []
    stop_conditions: list[str] = []
    total_records = 0
    total_objects = 0
    total_controls = 0

    for src in sources:
        _require_dict(src, "source")
        _check_no_secrets(src, context="migration source manifest")
        src_id = _require_nonempty_str(src.get("source_id"), "source.source_id")
        src_type = _require_nonempty_str(src.get("source_type"), "source.source_type")
        schema_version = _require_nonempty_str(src.get("schema_version"), "source.schema_version")
        export_boundary = _require_nonempty_str(src.get("export_boundary"), "source.export_boundary")
        seen_scopes.add(src_type)

        if src.get("missing_unique_source"):
            stop_conditions.append(f"missing unique source: {src_id}")
        if src.get("active_writer_unknown"):
            stop_conditions.append(f"unknown active writer for source: {src_id}")

        records = src.get("records") or []
        objects = src.get("objects") or []
        controls = src.get("controls") or []
        omissions = src.get("known_omissions") or []
        if not isinstance(records, list) or not isinstance(objects, list) or not isinstance(controls, list):
            raise ValueError(f"source '{src_id}' records/objects/controls must be lists")

        norm_records = []
        for rec in records:
            _require_dict(rec, "record")
            _require_nonempty_str(rec.get("project_id"), "record.project_id")
            _require_nonempty_str(rec.get("kind"), "record.kind")
            _require_nonempty_str(rec.get("id"), "record.id")
            rec_copy = json.loads(json.dumps(rec))
            rec_copy["legacy_digest"] = _legacy_record_digest(rec_copy)
            norm_records.append(rec_copy)

        total_records += len(norm_records)
        total_objects += len(objects)
        total_controls += len(controls)
        for om in omissions:
            known_omissions.append({"source_id": src_id, "omission": om})

        normalized_sources.append({
            "source_id": src_id,
            "source_type": src_type,
            "schema_version": schema_version,
            "export_boundary": export_boundary,
            "device_id": src.get("device_id"),
            "record_count": len(norm_records),
            "object_count": len(objects),
            "control_count": len(controls),
            "records": norm_records,
            "objects": objects,
            "controls": controls,
        })

    for scope in sorted(expected_scopes - seen_scopes):
        stop_conditions.append(f"missing expected scope: {scope}")

    manifest_id = str(args.get("manifest_id") or f"man-{uuid4().hex}")
    created_at = _now_iso()
    manifest_body = {
        "format_version": FORMAT_VERSION,
        "manifest_id": manifest_id,
        "rehearsal_id": rehearsal_id,
        "synthetic": True,
        "created_at": created_at,
        "sources": normalized_sources,
        "known_omissions": known_omissions,
        "stop_conditions": stop_conditions,
    }
    manifest_digest = _sha256_bytes(_canonical_bytes(manifest_body))

    with store.transaction():
        store.db.execute(
            """
            INSERT INTO migration_manifests (manifest_id, rehearsal_id, manifest_digest, manifest_json, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (manifest_id, rehearsal_id, manifest_digest, json.dumps(manifest_body, sort_keys=True), created_at),
        )

    return {
        "rehearsal_id": rehearsal_id,
        "manifest_id": manifest_id,
        "manifest_digest": manifest_digest,
        "synthetic": True,
        "source_count": len(normalized_sources),
        "record_count": total_records,
        "object_count": total_objects,
        "control_count": total_controls,
        "known_omissions": known_omissions,
        "stop_conditions": stop_conditions,
        "created_at": created_at,
    }


def _load_manifest(store: Any, manifest_id: str) -> dict[str, Any]:
    row = store.db.execute(
        "SELECT manifest_json, manifest_digest FROM migration_manifests WHERE manifest_id = ?",
        (manifest_id,),
    ).fetchone()
    if row is None:
        raise ValueError(f"unknown migration manifest_id: {manifest_id}")
    data = json.loads(row["manifest_json"])
    data["manifest_digest"] = row["manifest_digest"]
    return data


def _op_import_run(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    _ensure_schema(store)
    _check_synthetic_guard(args)
    if args.get("candidate_isolated", True) is not True:
        raise ValueError("migration import requires candidate_isolated=True")

    rehearsal_id = _require_nonempty_str(args.get("rehearsal_id"), "rehearsal_id")
    manifest_id = _require_nonempty_str(args.get("manifest_id"), "manifest_id")
    segment_id = str(args.get("segment_id") or "seg-default")
    manifest = _load_manifest(store, manifest_id)
    if manifest["rehearsal_id"] != rehearsal_id:
        raise ValueError("manifest rehearsal_id mismatch")
    if manifest.get("stop_conditions") and not bool(args.get("override_stop_conditions", False)):
        raise ValueError("migration blocked by stop conditions: " + "; ".join(manifest["stop_conditions"]))

    # Optional subset of sources for segmented import/resume testing.
    segment_sources = args.get("sources")
    if segment_sources is not None:
        if not isinstance(segment_sources, list):
            raise ValueError("sources must be a list")
        _check_no_secrets(segment_sources, context="migration segment sources")
        sources_to_process = segment_sources
    else:
        sources_to_process = manifest["sources"]

    request_id_base = str(args.get("request_id") or f"mig-{rehearsal_id}-{segment_id}-{uuid4().hex[:8]}")
    now = _now_iso()

    # Step 1 & 2: Load controls FIRST across all sources and enforce on Store BEFORE importing any content.
    erased_specs: set[tuple[str, str, str]] = set()
    revoked_devices: set[str] = set()
    invalidated_grants: set[str] = set()
    controls_loaded = 0

    for s_idx, src in enumerate(sources_to_process):
        for c_idx, ctrl in enumerate(src.get("controls") or []):
            _require_dict(ctrl, "control")
            _check_no_secrets(ctrl, context="migration control")
            ctype = str(ctrl.get("control_type") or "")
            target = ctrl.get("target") or {}
            cid = str(ctrl.get("control_id") or f"migctrl-{s_idx}-{c_idx}-{uuid4().hex[:8]}")
            if ctype == "erasure":
                spec = _erasure_spec(target)
                erased_specs.add(spec)
                _enforce_store_erasure(store, spec)
            elif ctype == "device_revocation":
                dev = str(target.get("revoked_device_id") or target.get("device_id"))
                revoked_devices.add(dev)
            elif ctype == "grant_invalidation":
                invalidated_grants.add(str(target["grant_id"]))
            existing_c = store.get("_recovery", "recovery.control", cid)
            if existing_c is None:
                store.put(
                    "_recovery",
                    "recovery.control",
                    cid,
                    {
                        "control_id": cid,
                        "control_type": ctype,
                        "target": target,
                        "imported_from_rehearsal": rehearsal_id,
                        "created_at": str(ctrl.get("created_at") or now),
                    },
                    expected=None,
                    request_id=f"{request_id_base}:ctrl:{s_idx}:{c_idx}",
                )
            controls_loaded += 1

    # Also honor controls already loaded in the candidate store from prior segments.
    for rec in store.list(project_id="_recovery", kind="recovery.control"):
        d = rec.get("data") or {}
        if d.get("control_type") == "erasure":
            t = d.get("target") or {}
            spec = _erasure_spec(t)
            erased_specs.add(spec)
            _enforce_store_erasure(store, spec)
        elif d.get("control_type") == "device_revocation":
            t = d.get("target") or {}
            revoked_devices.add(str(t.get("revoked_device_id") or t.get("device_id")))
        elif d.get("control_type") == "grant_invalidation":
            t = d.get("target") or {}
            invalidated_grants.add(str(t.get("grant_id")))

    # Step 3: Stage and verify objects before committing references.
    objects_dir = store.root / "migration_objects" / rehearsal_id
    objects_verified = 0
    for src in sources_to_process:
        for obj in src.get("objects") or []:
            _require_dict(obj, "object")
            obj_id = _require_nonempty_str(obj.get("object_id"), "object.object_id")
            expected_sha = _require_nonempty_str(obj.get("sha256"), "object.sha256")
            expected_size = obj.get("size")
            if not isinstance(expected_size, int) or expected_size < 0:
                raise ValueError(f"object '{obj_id}' size must be a non-negative integer")

            if obj.get("content_b64") is not None:
                raw_bytes = base64.b64decode(str(obj["content_b64"]), validate=True)
            elif obj.get("path") is not None:
                p = Path(str(obj["path"])).resolve()
                if not p.exists() or not p.is_file():
                    raise ValueError(f"migration object '{obj_id}' source path missing: {p}")
                raw_bytes = p.read_bytes()
            else:
                raise ValueError(f"migration object '{obj_id}' requires content_b64 or path")

            actual_sha = _sha256_bytes(raw_bytes)
            if len(raw_bytes) != expected_size or not hmac.compare_digest(actual_sha, expected_sha):
                raise ValueError(
                    f"migration object '{obj_id}' verification failed: size/sha256 mismatch "
                    f"(expected {expected_size}/{expected_sha}, got {len(raw_bytes)}/{actual_sha})"
                )

            safe_obj_name = re.sub(r"[^A-Za-z0-9._-]", "_", obj_id)
            staged_path = objects_dir / f"{safe_obj_name}_{actual_sha[:12]}.bin"
            _atomic_write_bytes(staged_path, raw_bytes)
            with store.transaction():
                store.db.execute(
                    """
                    INSERT OR REPLACE INTO migration_objects (rehearsal_id, object_id, sha256, size, staged_path, verified_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (rehearsal_id, obj_id, actual_sha, len(raw_bytes), str(staged_path), now),
                )
            objects_verified += 1

    # Step 4 & 5: Convert records preserving legacy IDs, digests, parentage, and state bijection.
    imported_count = 0
    skipped_idempotent_count = 0
    erased_filtered_count = 0
    grants_inert_count = 0
    uncertain_held_count = 0
    holds: list[dict[str, Any]] = []
    seen_workspace_bindings: dict[str, str] = {}

    for s_idx, src in enumerate(sources_to_process):
        src_id = str(src.get("source_id") or f"src-{s_idx}")
        for r_idx, raw_rec in enumerate(src.get("records") or []):
            _require_dict(raw_rec, "record")
            _check_no_secrets(raw_rec, context=f"migration record {src_id}[{r_idx}]")
            pid = _require_nonempty_str(raw_rec.get("project_id"), "record.project_id")
            kind = _require_nonempty_str(raw_rec.get("kind"), "record.kind")
            rid = _require_nonempty_str(raw_rec.get("id"), "record.id")
            legacy_digest = _legacy_record_digest(raw_rec)
            legacy_key = f"{pid}|{kind}|{rid}"

            # Check restart/idempotency rule: same segment/identity with identical digest skips;
            # different bytes for previously accepted identity raises ValueError!
            prev = store.db.execute(
                "SELECT legacy_digest, segment_id FROM migration_imported_segments WHERE rehearsal_id = ? AND legacy_key = ?",
                (rehearsal_id, legacy_key),
            ).fetchone()
            if prev is not None:
                if hmac.compare_digest(prev["legacy_digest"], legacy_digest):
                    skipped_idempotent_count += 1
                    continue
                raise ValueError(
                    f"conflicting bytes for previously accepted legacy identity '{legacy_key}' "
                    f"(previous digest {prev['legacy_digest']} != new {legacy_digest}); investigation required"
                )

            # Enforce erasure controls BEFORE writing content (including tombstones and scoped redactions).
            if _matches_erasure(pid, kind, rid, erased_specs) or (isinstance(raw_rec.get("data"), dict) and raw_rec["data"].get("erased") is True):
                if kind != "erased":
                    store.erase(pid, kind, rid)
                erased_filtered_count += 1
                continue

            data = json.loads(json.dumps(raw_rec.get("data") or {}))
            if not isinstance(data, dict):
                raise ValueError(f"record '{legacy_key}' data must be a dict")

            def _hold_record(reason_text: str) -> None:
                hold_id = f"hold-{uuid4().hex}"
                with store.transaction():
                    store.db.execute(
                        "INSERT INTO migration_holds (hold_id, rehearsal_id, legacy_key, reason, payload_json, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                        (hold_id, rehearsal_id, legacy_key, reason_text, json.dumps(raw_rec, sort_keys=True), now),
                    )
                holds.append({"hold_id": hold_id, "legacy_key": legacy_key, "reason": reason_text})

            # Check conflicting workspace bindings (never create duplicate project to bypass mismatch).
            dest_kind = kind
            ws_path = data.get("workspace_path") or (data.get("path") if kind in ("workspace", "workspace_pending") else None)
            if kind in ("project", "workspace", "workspace_pending") and isinstance(ws_path, str) and ws_path:
                ws_key = f"{data.get('machine_id') or data.get('device_id') or store.device_id}:{ws_path}"
                prior_pid = seen_workspace_bindings.get(ws_key)
                if prior_pid is not None and prior_pid != pid:
                    _hold_record(f"conflicting workspace mapping '{ws_key}' between projects '{prior_pid}' and '{pid}'")
                    continue
                seen_workspace_bindings[ws_key] = pid

            # Keep legacy workspaces strictly pending local verification (never active unverified workspace).
            if kind in ("workspace", "workspace_pending"):
                dest_kind = "workspace_pending"
                data["status"] = "pending_rebind"
                data["active"] = False
                data["requires_local_verification"] = True

            # Normalize project records to satisfy portfolio constraints (title + valid state).
            if dest_kind == "project":
                title = data.get("title") or data.get("label") or data.get("name")
                if not isinstance(title, str) or not title.strip():
                    _hold_record("project record missing title/label/name")
                    continue
                data["title"] = title
                pstate = str(data.get("state") or "active")
                if pstate not in _PORTFOLIO_PROJECT_STATES:
                    _hold_record(f"unsupported legacy project state '{pstate}'")
                    continue
                data["state"] = pstate
                if data.get("project_mode") == "cloud_only":
                    data["project_mode"] = "knowledge_only"
                    data.setdefault("folderless", True)

            # Normalize task records to satisfy portfolio.task_view & portfolio._task constraints.
            legacy_state_orig: str | None = None
            legacy_priority_orig: str | None = None
            task_normalized_priority: int | None = None
            task_defaulted_fields: dict[str, Any] = {}
            if dest_kind == "task":
                title = data.get("title")
                if not isinstance(title, str) or not title.strip():
                    _hold_record("task record missing non-empty title")
                    continue
                if isinstance(data.get("legacy_provenance"), dict):
                    prior_defaults = data["legacy_provenance"].get("defaulted_fields")
                    if isinstance(prior_defaults, dict):
                        task_defaulted_fields.update(json.loads(json.dumps(prior_defaults)))
                    prior_norm_prio = data["legacy_provenance"].get("normalized_priority")
                    if type(prior_norm_prio) is int:
                        task_normalized_priority = prior_norm_prio
                raw_state = str(data.get("state", "open"))
                if raw_state in LEGACY_TO_MAVEN_STATE:
                    legacy_state_orig = raw_state
                    data["state"] = raw_state
                    data["display_state"] = LEGACY_TO_MAVEN_STATE[raw_state]
                elif raw_state in MAVEN_TO_LEGACY_STATE:
                    legacy_state_orig = MAVEN_TO_LEGACY_STATE[raw_state]
                    data["state"] = legacy_state_orig
                    data["display_state"] = raw_state
                else:
                    # Hold ambiguous task states; never rewrite history to fit a label.
                    _hold_record(f"ambiguous legacy task state '{raw_state}' held for owner review")
                    continue
                priority_absent = "priority" not in data
                try:
                    norm_prio, legacy_priority_orig = _normalize_priority(data.get("priority"))
                except ValueError as exc:
                    _hold_record(str(exc))
                    continue
                data["priority"] = norm_prio
                task_normalized_priority = norm_prio
                if priority_absent:
                    task_defaulted_fields.setdefault("priority", norm_prio)
                if legacy_priority_orig is None and isinstance(data.get("legacy_priority"), str):
                    legacy_priority_orig = data["legacy_priority"]
                elif legacy_priority_orig is not None:
                    data["legacy_priority"] = legacy_priority_orig
                if "owner" not in data:
                    data["owner"] = "owner"
                    task_defaulted_fields.setdefault("owner", "owner")
                # Normalize legacy moved-task markers (reassigned_to / reassigned_from) for portfolio.task_view.
                if isinstance(data.get("reassigned_to"), dict) and data["reassigned_to"].get("project_id"):
                    if "moved_to" not in data:
                        data["moved_to"] = data["reassigned_to"]["project_id"]
                        task_defaulted_fields.setdefault("moved_to", data["moved_to"])
                    if data["reassigned_to"].get("id") and "moved_to_id" not in data:
                        data["moved_to_id"] = data["reassigned_to"]["id"]
                        task_defaulted_fields.setdefault("moved_to_id", data["moved_to_id"])
                if isinstance(data.get("reassigned_from"), dict) and data["reassigned_from"].get("project_id"):
                    if "origin" not in data:
                        data["origin"] = dict(data["reassigned_from"])
                        task_defaulted_fields.setdefault("origin", dict(data["reassigned_from"]))

            # Normalize knowledge records so portfolio.knowledge.search & _validate work cleanly.
            if dest_kind == "knowledge":
                title = data.get("title") or data.get("name") or data.get("summary")
                body = data.get("body") or data.get("rationale") or data.get("observed") or data.get("summary") or data.get("text")
                if not isinstance(title, str) or not title.strip() or not isinstance(body, str) or not body.strip():
                    _hold_record("knowledge record missing required title or body")
                    continue
                data["title"] = title
                data["body"] = body
                kstatus = str(data.get("status") or "accepted")
                if kstatus not in _PORTFOLIO_KNOWLEDGE_STATES:
                    _hold_record(f"unsupported knowledge status '{kstatus}'")
                    continue
                data["status"] = kstatus

            # Import grants strictly as inert history (never active execution authority).
            if _is_grant_record(dest_kind, data):
                data["active"] = False
                data["executable"] = False
                data["imported_as_history"] = True
                grants_inert_count += 1

            # Carry uncertain external operations forward as held (never auto-resubmit).
            if data.get("uncertain") is True or data.get("status") == "uncertain":
                data["status"] = "held"
                data["uncertain"] = True
                data["auto_resubmit"] = False
                uncertain_held_count += 1

            # Preserve opaque cursors without numeric sorting, preserve independent project links.
            base_known = bool(raw_rec.get("base_known", raw_rec.get("parent_revision") is not None or raw_rec.get("is_root", True)))
            data["_legacy"] = {
                "legacy_id": rid,
                "legacy_project_id": pid,
                "legacy_kind": kind,
                "legacy_digest": legacy_digest,
                "legacy_state": legacy_state_orig,
                "legacy_priority": legacy_priority_orig,
                "normalized_priority": task_normalized_priority,
                "defaulted_fields": task_defaulted_fields,
                "legacy_parent_revision": raw_rec.get("parent_revision"),
                "base_known": base_known,
                "speculative_merge_prohibited": not base_known,
                "source_id": src_id,
                "rehearsal_id": rehearsal_id,
                "segment_id": segment_id,
            }

            existing = store.get(pid, dest_kind, rid)
            store.put(
                pid,
                dest_kind,
                rid,
                data,
                expected=existing["revision"] if existing else None,
                request_id=f"{request_id_base}:rec:{s_idx}:{r_idx}",
            )
            with store.transaction():
                store.db.execute(
                    """
                    INSERT INTO migration_imported_segments (
                        rehearsal_id, legacy_key, segment_id, legacy_digest,
                        dest_project_id, dest_kind, dest_record_id, imported_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (rehearsal_id, legacy_key, segment_id, legacy_digest, pid, dest_kind, rid, now),
                )
            imported_count += 1

    return {
        "rehearsal_id": rehearsal_id,
        "manifest_id": manifest_id,
        "segment_id": segment_id,
        "candidate_isolated": True,
        "effects_enabled": False,
        "controls_loaded": controls_loaded,
        "imported_count": imported_count,
        "skipped_idempotent_count": skipped_idempotent_count,
        "erased_filtered_count": erased_filtered_count,
        "held_count": len(holds),
        "holds": holds,
        "objects_verified": objects_verified,
        "grants_inert_count": grants_inert_count,
        "uncertain_held_count": uncertain_held_count,
    }


def _op_compare(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    _ensure_schema(store)
    _check_synthetic_guard(args)
    rehearsal_id = _require_nonempty_str(args.get("rehearsal_id"), "rehearsal_id")
    manifest_id = _require_nonempty_str(args.get("manifest_id"), "manifest_id")
    manifest = _load_manifest(store, manifest_id)
    if manifest["rehearsal_id"] != rehearsal_id:
        raise ValueError("manifest rehearsal_id mismatch")

    # Independent reader: inspect store.list() directly, not converter counters!
    candidate_records: dict[tuple[str, str, str], dict[str, Any]] = {}
    for rec in store.list():
        candidate_records[(rec["project_id"], rec["kind"], rec["id"])] = rec

    hold_rows = store.db.execute(
        "SELECT legacy_key, reason FROM migration_holds WHERE rehearsal_id = ?",
        (rehearsal_id,),
    ).fetchall()
    held_keys = {r["legacy_key"]: r["reason"] for r in hold_rows}

    erased_specs: set[tuple[str, str, str]] = set()
    for src in manifest["sources"]:
        for ctrl in src.get("controls") or []:
            if ctrl.get("control_type") == "erasure":
                erased_specs.add(_erasure_spec(ctrl.get("target") or {}))

    expected_transformations: list[dict[str, Any]] = []
    known_source_gaps: list[dict[str, Any]] = list(manifest.get("known_omissions") or [])
    unresolved_conflicts: list[dict[str, Any]] = []
    defects: list[dict[str, Any]] = []
    counts_by_scope: dict[str, dict[str, int]] = {}

    identity_verified = True
    digest_verified = True
    state_roundtrip_verified = True
    controls_verified = True

    for src in manifest["sources"]:
        scope = src["source_type"]
        sc = counts_by_scope.setdefault(scope, {"source": 0, "candidate": 0, "erased": 0, "held": 0})
        for raw_rec in src["records"]:
            sc["source"] += 1
            pid = raw_rec["project_id"]
            kind = raw_rec["kind"]
            rid = raw_rec["id"]
            dest_kind = "workspace_pending" if kind == "workspace" else kind
            key = (pid, dest_kind, rid)
            legacy_key = f"{pid}|{kind}|{rid}"
            expected_digest = raw_rec["legacy_digest"]

            if _matches_erasure(pid, kind, rid, erased_specs) or (isinstance(raw_rec.get("data"), dict) and raw_rec["data"].get("erased") is True):
                sc["erased"] += 1
                if key in candidate_records or (pid, kind, rid) in candidate_records:
                    controls_verified = False
                    defects.append({"legacy_key": legacy_key, "defect": "erased record leaked into candidate store"})
                continue

            if legacy_key in held_keys:
                sc["held"] += 1
                unresolved_conflicts.append({"legacy_key": legacy_key, "reason": held_keys[legacy_key]})
                continue

            cand = candidate_records.get(key)
            if cand is None:
                identity_verified = False
                defects.append({"legacy_key": legacy_key, "defect": "missing unique source record in candidate"})
                continue

            sc["candidate"] += 1
            cdata = cand.get("data") or {}
            legacy_meta = cdata.get("_legacy") if isinstance(cdata, dict) else None
            if not isinstance(legacy_meta, dict) or legacy_meta.get("legacy_id") != rid:
                identity_verified = False
                defects.append({"legacy_key": legacy_key, "defect": "legacy_id metadata missing or altered"})
            if not isinstance(legacy_meta, dict) or not hmac.compare_digest(
                str(legacy_meta.get("legacy_digest", "")), expected_digest
            ):
                digest_verified = False
                defects.append({"legacy_key": legacy_key, "defect": "legacy_digest mismatch"})

            # Check 5-state round-trip fidelity & portfolio constraints for tasks.
            raw_data = raw_rec.get("data") or {}
            # A copied legacy digest does not verify the actual text in the new record.
            if dest_kind in ("project", "task", "knowledge"):
                title = raw_data.get("title")
                if dest_kind == "project":
                    title = title or raw_data.get("label") or raw_data.get("name")
                elif dest_kind == "knowledge":
                    title = title or raw_data.get("name") or raw_data.get("summary")
                    body = (raw_data.get("body") or raw_data.get("rationale") or raw_data.get("observed")
                            or raw_data.get("summary") or raw_data.get("text"))
                    if cdata.get("body") != body:
                        digest_verified = False
                        defects.append({"legacy_key": legacy_key, "defect": "knowledge body changed"})
                if cdata.get("title") != title:
                    digest_verified = False
                    defects.append({"legacy_key": legacy_key, "defect": "title changed"})

            if dest_kind == "task":
                orig_state = str(raw_data.get("state", "open"))
                expected_canonical = (
                    orig_state if orig_state in LEGACY_TO_MAVEN_STATE
                    else MAVEN_TO_LEGACY_STATE.get(orig_state)
                )
                expected_display = LEGACY_TO_MAVEN_STATE.get(expected_canonical or "")
                mapped_state = str(cdata.get("state"))
                display_state = str(cdata.get("display_state"))
                reverse_leg = MAVEN_TO_LEGACY_STATE.get(display_state)
                if mapped_state != expected_canonical or display_state != expected_display or reverse_leg != expected_canonical:
                    state_roundtrip_verified = False
                    defects.append({
                        "legacy_key": legacy_key,
                        "defect": f"state round-trip failed: {orig_state} -> ({mapped_state}, {display_state}) -> {reverse_leg}",
                    })
                elif expected_display != orig_state:
                    expected_transformations.append({
                        "legacy_key": legacy_key,
                        "transformation": f"task display label '{orig_state}' -> '{expected_display}' (canonical state '{mapped_state}')",
                    })
                if type(cdata.get("priority")) is not int or not 1 <= cdata["priority"] <= 4:
                    defects.append({"legacy_key": legacy_key, "defect": f"task priority {cdata.get('priority')!r} violates portfolio 1..4 integer constraint"})
                else:
                    try:
                        exp_prio, exp_orig_prio = _normalize_priority(raw_data.get("priority"))
                    except ValueError:
                        defects.append({"legacy_key": legacy_key, "defect": f"unknown task priority {raw_data.get('priority')!r} was not held"})
                    else:
                        if cdata["priority"] != exp_prio:
                            defects.append({"legacy_key": legacy_key, "defect": f"task priority mismatch: expected {exp_prio}, got {cdata['priority']}"})
                        if exp_orig_prio is not None:
                            if cdata.get("legacy_priority") != exp_orig_prio or (
                                isinstance(legacy_meta, dict) and legacy_meta.get("legacy_priority") != exp_orig_prio
                            ):
                                defects.append({"legacy_key": legacy_key, "defect": f"original task priority {exp_orig_prio!r} was not preserved"})
                            expected_transformations.append({
                                "legacy_key": legacy_key,
                                "transformation": f"task priority {exp_orig_prio!r} -> {exp_prio}",
                            })

            if dest_kind == "project":
                if not isinstance(cdata.get("title"), str) or not cdata["title"].strip():
                    defects.append({"legacy_key": legacy_key, "defect": "project missing portfolio title"})
                if raw_data.get("project_mode") == "cloud_only":
                    if cdata.get("project_mode") == "knowledge_only":
                        expected_transformations.append({
                            "legacy_key": legacy_key,
                            "transformation": "cloud_only -> knowledge_only",
                        })
                    else:
                        defects.append({"legacy_key": legacy_key, "defect": "cloud_only project was not mapped to knowledge_only"})

            if dest_kind == "knowledge":
                if not isinstance(cdata.get("title"), str) or not cdata["title"].strip() or not isinstance(cdata.get("body"), str) or not cdata["body"].strip():
                    defects.append({"legacy_key": legacy_key, "defect": "knowledge record missing portfolio title/body"})

            if dest_kind == "workspace_pending":
                if cdata.get("active") is not False or cdata.get("status") != "pending_rebind":
                    controls_verified = False
                    defects.append({"legacy_key": legacy_key, "defect": "workspace was not kept pending local verification"})

            if _is_grant_record(dest_kind, raw_data):
                if cdata.get("active") is not False or cdata.get("executable") is not False:
                    controls_verified = False
                    defects.append({"legacy_key": legacy_key, "defect": "historical grant became active/executable"})

            if raw_data.get("uncertain") is True or raw_data.get("status") == "uncertain":
                if cdata.get("status") != "held" or cdata.get("auto_resubmit") is not False:
                    controls_verified = False
                    defects.append({"legacy_key": legacy_key, "defect": "uncertain operation not held safely"})

    # Recompute object digests from staged bytes on disk.
    object_digests_verified = True
    for src in manifest["sources"]:
        for obj in src.get("objects") or []:
            oid = obj["object_id"]
            expected_sha = obj["sha256"]
            row = store.db.execute(
                "SELECT staged_path, sha256, size FROM migration_objects WHERE rehearsal_id = ? AND object_id = ?",
                (rehearsal_id, oid),
            ).fetchone()
            if row is None:
                object_digests_verified = False
                defects.append({"object_id": oid, "defect": "missing staged object"})
                continue
            p = Path(row["staged_path"])
            if not p.exists():
                object_digests_verified = False
                defects.append({"object_id": oid, "defect": "staged object file missing on disk"})
                continue
            recomputed = _sha256_bytes(p.read_bytes())
            if not hmac.compare_digest(recomputed, expected_sha):
                object_digests_verified = False
                defects.append({"object_id": oid, "defect": "recomputed object digest mismatch"})

    passed = (
        len(defects) == 0
        and identity_verified
        and digest_verified
        and object_digests_verified
        and state_roundtrip_verified
        and controls_verified
    )

    cutover_ready = bool(
        passed
        and len(unresolved_conflicts) == 0
        and len(manifest.get("stop_conditions") or []) == 0
        and len(known_source_gaps) == 0
    )

    return {
        "rehearsal_id": rehearsal_id,
        "manifest_id": manifest_id,
        "passed": passed,
        "cutover_ready": cutover_ready,
        "counts_by_scope": counts_by_scope,
        "identity_verified": identity_verified,
        "digest_verified": digest_verified,
        "object_digests_verified": object_digests_verified,
        "state_roundtrip_verified": state_roundtrip_verified,
        "controls_verified": controls_verified,
        "expected_transformations": expected_transformations,
        "known_source_gaps": known_source_gaps,
        "unresolved_conflicts": unresolved_conflicts,
        "defects": defects,
    }


def _op_freeze_check(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    _ensure_schema(store)
    _check_synthetic_guard(args)
    rehearsal_id = _require_nonempty_str(args.get("rehearsal_id"), "rehearsal_id")
    writers = args.get("writers")
    if not isinstance(writers, list) or not writers:
        raise ValueError("writers must be a non-empty list of writer freeze descriptors")

    offline_launchers = args.get("offline_launchers") or []
    pending_handoffs = args.get("pending_handoffs") or []
    if not isinstance(offline_launchers, list) or not isinstance(pending_handoffs, list):
        raise ValueError("offline_launchers and pending_handoffs must be lists")

    blockers: list[str] = []
    held_uncertain_ops: list[dict[str, Any]] = []

    for w in writers:
        _require_dict(w, "writer")
        wid = _require_nonempty_str(w.get("writer_id"), "writer.writer_id")
        wtype = _require_nonempty_str(w.get("writer_type"), "writer.writer_type")
        if w.get("stopped") is not True:
            blockers.append(f"writer '{wid}' ({wtype}) is not stopped")
        if w.get("fenced") is not True:
            blockers.append(f"writer '{wid}' ({wtype}) is not fenced; a marker alone cannot block writes")
        if wtype in ("local_sqlite", "cli", "mcp", "workspace") and w.get("local_write_block") is not True:
            blockers.append(f"local writer '{wid}' ({wtype}) lacks local_write_block (cloud freeze alone cannot block SQLite edits)")
        if w.get("legacy_binary") is True and w.get("binary_fenced") is not True:
            blockers.append(f"legacy binary writer '{wid}' is not confirmed fenced against bypass")
        for op_item in w.get("in_flight_ops") or []:
            _require_dict(op_item, "in_flight_op")
            op_id = _require_nonempty_str(op_item.get("op_id"), "in_flight_op.op_id")
            st = str(op_item.get("status") or "")
            if st == "settled":
                continue
            elif st == "uncertain":
                held_uncertain_ops.append({"writer_id": wid, "op_id": op_id, "status": "held_uncertain"})
            else:
                blockers.append(f"writer '{wid}' has unsettled in-flight operation '{op_id}' (status={st!r})")

    for launcher in offline_launchers:
        if isinstance(launcher, dict) and launcher.get("fenced") is True:
            continue
        blockers.append(f"unaccounted or unfenced offline launcher: {launcher}")

    for handoff in pending_handoffs:
        if isinstance(handoff, dict) and handoff.get("status") in ("settled", "held_uncertain"):
            if handoff.get("status") == "held_uncertain":
                held_uncertain_ops.append(handoff)
            continue
        blockers.append(f"unsettled pending handoff: {handoff}")

    freeze_passed = len(blockers) == 0
    checked_at = _now_iso()
    token_material = {
        "rehearsal_id": rehearsal_id,
        "freeze_passed": freeze_passed,
        "writers": writers,
        "held_uncertain_ops": held_uncertain_ops,
        "checked_at": checked_at,
        "nonce": uuid4().hex,
    }
    freeze_token = _sha256_bytes(_canonical_bytes(token_material))

    with store.transaction():
        store.db.execute(
            """
            INSERT INTO migration_freeze_checks (
                freeze_token, rehearsal_id, freeze_passed, blockers_json,
                held_uncertain_json, writers_json, checked_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                freeze_token,
                rehearsal_id,
                1 if freeze_passed else 0,
                json.dumps(blockers),
                json.dumps(held_uncertain_ops),
                json.dumps(writers),
                checked_at,
            ),
        )

    if not freeze_passed and bool(args.get("strict", False)):
        raise ValueError("freeze check failed: " + "; ".join(blockers))

    return {
        "rehearsal_id": rehearsal_id,
        "freeze_passed": freeze_passed,
        "freeze_token": freeze_token,
        "blockers": blockers,
        "held_uncertain_ops": held_uncertain_ops,
        "checked_writers": len(writers),
        "checked_at": checked_at,
    }


def _require_passed_freeze(store: Any, rehearsal_id: str, freeze_token: str) -> Any:
    row = store.db.execute(
        "SELECT * FROM migration_freeze_checks WHERE freeze_token = ? AND rehearsal_id = ?",
        (freeze_token, rehearsal_id),
    ).fetchone()
    if row is None:
        raise ValueError(f"unknown freeze_token '{freeze_token}' for rehearsal '{rehearsal_id}'")
    if not bool(row["freeze_passed"]):
        blockers = json.loads(row["blockers_json"])
        raise ValueError("freeze_token did not pass freeze checks: " + "; ".join(blockers))
    return row


def _op_authority_record(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    _ensure_schema(store)
    _check_synthetic_guard(args)
    rehearsal_id = _require_nonempty_str(args.get("rehearsal_id"), "rehearsal_id")
    freeze_token = _require_nonempty_str(args.get("freeze_token"), "freeze_token")
    manifest_digest = _require_nonempty_str(args.get("manifest_digest"), "manifest_digest")
    target_authority = _require_nonempty_str(args.get("target_authority"), "target_authority")
    if target_authority not in ("maven", "legacy"):
        raise ValueError("target_authority must be 'maven' or 'legacy'")
    device_ids = args.get("device_ids")
    if not isinstance(device_ids, list) or not device_ids or not all(isinstance(d, str) and d for d in device_ids):
        raise ValueError("device_ids must be a non-empty list of device IDs")
    if args.get("owner_confirmed") is not True:
        raise ValueError("owner_confirmed must be True to record an authority transfer decision")

    _require_passed_freeze(store, rehearsal_id, freeze_token)

    status = str(args.get("status") or "committed")
    if status not in ("committed", "pending"):
        raise ValueError("authority decision status must be 'committed' or 'pending'")

    # Never treat unsupported/incomplete rehearsals with stop conditions or unresolved holds as cutover-ready.
    if target_authority == "maven" and status == "committed":
        man_rows = store.db.execute(
            "SELECT manifest_json FROM migration_manifests WHERE rehearsal_id = ?",
            (rehearsal_id,),
        ).fetchall()
        for mr in man_rows:
            mj = json.loads(mr["manifest_json"])
            if mj.get("stop_conditions"):
                raise ValueError(
                    "not cutover-ready: manifest has stop conditions: " + "; ".join(mj["stop_conditions"])
                )
        hold_count = store.db.execute(
            "SELECT COUNT(*) FROM migration_holds WHERE rehearsal_id = ?",
            (rehearsal_id,),
        ).fetchone()[0]
        if hold_count > 0:
            raise ValueError(
                f"not cutover-ready: {hold_count} unresolved migration hold(s) remain for rehearsal '{rehearsal_id}'"
            )

    decision_id = str(args.get("decision_id") or f"authdec-{uuid4().hex}")
    generation = str(args.get("generation") or f"miggen-{uuid4().hex[:12]}")
    created_at = _now_iso()

    with store.transaction():
        store.db.execute(
            """
            INSERT INTO migration_authority_decisions (
                decision_id, rehearsal_id, freeze_token, manifest_digest,
                device_ids_json, target_authority, generation, status, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                decision_id,
                rehearsal_id,
                freeze_token,
                manifest_digest,
                json.dumps(sorted(device_ids)),
                target_authority,
                generation,
                status,
                created_at,
            ),
        )

    return {
        "decision_id": decision_id,
        "rehearsal_id": rehearsal_id,
        "freeze_token": freeze_token,
        "manifest_digest": manifest_digest,
        "device_ids": sorted(device_ids),
        "target_authority": target_authority,
        "generation": generation,
        "status": status,
        "permitted_writer": target_authority if status == "committed" else "neither",
        "created_at": created_at,
    }


_LEGACY_KNOWLEDGE_REVERSE_STATUS: dict[str, dict[str, str]] = {
    "decision": {"proposed": "proposed", "accepted": "accepted", "superseded": "superseded"},
    "reference": {"accepted": "active", "historical": "retired"},
    "plan": {"proposed": "proposed", "accepted": "approved", "historical": "done", "superseded": "superseded"},
    "risk": {"accepted": "open", "historical": "closed"},
}
_KNOWLEDGE_WRAPPER_KEYS = frozenset({
    "title",
    "body",
    "status",
    "legacy_kind",
    "legacy_fields",
    "legacy_provenance",
    "legacy_history",
})


def _collect_erasure_state(
    store: Any,
    post_cutover_controls: list[dict[str, Any]] | None = None,
) -> tuple[set[tuple[str, str, str]], set[str], list[dict[str, str]], str]:
    """Collect explicit erasure specs, importer-retained erasure mappings, and native ``hm_denials``.

    Never infers arbitrary record IDs from opaque ``hm_denials`` tags; includes native denial
    ``(tag, target)`` entries directly alongside verified explicit mappings.
    """
    erased_specs: set[tuple[str, str, str]] = set()
    erased_ids_flat: set[str] = set()

    for rec in store.list(project_id="_recovery", kind="recovery.control"):
        d = rec.get("data") or {}
        if d.get("control_type") == "erasure":
            spec = _erasure_spec(d.get("target") or {})
            erased_specs.add(spec)
            if spec[2] != "*":
                erased_ids_flat.add(spec[2])

    for ctrl in post_cutover_controls or []:
        _require_dict(ctrl, "post_cutover_control")
        if ctrl.get("control_type") == "erasure":
            spec = _erasure_spec(ctrl.get("target") or {})
            erased_specs.add(spec)
            if spec[2] != "*":
                erased_ids_flat.add(spec[2])

    native_denials: list[dict[str, str]] = [
        {"tag": str(row["tag"]), "target": str(row["target"])}
        for row in store.db.execute("SELECT tag, target FROM hm_denials ORDER BY tag, target").fetchall()
    ]
    denied_tags = {d["tag"] for d in native_denials}

    has_importer_erasures = store.db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='portfolio_import_erasures'"
    ).fetchone()
    if has_importer_erasures is not None:
        rows = store.db.execute(
            "SELECT project_id, kind, record_id, tag FROM portfolio_import_erasures ORDER BY project_id, kind, record_id"
        ).fetchall()
        for row in rows:
            pid, kind, rid, tag = str(row["project_id"]), str(row["kind"]), str(row["record_id"]), str(row["tag"])
            if tag in denied_tags or not store.permitted(pid, kind, rid):
                erased_specs.add((pid, kind, rid))
                if rid != "*":
                    erased_ids_flat.add(rid)

    erasure_digest = _sha256_bytes(
        _canonical_bytes({
            "erased_specs": sorted([list(k) for k in erased_specs]),
            "native_denials": native_denials,
        })
    )
    return erased_specs, erased_ids_flat, native_denials, erasure_digest


def _erasure_matches_with_aliases(
    store: Any,
    pid: str,
    kind: str,
    rid: str,
    erased_specs: set[tuple[str, str, str]],
    *,
    legacy_kind: str | None = None,
    data: dict[str, Any] | None = None,
) -> bool:
    """Match erasure controls across both MAVEN kinds and legacy taxonomy kinds."""
    from . import legacy

    kinds_to_check: set[str] = {kind}
    if isinstance(legacy_kind, str) and legacy_kind:
        kinds_to_check.add(legacy_kind)
    if kind in legacy._LEGACY_KNOWLEDGE_KINDS:
        kinds_to_check.add("knowledge")
    for k in kinds_to_check:
        if _matches_erasure(pid, k, rid, erased_specs):
            return True
        if not store.permitted(pid, k, rid, data=data if k == kind else None):
            return True
    return False


def _downgrade_record_for_rollback(
    pid: str,
    kind: str,
    rid: str,
    data: dict[str, Any],
    legacy_meta: dict[str, Any],
) -> tuple[str, dict[str, Any], dict[str, Any], list[str]]:
    """Deterministically downgrade a MAVEN record back to its legacy kind/state/data taxonomy."""
    from . import legacy

    hm_extra: dict[str, Any] = {}
    local_holds: list[str] = []
    if not isinstance(data, dict):
        return kind, data, hm_extra, local_holds

    for k in list(data.keys()):
        if k.startswith("maven_"):
            hm_extra[k] = data.pop(k)

    # Restore legacy knowledge kinds (decision, reference, plan, preference, risk, outcome, etc.).
    if kind == "knowledge":
        lkind = data.get("legacy_kind")
        lfields = data.get("legacy_fields")
        if isinstance(lkind, str) and lkind in legacy._LEGACY_KNOWLEDGE_KINDS and isinstance(lfields, dict):
            orig_title, orig_body = legacy._synthesize_knowledge_title_and_body(lkind, lfields, rid)
            orig_status = legacy._knowledge_status(lkind, lfields)
            extra_user_keys = {k: v for k, v in data.items() if k not in _KNOWLEDGE_WRAPPER_KEYS}
            restored = json.loads(json.dumps(lfields))
            unmodified = (
                data.get("title") == orig_title
                and data.get("body") == orig_body
                and data.get("status") == orig_status
                and not extra_user_keys
            )
            if unmodified:
                return lkind, restored, hm_extra, local_holds

            if data.get("title") != orig_title:
                title_fld = next(
                    (f for f in ("title", "name", "key", "question", "summary", "purpose") if f in restored),
                    "title",
                )
                restored[title_fld] = data.get("title")
            if data.get("body") != orig_body:
                body_fld = next(
                    (
                        f
                        for f in (
                            "body",
                            "body_markdown",
                            "rationale",
                            "summary",
                            "observed",
                            "description",
                            "text",
                            "answer",
                            "notes",
                            "completion_check",
                            "when_to_use",
                        )
                        if f in restored
                    ),
                    "body",
                )
                restored[body_fld] = data.get("body")
            if data.get("status") != orig_status:
                new_status = str(data.get("status") or "")
                rev_map = _LEGACY_KNOWLEDGE_REVERSE_STATUS.get(lkind)
                if rev_map is not None:
                    if new_status in rev_map:
                        state_key = "status" if ("status" in restored and "state" not in restored) else "state"
                        restored[state_key] = rev_map[new_status]
                    else:
                        local_holds.append(
                            f"legacy {lkind} '{rid}' status '{new_status}' has no representable legacy state"
                        )
                elif "status" in restored:
                    restored["status"] = new_status
                elif "state" in restored:
                    restored["state"] = new_status
            for ek, ev in extra_user_keys.items():
                restored[ek] = ev
            return lkind, restored, hm_extra, local_holds
        return kind, data, hm_extra, local_holds

    # Reverse 5-state mapping and strip synthesized import wrappers for tasks.
    if kind == "task":
        data.pop("display_state", None)
        data.pop("legacy_provenance", None)
        data.pop("legacy_history", None)
        data.pop("legacy_priority", None)
        if "state" in data:
            cur_state = str(data["state"])
            if cur_state in MAVEN_TO_LEGACY_STATE:
                data["state"] = MAVEN_TO_LEGACY_STATE[cur_state]
            elif cur_state not in LEGACY_TO_MAVEN_STATE:
                local_holds.append(f"task '{rid}' has non-representable state '{cur_state}'")
        orig_prio = legacy_meta.get("legacy_priority")
        norm_prio = legacy_meta.get("normalized_priority")
        if orig_prio is not None and norm_prio is not None and data.get("priority") == norm_prio:
            data["priority"] = orig_prio
        defaulted = legacy_meta.get("defaulted_fields")
        if isinstance(defaulted, dict):
            for dk, dval in defaulted.items():
                if dk in data and data[dk] == dval:
                    data.pop(dk, None)
        return kind, data, hm_extra, local_holds

    # Reverse knowledge_only -> cloud_only only if originally cloud_only and still folderless.
    if kind == "project" and data.get("project_mode") == "knowledge_only" and data.get("folderless"):
        data["project_mode"] = "cloud_only"
    return kind, data, hm_extra, local_holds


def _verify_applied_rollback(
    store: Any,
    target_path: Path,
    legacy_delta: list[dict[str, Any]],
    collisions: list[dict[str, Any]],
    erased_specs: set[tuple[str, str, str]],
    *,
    native_denials: list[dict[str, str]] | None = None,
    erasure_digest: str | None = None,
) -> dict[str, Any]:
    """Independently read back an isolated legacy rollback copy and verify counts, full data, and erasures."""
    verify_obj = json.loads(target_path.read_text(encoding="utf-8"))
    verified_records = verify_obj.get("records") or {}
    colliding_keys = {c["legacy_key"] for c in collisions}

    expected_counts_by_kind: dict[str, int] = {}
    expected_counts_by_project: dict[str, int] = {}
    applied_counts_by_kind: dict[str, int] = {}
    applied_counts_by_project: dict[str, int] = {}
    defects: list[dict[str, Any]] = []
    verified_record_count = 0

    for entry in legacy_delta:
        flat_key = f"{entry['project_id']}|{entry['kind']}|{entry['id']}"
        if flat_key in colliding_keys:
            continue
        ekind = entry["kind"]
        epid = entry["project_id"]
        expected_counts_by_kind[ekind] = expected_counts_by_kind.get(ekind, 0) + 1
        expected_counts_by_project[epid] = expected_counts_by_project.get(epid, 0) + 1

        actual = verified_records.get(flat_key)
        if not isinstance(actual, dict):
            defects.append({"legacy_key": flat_key, "defect": "missing applied record in isolated legacy copy"})
            continue
        if actual.get("project_id") != epid or actual.get("kind") != ekind or actual.get("id") != entry["id"]:
            defects.append({"legacy_key": flat_key, "defect": "applied record identity/kind mismatch"})
            continue
        if actual.get("data") != entry["data"]:
            defects.append({"legacy_key": flat_key, "defect": "applied record full data mismatch"})
            continue
        recomputed_digest = _sha256_bytes(
            _canonical_bytes({
                "project_id": actual["project_id"],
                "kind": actual["kind"],
                "id": actual["id"],
                "data": actual["data"],
            })
        )
        if not hmac.compare_digest(recomputed_digest, str(entry.get("export_digest", ""))) or not hmac.compare_digest(
            recomputed_digest, str(actual.get("export_digest", ""))
        ):
            defects.append({"legacy_key": flat_key, "defect": "applied record export_digest mismatch"})
            continue

        applied_counts_by_kind[ekind] = applied_counts_by_kind.get(ekind, 0) + 1
        applied_counts_by_project[epid] = applied_counts_by_project.get(epid, 0) + 1
        verified_record_count += 1

    counts_by_kind: dict[str, int] = {}
    counts_by_project: dict[str, int] = {}
    for flat_key, rec in verified_records.items():
        parts = flat_key.split("|", 2)
        if len(parts) == 3:
            p_part, k_part, r_part = parts
            counts_by_kind[k_part] = counts_by_kind.get(k_part, 0) + 1
            counts_by_project[p_part] = counts_by_project.get(p_part, 0) + 1
            if _erasure_matches_with_aliases(store, p_part, k_part, r_part, erased_specs):
                defects.append({"legacy_key": flat_key, "defect": "erased record remained in isolated legacy copy"})

    if native_denials is not None and verify_obj.get("native_denials") != native_denials:
        defects.append({"legacy_key": "_controls", "defect": "native_denials mismatch in isolated legacy copy"})
    if erasure_digest is not None and verify_obj.get("erasure_digest") != erasure_digest:
        defects.append({"legacy_key": "_controls", "defect": "erasure_digest mismatch in isolated legacy copy"})

    passed = (
        len(defects) == 0
        and len(collisions) == 0
        and applied_counts_by_kind == expected_counts_by_kind
        and applied_counts_by_project == expected_counts_by_project
    )
    return {
        "independent_verification_passed": passed,
        "verified_record_count": verified_record_count,
        "counts_by_kind": dict(sorted(counts_by_kind.items())),
        "counts_by_project": dict(sorted(counts_by_project.items())),
        "expected_counts_by_kind": dict(sorted(expected_counts_by_kind.items())),
        "expected_counts_by_project": dict(sorted(expected_counts_by_project.items())),
        "verification_defects": defects,
    }


def _op_rollback_export(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    _ensure_schema(store)
    _check_synthetic_guard(args)
    rehearsal_id = _require_nonempty_str(args.get("rehearsal_id"), "rehearsal_id")
    freeze_token = _require_nonempty_str(args.get("freeze_token"), "freeze_token")
    supplement_path = Path(_require_nonempty_str(args.get("supplement_path"), "supplement_path")).resolve()
    supplement_key = _require_nonempty_str(args.get("supplement_key"), "supplement_key")

    if supplement_path == store.root.resolve() or store.root.resolve() in supplement_path.parents:
        raise ValueError("supplement_path must be outside store.root")

    _require_passed_freeze(store, rehearsal_id, freeze_token)

    # Collect all erasure controls (stored + post-cutover + importer mappings + native hm_denials).
    erased_specs, erased_ids_flat, native_denials, erasure_digest = _collect_erasure_state(
        store, post_cutover_controls=args.get("post_cutover_controls")
    )

    legacy_delta: list[dict[str, Any]] = []
    supplement_records: list[dict[str, Any]] = []
    redacted_credential_exclusions: list[dict[str, Any]] = []
    erased_excluded_count = 0
    restricted_excluded_count = 0
    credentials_excluded_count = 0
    grants_excluded_count = 0
    hold_reasons: list[str] = []

    for rec in sorted(store.list(), key=lambda r: (r["project_id"], r["kind"], r["id"])):
        pid = rec["project_id"]
        kind = rec["kind"]
        rid = rec["id"]
        if pid in ("_recovery", MIGRATION_PROJECT_ID):
            continue
        if _is_secret_record(kind):
            continue
        if _erasure_matches_with_aliases(
            store,
            pid,
            kind,
            rid,
            erased_specs,
            legacy_kind=(rec.get("data") or {}).get("legacy_kind") if isinstance(rec.get("data"), dict) else None,
            data=rec.get("data"),
        ):
            erased_excluded_count += 1
            continue

        raw_rec_data = rec["data"]
        if isinstance(raw_rec_data, dict) and raw_rec_data.get("requires_maven_state") is True:
            hold_reasons.append(f"record '{pid}/{kind}/{rid}' depends on MAVEN-only state; cannot safely reopen incomplete legacy system")

        if _is_export_restricted(store, pid, kind, rid, raw_rec_data):
            restricted_excluded_count += 1
            continue

        data = json.loads(json.dumps(raw_rec_data))
        if _is_grant_record(kind, data):
            grants_excluded_count += 1
            continue

        is_hm_only = _is_maven_only_record(pid, kind, data)
        cred_keys, has_cred_value = _scan_rollback_credentials(data)
        if cred_keys or has_cred_value:
            credentials_excluded_count += 1
            redacted_credential_exclusions.append({
                "project_id": pid,
                "kind": kind,
                "id": rid,
                "revision": rec["revision"],
                "record_digest": _sha256_bytes(_canonical_bytes(data)),
                "maven_only": is_hm_only,
                "flagged_key_count": len(cred_keys),
                "has_credential_pattern": has_cred_value,
                "redacted": True,
            })
            if not is_hm_only:
                hold_reasons.append(
                    f"record '{pid}/{kind}/{rid}' withheld from legacy_delta due to credential/secret material (redacted)"
                )
            continue

        # Separate eligible MAVEN-only records into encrypted lossless supplement.
        if is_hm_only:
            supplement_records.append({
                "project_id": pid,
                "kind": kind,
                "id": rid,
                "revision": rec["revision"],
                "data": data,
            })
            continue

        # Deterministic downgrade for representable records.
        legacy_meta = data.pop("_legacy", {}) if isinstance(data, dict) else {}
        export_kind, data, hm_extra, local_holds = _downgrade_record_for_rollback(pid, kind, rid, data, legacy_meta)
        hold_reasons.extend(local_holds)

        if hm_extra:
            supplement_records.append({
                "project_id": pid,
                "kind": f"{export_kind}.maven_fields",
                "id": rid,
                "revision": rec["revision"],
                "data": hm_extra,
            })

        legacy_id = str(legacy_meta.get("legacy_id") or rid)
        legacy_entry = {
            "project_id": pid,
            "kind": export_kind,
            "id": legacy_id,
            "legacy_digest": legacy_meta.get("legacy_digest"),
            "export_digest": _sha256_bytes(_canonical_bytes({"project_id": pid, "kind": export_kind, "id": legacy_id, "data": data})),
            "maven_revision": rec["revision"],
            "data": data,
        }
        legacy_delta.append(legacy_entry)

    # Preserve submitted/uncertain external actions without allowing resend.
    held_external_actions: list[dict[str, Any]] = []
    for act in args.get("external_actions") or []:
        _require_dict(act, "external_action")
        _check_no_secrets(act, context="external_action")
        op_id = _require_nonempty_str(act.get("op_id"), "external_action.op_id")
        held_external_actions.append({
            "op_id": op_id,
            "provider_item_id": act.get("provider_item_id"),
            "status": str(act.get("status") or "held_uncertain"),
            "resend_allowed": False,
            "verify_provider_before_action": True,
        })

    # Write AES-256-GCM encrypted lossless supplement.
    rollback_id = f"rb-{uuid4().hex}"
    supplement_id = f"supp-{uuid4().hex}"
    created_at = _now_iso()
    supplement_payload = {
        "format_version": FORMAT_VERSION,
        "supplement_id": supplement_id,
        "rollback_id": rollback_id,
        "rehearsal_id": rehearsal_id,
        "created_at": created_at,
        "erasure_digest": erasure_digest,
        "erased_excluded_count": erased_excluded_count,
        "restricted_excluded_count": restricted_excluded_count,
        "credentials_excluded_count": credentials_excluded_count,
        "redacted_credential_exclusions": redacted_credential_exclusions,
        "native_denials": native_denials,
        "records": supplement_records,
        "held_external_actions": held_external_actions,
    }
    supp_bytes = _canonical_bytes(supplement_payload)
    supp_sha256 = _sha256_bytes(supp_bytes)
    header = {
        "format_version": FORMAT_VERSION,
        "supplement_id": supplement_id,
        "rollback_id": rollback_id,
        "rehearsal_id": rehearsal_id,
        "created_at": created_at,
        "erasure_digest": erasure_digest,
        "record_count": len(supplement_records),
        "payload_sha256": supp_sha256,
        "key_embedded": False,
    }
    aad = b"maven-migration-supplement-v1:" + _canonical_bytes(header)
    envelope = _encrypt_supplement(supp_bytes, supplement_key, aad)
    package = {"header": header, "envelope": envelope}
    _atomic_write_json(supplement_path, package)

    safe_to_reopen_legacy = len(hold_reasons) == 0

    with store.transaction():
        store.db.execute(
            """
            INSERT INTO migration_rollbacks (
                rollback_id, rehearsal_id, freeze_token, legacy_delta_json,
                supplement_path, supplement_id, supplement_sha256,
                held_actions_json, safe_to_reopen_legacy, hold_reasons_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                rollback_id,
                rehearsal_id,
                freeze_token,
                json.dumps(legacy_delta, sort_keys=True),
                str(supplement_path),
                supplement_id,
                supp_sha256,
                json.dumps(held_external_actions, sort_keys=True),
                1 if safe_to_reopen_legacy else 0,
                json.dumps(hold_reasons),
                created_at,
            ),
        )

    return {
        "rollback_id": rollback_id,
        "rehearsal_id": rehearsal_id,
        "legacy_delta": legacy_delta,
        "legacy_record_count": len(legacy_delta),
        "erased_record_ids": sorted(erased_ids_flat),
        "erased_excluded_count": erased_excluded_count,
        "restricted_excluded_count": restricted_excluded_count,
        "credentials_excluded_count": credentials_excluded_count,
        "redacted_credential_exclusions": redacted_credential_exclusions,
        "native_denials": native_denials,
        "native_denial_count": len(native_denials),
        "erasure_digest": erasure_digest,
        "grants_excluded_count": grants_excluded_count,
        "supplement_path": str(supplement_path),
        "supplement_id": supplement_id,
        "supplement_sha256": supp_sha256,
        "supplement_record_count": len(supplement_records),
        "held_external_actions": held_external_actions,
        "safe_to_reopen_legacy": safe_to_reopen_legacy,
        "hold_reasons": hold_reasons,
        "key_embedded": False,
        "created_at": created_at,
    }


def _op_rollback_verify_supplement(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    _ensure_schema(store)
    _check_synthetic_guard(args)
    supplement_path = Path(_require_nonempty_str(args.get("supplement_path"), "supplement_path")).resolve()
    supplement_key = _require_nonempty_str(args.get("supplement_key"), "supplement_key")
    expected_erased_ids = set(args.get("expected_erased_ids") or [])

    if not supplement_path.exists():
        raise ValueError(f"encrypted supplement not found: {supplement_path}")
    try:
        package = json.loads(supplement_path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise ValueError(f"corrupt supplement JSON: {exc}") from exc
    if not isinstance(package, dict) or not isinstance(package.get("header"), dict) or not isinstance(package.get("envelope"), dict):
        raise ValueError("corrupt supplement package structure")

    header = package["header"]
    _check_no_secrets(header, context="supplement header")
    aad = b"maven-migration-supplement-v1:" + _canonical_bytes(header)
    plaintext = _decrypt_supplement(package["envelope"], supplement_key, aad)
    computed_sha = _sha256_bytes(plaintext)
    if not hmac.compare_digest(computed_sha, str(header.get("payload_sha256", ""))):
        raise ValueError("supplement integrity check failed: payload_sha256 mismatch")

    payload = json.loads(plaintext.decode("utf-8"))
    records = payload.get("records") or []
    leaked = [r["id"] for r in records if r.get("id") in expected_erased_ids]
    if leaked:
        raise ValueError(f"erased record(s) leaked into encrypted supplement: {leaked}")

    return {
        "verified": True,
        "supplement_id": header["supplement_id"],
        "rollback_id": header["rollback_id"],
        "rehearsal_id": header["rehearsal_id"],
        "record_count": len(records),
        "records": records,
        "held_external_actions": payload.get("held_external_actions") or [],
        "payload_sha256": computed_sha,
        "erasure_digest": header["erasure_digest"],
    }


def _op_rollback_apply(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    _ensure_schema(store)
    _check_synthetic_guard(args)
    rollback_id = _require_nonempty_str(args.get("rollback_id"), "rollback_id")
    legacy_target_path = Path(_require_nonempty_str(args.get("legacy_target_path"), "legacy_target_path")).resolve()
    if args.get("owner_confirmed") is not True:
        raise ValueError("owner_confirmed must be True to apply rollback to isolated legacy copy")
    if legacy_target_path == store.root.resolve() or store.root.resolve() in legacy_target_path.parents:
        raise ValueError("legacy_target_path must be an isolated copy outside store.root")

    row = store.db.execute(
        "SELECT * FROM migration_rollbacks WHERE rollback_id = ?",
        (rollback_id,),
    ).fetchone()
    if row is None:
        raise ValueError(f"unknown rollback_id: {rollback_id}")

    hold_reasons = json.loads(row["hold_reasons_json"])
    if not bool(row["safe_to_reopen_legacy"]) and not bool(args.get("allow_incomplete_legacy", False)):
        raise ValueError(
            "rollback blocked: safe operation depends on MAVEN-only state: " + "; ".join(hold_reasons)
        )

    legacy_delta = json.loads(row["legacy_delta_json"])
    held_actions = json.loads(row["held_actions_json"])
    erased_specs, _, native_denials, erasure_digest = _collect_erasure_state(
        store, post_cutover_controls=args.get("post_cutover_controls")
    )

    if legacy_target_path.exists():
        legacy_copy = json.loads(legacy_target_path.read_text(encoding="utf-8"))
        if not isinstance(legacy_copy, dict):
            raise ValueError("isolated legacy target file must contain a JSON object")
    else:
        legacy_copy = {"records": {}, "held_external_actions": [], "erased_keys": []}

    existing_records: dict[str, Any] = legacy_copy.setdefault("records", {})
    collisions: list[dict[str, Any]] = []
    applied_count = 0
    erased_removed_count = 0

    # Remove erased records from isolated legacy copy across all erasure scopes and legacy/MAVEN kind aliases.
    for flat_key in list(existing_records.keys()):
        parts = flat_key.split("|", 2)
        if len(parts) == 3 and _erasure_matches_with_aliases(store, parts[0], parts[1], parts[2], erased_specs):
            del existing_records[flat_key]
            erased_removed_count += 1
    legacy_copy["erased_keys"] = sorted(f"{k[0]}|{k[1]}|{k[2]}" for k in erased_specs)
    legacy_copy["native_denials"] = native_denials
    legacy_copy["erasure_digest"] = erasure_digest

    for entry in legacy_delta:
        flat_key = f"{entry['project_id']}|{entry['kind']}|{entry['id']}"
        cur = existing_records.get(flat_key)
        if cur is not None:
            cur_digest = cur.get("legacy_digest") or cur.get("export_digest")
            # Detect unexpected concurrent modification in legacy target vs original legacy_digest.
            if entry.get("legacy_digest") and cur_digest and cur_digest != entry["legacy_digest"] and cur_digest != entry["export_digest"]:
                collisions.append({
                    "legacy_key": flat_key,
                    "legacy_target_digest": cur_digest,
                    "expected_base_digest": entry["legacy_digest"],
                    "reason": "legacy copy diverged since rehearsal export; held for reconciliation",
                })
                continue
        existing_records[flat_key] = {
            "project_id": entry["project_id"],
            "kind": entry["kind"],
            "id": entry["id"],
            "export_digest": entry["export_digest"],
            "data": entry["data"],
        }
        applied_count += 1

    # Record held external actions with resend_allowed=False.
    legacy_copy["held_external_actions"] = held_actions
    legacy_copy["last_rollback_id"] = rollback_id
    legacy_copy["applied_at"] = _now_iso()
    legacy_copy["candidate_preserved"] = True
    _atomic_write_json(legacy_target_path, legacy_copy)

    # Independent verification read-back of written isolated legacy copy (counts + full data + erasures).
    verification = _verify_applied_rollback(
        store,
        legacy_target_path,
        legacy_delta,
        collisions,
        erased_specs,
        native_denials=native_denials,
        erasure_digest=erasure_digest,
    )

    return {
        "rollback_id": rollback_id,
        "legacy_target_path": str(legacy_target_path),
        "applied_count": applied_count,
        "erased_removed_count": erased_removed_count,
        "native_denial_count": len(native_denials),
        "erasure_digest": erasure_digest,
        "collisions_count": len(collisions),
        "collisions": collisions,
        "held_external_actions_count": len(held_actions),
        "external_actions_resent": 0,
        "candidate_store_preserved": True,
        **verification,
    }


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(round((pct / 100.0) * (len(ordered) - 1)))))
    return round(ordered[idx], 3)


def _op_benchmark_measure(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    _ensure_schema(store)
    _check_synthetic_guard(args)
    samples = int(args.get("samples", 25))
    if samples <= 0 or samples > 5000:
        raise ValueError("samples must be between 1 and 5000")
    project_id = str(args.get("project_id") or f"bench-{uuid4().hex[:8]}")

    write_latencies: list[float] = []
    lookup_latencies: list[float] = []
    errors = 0

    for i in range(samples):
        rid = f"bench-task-{i}"
        t0 = time.perf_counter()
        try:
            store.put(
                project_id,
                "task",
                rid,
                {"title": f"Synthetic Task {i}", "state": "open", "display_state": "Not started", "priority": 2, "owner": "owner"},
                expected=None,
                request_id=f"bench-w-{project_id}-{i}",
            )
        except Exception:
            errors += 1
        write_latencies.append((time.perf_counter() - t0) * 1000.0)

        t1 = time.perf_counter()
        rec = store.get(project_id, "task", rid)
        if rec is None:
            errors += 1
        lookup_latencies.append((time.perf_counter() - t1) * 1000.0)

    write_p95 = _percentile(write_latencies, 95)
    lookup_p95 = _percentile(lookup_latencies, 95)
    return {
        "project_id": project_id,
        "samples": samples,
        "errors": errors,
        "local_only": True,
        "provider_wait_ms": 0.0,
        "task_write_ms": {
            "p50": _percentile(write_latencies, 50),
            "p95": write_p95,
            "max": round(max(write_latencies), 3),
            "provisional_threshold_p95_ms": 250.0,
            "within_provisional_threshold": write_p95 < 250.0,
        },
        "lookup_ms": {
            "p50": _percentile(lookup_latencies, 50),
            "p95": lookup_p95,
            "max": round(max(lookup_latencies), 3),
            "provisional_threshold_p95_ms": 50.0,
            "within_provisional_threshold": lookup_p95 < 50.0,
        },
    }


_HANDLERS = {
    "migration.manifest.create": _op_manifest_create,
    "migration.import.run": _op_import_run,
    "migration.compare": _op_compare,
    "migration.freeze.check": _op_freeze_check,
    "migration.authority.record": _op_authority_record,
    "migration.rollback.export": _op_rollback_export,
    "migration.rollback.verify_supplement": _op_rollback_verify_supplement,
    "migration.rollback.apply": _op_rollback_apply,
    "migration.benchmark.measure": _op_benchmark_measure,
}


def handle(store: Any, op: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
    """Dispatch a ``migration.*`` operation against ``store`` and return a JSON-safe dict."""
    if not isinstance(op, str) or not op.startswith("migration."):
        raise ValueError(f"unsupported migration operation: {op!r}")
    fn = _HANDLERS.get(op)
    if fn is None:
        raise ValueError(f"unknown migration operation: {op}")
    if args is None:
        payload: dict[str, Any] = {}
    elif isinstance(args, dict):
        payload = dict(args)
    else:
        raise ValueError("args must be a dict or None")
    return fn(store, payload)
