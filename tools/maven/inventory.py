"""Asset metadata inventory, project/global views, health checks, and selective
file synchronization with resumable chunked transfers, divergence preservation,
single-writer enforcement, and echo/loop suppression.

Public module exporting ``handle(store, op, args) -> dict`` for ``inventory.*`` ops.
Replicates via ``store.put`` only; uses ``store.db`` (``inventory_*`` tables) for
strictly local transfer staging and loop-guard state. Never copies live keys,
deletes files via inventory removal, or grants execution authority.
"""
from __future__ import annotations

import base64
from datetime import datetime, timezone
import fnmatch
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import shutil
from typing import Any
from uuid import uuid4

from .portfolio import workspace_bindings

_LOCATION_TYPES = frozenset({
    "local_dir",
    "network_dir",
    "git_repo",
    "google_drive",
    "onedrive",
    "sharepoint",
    "s3",
    "maven_managed",
    "vault",
    "external_system",
})
_ASSET_TYPES = frozenset({
    "document",
    "spreadsheet",
    "presentation",
    "repository",
    "dataset",
    "artifact",
    "communication_ref",
    "other",
})
_CLASSIFICATIONS = frozenset({
    "working_material",
    "draft",
    "review_candidate",
    "final",
    "published",
    "superseded",
    "temporary",
})
_PROTECTION_STATUSES = frozenset({
    "independent_backup",
    "provider_versioned",
    "git_remote",
    "synchronized_only",
    "local_only",
    "unprotected",
    "unknown",
})
_DEFAULT_EXCLUDES = (
    ".git",
    ".git/*",
    "__pycache__",
    "__pycache__/*",
    "node_modules",
    "node_modules/*",
    ".venv",
    ".venv/*",
    ".DS_Store",
    "*.tmp",
    "*.part",
)
_FORBIDDEN_SECRET_KEYS = frozenset({
    "password",
    "passwd",
    "secret",
    "private_key",
    "api_key",
    "access_token",
    "refresh_token",
    "session_cookie",
    "oauth_token",
    "aws_secret_access_key",
    "service_account_token",
    "recovery_key",
})
_PEM_RE = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _canonical_bytes(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> tuple[str, int]:
    h = hashlib.sha256()
    total = 0
    with path.open("rb") as fh:
        while True:
            buf = fh.read(65536)
            if not buf:
                break
            h.update(buf)
            total += len(buf)
    return h.hexdigest(), total


def _require_nonempty_str(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string")
    return value


def _require_dict(value: Any, name: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"{name} must be a dict")
    return value


def _check_no_secrets(value: Any, *, context: str = "inventory") -> None:
    if isinstance(value, dict):
        for k, v in value.items():
            if str(k).lower() in _FORBIDDEN_SECRET_KEYS:
                raise ValueError(f"credential/secret field '{k}' is prohibited in {context}")
            _check_no_secrets(v, context=context)
    elif isinstance(value, list):
        for item in value:
            _check_no_secrets(item, context=context)
    elif isinstance(value, str):
        if _PEM_RE.search(value):
            raise ValueError(f"private key material is prohibited in {context}")


def _ensure_schema(store: Any) -> None:
    with store.transaction():
        db = store.db
        db.execute(
            """
            CREATE TABLE IF NOT EXISTS inventory_transfers (
                transfer_id TEXT PRIMARY KEY,
                rule_id TEXT,
                project_id TEXT NOT NULL,
                asset_id TEXT NOT NULL,
                source_location_id TEXT NOT NULL,
                dest_location_id TEXT NOT NULL,
                source_path TEXT NOT NULL,
                dest_path TEXT NOT NULL,
                staging_path TEXT NOT NULL,
                expected_sha256 TEXT NOT NULL,
                expected_size INTEGER NOT NULL,
                base_digest TEXT,
                dest_initial_digest TEXT,
                origin_chain_json TEXT NOT NULL,
                target_device_id TEXT NOT NULL,
                source_device_id TEXT,
                destination_scope TEXT,
                start_projection_epoch INTEGER NOT NULL DEFAULT 0,
                source_asset_revision TEXT,
                source_location_revision TEXT,
                dest_location_revision TEXT,
                rule_revision TEXT,
                bytes_received INTEGER NOT NULL DEFAULT 0,
                next_offset INTEGER NOT NULL DEFAULT 0,
                chunk_size INTEGER NOT NULL,
                state TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        cols = {row["name"] for row in db.execute("PRAGMA table_info(inventory_transfers)").fetchall()}
        for col, col_def in (
            ("source_device_id", "TEXT"),
            ("destination_scope", "TEXT"),
            ("start_projection_epoch", "INTEGER NOT NULL DEFAULT 0"),
            ("source_asset_revision", "TEXT"),
            ("source_location_revision", "TEXT"),
            ("dest_location_revision", "TEXT"),
            ("rule_revision", "TEXT"),
        ):
            if col not in cols:
                db.execute(f"ALTER TABLE inventory_transfers ADD COLUMN {col} {col_def}")
        db.execute(
            """
            CREATE TABLE IF NOT EXISTS inventory_sync_guard (
                guard_key TEXT PRIMARY KEY,
                asset_id TEXT NOT NULL,
                location_id TEXT NOT NULL,
                normalized_path TEXT NOT NULL,
                last_verified_digest TEXT NOT NULL,
                last_transfer_id TEXT NOT NULL,
                last_source_location_id TEXT NOT NULL,
                origin_chain_json TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        db.execute(
            """
            CREATE TABLE IF NOT EXISTS inventory_sync_writers (
                normalized_dest_path TEXT PRIMARY KEY,
                rule_id TEXT NOT NULL,
                writer_id TEXT NOT NULL,
                project_id TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )


def _guard_key(asset_id: str, location_id: str) -> str:
    return f"{asset_id}::{location_id}"


def _norm_path(path_str: str) -> str:
    return str(Path(path_str).resolve())


def _is_path_overlap(a: str, b: str) -> bool:
    try:
        pa = Path(a).resolve()
        pb = Path(b).resolve()
    except Exception:
        return a == b
    return pa == pb or pa in pb.parents or pb in pa.parents


def _matches_any(rel_path: str, patterns: list[str]) -> bool:
    parts = Path(rel_path).parts
    for pat in patterns:
        if fnmatch.fnmatch(rel_path, pat):
            return True
        if any(fnmatch.fnmatch(p, pat) for p in parts):
            return True
    return False


def _infer_protection_status(locations: list[dict[str, Any]], explicit: str | None) -> tuple[str, bool]:
    if explicit is not None:
        if explicit not in _PROTECTION_STATUSES:
            raise ValueError(f"unsupported protection_status: {explicit}")
        return explicit, explicit == "independent_backup"

    roles = {str(loc.get("role") or "") for loc in locations}
    if "backup" in roles or "archive" in roles:
        return "independent_backup", True
    if any(loc.get("is_git") for loc in locations):
        return "git_remote", False
    if any(loc.get("provider_managed_sync") for loc in locations):
        return "provider_versioned", False
    machines = {str(loc.get("machine_id") or "") for loc in locations if loc.get("machine_id")}
    if len(locations) > 1 or len(machines) > 1:
        # FA-15: Synchronization is NOT independent backup!
        return "synchronized_only", False
    if len(locations) == 1:
        return "local_only", False
    return "unknown", False


def _staging_root(store: Any) -> Path:
    return (store.root / "inventory_staging").resolve()


def _validate_staging_path(store: Any, raw_path: str) -> Path:
    """Validate that a staging path is a non-symlink .part file strictly inside store.root/inventory_staging."""
    if not isinstance(raw_path, str) or not raw_path.strip() or "\x00" in raw_path:
        raise ValueError("refusing invalid staging path")
    p = Path(raw_path)
    if ".." in p.parts or p.is_symlink():
        raise ValueError("refusing unsafe symlink or traversal staging path")
    root = _staging_root(store)
    resolved_parent = p.parent.resolve()
    if resolved_parent != root or not p.name.endswith(".part") or "/" in p.name or "\\" in p.name:
        raise ValueError(f"refusing unsafe staging path outside inventory_staging: {raw_path!r}")
    return resolved_parent / p.name


def _safe_unlink_staging(store: Any, raw_path: str) -> None:
    """Unlink a staging file ONLY after proving it resides strictly inside store.root/inventory_staging."""
    safe = _validate_staging_path(store, raw_path)
    if safe.is_symlink():
        raise ValueError("refusing to unlink symlink in inventory_staging")
    safe.unlink(missing_ok=True)


def _require_not_recovery_held(store: Any) -> None:
    from . import recovery
    if recovery.held(store):
        raise ValueError(
            "inventory transfer blocked: store is under active recovery hold until approved recovery.authority.release"
        )


def _store_projection_epoch(store: Any) -> int:
    fn = getattr(store, "projection_epoch", None)
    return int(fn()) if callable(fn) else 0


def _store_is_revoked(store: Any, device_id: str) -> bool:
    fn = getattr(store, "revoked", None)
    if callable(fn) and fn(device_id):
        return True
    row = store.db.execute(
        "SELECT revoked FROM hm_identities WHERE device_id = ?",
        (device_id,),
    ).fetchone() if store.db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='hm_identities'"
    ).fetchone() else None
    return bool(row and row["revoked"])


def _store_is_permitted(
    store: Any,
    project_id: str,
    kind: str,
    record_id: str,
    *,
    peer_id: str | None = None,
    destination: str | None = None,
    data: dict[str, Any] | None = None,
) -> bool:
    fn = getattr(store, "permitted", None)
    if not callable(fn):
        return True
    return bool(fn(project_id, kind, record_id, peer_id=peer_id, destination=destination, data=data))


def _check_asset_authorization(
    store: Any,
    project_id: str,
    asset_id: str,
    target_device_id: str,
    *,
    source_device_id: str | None = None,
    destination_scope: str | None = None,
) -> dict[str, Any] | None:
    # 1) Check device revocations via Store.revoked / hm_identities.
    for dev in filter(None, (store.device_id, target_device_id, source_device_id)):
        if _store_is_revoked(store, str(dev)):
            raise ValueError(f"device '{dev}' is revoked; transfer denied")

    # 2) Check real Store monotone controls (withdrawal, erasure, scope/destination restrictions).
    asset = store.get(project_id, "inventory.asset", asset_id)
    asset_data = asset["data"] if (asset and isinstance(asset.get("data"), dict)) else None
    if not _store_is_permitted(store, project_id, "inventory.asset", asset_id, data=asset_data):
        raise ValueError(f"asset '{asset_id}' in project '{project_id}' is withdrawn or erased by store policy")
    if not _store_is_permitted(
        store,
        project_id,
        "inventory.asset",
        asset_id,
        peer_id=target_device_id,
        destination=destination_scope,
        data=asset_data,
    ):
        raise ValueError(
            f"target device '{target_device_id}' or destination '{destination_scope}' is denied for asset '{asset_id}'"
        )
    if not _store_is_permitted(store, project_id, "project", project_id, peer_id=target_device_id, destination=destination_scope):
        raise ValueError(f"project '{project_id}' scope withdrawn or denied for target '{target_device_id}'")

    # 3) Check inventory-level project and asset policies.
    proj_pol = store.get(project_id, "inventory.policy", f"project:{project_id}")
    if proj_pol and isinstance(proj_pol.get("data"), dict):
        pd = proj_pol["data"]
        if pd.get("excluded") is True:
            raise ValueError(f"project '{project_id}' is excluded from inventory sync")
        allowed = pd.get("allowed_devices")
        if isinstance(allowed, list) and target_device_id not in allowed:
            raise ValueError(f"device '{target_device_id}' is not authorized by project policy for '{project_id}'")

    if asset_data is not None:
        if asset_data.get("status") == "removed":
            raise ValueError(f"asset '{asset_id}' has been removed from inventory")
        pol = asset_data.get("policy") or {}
        if isinstance(pol, dict):
            if pol.get("excluded") is True:
                raise ValueError(f"asset '{asset_id}' is excluded from sync by policy")
            allowed = pol.get("allowed_devices")
            if isinstance(allowed, list) and target_device_id not in allowed:
                raise ValueError(f"device '{target_device_id}' is not authorized for asset '{asset_id}'")
    return asset


def _abort_staged_transfer(store: Any, transfer_id: str, raw_staging_path: str, state: str) -> None:
    """Safely discard a validated staging file and mark transfer aborted. Never deletes arbitrary paths."""
    _safe_unlink_staging(store, raw_staging_path)
    with store.transaction():
        store.db.execute(
            "UPDATE inventory_transfers SET state = ?, updated_at = ? WHERE transfer_id = ?",
            (state, _now_iso(), transfer_id),
        )


def _recheck_staged_transfer(store: Any, row: Any, *, for_commit: bool = False) -> Path:
    """Recheck recovery hold, safe staging path, withdrawal/revocation/scope, source metadata revision, and destination.

    Staged bytes never confer authority; on any denial or staleness, safely removes the validated
    staging file and refuses to promote stale or unauthorized bytes.
    """
    _require_not_recovery_held(store)
    transfer_id = row["transfer_id"]
    staging_path = _validate_staging_path(store, row["staging_path"])

    project_id = row["project_id"]
    asset_id = row["asset_id"]
    target_device_id = row["target_device_id"]
    source_device_id = row["source_device_id"]
    destination_scope = row["destination_scope"]

    # Recheck device revocation, real Store withdrawal/scope, and inventory policies.
    try:
        cur_asset = _check_asset_authorization(
            store,
            project_id,
            asset_id,
            target_device_id,
            source_device_id=source_device_id,
            destination_scope=destination_scope,
        )
    except ValueError:
        _abort_staged_transfer(store, transfer_id, row["staging_path"], "revoked_aborted")
        raise

    # Check source asset metadata revision freshness (never promote stale bytes after asset metadata changed or vanished).
    start_asset_rev = row["source_asset_revision"]
    if start_asset_rev is not None:
        if cur_asset is None:
            _abort_staged_transfer(store, transfer_id, row["staging_path"], "withdrawn_aborted")
            raise ValueError(f"source asset '{asset_id}' no longer exists or was withdrawn; refusing to promote staged bytes")
        if cur_asset["revision"] != start_asset_rev:
            _abort_staged_transfer(store, transfer_id, row["staging_path"], "stale_aborted")
            raise ValueError(
                f"stale staged transfer '{transfer_id}': source asset metadata revision changed "
                f"({start_asset_rev} -> {cur_asset['revision']}); refusing to promote stale bytes"
            )

    # Check registered source/destination locations and sync rule revisions.
    start_src_loc_rev = row["source_location_revision"]
    if start_src_loc_rev is not None:
        cur_src_loc = store.get(project_id, "inventory.location", row["source_location_id"])
        if (
            cur_src_loc is None
            or cur_src_loc["data"].get("status") != "active"
            or cur_src_loc["revision"] != start_src_loc_rev
        ):
            _abort_staged_transfer(store, transfer_id, row["staging_path"], "stale_aborted")
            raise ValueError("source location metadata changed or removed; refusing to promote staged bytes")

    cur_dst_loc = None
    start_dst_loc_rev = row["dest_location_revision"]
    if start_dst_loc_rev is not None:
        cur_dst_loc = store.get(project_id, "inventory.location", row["dest_location_id"])
        if (
            cur_dst_loc is None
            or cur_dst_loc["data"].get("status") != "active"
            or cur_dst_loc["revision"] != start_dst_loc_rev
        ):
            _abort_staged_transfer(store, transfer_id, row["staging_path"], "stale_aborted")
            raise ValueError("destination location metadata changed or removed; refusing to promote staged bytes")

    start_rule_rev = row["rule_revision"]
    if row["rule_id"] is not None and start_rule_rev is not None:
        cur_rule = store.get(project_id, "inventory.sync_rule", row["rule_id"])
        if (
            cur_rule is None
            or cur_rule["revision"] != start_rule_rev
            or _norm_path(cur_rule["data"]["dest_path"]) != _norm_path(row["dest_path"])
            or cur_rule["data"].get("target_device_id") != target_device_id
        ):
            _abort_staged_transfer(store, transfer_id, row["staging_path"], "stale_aborted")
            raise ValueError("sync rule or destination changed since transfer started; refusing to promote staged bytes")

    # Verify destination path safety and source bytes freshness before commit.
    if for_commit:
        dest_path = Path(row["dest_path"])
        if dest_path.is_symlink():
            _abort_staged_transfer(store, transfer_id, row["staging_path"], "stale_aborted")
            raise ValueError("refusing to promote staged bytes to symlink destination")
        if cur_dst_loc is not None and cur_dst_loc["data"].get("location_type") in ("local_dir", "git_repo"):
            loc_root = Path(cur_dst_loc["data"]["path_or_uri"]).resolve()
            resolved_dest = dest_path.resolve()
            if resolved_dest != loc_root and loc_root not in resolved_dest.parents:
                _abort_staged_transfer(store, transfer_id, row["staging_path"], "stale_aborted")
                raise ValueError("destination path escapes registered destination location boundary")
        src_path = Path(row["source_path"])
        if src_path.exists() and src_path.is_file():
            cur_src_sha, cur_src_size = _sha256_file(src_path)
            if cur_src_size != row["expected_size"] or not hmac.compare_digest(cur_src_sha, row["expected_sha256"]):
                _abort_staged_transfer(store, transfer_id, row["staging_path"], "stale_aborted")
                raise ValueError("source file changed on disk since staging began; refusing to promote stale bytes")

    return staging_path


def _op_location_register(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    _ensure_schema(store)
    _check_no_secrets(args, context="location registration")
    project_id = _require_nonempty_str(args.get("project_id"), "project_id")
    location_type = _require_nonempty_str(args.get("location_type"), "location_type")
    if location_type not in _LOCATION_TYPES:
        raise ValueError(f"unsupported location_type: {location_type}")
    path_or_uri = _require_nonempty_str(args.get("path_or_uri"), "path_or_uri")
    location_id = str(args.get("location_id") or f"loc-{uuid4().hex}")
    machine_id = str(args.get("machine_id") or store.device_id)
    include_patterns = list(args.get("include_patterns") or [])
    exclude_patterns = list(args.get("exclude_patterns") or [])
    default_policy = dict(args.get("default_policy") or {})
    request_id = str(args.get("request_id") or f"locreg-{uuid4().hex}")

    # Detect overlapping registered local locations in same project & machine (FA-05.8).
    overlaps: list[str] = []
    if location_type in ("local_dir", "git_repo"):
        for rec in store.list(project_id=project_id, kind="inventory.location"):
            d = rec.get("data") or {}
            if d.get("status") == "removed" or rec["id"] == location_id:
                continue
            if d.get("location_type") in ("local_dir", "git_repo") and d.get("machine_id") == machine_id:
                if _is_path_overlap(path_or_uri, str(d.get("path_or_uri", ""))):
                    overlaps.append(rec["id"])

    now = _now_iso()
    payload = {
        "location_id": location_id,
        "project_id": project_id,
        "location_type": location_type,
        "path_or_uri": path_or_uri,
        "machine_id": machine_id,
        "provider": args.get("provider"),
        "account": args.get("account"),
        "access_mechanism": args.get("access_mechanism") or ("local_fs" if location_type == "local_dir" else location_type),
        "include_patterns": include_patterns,
        "exclude_patterns": exclude_patterns,
        "default_policy": default_policy,
        "provider_managed_sync": bool(args.get("provider_managed_sync", False)),
        "git_managed": bool(args.get("git_managed", location_type == "git_repo")),
        "status": "active",
        "overlaps": overlaps,
        "registered_at": now,
        "last_verified": None,
        "write_authorized": False,  # FA-05.9: registration never authorizes modifying underlying storage.
    }
    existing = store.get(project_id, "inventory.location", location_id)
    rec = store.put(
        project_id,
        "inventory.location",
        location_id,
        payload,
        expected=existing["revision"] if existing else None,
        request_id=request_id,
    )
    return {
        "location_id": location_id,
        "project_id": project_id,
        "revision": rec["revision"],
        "overlaps": overlaps,
        "write_authorized": False,
    }


def _op_location_remove(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    _ensure_schema(store)
    project_id = _require_nonempty_str(args.get("project_id"), "project_id")
    location_id = _require_nonempty_str(args.get("location_id"), "location_id")
    request_id = str(args.get("request_id") or f"locrem-{uuid4().hex}")

    existing = store.get(project_id, "inventory.location", location_id)
    if existing is None:
        raise ValueError(f"unknown location_id '{location_id}' in project '{project_id}'")
    data = json.loads(json.dumps(existing["data"]))
    data["status"] = "removed"
    data["removed_at"] = _now_iso()
    rec = store.put(
        project_id,
        "inventory.location",
        location_id,
        data,
        expected=existing["revision"],
        request_id=request_id,
    )
    return {
        "location_id": location_id,
        "project_id": project_id,
        "status": "removed",
        "revision": rec["revision"],
        "underlying_files_deleted": False,
    }


def _op_location_discover(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    _ensure_schema(store)
    project_id = _require_nonempty_str(args.get("project_id"), "project_id")
    location_id = _require_nonempty_str(args.get("location_id"), "location_id")
    exclude_defaults = bool(args.get("exclude_defaults", True))
    request_id_base = str(args.get("request_id") or f"disc-{uuid4().hex}")

    loc_rec = store.get(project_id, "inventory.location", location_id)
    if loc_rec is None or loc_rec["data"].get("status") == "removed":
        raise ValueError(f"active location '{location_id}' not found in project '{project_id}'")
    loc = loc_rec["data"]
    if loc["location_type"] not in ("local_dir", "git_repo"):
        raise ValueError(f"local discovery only supports local_dir/git_repo, not '{loc['location_type']}'")

    root_dir = Path(loc["path_or_uri"]).resolve()
    now = _now_iso()
    if not root_dir.exists() or not root_dir.is_dir():
        # FA-05.11, FA-16.5, FA-A36: Inaccessible location must NOT remove existing inventory!
        loc_updated = json.loads(json.dumps(loc))
        loc_updated["availability"] = "inaccessible"
        loc_updated["last_attempt_at"] = now
        store.put(
            project_id,
            "inventory.location",
            location_id,
            loc_updated,
            expected=loc_rec["revision"],
            request_id=f"{request_id_base}:loc",
        )
        return {
            "project_id": project_id,
            "location_id": location_id,
            "coverage": "partial",
            "inaccessible_locations": [location_id],
            "discovered_count": 0,
            "unchanged_skipped_count": 0,
            "moved_detected_count": 0,
            "existing_inventory_preserved": True,
        }

    excludes = list(loc.get("exclude_patterns") or [])
    if exclude_defaults:
        excludes.extend(_DEFAULT_EXCLUDES)
    includes = list(loc.get("include_patterns") or [])

    existing_assets = store.list(project_id=project_id, kind="inventory.asset")
    by_path: dict[str, dict[str, Any]] = {}
    by_digest: dict[str, list[dict[str, Any]]] = {}
    for arec in existing_assets:
        ad = arec.get("data") or {}
        if ad.get("status") == "removed":
            continue
        for aloc in ad.get("locations") or []:
            if aloc.get("location_id") == location_id and aloc.get("path"):
                by_path[str(Path(aloc["path"]).resolve())] = arec
                if aloc.get("digest"):
                    by_digest.setdefault(str(aloc["digest"]), []).append(arec)

    discovered_count = 0
    unchanged_skipped = 0
    moved_detected = 0
    seen_paths: set[str] = set()
    idx = 0

    for dirpath, dirnames, filenames in os.walk(root_dir):
        rel_dir = Path(dirpath).relative_to(root_dir)
        # Prune excluded directories deterministically (FA-11.4: explicit exclusions win).
        kept_dirs = []
        for dname in sorted(dirnames):
            rel = str((rel_dir / dname).as_posix()) if str(rel_dir) != "." else dname
            if _matches_any(rel, excludes):
                continue
            kept_dirs.append(dname)
        dirnames[:] = kept_dirs

        for fname in sorted(filenames):
            rel = str((rel_dir / fname).as_posix()) if str(rel_dir) != "." else fname
            if _matches_any(rel, excludes):
                continue
            if includes and not _matches_any(rel, includes):
                continue
            fpath = (Path(dirpath) / fname).resolve()
            if not fpath.is_file() or fpath.is_symlink():
                continue
            fpath_str = str(fpath)
            seen_paths.add(fpath_str)
            st = fpath.stat()

            existing_rec = by_path.get(fpath_str)
            if existing_rec is not None:
                eloc = next(
                    (x for x in existing_rec["data"].get("locations", []) if x.get("location_id") == location_id and str(Path(x["path"]).resolve()) == fpath_str),
                    None,
                )
                if eloc and eloc.get("size") == st.st_size and eloc.get("mtime_ns") == st.st_mtime_ns:
                    unchanged_skipped += 1
                    continue

            digest, size = _sha256_file(fpath)

            # Recognize rename/move within the same registered location if digest matches an asset whose old path vanished.
            if existing_rec is None and digest in by_digest:
                for cand in by_digest[digest]:
                    for cloc in cand["data"].get("locations", []):
                        if cloc.get("location_id") == location_id and cloc.get("path"):
                            old_p = Path(cloc["path"])
                            if not old_p.exists():
                                existing_rec = cand
                                moved_detected += 1
                                break
                    if existing_rec is not None:
                        break

            idx += 1
            loc_entry = {
                "location_id": location_id,
                "machine_id": loc["machine_id"],
                "path": fpath_str,
                "role": "authoritative",
                "digest": digest,
                "size": size,
                "mtime_ns": st.st_mtime_ns,
                "available": True,
                "last_verified": now,
                "is_git": bool(loc.get("git_managed")),
                "provider_managed_sync": bool(loc.get("provider_managed_sync")),
            }

            if existing_rec is not None:
                # Preserve owner-supplied description, annotations, classification, and authoritative designation (FA-02.4, FA-A13).
                ad = json.loads(json.dumps(existing_rec["data"]))
                ad["name"] = fname
                locs = [x for x in ad.get("locations", []) if x.get("location_id") != location_id]
                locs.append(loc_entry)
                ad["locations"] = locs
                ad["last_verified"] = now
                prot, indep = _infer_protection_status(locs, None if ad.get("protection_source") != "owner" else ad.get("protection_status"))
                ad["protection_status"] = prot
                ad["independently_backed_up"] = indep
                store.put(
                    project_id,
                    "inventory.asset",
                    existing_rec["id"],
                    ad,
                    expected=existing_rec["revision"],
                    request_id=f"{request_id_base}:upd:{idx}",
                )
            else:
                asset_id = f"ast-{uuid4().hex}"
                prot, indep = _infer_protection_status([loc_entry], None)
                ad = {
                    "asset_id": asset_id,
                    "project_id": project_id,
                    "name": fname,
                    "asset_type": _guess_asset_type(fname),
                    "description": "",
                    "owner_annotations": {},
                    "classification": None,
                    "authoritative_location_id": location_id,
                    "provider_id": None,
                    "locations": [loc_entry],
                    "additional_projects": [],
                    "knowledge_refs": [],
                    "task_refs": [],
                    "policy": dict(loc.get("default_policy") or {}),
                    "protection_status": prot,
                    "protection_source": "observed",
                    "independently_backed_up": indep,
                    "availability": "available",
                    "indexing_status": "metadata_only",
                    "status": "active",
                    "last_verified": now,
                }
                store.put(
                    project_id,
                    "inventory.asset",
                    asset_id,
                    ad,
                    expected=None,
                    request_id=f"{request_id_base}:new:{idx}",
                )
            discovered_count += 1

    # Update location last_verified timestamp.
    loc_updated = json.loads(json.dumps(loc))
    loc_updated["availability"] = "available"
    loc_updated["last_verified"] = now
    store.put(
        project_id,
        "inventory.location",
        location_id,
        loc_updated,
        expected=loc_rec["revision"],
        request_id=f"{request_id_base}:locdone",
    )

    return {
        "project_id": project_id,
        "location_id": location_id,
        "coverage": "complete",
        "inaccessible_locations": [],
        "discovered_count": discovered_count,
        "unchanged_skipped_count": unchanged_skipped,
        "moved_detected_count": moved_detected,
    }


def _guess_asset_type(filename: str) -> str:
    ext = Path(filename).suffix.lower()
    if ext in (".md", ".txt", ".docx", ".doc", ".pdf", ".rtf"):
        return "document"
    if ext in (".xlsx", ".xls", ".csv", ".ods"):
        return "spreadsheet"
    if ext in (".pptx", ".ppt", ".key", ".odp"):
        return "presentation"
    if ext in (".json", ".parquet", ".sqlite", ".db"):
        return "dataset"
    return "other"


def _op_asset_upsert(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    _ensure_schema(store)
    _check_no_secrets(args, context="asset metadata")
    project_id = _require_nonempty_str(args.get("project_id"), "project_id")
    asset_id = str(args.get("asset_id") or f"ast-{uuid4().hex}")
    name = _require_nonempty_str(args.get("name"), "name")
    asset_type = str(args.get("asset_type") or _guess_asset_type(name))
    if asset_type not in _ASSET_TYPES:
        raise ValueError(f"unsupported asset_type: {asset_type}")

    classification = args.get("classification")
    if classification is not None and classification not in _CLASSIFICATIONS:
        raise ValueError(f"unsupported classification: {classification}")

    locations = args.get("locations") or []
    if not isinstance(locations, list):
        raise ValueError("locations must be a list")
    for loc in locations:
        _require_dict(loc, "location entry")

    source_mode = str(args.get("source") or "owner")
    request_id = str(args.get("request_id") or f"astup-{uuid4().hex}")
    existing = store.get(project_id, "inventory.asset", asset_id)

    expected = args.get("expected")
    if expected is None and existing is not None:
        expected = existing["revision"]

    ex_data = existing["data"] if existing is not None else {}
    # Preserve owner-supplied description/annotations on auto_discovery updates (FA-02.4, FA-A13).
    if source_mode == "auto_discovery" and ex_data:
        description = ex_data.get("description") or str(args.get("description") or "")
        owner_annotations = ex_data.get("owner_annotations") or dict(args.get("owner_annotations") or {})
        classification_final = ex_data.get("classification") if ex_data.get("classification") is not None else classification
        auth_loc = ex_data.get("authoritative_location_id") or args.get("authoritative_location_id")
    else:
        description = str(args.get("description") if "description" in args else ex_data.get("description", ""))
        owner_annotations = dict(args.get("owner_annotations") if "owner_annotations" in args else ex_data.get("owner_annotations", {}))
        classification_final = classification if "classification" in args else ex_data.get("classification")
        auth_loc = args.get("authoritative_location_id") if "authoritative_location_id" in args else ex_data.get("authoritative_location_id")

    explicit_prot = args.get("protection_status")
    prot, indep_backup = _infer_protection_status(locations, explicit_prot)

    # Detect same-name different-content assets in same project without auto-merging (FA-14.5, FA-A16).
    my_digests = {str(l.get("digest")) for l in locations if l.get("digest")}
    same_name_diff_content: list[str] = []
    for other in store.list(project_id=project_id, kind="inventory.asset"):
        if other["id"] == asset_id or other["data"].get("status") == "removed":
            continue
        if other["data"].get("name") == name:
            o_digests = {str(l.get("digest")) for l in other["data"].get("locations", []) if l.get("digest")}
            if my_digests and o_digests and my_digests.isdisjoint(o_digests):
                same_name_diff_content.append(other["id"])

    now = _now_iso()
    payload = {
        "asset_id": asset_id,
        "project_id": project_id,
        "name": name,
        "asset_type": asset_type,
        "description": description,
        "owner_annotations": owner_annotations,
        "classification": classification_final,
        "authoritative_location_id": auth_loc,
        "provider_id": args.get("provider_id") if "provider_id" in args else ex_data.get("provider_id"),
        "locations": locations,
        "additional_projects": sorted(set(args.get("additional_projects") if "additional_projects" in args else ex_data.get("additional_projects", []))),
        "knowledge_refs": list(args.get("knowledge_refs") if "knowledge_refs" in args else ex_data.get("knowledge_refs", [])),
        "task_refs": list(args.get("task_refs") if "task_refs" in args else ex_data.get("task_refs", [])),
        "policy": dict(args.get("policy") if "policy" in args else ex_data.get("policy", {})),
        "protection_status": prot,
        "protection_source": "owner" if explicit_prot else "observed",
        "independently_backed_up": indep_backup,
        "availability": str(args.get("availability") or ex_data.get("availability") or ("available" if any(l.get("available", True) for l in locations) else "unavailable")),
        "indexing_status": str(args.get("indexing_status") or ex_data.get("indexing_status") or "metadata_only"),
        "status": "active",
        "last_verified": str(args.get("last_verified") or now),
        "same_name_different_content": same_name_diff_content,
    }
    rec = store.put(
        project_id,
        "inventory.asset",
        asset_id,
        payload,
        expected=expected,
        request_id=request_id,
    )
    return {
        "asset_id": asset_id,
        "project_id": project_id,
        "revision": rec["revision"],
        "protection_status": prot,
        "independently_backed_up": indep_backup,
        "same_name_different_content": same_name_diff_content,
        "bytes_moved": False,
    }


def _op_asset_get(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    _ensure_schema(store)
    project_id = _require_nonempty_str(args.get("project_id"), "project_id")
    asset_id = _require_nonempty_str(args.get("asset_id"), "asset_id")
    rec = store.get(project_id, "inventory.asset", asset_id)
    if rec is None:
        raise ValueError(f"asset '{asset_id}' not found in project '{project_id}'")
    return {"asset": rec["data"], "revision": rec["revision"]}


def _op_asset_list(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    _ensure_schema(store)
    project_id = args.get("project_id")
    machine_id = args.get("machine_id")
    classification = args.get("classification")
    protection_status = args.get("protection_status")
    include_removed = bool(args.get("include_removed", False))

    records = store.list(project_id=project_id, kind="inventory.asset")
    items: list[dict[str, Any]] = []
    for rec in records:
        d = rec.get("data") or {}
        if not include_removed and d.get("status") == "removed":
            continue
        if machine_id is not None:
            if not any(loc.get("machine_id") == machine_id for loc in d.get("locations") or []):
                continue
        if classification is not None and d.get("classification") != classification:
            continue
        if protection_status is not None and d.get("protection_status") != protection_status:
            continue
        items.append({"revision": rec["revision"], **d})
    items.sort(key=lambda x: (str(x.get("project_id", "")), str(x.get("name", "")), str(x.get("asset_id", ""))))
    return {"assets": items, "count": len(items)}


def _op_asset_remove(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    _ensure_schema(store)
    project_id = _require_nonempty_str(args.get("project_id"), "project_id")
    asset_id = _require_nonempty_str(args.get("asset_id"), "asset_id")
    request_id = str(args.get("request_id") or f"astrem-{uuid4().hex}")

    existing = store.get(project_id, "inventory.asset", asset_id)
    if existing is None:
        raise ValueError(f"asset '{asset_id}' not found in project '{project_id}'")
    data = json.loads(json.dumps(existing["data"]))
    data["status"] = "removed"
    data["removed_at"] = _now_iso()
    rec = store.put(
        project_id,
        "inventory.asset",
        asset_id,
        data,
        expected=existing["revision"],
        request_id=request_id,
    )
    return {
        "asset_id": asset_id,
        "project_id": project_id,
        "status": "removed",
        "revision": rec["revision"],
        "underlying_files_deleted": False,
    }


def _op_asset_set_authoritative(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    _ensure_schema(store)
    project_id = _require_nonempty_str(args.get("project_id"), "project_id")
    asset_id = _require_nonempty_str(args.get("asset_id"), "asset_id")
    location_id = _require_nonempty_str(args.get("location_id"), "location_id")
    request_id = str(args.get("request_id") or f"astauth-{uuid4().hex}")

    existing = store.get(project_id, "inventory.asset", asset_id)
    if existing is None:
        raise ValueError(f"asset '{asset_id}' not found in project '{project_id}'")
    data = json.loads(json.dumps(existing["data"]))
    locs = data.get("locations") or []
    if not any(l.get("location_id") == location_id for l in locs):
        raise ValueError(f"location_id '{location_id}' is not associated with asset '{asset_id}'")

    for l in locs:
        if l.get("location_id") == location_id:
            l["role"] = "authoritative"
        elif l.get("role") == "authoritative":
            l["role"] = "working_copy"
    data["authoritative_location_id"] = location_id
    rec = store.put(
        project_id,
        "inventory.asset",
        asset_id,
        data,
        expected=existing["revision"],
        request_id=request_id,
    )
    return {
        "asset_id": asset_id,
        "authoritative_location_id": location_id,
        "preserved_locations_count": len(locs),
        "competing_copies_deleted": False,
        "revision": rec["revision"],
    }


def _op_policy_set(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    _ensure_schema(store)
    _check_no_secrets(args, context="inventory policy")
    project_id = _require_nonempty_str(args.get("project_id"), "project_id")
    asset_id = args.get("asset_id")
    policy = _require_dict(args.get("policy"), "policy")
    request_id = str(args.get("request_id") or f"polset-{uuid4().hex}")

    impacted_assets: list[str] = []
    aborted_transfers: list[str] = []

    if asset_id is not None:
        asset_id = _require_nonempty_str(asset_id, "asset_id")
        existing = store.get(project_id, "inventory.asset", asset_id)
        if existing is None:
            raise ValueError(f"asset '{asset_id}' not found in project '{project_id}'")
        data = json.loads(json.dumps(existing["data"]))
        data["policy"] = policy
        store.put(project_id, "inventory.asset", asset_id, data, expected=existing["revision"], request_id=request_id)
        impacted_assets.append(asset_id)
    else:
        pol_id = f"project:{project_id}"
        existing_p = store.get(project_id, "inventory.policy", pol_id)
        store.put(
            project_id,
            "inventory.policy",
            pol_id,
            {"project_id": project_id, **policy, "updated_at": _now_iso()},
            expected=existing_p["revision"] if existing_p else None,
            request_id=request_id,
        )
        for arec in store.list(project_id=project_id, kind="inventory.asset"):
            if arec["data"].get("status") != "removed":
                impacted_assets.append(arec["id"])

    # Immediately abort any in-progress local transfers that are now unauthorized (P2 item 4).
    rows = store.db.execute(
        "SELECT * FROM inventory_transfers WHERE project_id = ? AND state = 'in_progress'",
        (project_id,),
    ).fetchall()
    for row in rows:
        if asset_id is not None and row["asset_id"] != asset_id:
            continue
        try:
            _check_asset_authorization(
                store,
                project_id,
                row["asset_id"],
                row["target_device_id"],
                source_device_id=row["source_device_id"],
                destination_scope=row["destination_scope"],
            )
        except ValueError:
            _abort_staged_transfer(store, row["transfer_id"], row["staging_path"], "revoked_aborted")
            aborted_transfers.append(row["transfer_id"])

    return {
        "project_id": project_id,
        "asset_id": asset_id,
        "policy": policy,
        "impacted_assets_count": len(impacted_assets),
        "impacted_assets": impacted_assets,
        "aborted_transfers": aborted_transfers,
        "retained_copies_deleted": False,
    }


def _inventory_rows(store, project_id=None, excluded=()):
    def active(kind):
        for record in store.iter_list(project_id, kind):
            data = record["data"]
            if record["project_id"] in excluded or data.get("status") == "removed":
                continue
            if kind == "inventory.asset":
                # Keep discussion pinned to the displayed bytes, not a later list request.
                data["revision"] = record["revision"]
            yield data

    return list(active("inventory.asset")), list(active("inventory.location"))


def _compute_health(store, assets, locations, project_id=None, excluded=()):
    conflicts = [r["data"] for r in store.iter_list(project_id, "inventory.conflict")
                 if r["project_id"] not in excluded and r["data"].get("status") == "unresolved"]

    categories: dict[str, list[dict[str, Any]]] = {
        "unprotected": [],
        "local_only": [],
        "missing": [],
        "inaccessible": [],
        "stale": [],
        "conflicting": [],
        "duplicate": [],
        "unindexed": [],
        "orphaned": [],
        "unclassified": [],
        "policy_exception": [],
        "unknown": [],
    }

    digest_to_assets: dict[str, list[dict[str, Any]]] = {}
    for loc in locations:
        if loc.get("availability") == "inaccessible":
            categories["inaccessible"].append({"location_id": loc["location_id"], "project_id": loc["project_id"], "path_or_uri": loc["path_or_uri"]})

    for a in assets:
        pol = a.get("policy") or {}
        if pol.get("excluded") is True:
            # FA-16.6: Approved exclusions are not reported as unexpected failures.
            continue
        ref = {"asset_id": a["asset_id"], "project_id": a["project_id"], "name": a["name"]}
        prot = a.get("protection_status")
        if prot in ("unprotected", "local_only", "synchronized_only") and not a.get("independently_backed_up"):
            categories["unprotected"].append({**ref, "protection_status": prot})
        if prot == "local_only":
            categories["local_only"].append(ref)
        if prot == "unknown":
            categories["unknown"].append(ref)
        if a.get("availability") == "missing":
            categories["missing"].append(ref)
        elif a.get("availability") == "inaccessible":
            categories["inaccessible"].append(ref)
        if a.get("indexing_status") in ("unindexed", "failed"):
            categories["unindexed"].append(ref)
        if a.get("classification") is None:
            categories["unclassified"].append(ref)
        if pol.get("backup_required") is True and not a.get("independently_backed_up"):
            categories["policy_exception"].append({**ref, "reason": "backup_required policy not satisfied"})

        for loc in a.get("locations") or []:
            dig = loc.get("digest")
            if dig:
                digest_to_assets.setdefault(str(dig), []).append(a)

    for dig, group in digest_to_assets.items():
        unique_ids = sorted({g["asset_id"] for g in group})
        if len(unique_ids) > 1:
            categories["duplicate"].append({"digest": dig, "asset_ids": unique_ids})

    for c in conflicts:
        categories["conflicting"].append({
            "conflict_id": c["conflict_id"],
            "project_id": c["project_id"],
            "asset_id": c["asset_id"],
            "source_digest": c["source_digest"],
            "dest_digest": c["dest_digest"],
        })

    return {
        "project_id": project_id,
        "has_inventory": bool(locations or assets),
        "categories": categories,
        "total_issues": sum(len(v) for v in categories.values()),
    }


def _op_health(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    _ensure_schema(store)
    project_id = args.get("project_id")
    return _compute_health(store, *_inventory_rows(store, project_id), project_id)


def _op_project_view(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    _ensure_schema(store)
    project_id = _require_nonempty_str(args.get("project_id"), "project_id")
    assets, locations = _inventory_rows(store, project_id)
    sync_rules = [r["data"] for r in store.list(project_id=project_id, kind="inventory.sync_rule")]
    health = _compute_health(store, assets, locations, project_id)
    workspaces = workspace_bindings(store, project_id)
    inaccessible_locs = [l["location_id"] for l in locations if l.get("availability") == "inaccessible"]
    excluded_assets = [a["asset_id"] for a in assets if (a.get("policy") or {}).get("excluded") is True]

    # Single-location loss risk analysis (Question 6 of FA-01).
    at_risk_by_machine: dict[str, list[str]] = {}
    for a in assets:
        if a.get("independently_backed_up"):
            continue
        machines = sorted({str(l.get("machine_id")) for l in a.get("locations") or [] if l.get("machine_id")})
        if len(machines) == 1:
            at_risk_by_machine.setdefault(machines[0], []).append(a["asset_id"])

    return {
        "project_id": project_id,
        "workspaces": workspaces,
        "folderless": not workspaces and not any(l["location_type"] in ("local_dir", "git_repo") for l in locations),
        "generated_at": _now_iso(),
        "coverage": {
            "status": "not_inventoried" if not locations and not assets else "partial" if inaccessible_locs else "complete",
            "inaccessible_locations": inaccessible_locs,
            "excluded_assets_count": len(excluded_assets),
        },
        "locations": locations,
        "assets": assets,
        "sync_rules": sync_rules,
        "health": health,
        "single_machine_loss_risk": at_risk_by_machine,
        "credential_values_included": False,
    }


def _op_project_export(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    view = _op_project_view(store, args)
    _check_no_secrets(view, context="inventory export")
    lines = [
        f"# Project Inventory: {view['project_id']}",
        f"Generated: {view['generated_at']}",
        f"Coverage: {view['coverage']['status'].replace('_', ' ')}",
        f"Folderless: {'Yes' if view['folderless'] else 'No'}",
        "",
        f"## Locations ({len(view['locations'])})",
    ]
    for loc in view["locations"]:
        lines.append(f"- `{loc['location_id']}` ({loc['location_type']}): {loc['path_or_uri']} [machine={loc['machine_id']}]")
    lines.append("")
    lines.append(f"## Assets ({len(view['assets'])})")
    for a in view["assets"]:
        lines.append(
            f"- `{a['asset_id']}` **{a['name']}** ({a['asset_type']}) "
            f"| protection={a['protection_status']} | availability={a['availability']}"
        )
    if view["coverage"]["inaccessible_locations"]:
        lines.append("")
        lines.append(f"## Coverage Gaps: {', '.join(view['coverage']['inaccessible_locations'])}")

    return {
        "project_id": view["project_id"],
        "generated_at": view["generated_at"],
        "coverage": view["coverage"],
        "markdown": "\n".join(lines),
        "json": view,
        "credential_values_included": False,
    }


def _op_global_view(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    _ensure_schema(store)
    machine_filter = args.get("machine_id")
    provider_filter = args.get("provider")

    projects, excluded = set(), set()
    for row in store.iter_list(kind="project"):
        if args.get("exclude_archived") and row["data"].get("state") == "archived":
            excluded.add(row["project_id"])
        else:
            projects.add(row["project_id"])
    all_assets, all_locations = _inventory_rows(store, excluded=excluded)

    # Deduplicate shared assets across projects (FA-03.5).
    unique_assets: dict[str, dict[str, Any]] = {}
    shared_asset_ids: set[str] = set()
    projects_seen: set[str] = set()
    by_machine: dict[str, list[str]] = {}
    by_provider: dict[str, list[str]] = {}
    managed_bytes = 0
    referenced_external_bytes = 0

    loc_map = {l["location_id"]: l for l in all_locations}
    for l in all_locations:
        projects_seen.add(l["project_id"])

    for a in all_assets:
        aid = a["asset_id"]
        projects_seen.add(a["project_id"])
        if any(pid not in excluded for pid in a.get("additional_projects", ())):
            shared_asset_ids.add(aid)
        if aid in unique_assets:
            shared_asset_ids.add(aid)
            continue

        locs = a.get("locations") or []
        if machine_filter is not None and not any(l.get("machine_id") == machine_filter for l in locs):
            continue
        if provider_filter is not None and not any((loc_map.get(l.get("location_id"), {}).get("provider") or l.get("provider")) == provider_filter for l in locs):
            continue

        unique_assets[aid] = a
        for l in locs:
            m = l.get("machine_id")
            if m:
                by_machine.setdefault(str(m), []).append(aid)
            loc_meta = loc_map.get(l.get("location_id") or "", {})
            prov = loc_meta.get("provider") or l.get("provider") or loc_meta.get("location_type") or "local"
            by_provider.setdefault(str(prov), []).append(aid)
            sz = int(l.get("size") or 0)
            if loc_meta.get("location_type") == "maven_managed":
                managed_bytes += sz
            else:
                referenced_external_bytes += sz

    machine_only_assets: list[str] = []
    if machine_filter is not None:
        for aid, a in unique_assets.items():
            ms = {l.get("machine_id") for l in a.get("locations") or [] if l.get("machine_id")}
            if ms == {machine_filter} and not a.get("independently_backed_up"):
                machine_only_assets.append(aid)

    health = _compute_health(store, all_assets, all_locations, excluded=excluded)
    return {
        "generated_at": _now_iso(),
        "project_count": len(projects),
        "inventoried_project_count": len(projects.intersection(projects_seen)),
        "projects": sorted(projects_seen),
        "unique_asset_count": len(unique_assets),
        "shared_asset_ids": sorted(shared_asset_ids),
        "by_machine": {k: sorted(set(v)) for k, v in by_machine.items()},
        "by_provider": {k: sorted(set(v)) for k, v in by_provider.items()},
        "machine_only_unprotected_assets": sorted(machine_only_assets),
        "storage_consumption": {
            "managed_bytes": managed_bytes,
            "referenced_external_bytes": referenced_external_bytes,
        },
        "health_summary": {k: len(v) for k, v in health["categories"].items()},
        "total_issues": health["total_issues"],
    }


def _op_sync_configure(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    _ensure_schema(store)
    _check_no_secrets(args, context="sync configuration")
    project_id = _require_nonempty_str(args.get("project_id"), "project_id")
    asset_id = _require_nonempty_str(args.get("asset_id"), "asset_id")
    source_location_id = _require_nonempty_str(args.get("source_location_id"), "source_location_id")
    dest_location_id = _require_nonempty_str(args.get("dest_location_id"), "dest_location_id")
    source_path = _norm_path(_require_nonempty_str(args.get("source_path"), "source_path"))
    dest_path = _norm_path(_require_nonempty_str(args.get("dest_path"), "dest_path"))
    if source_path == dest_path:
        raise ValueError("source_path and dest_path must be distinct")

    direction = str(args.get("direction") or "one_way")
    if direction not in ("one_way", "bidirectional"):
        raise ValueError("direction must be 'one_way' or 'bidirectional'")
    delete_policy = str(args.get("delete_policy") or "never_propagate")
    if delete_policy not in ("never_propagate", "quarantine_only", "explicit_confirm"):
        raise ValueError("unsupported delete_policy")

    # FA-13.10 / FA-13.11 / FA-13.12: avoid competing sync over provider-managed or Git-managed files.
    force_override = bool(args.get("force_override", False))
    if bool(args.get("provider_managed_sync", False)) and not force_override:
        raise ValueError("competing sync rejected: prefer existing provider-managed synchronization")
    if bool(args.get("git_managed", False)) and not force_override:
        raise ValueError("competing sync rejected: prefer Git for version-controlled source files")

    rule_id = str(args.get("rule_id") or f"sync-{uuid4().hex}")
    writer_id = str(args.get("writer_id") or f"writer-{store.device_id}")
    chunk_size = int(args.get("chunk_size") or 65536)
    if chunk_size <= 0:
        raise ValueError("chunk_size must be a positive integer")
    request_id = str(args.get("request_id") or f"synccfg-{uuid4().hex}")

    # Enforce ONE writer per managed destination path (P4b).
    existing_writer = store.db.execute(
        "SELECT rule_id, writer_id FROM inventory_sync_writers WHERE normalized_dest_path = ?",
        (dest_path,),
    ).fetchone()
    if existing_writer is not None and (existing_writer["rule_id"] != rule_id or existing_writer["writer_id"] != writer_id):
        raise ValueError(
            f"single-writer guard: managed path '{dest_path}' already owned by writer '{existing_writer['writer_id']}' (rule '{existing_writer['rule_id']}')"
        )

    now = _now_iso()
    payload = {
        "rule_id": rule_id,
        "project_id": project_id,
        "asset_id": asset_id,
        "source_location_id": source_location_id,
        "dest_location_id": dest_location_id,
        "source_path": source_path,
        "dest_path": dest_path,
        "direction": direction,
        "delete_policy": delete_policy,
        "writer_id": writer_id,
        "chunk_size": chunk_size,
        "target_device_id": str(args.get("target_device_id") or store.device_id),
        "source_device_id": str(args.get("source_device_id") or store.device_id),
        "destination_scope": args.get("destination_scope"),
        "updated_at": now,
    }
    existing = store.get(project_id, "inventory.sync_rule", rule_id)
    rec = store.put(
        project_id,
        "inventory.sync_rule",
        rule_id,
        payload,
        expected=existing["revision"] if existing else None,
        request_id=request_id,
    )
    with store.transaction():
        store.db.execute(
            """
            INSERT INTO inventory_sync_writers (normalized_dest_path, rule_id, writer_id, project_id, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(normalized_dest_path) DO UPDATE SET rule_id=excluded.rule_id,
                writer_id=excluded.writer_id,project_id=excluded.project_id,updated_at=excluded.updated_at
            """,
            (dest_path, rule_id, writer_id, project_id, now),
        )
    return {"rule_id": rule_id, "revision": rec["revision"], "writer_id": writer_id, "dest_path": dest_path}


def _record_conflict(
    store: Any,
    *,
    project_id: str,
    asset_id: str,
    source_location_id: str,
    dest_location_id: str,
    source_path: str,
    dest_path: str,
    source_digest: str,
    dest_digest: str,
    base_digest: str | None,
    reason: str,
) -> dict[str, Any]:
    conflict_id = f"conf-{uuid4().hex}"
    now = _now_iso()
    payload = {
        "conflict_id": conflict_id,
        "project_id": project_id,
        "asset_id": asset_id,
        "source_location_id": source_location_id,
        "dest_location_id": dest_location_id,
        "source_path": source_path,
        "dest_path": dest_path,
        "source_digest": source_digest,
        "dest_digest": dest_digest,
        "base_digest": base_digest,
        "reason": reason,
        "status": "unresolved",
        "created_at": now,
    }
    store.put(
        project_id,
        "inventory.conflict",
        conflict_id,
        payload,
        expected=None,
        request_id=f"confreq-{uuid4().hex}",
    )
    return payload


def _op_transfer_start(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    _ensure_schema(store)
    _require_not_recovery_held(store)
    project_id = _require_nonempty_str(args.get("project_id"), "project_id")
    asset_id = _require_nonempty_str(args.get("asset_id"), "asset_id")
    source_location_id = _require_nonempty_str(args.get("source_location_id"), "source_location_id")
    dest_location_id = _require_nonempty_str(args.get("dest_location_id"), "dest_location_id")
    source_path = Path(_require_nonempty_str(args.get("source_path"), "source_path")).resolve()
    dest_path = Path(_require_nonempty_str(args.get("dest_path"), "dest_path")).resolve()
    target_device_id = str(args.get("target_device_id") or store.device_id)
    source_device_id = str(args.get("source_device_id") or store.device_id)
    destination_scope = args.get("destination_scope")
    if destination_scope is not None:
        destination_scope = _require_nonempty_str(destination_scope, "destination_scope")
    rule_id = args.get("rule_id")
    chunk_size = int(args.get("chunk_size") or 65536)
    if chunk_size <= 0:
        raise ValueError("chunk_size must be positive")

    # If resuming an explicit transfer_id, recheck latest rights, withdrawal, revocation, and metadata revisions first!
    requested_tid = args.get("transfer_id")
    if requested_tid is not None:
        requested_tid = _require_nonempty_str(requested_tid, "transfer_id")
        if "/" in requested_tid or "\\" in requested_tid or ".." in requested_tid or "\x00" in requested_tid:
            raise ValueError("transfer_id contains illegal path characters")
        ex_t = store.db.execute(
            "SELECT * FROM inventory_transfers WHERE transfer_id = ?",
            (requested_tid,),
        ).fetchone()
        if ex_t is not None and ex_t["state"] == "in_progress":
            _recheck_staged_transfer(store, ex_t, for_commit=False)
            if not source_path.exists() or not source_path.is_file():
                _abort_staged_transfer(store, requested_tid, ex_t["staging_path"], "stale_aborted")
                raise ValueError("source file unavailable on resume; staged transfer aborted")
            cur_src_sha, cur_src_size = _sha256_file(source_path)
            if cur_src_size != ex_t["expected_size"] or not hmac.compare_digest(cur_src_sha, ex_t["expected_sha256"]):
                _abort_staged_transfer(store, requested_tid, ex_t["staging_path"], "stale_aborted")
                raise ValueError("source file changed before resume; refusing to reuse stale staged bytes")
            return {
                "status": "resumed",
                "transfer_id": ex_t["transfer_id"],
                "expected_size": ex_t["expected_size"],
                "expected_sha256": ex_t["expected_sha256"],
                "bytes_received": ex_t["bytes_received"],
                "next_offset": ex_t["next_offset"],
                "chunk_size": ex_t["chunk_size"],
                "dest_published": False,
            }

    asset_rec = _check_asset_authorization(
        store,
        project_id,
        asset_id,
        target_device_id,
        source_device_id=source_device_id,
        destination_scope=destination_scope,
    )

    # Missing source guard: NEVER infer global deletion from one missing location!
    if not source_path.exists() or not source_path.is_file():
        return {
            "status": "source_missing_preserved_dest",
            "dest_preserved": dest_path.exists(),
            "dest_deleted": False,
            "reason": f"source '{source_path}' is missing or unavailable; destination preserved and never deleted automatically",
        }

    source_digest, source_size = _sha256_file(source_path)
    if args.get("expected_sha256") is not None and not hmac.compare_digest(source_digest, str(args["expected_sha256"])):
        raise ValueError("source file digest does not match expected_sha256")
    if args.get("expected_size") is not None and source_size != int(args["expected_size"]):
        raise ValueError("source file size does not match expected_size")

    dest_exists = dest_path.exists() and dest_path.is_file()
    dest_digest: str | None = _sha256_file(dest_path)[0] if dest_exists else None

    # Echo / Loop Guard: check if this exact digest arrived at source FROM dest (or dest is in origin_chain).
    src_guard = store.db.execute(
        "SELECT * FROM inventory_sync_guard WHERE guard_key = ?",
        (_guard_key(asset_id, source_location_id),),
    ).fetchone()
    dest_guard = store.db.execute(
        "SELECT * FROM inventory_sync_guard WHERE guard_key = ?",
        (_guard_key(asset_id, dest_location_id),),
    ).fetchone()

    incoming_origin_chain = list(args.get("origin_chain") or [])
    if src_guard is not None and hmac.compare_digest(src_guard["last_verified_digest"], source_digest):
        prev_chain = json.loads(src_guard["origin_chain_json"])
        if dest_location_id in prev_chain or src_guard["last_source_location_id"] == dest_location_id:
            return {
                "status": "suppressed_loop",
                "loop_detected": True,
                "source_digest": source_digest,
                "reason": (
                    f"echo/loop suppressed: digest {source_digest[:12]} at '{source_location_id}' "
                    f"originated from or already traversed '{dest_location_id}'"
                ),
            }
        incoming_origin_chain = prev_chain

    if dest_location_id in incoming_origin_chain:
        return {
            "status": "suppressed_loop",
            "loop_detected": True,
            "source_digest": source_digest,
            "reason": f"loop suppressed: destination '{dest_location_id}' already in origin_chain",
        }

    # Unchanged skip (FA-13.5).
    if dest_exists and dest_digest is not None and hmac.compare_digest(dest_digest, source_digest):
        return {
            "status": "unchanged",
            "skipped": True,
            "bytes_transferred": 0,
            "digest": source_digest,
        }

    # Divergence Guard (FA-13.8, FA-14.10, FA-A17):
    # Determine proven common base digest from args or sync_guard watermark.
    base_digest = args.get("base_digest")
    if base_digest is None and dest_guard is not None:
        base_digest = dest_guard["last_verified_digest"]
    elif base_digest is None and src_guard is not None:
        base_digest = src_guard["last_verified_digest"]

    if dest_exists and dest_digest is not None:
        # Both sides edited since base, OR destination exists with different bytes and no proven common base!
        divergent = (
            base_digest is None
            or (
                not hmac.compare_digest(dest_digest, str(base_digest))
                and not hmac.compare_digest(source_digest, str(base_digest))
            )
            or (
                not hmac.compare_digest(dest_digest, str(base_digest))
                and hmac.compare_digest(source_digest, str(base_digest))
            )
        )
        if divergent:
            conflict = _record_conflict(
                store,
                project_id=project_id,
                asset_id=asset_id,
                source_location_id=source_location_id,
                dest_location_id=dest_location_id,
                source_path=str(source_path),
                dest_path=str(dest_path),
                source_digest=source_digest,
                dest_digest=dest_digest,
                base_digest=str(base_digest) if base_digest is not None else None,
                reason="concurrent divergent edits or missing common base; both versions preserved without silent overwrite",
            )
            return {
                "status": "conflict_divergent",
                "conflict_id": conflict["conflict_id"],
                "source_digest": source_digest,
                "dest_digest": dest_digest,
                "base_digest": base_digest,
                "preserved_both": True,
                "dest_overwritten": False,
            }

    transfer_id = str(requested_tid or f"xfer-{uuid4().hex}")
    if "/" in transfer_id or "\\" in transfer_id or ".." in transfer_id or "\x00" in transfer_id:
        raise ValueError("transfer_id contains illegal path characters")
    staging_dir = _staging_root(store)
    staging_dir.mkdir(parents=True, exist_ok=True)
    staging_path = _validate_staging_path(store, str(staging_dir / f"{transfer_id}.part"))
    staging_path.write_bytes(b"")

    start_epoch = _store_projection_epoch(store)
    src_asset_rev = asset_rec["revision"] if asset_rec is not None else None
    src_loc_rec = store.get(project_id, "inventory.location", source_location_id)
    src_loc_rev = src_loc_rec["revision"] if src_loc_rec is not None else None
    dst_loc_rec = store.get(project_id, "inventory.location", dest_location_id)
    dst_loc_rev = dst_loc_rec["revision"] if dst_loc_rec is not None else None
    rule_rec_cur = store.get(project_id, "inventory.sync_rule", str(rule_id)) if rule_id is not None else None
    rule_rev = rule_rec_cur["revision"] if rule_rec_cur is not None else None

    origin_chain = list(dict.fromkeys([*incoming_origin_chain, source_location_id]))
    now = _now_iso()
    with store.transaction():
        store.db.execute(
            """
            INSERT INTO inventory_transfers (
                transfer_id, rule_id, project_id, asset_id, source_location_id, dest_location_id,
                source_path, dest_path, staging_path, expected_sha256, expected_size,
                base_digest, dest_initial_digest, origin_chain_json, target_device_id,
                source_device_id, destination_scope, start_projection_epoch,
                source_asset_revision, source_location_revision, dest_location_revision, rule_revision,
                bytes_received, next_offset, chunk_size, state, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, ?, 'in_progress', ?, ?)
            """,
            (
                transfer_id,
                rule_id,
                project_id,
                asset_id,
                source_location_id,
                dest_location_id,
                str(source_path),
                str(dest_path),
                str(staging_path),
                source_digest,
                source_size,
                str(base_digest) if base_digest is not None else None,
                dest_digest,
                json.dumps(origin_chain),
                target_device_id,
                source_device_id,
                destination_scope,
                start_epoch,
                src_asset_rev,
                src_loc_rev,
                dst_loc_rev,
                rule_rev,
                chunk_size,
                now,
                now,
            ),
        )

    return {
        "status": "in_progress",
        "transfer_id": transfer_id,
        "expected_size": source_size,
        "expected_sha256": source_digest,
        "start_projection_epoch": start_epoch,
        "source_asset_revision": src_asset_rev,
        "bytes_received": 0,
        "next_offset": 0,
        "chunk_size": chunk_size,
        "dest_published": False,
    }


def _op_transfer_chunk(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    _ensure_schema(store)
    _require_not_recovery_held(store)
    transfer_id = _require_nonempty_str(args.get("transfer_id"), "transfer_id")
    row = store.db.execute(
        "SELECT * FROM inventory_transfers WHERE transfer_id = ?",
        (transfer_id,),
    ).fetchone()
    if row is None:
        raise ValueError(f"unknown transfer_id: {transfer_id}")
    if row["state"] != "in_progress":
        raise ValueError(f"transfer '{transfer_id}' is not in_progress (state={row['state']})")

    # Recheck staging path safety, withdrawal, revocation, new scope, and metadata revision mid-transfer.
    staging_path = _recheck_staged_transfer(store, row, for_commit=False)

    offset = int(args.get("offset", row["next_offset"]))
    if offset < 0 or offset > row["expected_size"]:
        raise ValueError(f"chunk offset {offset} out of bounds [0, {row['expected_size']}]")
    if offset != row["next_offset"]:
        raise ValueError(f"expected sequential resume offset {row['next_offset']}, got {offset}")

    if args.get("read_from_source") is True:
        src_path = Path(row["source_path"])
        if not src_path.exists():
            raise ValueError("source file unavailable during chunked transfer")
        read_len = int(args.get("length") or row["chunk_size"])
        with src_path.open("rb") as fh:
            fh.seek(offset)
            chunk_bytes = fh.read(read_len)
    else:
        data_b64 = _require_nonempty_str(args.get("data_b64"), "data_b64")
        chunk_bytes = base64.b64decode(data_b64, validate=True)

    new_offset = offset + len(chunk_bytes)
    if new_offset > row["expected_size"]:
        raise ValueError(f"chunk exceeds expected_size ({new_offset} > {row['expected_size']})")

    staging_path.parent.mkdir(parents=True, exist_ok=True)
    mode = "r+b" if staging_path.exists() else "wb"
    with staging_path.open(mode) as fh:
        fh.seek(offset)
        fh.write(chunk_bytes)
        fh.flush()
        os.fsync(fh.fileno())

    now = _now_iso()
    with store.transaction():
        store.db.execute(
            "UPDATE inventory_transfers SET bytes_received = ?, next_offset = ?, updated_at = ? WHERE transfer_id = ?",
            (new_offset, new_offset, now, transfer_id),
        )

    return {
        "transfer_id": transfer_id,
        "bytes_received": new_offset,
        "next_offset": new_offset,
        "expected_size": row["expected_size"],
        "complete": new_offset == row["expected_size"],
        "dest_published": False,
    }


def _op_transfer_commit(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    _ensure_schema(store)
    _require_not_recovery_held(store)
    transfer_id = _require_nonempty_str(args.get("transfer_id"), "transfer_id")
    row = store.db.execute(
        "SELECT * FROM inventory_transfers WHERE transfer_id = ?",
        (transfer_id,),
    ).fetchone()
    if row is None:
        raise ValueError(f"unknown transfer_id: {transfer_id}")
    if row["state"] != "in_progress":
        raise ValueError(f"cannot commit transfer '{transfer_id}' in state '{row['state']}'")

    dest_path = Path(row["dest_path"])
    now = _now_iso()

    # Recheck latest target rights, withdrawal, revocation, scope, source metadata revision, and destination before commit!
    staging_path = _recheck_staged_transfer(store, row, for_commit=True)

    if not staging_path.exists():
        raise ValueError(f"staged file missing for transfer '{transfer_id}'")

    # Verify complete byte length AND SHA-256 before publishing!
    staged_sha, staged_size = _sha256_file(staging_path)
    if staged_size != row["expected_size"] or not hmac.compare_digest(staged_sha, row["expected_sha256"]):
        raise ValueError(
            f"transfer integrity check failed before publish: expected {row['expected_size']}/{row['expected_sha256']}, "
            f"staged {staged_size}/{staged_sha}; partial/corrupt copy NOT published"
        )

    # Recheck destination for concurrent divergence during the transfer!
    cur_dest_digest: str | None = _sha256_file(dest_path)[0] if (dest_path.exists() and dest_path.is_file()) else None
    if cur_dest_digest != row["dest_initial_digest"]:
        _safe_unlink_staging(store, row["staging_path"])
        conflict = _record_conflict(
            store,
            project_id=row["project_id"],
            asset_id=row["asset_id"],
            source_location_id=row["source_location_id"],
            dest_location_id=row["dest_location_id"],
            source_path=row["source_path"],
            dest_path=row["dest_path"],
            source_digest=staged_sha,
            dest_digest=str(cur_dest_digest),
            base_digest=row["base_digest"],
            reason="destination modified concurrently during chunked transfer; preserved both versions",
        )
        with store.transaction():
            store.db.execute(
                "UPDATE inventory_transfers SET state = 'conflict_aborted', updated_at = ? WHERE transfer_id = ?",
                (now, transfer_id),
            )
        return {
            "status": "conflict_divergent",
            "transfer_id": transfer_id,
            "conflict_id": conflict["conflict_id"],
            "dest_published": False,
            "preserved_both": True,
        }

    # Atomic publish to destination via sibling temp file + os.replace.
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    dest_tmp = dest_path.parent / f".{dest_path.name}.{uuid4().hex}.tmp"
    try:
        shutil.copyfile(staging_path, dest_tmp)
        with dest_tmp.open("rb") as fh:
            os.fsync(fh.fileno())
        os.replace(dest_tmp, dest_path)
    finally:
        if dest_tmp.exists():
            dest_tmp.unlink(missing_ok=True)
    _safe_unlink_staging(store, row["staging_path"])

    src_origin_chain = json.loads(row["origin_chain_json"])
    origin_chain = list(dict.fromkeys([*src_origin_chain, row["dest_location_id"]]))
    with store.transaction():
        store.db.execute(
            "UPDATE inventory_transfers SET state = 'committed', updated_at = ? WHERE transfer_id = ?",
            (now, transfer_id),
        )
        # Update echo/loop guard watermarks on BOTH endpoints.
        # Dest records the full origin_chain (including source) so echoing back to source or an ancestor is suppressed.
        store.db.execute(
            """
            INSERT INTO inventory_sync_guard (
                guard_key, asset_id, location_id, normalized_path,
                last_verified_digest, last_transfer_id, last_source_location_id, origin_chain_json, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(guard_key) DO UPDATE SET asset_id=excluded.asset_id,
                location_id=excluded.location_id,normalized_path=excluded.normalized_path,
                last_verified_digest=excluded.last_verified_digest,last_transfer_id=excluded.last_transfer_id,
                last_source_location_id=excluded.last_source_location_id,origin_chain_json=excluded.origin_chain_json,
                updated_at=excluded.updated_at
            """,
            (
                _guard_key(row["asset_id"], row["dest_location_id"]),
                row["asset_id"],
                row["dest_location_id"],
                str(dest_path),
                staged_sha,
                transfer_id,
                row["source_location_id"],
                json.dumps(origin_chain),
                now,
            ),
        )
        # Source records its own pre-dest chain so re-running source->dest detects unchanged bytes instead of a self-loop.
        store.db.execute(
            """
            INSERT INTO inventory_sync_guard (
                guard_key, asset_id, location_id, normalized_path,
                last_verified_digest, last_transfer_id, last_source_location_id, origin_chain_json, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(guard_key) DO UPDATE SET asset_id=excluded.asset_id,
                location_id=excluded.location_id,normalized_path=excluded.normalized_path,
                last_verified_digest=excluded.last_verified_digest,last_transfer_id=excluded.last_transfer_id,
                last_source_location_id=excluded.last_source_location_id,origin_chain_json=excluded.origin_chain_json,
                updated_at=excluded.updated_at
            """,
            (
                _guard_key(row["asset_id"], row["source_location_id"]),
                row["asset_id"],
                row["source_location_id"],
                row["source_path"],
                staged_sha,
                transfer_id,
                row["source_location_id"],
                json.dumps(src_origin_chain),
                now,
            ),
        )

    # Update asset metadata with newly synchronized destination location (still NOT independent backup!).
    asset_rec = store.get(row["project_id"], "inventory.asset", row["asset_id"])
    if asset_rec is not None:
        ad = json.loads(json.dumps(asset_rec["data"]))
        locs = [l for l in ad.get("locations") or [] if l.get("location_id") != row["dest_location_id"]]
        locs.append({
            "location_id": row["dest_location_id"],
            "machine_id": row["target_device_id"],
            "path": str(dest_path),
            "role": "replica",
            "digest": staged_sha,
            "size": staged_size,
            "available": True,
            "last_verified": now,
        })
        ad["locations"] = locs
        prot, indep = _infer_protection_status(locs, None if ad.get("protection_source") != "owner" else ad.get("protection_status"))
        ad["protection_status"] = prot
        ad["independently_backed_up"] = indep
        store.put(
            row["project_id"],
            "inventory.asset",
            row["asset_id"],
            ad,
            expected=asset_rec["revision"],
            request_id=f"xfercommit-{transfer_id}",
        )

    return {
        "status": "committed",
        "transfer_id": transfer_id,
        "dest_path": str(dest_path),
        "digest": staged_sha,
        "size": staged_size,
        "dest_published": True,
        "independently_backed_up": False,
        "origin_chain": origin_chain,
    }


def _op_transfer_abort(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    _ensure_schema(store)
    transfer_id = _require_nonempty_str(args.get("transfer_id"), "transfer_id")
    row = store.db.execute(
        "SELECT * FROM inventory_transfers WHERE transfer_id = ?",
        (transfer_id,),
    ).fetchone()
    if row is None:
        raise ValueError(f"unknown transfer_id: {transfer_id}")
    _abort_staged_transfer(store, transfer_id, row["staging_path"], "aborted")
    return {"transfer_id": transfer_id, "state": "aborted", "dest_published": False}


def _op_transfer_status(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    _ensure_schema(store)
    transfer_id = _require_nonempty_str(args.get("transfer_id"), "transfer_id")
    row = store.db.execute(
        "SELECT * FROM inventory_transfers WHERE transfer_id = ?",
        (transfer_id,),
    ).fetchone()
    if row is None:
        raise ValueError(f"unknown transfer_id: {transfer_id}")
    return {
        "transfer_id": row["transfer_id"],
        "project_id": row["project_id"],
        "asset_id": row["asset_id"],
        "state": row["state"],
        "bytes_received": row["bytes_received"],
        "next_offset": row["next_offset"],
        "expected_size": row["expected_size"],
        "expected_sha256": row["expected_sha256"],
        "staged_exists": Path(row["staging_path"]).exists(),
        "dest_published": row["state"] == "committed",
        "updated_at": row["updated_at"],
    }


def _op_sync_run(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    _ensure_schema(store)
    _require_not_recovery_held(store)
    rule_id = args.get("rule_id")
    project_id = args.get("project_id")
    reverse = bool(args.get("reverse", False))
    max_chunks = args.get("max_chunks")
    if max_chunks is not None and (not isinstance(max_chunks, int) or max_chunks <= 0):
        raise ValueError("max_chunks must be a positive integer")

    if rule_id is not None:
        project_id = _require_nonempty_str(project_id, "project_id")
        rule_rec = store.get(project_id, "inventory.sync_rule", str(rule_id))
        if rule_rec is None:
            raise ValueError(f"unknown sync rule '{rule_id}' in project '{project_id}'")
        rule = rule_rec["data"]
        if reverse and rule["direction"] != "bidirectional":
            raise ValueError(f"sync rule '{rule_id}' is one_way and cannot run in reverse")
        start_args = {
            "rule_id": rule["rule_id"],
            "project_id": rule["project_id"],
            "asset_id": rule["asset_id"],
            "source_location_id": rule["dest_location_id"] if reverse else rule["source_location_id"],
            "dest_location_id": rule["source_location_id"] if reverse else rule["dest_location_id"],
            "source_path": rule["dest_path"] if reverse else rule["source_path"],
            "dest_path": rule["source_path"] if reverse else rule["dest_path"],
            "chunk_size": args.get("chunk_size") or rule["chunk_size"],
            "target_device_id": args.get("target_device_id") or rule["target_device_id"],
            "source_device_id": args.get("source_device_id") or rule.get("source_device_id") or store.device_id,
            "destination_scope": args.get("destination_scope") if "destination_scope" in args else rule.get("destination_scope"),
            "base_digest": args.get("base_digest"),
            "transfer_id": args.get("transfer_id"),
            "origin_chain": args.get("origin_chain"),
        }
    else:
        start_args = dict(args)

    # Auto-resume any existing in-progress transfer for this rule/asset/path if transfer_id not supplied.
    if not start_args.get("transfer_id") and rule_id is not None:
        ex_row = store.db.execute(
            """
            SELECT transfer_id FROM inventory_transfers
            WHERE rule_id = ? AND source_location_id = ? AND dest_location_id = ? AND state = 'in_progress'
            ORDER BY created_at DESC LIMIT 1
            """,
            (rule_id, start_args["source_location_id"], start_args["dest_location_id"]),
        ).fetchone()
        if ex_row is not None:
            start_args["transfer_id"] = ex_row["transfer_id"]

    start_res = _op_transfer_start(store, start_args)
    if start_res["status"] not in ("in_progress", "resumed"):
        return start_res

    transfer_id = start_res["transfer_id"]
    chunks_sent = 0
    while True:
        st = _op_transfer_status(store, {"transfer_id": transfer_id})
        if st["next_offset"] >= st["expected_size"]:
            break
        if max_chunks is not None and chunks_sent >= max_chunks:
            return {
                "status": "interrupted",
                "transfer_id": transfer_id,
                "chunks_sent": chunks_sent,
                "bytes_received": st["bytes_received"],
                "next_offset": st["next_offset"],
                "expected_size": st["expected_size"],
                "dest_published": False,
            }
        _op_transfer_chunk(store, {"transfer_id": transfer_id, "read_from_source": True})
        chunks_sent += 1

    commit_res = _op_transfer_commit(store, {"transfer_id": transfer_id})
    commit_res["chunks_sent"] = chunks_sent
    return commit_res


def _op_conflict_list(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    _ensure_schema(store)
    project_id = args.get("project_id")
    status = args.get("status", "unresolved")
    items = []
    for rec in store.list(project_id=project_id, kind="inventory.conflict"):
        d = rec["data"]
        if status is not None and d.get("status") != status:
            continue
        items.append({"revision": rec["revision"], **d})
    return {"conflicts": items, "count": len(items)}


def _op_conflict_resolve(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    _ensure_schema(store)
    project_id = _require_nonempty_str(args.get("project_id"), "project_id")
    conflict_id = _require_nonempty_str(args.get("conflict_id"), "conflict_id")
    resolution = _require_nonempty_str(args.get("resolution"), "resolution")
    if resolution not in ("keep_source", "keep_dest", "keep_both_renamed"):
        raise ValueError("resolution must be 'keep_source', 'keep_dest', or 'keep_both_renamed'")
    expected_src = _require_nonempty_str(args.get("expected_source_digest"), "expected_source_digest")
    expected_dst = _require_nonempty_str(args.get("expected_dest_digest"), "expected_dest_digest")
    request_id = str(args.get("request_id") or f"confres-{uuid4().hex}")

    rec = store.get(project_id, "inventory.conflict", conflict_id)
    if rec is None:
        raise ValueError(f"unknown conflict_id '{conflict_id}' in project '{project_id}'")
    c = json.loads(json.dumps(rec["data"]))
    if c.get("status") != "unresolved":
        raise ValueError(f"conflict '{conflict_id}' is already resolved")

    src_path = Path(c["source_path"])
    dst_path = Path(c["dest_path"])
    cur_src_sha = _sha256_file(src_path)[0] if src_path.exists() else None
    cur_dst_sha = _sha256_file(dst_path)[0] if dst_path.exists() else None
    if cur_src_sha != expected_src or cur_dst_sha != expected_dst:
        raise ValueError("stale conflict resolution rejected: file contents changed since conflict was reviewed")

    copied_conflict_path: str | None = None
    now = _now_iso()
    if resolution == "keep_source":
        tmp = dst_path.parent / f".{dst_path.name}.{uuid4().hex}.tmp"
        shutil.copyfile(src_path, tmp)
        os.replace(tmp, dst_path)
        winning_digest = cur_src_sha
    elif resolution == "keep_dest":
        tmp = src_path.parent / f".{src_path.name}.{uuid4().hex}.tmp"
        shutil.copyfile(dst_path, tmp)
        os.replace(tmp, src_path)
        winning_digest = cur_dst_sha
    else:
        alt_path = dst_path.parent / f"{dst_path.stem}.conflict-{conflict_id[:8]}{dst_path.suffix}"
        shutil.copyfile(src_path, alt_path)
        copied_conflict_path = str(alt_path)
        winning_digest = cur_dst_sha

    if resolution in ("keep_source", "keep_dest") and winning_digest:
        with store.transaction():
            for loc_id, p in ((c["source_location_id"], src_path), (c["dest_location_id"], dst_path)):
                store.db.execute(
                    """
                    INSERT INTO inventory_sync_guard (
                        guard_key, asset_id, location_id, normalized_path,
                        last_verified_digest, last_transfer_id, last_source_location_id, origin_chain_json, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(guard_key) DO UPDATE SET asset_id=excluded.asset_id,
                        location_id=excluded.location_id,normalized_path=excluded.normalized_path,
                        last_verified_digest=excluded.last_verified_digest,last_transfer_id=excluded.last_transfer_id,
                        last_source_location_id=excluded.last_source_location_id,origin_chain_json=excluded.origin_chain_json,
                        updated_at=excluded.updated_at
                    """,
                    (
                        _guard_key(c["asset_id"], loc_id),
                        c["asset_id"],
                        loc_id,
                        str(p),
                        winning_digest,
                        f"resolve-{conflict_id}",
                        loc_id,
                        json.dumps([c["source_location_id"], c["dest_location_id"]]),
                        now,
                    ),
                )

    c["status"] = "resolved"
    c["resolution"] = resolution
    c["resolved_at"] = now
    c["copied_conflict_path"] = copied_conflict_path
    new_rec = store.put(
        project_id,
        "inventory.conflict",
        conflict_id,
        c,
        expected=rec["revision"],
        request_id=request_id,
    )
    return {
        "conflict_id": conflict_id,
        "status": "resolved",
        "resolution": resolution,
        "copied_conflict_path": copied_conflict_path,
        "revision": new_rec["revision"],
    }


_HANDLERS = {
    "inventory.location.register": _op_location_register,
    "inventory.location.remove": _op_location_remove,
    "inventory.location.discover": _op_location_discover,
    "inventory.asset.upsert": _op_asset_upsert,
    "inventory.asset.get": _op_asset_get,
    "inventory.asset.list": _op_asset_list,
    "inventory.asset.remove": _op_asset_remove,
    "inventory.asset.set_authoritative": _op_asset_set_authoritative,
    "inventory.policy.set": _op_policy_set,
    "inventory.project.view": _op_project_view,
    "inventory.project.export": _op_project_export,
    "inventory.global.view": _op_global_view,
    "inventory.health": _op_health,
    "inventory.sync.configure": _op_sync_configure,
    "inventory.sync.run": _op_sync_run,
    "inventory.transfer.start": _op_transfer_start,
    "inventory.transfer.chunk": _op_transfer_chunk,
    "inventory.transfer.commit": _op_transfer_commit,
    "inventory.transfer.abort": _op_transfer_abort,
    "inventory.transfer.status": _op_transfer_status,
    "inventory.conflict.list": _op_conflict_list,
    "inventory.conflict.resolve": _op_conflict_resolve,
}


def handle(store: Any, op: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
    """Dispatch an ``inventory.*`` operation against ``store`` and return a JSON-safe dict."""
    if not isinstance(op, str) or not op.startswith("inventory."):
        raise ValueError(f"unsupported inventory operation: {op!r}")
    fn = _HANDLERS.get(op)
    if fn is None:
        raise ValueError(f"unknown inventory operation: {op}")
    if args is None:
        payload: dict[str, Any] = {}
    elif isinstance(args, dict):
        payload = dict(args)
    else:
        raise ValueError("args must be a dict or None")
    return fn(store, payload)
