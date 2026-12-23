"""Production offline portfolio importer, independent verifier, and rollback helper.

Imports official legacy portfolio project dicts and standard reconciliation envelopes
from cloud and local workspace origins directly into a MAVEN ``Store`` offline:
- Never weakens or bypasses synthetic guards in ``migration.py`` or ``legacy.py``.
- Never touches ``migration_manifests`` or ``maven_rehearsal``, so a production ``Store``
  is not permanently trapped in ``recovery.held(store) == True``.
- Validates all projects, origins, and standard reconciliation envelopes strictly before
  writing (fail closed on secrets, malformed inputs, or unknown project claims).
- Applies erasure tombstones before live data (tombstone always wins).
- Deduplicates complete histories across origins, preserves local-only records, resolves
  multi-origin edits strictly by proved ancestry (``reconcile_records.accept_change``)
  with no last-write-wins, and retains ambiguous branches and unknown priorities privately
  in local ``portfolio_import_holds`` (never in ``hm_revisions`` or ``hm_search``).
- Verifies imports independently via read-back and provides deterministic offline
  rollback export, encrypted lossless supplement verification, and isolated apply.
"""
from __future__ import annotations

from dataclasses import dataclass
import hmac
import json
from pathlib import Path
from typing import Any
from uuid import uuid4

from tools import reconcile_records

from . import legacy, migration, peer_revision, portfolio, recovery

FORMAT_VERSION = 1

_ENVELOPE_KEYS = frozenset({"project_id", "origin", "record", "history"})
_TOMBSTONE_ERASE_KINDS = (
    "task",
    "knowledge",
    "execution_grant",
    "secret_reference_legacy",
    "workspace_pending",
)


@dataclass
class _Branch:
    eq_key: tuple[str, frozenset[str]]
    envelope: dict[str, Any]
    envelope_digest: str
    origins: list[str]
    duplicate_copies: int


def _require_store(store: Any) -> None:
    required_attrs = ("db", "root", "device_id", "put", "get", "list", "erase", "transaction", "permitted")
    missing = [attr for attr in required_attrs if not hasattr(store, attr)]
    if missing:
        raise ValueError(f"store is missing required MAVEN Store interface attributes: {', '.join(missing)}")


def _require_rehearsal_id(rehearsal_id: Any) -> str:
    val = migration._require_nonempty_str(rehearsal_id, "rehearsal_id")
    if "\x00" in val:
        raise ValueError("rehearsal_id must not contain NUL bytes")
    return val


def _require_uuid(value: Any, name: str) -> str:
    try:
        return reconcile_records.record_uuid(value)
    except ValueError:
        raise ValueError(f"{name} must be a canonical lowercase UUID: {value!r}") from None


def _require_origin(value: Any, name: str = "envelope.origin") -> str:
    if value == "cloud":
        return "cloud"
    return _require_uuid(value, name)


def _check_safe_output_path(path_value: Any, name: str, *, store_root: Path | None = None) -> Path:
    raw = migration._require_nonempty_str(path_value, name)
    norm = raw.replace("\\", "/")
    for marker in migration._LIVE_PATH_MARKERS:
        if marker in norm:
            raise ValueError(f"path '{raw}' appears to target a forbidden live credential/profile location")
    resolved = Path(raw).expanduser().resolve()
    if store_root is not None:
        sroot = store_root.resolve()
        if resolved == sroot or sroot in resolved.parents:
            raise ValueError(f"{name} must be outside store.root")
    return resolved


def _ensure_schema(store: Any) -> None:
    """Create strictly local private tables without touching migration_manifests or maven_rehearsal."""
    db = store.db
    with store.transaction():
        db.execute(
            """
            CREATE TABLE IF NOT EXISTS portfolio_import_runs (
                rehearsal_id TEXT PRIMARY KEY,
                summary_json TEXT NOT NULL,
                verified INTEGER NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        db.execute(
            """
            CREATE TABLE IF NOT EXISTS portfolio_import_records (
                rehearsal_id TEXT NOT NULL,
                legacy_key TEXT NOT NULL,
                record_digest TEXT NOT NULL,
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
            CREATE TABLE IF NOT EXISTS portfolio_import_holds (
                hold_id TEXT PRIMARY KEY,
                rehearsal_id TEXT NOT NULL,
                project_id TEXT NOT NULL,
                record_id TEXT NOT NULL,
                legacy_key TEXT NOT NULL,
                hold_digest TEXT NOT NULL,
                kind TEXT NOT NULL,
                reason TEXT NOT NULL,
                origins_json TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                created_at TEXT NOT NULL,
                UNIQUE (rehearsal_id, legacy_key, hold_digest)
            )
            """
        )
        db.execute(
            """
            CREATE TABLE IF NOT EXISTS portfolio_import_erasures (
                rehearsal_id TEXT NOT NULL,
                project_id TEXT NOT NULL,
                kind TEXT NOT NULL,
                record_id TEXT NOT NULL,
                tag TEXT NOT NULL,
                source TEXT NOT NULL,
                created_at TEXT NOT NULL,
                PRIMARY KEY (project_id, kind, record_id)
            )
            """
        )
        db.execute(
            """
            CREATE TABLE IF NOT EXISTS portfolio_import_rollbacks (
                rollback_id TEXT PRIMARY KEY,
                rehearsal_id TEXT NOT NULL,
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


def _canonicalize_envelope(envelope: dict[str, Any]) -> dict[str, Any]:
    """Return a deep-copied standard reconciliation envelope with deterministically ordered history."""
    rec = json.loads(json.dumps(envelope["record"]))
    raw_history = envelope["history"]
    if not raw_history:
        return {"record": rec, "history": []}
    entries_by_digest: dict[str, dict[str, Any]] = {}
    for entry in raw_history:
        copied = json.loads(json.dumps(entry))
        entries_by_digest[reconcile_records.digest(copied)] = copied
    ordered = sorted(
        entries_by_digest,
        key=lambda key: (entries_by_digest[key]["record"]["written_at"], key),
    )
    return {"record": rec, "history": [entries_by_digest[k] for k in ordered]}


def _envelope_eq_key(envelope: dict[str, Any]) -> tuple[str, frozenset[str]]:
    rec_digest = reconcile_records.digest(envelope["record"])
    hist_digests = frozenset(reconcile_records.digest(entry) for entry in envelope["history"])
    return rec_digest, hist_digests


def _can_descend(previous: dict[str, Any], incoming: dict[str, Any]) -> bool:
    try:
        reconcile_records.accept_change(previous, incoming)
    except ValueError:
        return False
    return True


def _strictly_descends(ancestor: dict[str, Any], descendant: dict[str, Any]) -> bool:
    """True iff ``descendant`` proves it descends from ``ancestor`` and not vice versa."""
    return _can_descend(ancestor, descendant) and not _can_descend(descendant, ancestor)


def _validate_inputs(
    projects: Any,
    envelopes: Any,
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]], list[dict[str, Any]]]:
    """Strictly validate all official portfolio projects and standard reconciliation envelopes."""
    if not isinstance(projects, list):
        raise ValueError("projects must be a list of official portfolio project dicts")
    if not isinstance(envelopes, list):
        raise ValueError("envelopes must be a list of reconciliation envelope dicts")

    normalized_projects: list[dict[str, Any]] = []
    projects_by_id: dict[str, dict[str, Any]] = {}
    project_digests: dict[str, str] = {}

    for idx, proj in enumerate(projects):
        if not isinstance(proj, dict):
            raise ValueError(f"projects[{idx}] must be a dict")
        migration._check_no_secrets(proj, context=f"projects[{idx}]")
        pid = _require_uuid(proj.get("id"), f"projects[{idx}].id")

        raw_label = proj.get("label") if "label" in proj else proj.get("title")
        if not isinstance(raw_label, str) or not raw_label.strip() or "\x00" in raw_label:
            raise ValueError(f"projects[{idx}] ({pid}) must have a non-empty label")

        raw_desc = proj.get("description", "")
        if raw_desc is None:
            raw_desc = ""
        if not isinstance(raw_desc, str) or "\x00" in raw_desc:
            raise ValueError(f"projects[{idx}] ({pid}) description must be a string")

        raw_state = proj.get("state", "active")
        if not isinstance(raw_state, str) or not raw_state.strip():
            raise ValueError(f"projects[{idx}] ({pid}) state must be a non-empty string")

        is_nexus = proj.get("is_nexus", False)
        if type(is_nexus) is not bool:
            raise ValueError(f"projects[{idx}] ({pid}) is_nexus must be a boolean")

        raw_workspaces = proj.get("workspaces", [])
        if raw_workspaces is None:
            raw_workspaces = []
        if not isinstance(raw_workspaces, list):
            raise ValueError(f"projects[{idx}] ({pid}) workspaces must be a list")

        norm_ws: list[dict[str, Any]] = []
        for w_idx, ws in enumerate(raw_workspaces):
            if not isinstance(ws, dict):
                raise ValueError(f"projects[{idx}].workspaces[{w_idx}] must be a dict")
            ws_id = _require_uuid(ws.get("id"), f"projects[{idx}].workspaces[{w_idx}].id")
            ws_path = ws.get("path")
            if not isinstance(ws_path, str) or not ws_path.strip() or "\x00" in ws_path:
                raise ValueError(f"projects[{idx}].workspaces[{w_idx}] ({ws_id}) must have a non-empty path")
            machine_id = ws.get("machine_id", "")
            if machine_id is None:
                machine_id = ""
            if not isinstance(machine_id, str) or "\x00" in machine_id:
                raise ValueError(f"projects[{idx}].workspaces[{w_idx}] machine_id must be a string")
            norm_ws.append({
                "id": ws_id,
                "machine_id": machine_id,
                "path": ws_path,
                "attached_at": ws.get("attached_at"),
                "last_sync": ws.get("last_sync"),
                "last_reconcile": ws.get("last_reconcile"),
                "status": ws.get("status"),
                "pending": ws.get("pending"),
            })

        norm_proj = {
            "id": pid,
            "label": raw_label,
            "description": raw_desc,
            "state": raw_state,
            "revision": proj.get("revision"),
            "is_nexus": is_nexus,
            "workspaces": norm_ws,
        }
        p_digest = migration._sha256_bytes(migration._canonical_bytes(norm_proj))
        if pid in project_digests:
            if not hmac.compare_digest(project_digests[pid], p_digest):
                raise ValueError(f"conflicting duplicate project entry for project_id {pid}")
            continue
        project_digests[pid] = p_digest
        projects_by_id[pid] = norm_proj
        normalized_projects.append(norm_proj)

    if sum(p['is_nexus'] and p['state'] != 'archived' for p in normalized_projects) > 1:
        raise ValueError("Multiple current Nexus bindings")
    validated_envelopes: list[dict[str, Any]] = []
    for idx, env_item in enumerate(envelopes):
        if not isinstance(env_item, dict):
            raise ValueError(f"envelopes[{idx}] must be a dict")
        if set(env_item.keys()) != _ENVELOPE_KEYS:
            raise ValueError(
                f"envelopes[{idx}] must contain exact keys {sorted(_ENVELOPE_KEYS)}; "
                f"got {sorted(env_item.keys())}"
            )
        pid = _require_uuid(env_item.get("project_id"), f"envelopes[{idx}].project_id")
        if pid not in projects_by_id:
            raise ValueError(
                f"envelopes[{idx}] references project_id {pid!r} not present in official projects list"
            )
        origin = _require_origin(env_item.get("origin"), f"envelopes[{idx}].origin")
        std_env = {"record": env_item["record"], "history": env_item["history"]}
        # Actual credential rejection and wire/schema validation by reconcile_records remain fatal.
        reconcile_records.validate_project_envelope(std_env, pid, strict_current=False)
        canon_env = _canonicalize_envelope(std_env)
        env_digest = reconcile_records.digest(canon_env)

        forbidden_keys, has_pem = migration._scan_no_secrets(canon_env)
        if has_pem:
            raise ValueError(f"private key material is forbidden in envelopes[{idx}]")
        if forbidden_keys:
            # _check_no_secrets forbidden key ONLY in an otherwise valid envelope:
            # discard raw flagged payload immediately and retain only redacted metadata + digest.
            validated_envelopes.append({
                "project_id": pid,
                "origin": origin,
                "record_id": canon_env["record"]["id"],
                "envelope": None,
                "envelope_digest": env_digest,
                "written_at": canon_env["record"]["written_at"],
                "record_kind": canon_env["record"].get("kind"),
                "history_count": len(canon_env["history"]),
                "forbidden_keys": forbidden_keys,
            })
        else:
            validated_envelopes.append({
                "project_id": pid,
                "origin": origin,
                "record_id": canon_env["record"]["id"],
                "envelope": canon_env,
                "envelope_digest": env_digest,
                "written_at": canon_env["record"]["written_at"],
                "record_kind": canon_env["record"].get("kind"),
                "history_count": len(canon_env["history"]),
                "forbidden_keys": [],
            })

    return normalized_projects, projects_by_id, validated_envelopes


def _resolve_bucket(
    project_id: str,
    record_id: str,
    items: list[dict[str, Any]],
) -> dict[str, Any]:
    """Resolve all origin envelopes for one ``(project_id, record_id)`` without last-write-wins."""
    tombstones = [
        it for it in items
        if it["envelope"] is not None and it["envelope"]["record"].get("erased") is True
    ]
    flagged_items = [it for it in items if it.get("forbidden_keys")]
    live_items = [
        it for it in items
        if it["envelope"] is not None and it["envelope"]["record"].get("erased") is not True
    ]

    all_origins = sorted({it["origin"] for it in items})

    # 1. Tombstone ALWAYS wins, regardless of wall-clock timestamp or number of live copies.
    if tombstones:
        tombstone_origins = sorted({it["origin"] for it in tombstones})
        live_origins = sorted({it["origin"] for it in live_items + flagged_items})
        observed_kinds: set[str] = set()
        for it in live_items:
            lk = it["envelope"]["record"].get("kind")
            ld = it["envelope"]["record"].get("data") or {}
            if lk == "task":
                observed_kinds.add("task")
            elif isinstance(lk, str) and legacy._is_legacy_grant_or_procedure(lk, ld):
                observed_kinds.add("execution_grant")
            elif isinstance(lk, str) and legacy._is_legacy_secret_ref_setting(lk, ld):
                observed_kinds.add("secret_reference_legacy")
            elif lk in legacy._LEGACY_KNOWLEDGE_KINDS:
                observed_kinds.add("knowledge")
        return {
            "status": "tombstone",
            "project_id": project_id,
            "record_id": record_id,
            "origins": all_origins,
            "tombstone_origins": tombstone_origins,
            "superseded_live_origins": live_origins,
            "superseded_live_count": len(live_items) + len(flagged_items),
            "observed_dest_kinds": sorted(observed_kinds),
        }

    # 1b. If ANY origin envelope for this ID was flagged by _check_no_secrets forbidden keys,
    # suppress the ENTIRE affected ID across ALL sources without writing raw flagged material.
    if flagged_items:
        all_forbidden_keys = sorted({k for it in flagged_items for k in it["forbidden_keys"]})
        flagged_origins = sorted({it["origin"] for it in flagged_items})
        redacted_envelopes = [
            {
                "origin": it["origin"],
                "envelope_digest": it["envelope_digest"],
                "written_at": it["written_at"],
                "record_kind": it["record_kind"],
                "history_count": it["history_count"],
                "flagged": bool(it.get("forbidden_keys")),
                "forbidden_keys": list(it.get("forbidden_keys") or []),
            }
            for it in sorted(items, key=lambda x: (x["origin"], x["envelope_digest"]))
        ]
        return {
            "status": "hold",
            "project_id": project_id,
            "record_id": record_id,
            "kind": "forbidden_secret_key",
            "redacted": True,
            "reason": (
                f"forbidden key(s) {all_forbidden_keys} flagged by _check_no_secrets; "
                f"entire record suppressed across origins {all_origins} with redacted hold"
            ),
            "origins": all_origins,
            "payload": {
                "redacted": True,
                "forbidden_keys": all_forbidden_keys,
                "flagged_origins": flagged_origins,
                "origins": all_origins,
                "envelopes": redacted_envelopes,
            },
        }

    # 2. Check for contradictory snapshots from the exact same origin.
    per_origin_keys: dict[str, set[tuple[str, frozenset[str]]]] = {}
    for it in live_items:
        eq = _envelope_eq_key(it["envelope"])
        per_origin_keys.setdefault(it["origin"], set()).add(eq)
    conflicting_same_origin = sorted(o for o, keys in per_origin_keys.items() if len(keys) > 1)
    if conflicting_same_origin:
        return {
            "status": "hold",
            "project_id": project_id,
            "record_id": record_id,
            "kind": "ambiguous_branch",
            "reason": (
                f"conflicting envelopes from the same origin(s) {conflicting_same_origin}; "
                "retained privately as hold (no last-write-wins)"
            ),
            "origins": all_origins,
            "branches": [
                {
                    "origin": it["origin"],
                    "envelope_digest": reconcile_records.digest(it["envelope"]),
                    "written_at": it["envelope"]["record"]["written_at"],
                    "envelope": it["envelope"],
                }
                for it in live_items
            ],
        }

    # 3. Deduplicate identical (record, complete history) envelopes across origins.
    by_eq: dict[tuple[str, frozenset[str]], list[dict[str, Any]]] = {}
    for it in live_items:
        by_eq.setdefault(_envelope_eq_key(it["envelope"]), []).append(it)

    branches: list[_Branch] = []
    total_duplicate_copies = 0
    for eq_key, group in sorted(by_eq.items(), key=lambda kv: (kv[0][0], sorted(kv[0][1]))):
        canon_env = group[0]["envelope"]
        branch_origins = sorted({it["origin"] for it in group})
        dups = len(group) - 1
        total_duplicate_copies += dups
        branches.append(
            _Branch(
                eq_key=eq_key,
                envelope=canon_env,
                envelope_digest=reconcile_records.digest(canon_env),
                origins=branch_origins,
                duplicate_copies=dups,
            )
        )

    is_local_only = "cloud" not in all_origins

    # 4. Single distinct branch after deduplication.
    if len(branches) == 1:
        winner = branches[0]
        resolution = (
            "deduplicated"
            if (len(winner.origins) > 1 or winner.duplicate_copies > 0)
            else ("local_only" if is_local_only else "cloud_only")
        )
        return {
            "status": "resolved",
            "project_id": project_id,
            "record_id": record_id,
            "resolution": resolution,
            "is_local_only": is_local_only,
            "duplicate_copies": total_duplicate_copies,
            "winner": winner,
            "origins": all_origins,
            "winning_origins": winner.origins,
            "superseded_origins": [],
        }

    # 5. Multiple distinct branches: ONLY accept a unique proved descendant (never last-write-wins).
    winners = [
        cand
        for cand in branches
        if all(_strictly_descends(other.envelope, cand.envelope) for other in branches if other is not cand)
    ]
    if len(winners) == 1:
        winner = winners[0]
        superseded_origins = sorted({
            orig
            for other in branches
            if other is not winner
            for orig in other.origins
            if orig not in winner.origins
        })
        return {
            "status": "resolved",
            "project_id": project_id,
            "record_id": record_id,
            "resolution": "proved_descendant",
            "is_local_only": is_local_only,
            "duplicate_copies": total_duplicate_copies,
            "winner": winner,
            "origins": all_origins,
            "winning_origins": winner.origins,
            "superseded_origins": superseded_origins,
        }

    # Ambiguous / divergent / cyclic / unproved branches -> retain privately as hold.
    return {
        "status": "hold",
        "project_id": project_id,
        "record_id": record_id,
        "kind": "ambiguous_branch",
        "reason": (
            f"ambiguous divergent branches across origins {all_origins} with no unique proved descendant; "
            "retained privately as hold (no last-write-wins)"
        ),
        "origins": all_origins,
        "branches": [
            {
                "origins": br.origins,
                "envelope_digest": br.envelope_digest,
                "written_at": br.envelope["record"]["written_at"],
                "envelope": br.envelope,
            }
            for br in branches
        ],
    }


def _convert_resolved_envelope(
    resolved: dict[str, Any],
    *,
    rehearsal_id: str,
) -> dict[str, Any]:
    """Convert one resolved winning reconciliation envelope into a MAVEN record or hold."""
    project_id = resolved["project_id"]
    record_id = resolved["record_id"]
    winner: _Branch = resolved["winner"]
    envelope = winner.envelope
    rec = envelope["record"]
    history = envelope["history"]
    legacy_kind = rec["kind"]
    raw_data = rec["data"]
    env_digest = winner.envelope_digest

    history_versions: list[dict[str, Any]] = []
    parent_revision: str | None = None
    for entry in history:
        hrec = entry["record"]
        h_digest = migration._sha256_bytes(migration._canonical_bytes(hrec))
        history_versions.append({
            "written_at": hrec["written_at"],
            "kind": hrec["kind"],
            "reason": entry["reason"],
            "digest": h_digest,
            "data": json.loads(json.dumps(hrec["data"])),
        })
        parent_revision = h_digest

    provenance = {
        "rehearsal_id": rehearsal_id,
        "resolution": resolved["resolution"],
        "origins": resolved["origins"],
        "winning_origins": resolved["winning_origins"],
        "superseded_origins": resolved["superseded_origins"],
        "legacy_kind": legacy_kind,
        "written_at": rec["written_at"],
        "history_count": len(history_versions),
        "envelope_digest": env_digest,
    }

    base_meta = {
        "legacy_id": record_id,
        "legacy_project_id": project_id,
        "legacy_kind": legacy_kind,
        "legacy_digest": env_digest,
        "legacy_state": None,
        "legacy_priority": None,
        "legacy_parent_revision": parent_revision,
        "base_known": True,
        "speculative_merge_prohibited": False,
        "rehearsal_id": rehearsal_id,
        "origins": resolved["origins"],
    }

    # 1. Historical grant/procedure -> strictly inactive history.
    if legacy._is_legacy_grant_or_procedure(legacy_kind, raw_data):
        grant_data = json.loads(json.dumps(raw_data))
        grant_data["active"] = False
        grant_data["executable"] = False
        grant_data["imported_as_history"] = True
        grant_data["legacy_provenance"] = provenance
        if history_versions:
            grant_data["legacy_history"] = history_versions
        grant_data["_legacy"] = dict(base_meta)
        return {"status": "ok", "dest_kind": "execution_grant", "data": grant_data, "digest": env_digest}

    # 2. Legacy secret catalog reference -> reference-only, never plaintext.
    if legacy._is_legacy_secret_ref_setting(legacy_kind, raw_data):
        ref_data = {
            "key": raw_data.get("key"),
            "scope": raw_data.get("scope", "project"),
            "metadata": json.loads(json.dumps(raw_data.get("value"))) if isinstance(raw_data.get("value"), dict) else None,
            "rebind_required": True,
            "active": False,
            "legacy_provenance": provenance,
            "_legacy": dict(base_meta),
        }
        if history_versions:
            ref_data["legacy_history"] = history_versions
        return {"status": "ok", "dest_kind": "secret_reference_legacy", "data": ref_data, "digest": env_digest}

    # 3. Legacy task -> normalized portfolio task preserving named priority, 5-state bijection, and moved markers.
    if legacy_kind == "task":
        tdata = json.loads(json.dumps(raw_data))
        title = tdata.get("title")
        if not isinstance(title, str) or not title.strip():
            return {
                "status": "hold",
                "kind": "task_invalid",
                "reason": "task record missing non-empty title",
                "payload": {"origins": resolved["origins"], "envelope": envelope},
            }

        raw_state = str(tdata.get("state", "open"))
        if raw_state in migration.LEGACY_TO_MAVEN_STATE:
            canonical_state = raw_state
            display_state = migration.LEGACY_TO_MAVEN_STATE[raw_state]
        elif raw_state in migration.MAVEN_TO_LEGACY_STATE:
            canonical_state = migration.MAVEN_TO_LEGACY_STATE[raw_state]
            display_state = raw_state
        else:
            return {
                "status": "hold",
                "kind": "task_state_unknown",
                "reason": f"ambiguous legacy task state '{raw_state}' held for owner review",
                "payload": {"origins": resolved["origins"], "envelope": envelope},
            }

        priority_absent = "priority" not in tdata
        try:
            norm_prio, orig_prio = migration._normalize_priority(tdata.get("priority"))
        except ValueError as exc:
            return {
                "status": "hold",
                "kind": "task_priority_unknown",
                "reason": str(exc),
                "payload": {"origins": resolved["origins"], "envelope": envelope},
            }

        defaulted_fields: dict[str, Any] = {}
        tdata["state"] = canonical_state
        tdata["display_state"] = display_state
        tdata["priority"] = norm_prio
        if priority_absent:
            defaulted_fields["priority"] = norm_prio
        if orig_prio is not None:
            tdata["legacy_priority"] = orig_prio
        if "owner" not in tdata:
            tdata["owner"] = "owner"
            defaulted_fields["owner"] = "owner"

        if isinstance(tdata.get("reassigned_to"), dict) and tdata["reassigned_to"].get("project_id"):
            if "moved_to" not in tdata:
                tdata["moved_to"] = tdata["reassigned_to"]["project_id"]
                defaulted_fields["moved_to"] = tdata["moved_to"]
            if tdata["reassigned_to"].get("id") and "moved_to_id" not in tdata:
                tdata["moved_to_id"] = tdata["reassigned_to"]["id"]
                defaulted_fields["moved_to_id"] = tdata["moved_to_id"]
        if isinstance(tdata.get("reassigned_from"), dict) and tdata["reassigned_from"].get("project_id"):
            if "origin" not in tdata:
                tdata["origin"] = dict(tdata["reassigned_from"])
                defaulted_fields["origin"] = dict(tdata["reassigned_from"])

        tdata["legacy_provenance"] = provenance
        if history_versions:
            tdata["legacy_history"] = history_versions
        meta = dict(base_meta)
        meta["legacy_state"] = canonical_state
        meta["legacy_priority"] = orig_prio
        meta["normalized_priority"] = norm_prio
        meta["defaulted_fields"] = defaulted_fields
        tdata["_legacy"] = meta
        return {"status": "ok", "dest_kind": "task", "data": tdata, "digest": env_digest}

    # 4. Legacy knowledge kinds -> normalized portfolio 'knowledge' record.
    if legacy_kind in legacy._LEGACY_KNOWLEDGE_KINDS:
        title, body = legacy._synthesize_knowledge_title_and_body(legacy_kind, raw_data, record_id)
        kdata: dict[str, Any] = {
            "title": title,
            "body": body,
            "status": legacy._knowledge_status(legacy_kind, raw_data),
            "legacy_kind": legacy_kind,
            "legacy_fields": json.loads(json.dumps(raw_data)),
            "legacy_provenance": provenance,
            "_legacy": dict(base_meta),
        }
        if history_versions:
            kdata["legacy_history"] = history_versions
        return {"status": "ok", "dest_kind": "knowledge", "data": kdata, "digest": env_digest}

    # 5. Any unknown kind -> fail closed as private hold.
    return {
        "status": "hold",
        "kind": "unsupported_kind",
        "reason": f"unsupported legacy record kind {legacy_kind!r}; retained privately as hold",
        "payload": {"origins": resolved["origins"], "envelope": envelope},
    }


def _record_hold(
    store: Any,
    *,
    rehearsal_id: str,
    project_id: str,
    record_id: str,
    legacy_key: str,
    kind: str,
    reason: str,
    origins: list[str],
    payload: dict[str, Any],
    created_at: str,
) -> dict[str, Any]:
    """Persist a private hold locally in ``portfolio_import_holds`` (idempotent on digest)."""
    hold_digest = migration._sha256_bytes(
        migration._canonical_bytes({
            "legacy_key": legacy_key,
            "kind": kind,
            "reason": reason,
            "origins": origins,
            "payload": payload,
        })
    )
    existing = store.db.execute(
        """
        SELECT hold_id FROM portfolio_import_holds
        WHERE rehearsal_id = ? AND legacy_key = ? AND hold_digest = ?
        """,
        (rehearsal_id, legacy_key, hold_digest),
    ).fetchone()
    if existing is not None:
        hold_id = str(existing["hold_id"])
    else:
        hold_id = f"pihold-{uuid4().hex}"
        with store.transaction():
            store.db.execute(
                """
                INSERT INTO portfolio_import_holds (
                    hold_id, rehearsal_id, project_id, record_id, legacy_key,
                    hold_digest, kind, reason, origins_json, payload_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    hold_id,
                    rehearsal_id,
                    project_id,
                    record_id,
                    legacy_key,
                    hold_digest,
                    kind,
                    reason,
                    json.dumps(origins),
                    json.dumps(payload, sort_keys=True),
                    created_at,
                ),
            )
    return {
        "hold_id": hold_id,
        "project_id": project_id,
        "record_id": record_id,
        "kind": kind,
        "reason": reason,
        "origins": origins,
    }


def _put_idempotent(
    store: Any,
    *,
    rehearsal_id: str,
    legacy_key: str,
    record_digest: str,
    project_id: str,
    dest_kind: str,
    record_id: str,
    data: dict[str, Any],
    request_id: str,
    now: str,
) -> str:
    """Write a converted record to ``store`` honoring the restart/idempotency rule.

    Returns ``"imported"``, ``"skipped_idempotent"``, or ``"erased_filtered"``.
    """
    prev = store.db.execute(
        """
        SELECT record_digest, dest_kind FROM portfolio_import_records
        WHERE rehearsal_id = ? AND legacy_key = ?
        """,
        (rehearsal_id, legacy_key),
    ).fetchone()
    if prev is not None:
        if hmac.compare_digest(str(prev["record_digest"]), record_digest):
            return "skipped_idempotent"
        raise ValueError(
            f"conflicting bytes for previously accepted identity '{legacy_key}' "
            f"(previous digest {prev['record_digest']} != new {record_digest}); investigation required"
        )

    if not store.permitted(project_id, dest_kind, record_id, data=data):
        return "erased_filtered"

    existing = store.get(project_id, dest_kind, record_id)
    if existing is not None:
        existing_meta = (existing.get("data") or {}).get("_legacy")
        existing_digest = existing_meta.get("legacy_digest") if isinstance(existing_meta, dict) else None
        if isinstance(existing_digest, str) and hmac.compare_digest(existing_digest, record_digest):
            with store.transaction():
                store.db.execute(
                    """
                    INSERT INTO portfolio_import_records (
                        rehearsal_id, legacy_key, record_digest,
                        dest_project_id, dest_kind, dest_record_id, imported_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (rehearsal_id, legacy_key, record_digest, project_id, dest_kind, record_id, now),
                )
            return "skipped_idempotent"
        raise ValueError(
            f"destination record '{project_id}/{dest_kind}/{record_id}' already exists with different content; "
            "refusing to overwrite without proved reconciliation"
        )

    store.put(
        project_id,
        dest_kind,
        record_id,
        data,
        expected=None,
        request_id=request_id,
    )
    with store.transaction():
        store.db.execute(
            """
            INSERT INTO portfolio_import_records (
                rehearsal_id, legacy_key, record_digest,
                dest_project_id, dest_kind, dest_record_id, imported_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (rehearsal_id, legacy_key, record_digest, project_id, dest_kind, record_id, now),
        )
    return "imported"


def list_holds(store: Any, *, rehearsal_id: str | None = None) -> list[dict[str, Any]]:
    """Return privately retained import holds from local ``portfolio_import_holds``."""
    _require_store(store)
    _ensure_schema(store)
    if rehearsal_id is not None:
        rid = _require_rehearsal_id(rehearsal_id)
        rows = store.db.execute(
            """
            SELECT hold_id, rehearsal_id, project_id, record_id, legacy_key,
                   kind, reason, origins_json, payload_json, created_at
            FROM portfolio_import_holds
            WHERE rehearsal_id = ?
            ORDER BY project_id, record_id, hold_id
            """,
            (rid,),
        ).fetchall()
    else:
        rows = store.db.execute(
            """
            SELECT hold_id, rehearsal_id, project_id, record_id, legacy_key,
                   kind, reason, origins_json, payload_json, created_at
            FROM portfolio_import_holds
            ORDER BY rehearsal_id, project_id, record_id, hold_id
            """
        ).fetchall()
    return [
        {
            "hold_id": r["hold_id"],
            "rehearsal_id": r["rehearsal_id"],
            "project_id": r["project_id"],
            "record_id": r["record_id"],
            "legacy_key": r["legacy_key"],
            "kind": r["kind"],
            "reason": r["reason"],
            "origins": json.loads(r["origins_json"]),
            "payload": json.loads(r["payload_json"]),
            "created_at": r["created_at"],
        }
        for r in rows
    ]


def verify_portfolio(
    store: Any,
    *,
    projects: list[dict[str, Any]],
    envelopes: list[dict[str, Any]],
    rehearsal_id: str,
) -> dict[str, Any]:
    """Independently read ``store`` and local holds to verify portfolio import fidelity."""
    _require_store(store)
    rid = _require_rehearsal_id(rehearsal_id)
    _ensure_schema(store)
    norm_projects, _, val_envelopes = _validate_inputs(projects, envelopes)

    candidate_records: dict[tuple[str, str, str], dict[str, Any]] = {}
    for rec in store.list():
        candidate_records[(rec["project_id"], rec["kind"], rec["id"])] = rec

    holds_by_key: dict[str, list[dict[str, Any]]] = {}
    for h in list_holds(store, rehearsal_id=rid):
        holds_by_key.setdefault(h["legacy_key"], []).append(h)

    defects: list[dict[str, Any]] = []
    projects_verified = 0
    workspaces_verified = 0
    records_verified = 0
    tombstones_verified = 0
    holds_verified = 0

    # 1. Verify official projects and pending workspaces independently.
    seen_ws_bindings: dict[str, str] = {}
    held_projects: set[str] = set()
    for proj in norm_projects:
        pid = proj["id"]
        proj_key = f"{pid}|project|{pid}"
        if proj["state"] not in portfolio.PROJECT_STATES:
            held_projects.add(pid)
            if proj_key in holds_by_key and (pid, "project", pid) not in candidate_records:
                holds_verified += 1
            else:
                defects.append({"key": proj_key, "defect": "invalid project state was not retained privately as hold"})
            continue

        cand_proj = candidate_records.get((pid, "project", pid))
        if cand_proj is None:
            defects.append({"key": proj_key, "defect": "missing project record in store"})
        else:
            pdata = cand_proj["data"]
            if pdata.get("title") != proj["label"]:
                defects.append({"key": proj_key, "defect": "project title mismatch"})
            if pdata.get("state") != proj["state"]:
                defects.append({"key": proj_key, "defect": "project state mismatch"})
            if not proj["workspaces"]:
                if pdata.get("project_mode") != "knowledge_only" or pdata.get("folderless") is not True:
                    defects.append({"key": proj_key, "defect": "folderless project not mapped to knowledge_only"})
            projects_verified += 1

        for ws in proj["workspaces"]:
            ws_id = ws["id"]
            ws_key = f"{pid}|workspace_pending|{ws_id}"
            bind_key = f"{ws['machine_id'] or store.device_id}:{ws['path']}"
            prior_pid = seen_ws_bindings.get(bind_key)
            if prior_pid is not None and prior_pid != pid:
                if ws_key in holds_by_key and (pid, "workspace_pending", ws_id) not in candidate_records:
                    holds_verified += 1
                else:
                    defects.append({"key": ws_key, "defect": "conflicting workspace binding not held privately"})
                continue
            seen_ws_bindings[bind_key] = pid

            if (pid, "workspace", ws_id) in candidate_records:
                defects.append({"key": ws_key, "defect": "unverified workspace imported as active 'workspace'"})
                continue
            cand_ws = candidate_records.get((pid, "workspace_pending", ws_id))
            if cand_ws is None:
                defects.append({"key": ws_key, "defect": "missing workspace_pending record"})
            else:
                wdata = cand_ws["data"]
                if wdata.get("active") is not False or wdata.get("status") != "pending_rebind":
                    defects.append({"key": ws_key, "defect": "workspace_pending not kept inactive/pending_rebind"})
                workspaces_verified += 1

    # 2. Group envelopes by (project_id, record_id) and verify every resolution independently.
    buckets: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for item in val_envelopes:
        buckets.setdefault((item["project_id"], item["record_id"]), []).append(item)

    for (pid, rec_id), items in sorted(buckets.items()):
        resolved = _resolve_bucket(pid, rec_id, items)
        lkey = f"{pid}|record|{rec_id}"

        if resolved["status"] == "tombstone":
            leaked_kinds = [
                k for k in set(_TOMBSTONE_ERASE_KINDS) | set(resolved["observed_dest_kinds"])
                if (pid, k, rec_id) in candidate_records or store.permitted(pid, k, rec_id)
            ]
            if leaked_kinds:
                defects.append({
                    "key": lkey,
                    "defect": f"tombstoned record leaked or not erased for kinds {sorted(leaked_kinds)}",
                })
            else:
                tombstones_verified += 1
            continue

        if pid in held_projects:
            leaked = [k for k in _TOMBSTONE_ERASE_KINDS if (pid, k, rec_id) in candidate_records]
            if leaked:
                defects.append({"key": lkey, "defect": f"record for held project leaked into store as {leaked}"})
            elif lkey not in holds_by_key:
                defects.append({"key": lkey, "defect": "record for held project missing from private holds"})
            else:
                holds_verified += 1
            continue

        if resolved["status"] == "hold":
            leaked = [k for k in _TOMBSTONE_ERASE_KINDS if (pid, k, rec_id) in candidate_records]
            if leaked:
                defects.append({"key": lkey, "defect": f"held record ({resolved['kind']}) leaked into store as {leaked}"})
            elif lkey not in holds_by_key:
                defects.append({"key": lkey, "defect": f"held record ({resolved['kind']}) missing from private holds"})
            elif resolved.get("redacted"):
                expected_digests = sorted(e["envelope_digest"] for e in resolved["payload"]["envelopes"])
                matched = False
                for h in holds_by_key[lkey]:
                    hp = h.get("payload") or {}
                    actual_digests = sorted(
                        e.get("envelope_digest", "")
                        for e in (hp.get("envelopes") or [])
                        if isinstance(e, dict)
                    )
                    if (
                        h.get("kind") == "forbidden_secret_key"
                        and hp.get("redacted") is True
                        and "branches" not in hp
                        and "envelope" not in hp
                        and actual_digests == expected_digests
                    ):
                        try:
                            migration._check_no_secrets(hp, context=f"redacted hold {lkey}")
                        except ValueError:
                            defects.append({"key": lkey, "defect": "redacted hold payload leaked forbidden secret key"})
                        else:
                            matched = True
                            break
                if matched:
                    holds_verified += 1
                else:
                    defects.append({"key": lkey, "defect": "redacted forbidden-key hold missing expected redacted metadata/digests"})
            else:
                holds_verified += 1
            continue

        converted = _convert_resolved_envelope(resolved, rehearsal_id=rid)
        if converted["status"] == "hold":
            leaked = [k for k in _TOMBSTONE_ERASE_KINDS if (pid, k, rec_id) in candidate_records]
            if leaked:
                defects.append({"key": lkey, "defect": f"held record ({converted['kind']}) leaked into store as {leaked}"})
            elif lkey not in holds_by_key:
                defects.append({"key": lkey, "defect": f"held record ({converted['kind']}) missing from private holds"})
            else:
                holds_verified += 1
            continue

        dest_kind = converted["dest_kind"]
        expected_data = converted["data"]
        if not store.permitted(pid, dest_kind, rec_id, data=expected_data):
            if (pid, dest_kind, rec_id) in candidate_records:
                defects.append({"key": lkey, "defect": "policy-denied record leaked into store"})
            else:
                tombstones_verified += 1
            continue

        cand = candidate_records.get((pid, dest_kind, rec_id))
        if cand is None:
            defects.append({"key": lkey, "defect": f"missing resolved {dest_kind} record in store"})
            continue

        cdata = cand["data"]
        cmeta = cdata.get("_legacy") if isinstance(cdata, dict) else None
        if not isinstance(cmeta, dict) or not hmac.compare_digest(
            str(cmeta.get("legacy_digest", "")), converted["digest"]
        ):
            defects.append({"key": lkey, "defect": "legacy_digest mismatch in imported record"})
            continue

        expected_hist = expected_data.get("legacy_history") or []
        actual_hist = cdata.get("legacy_history") or []
        if len(actual_hist) != len(expected_hist) or [h.get("digest") for h in actual_hist] != [
            h.get("digest") for h in expected_hist
        ]:
            defects.append({"key": lkey, "defect": "legacy_history mismatch in imported record"})

        if dest_kind == "task":
            if cdata.get("title") != expected_data["title"]:
                defects.append({"key": lkey, "defect": "task title mismatch"})
            if cdata.get("state") != expected_data["state"] or cdata.get("display_state") != expected_data["display_state"]:
                defects.append({"key": lkey, "defect": "task state/display_state mismatch"})
            if migration.MAVEN_TO_LEGACY_STATE.get(str(cdata.get("display_state"))) != cdata.get("state"):
                defects.append({"key": lkey, "defect": "task 5-state reverse bijection failed"})
            if type(cdata.get("priority")) is not int or cdata["priority"] != expected_data["priority"]:
                defects.append({"key": lkey, "defect": "task priority mismatch"})
            if expected_data.get("legacy_priority") is not None:
                if (
                    cdata.get("legacy_priority") != expected_data["legacy_priority"]
                    or cmeta.get("legacy_priority") != expected_data["legacy_priority"]
                ):
                    defects.append({"key": lkey, "defect": "original named/string priority was not preserved"})
        elif dest_kind == "knowledge":
            if cdata.get("title") != expected_data["title"] or cdata.get("body") != expected_data["body"]:
                defects.append({"key": lkey, "defect": "knowledge title/body mismatch"})
            if cdata.get("legacy_kind") != expected_data["legacy_kind"]:
                defects.append({"key": lkey, "defect": "knowledge legacy_kind mismatch"})
        elif dest_kind == "execution_grant":
            if cdata.get("active") is not False or cdata.get("executable") is not False:
                defects.append({"key": lkey, "defect": "historical grant became active/executable"})
        elif dest_kind == "secret_reference_legacy":
            if cdata.get("active") is not False or cdata.get("rebind_required") is not True:
                defects.append({"key": lkey, "defect": "secret reference not kept inactive/rebind_required"})

        records_verified += 1

    # 3. Verify portfolio.task_view succeeds cleanly over all imported tasks.
    try:
        tv = portfolio.task_view(store)
        task_view_count = len(tv)
    except Exception as exc:
        task_view_count = -1
        defects.append({"key": "_portfolio", "defect": f"portfolio.task_view failed: {exc}"})

    return {
        "rehearsal_id": rid,
        "passed": len(defects) == 0,
        "projects_verified": projects_verified,
        "workspaces_verified": workspaces_verified,
        "records_verified": records_verified,
        "tombstones_verified": tombstones_verified,
        "holds_verified": holds_verified,
        "task_view_count": task_view_count,
        "recovery_held": recovery.held(store),
        "defects": defects,
    }


def import_portfolio(
    store: Any,
    *,
    projects: list[dict[str, Any]],
    envelopes: list[dict[str, Any]],
    rehearsal_id: str,
) -> dict[str, Any]:
    """Production offline portfolio import from official project dicts and reconciliation envelopes.

    Parameters
    ----------
    store:
        Target MAVEN ``Store`` instance.
    projects:
        Official list of portfolio project dicts (from portfolio registry).
    envelopes:
        List of ``{project_id, origin, record, history}`` dicts where ``origin`` is
        ``"cloud"`` or a canonical lowercase workspace UUID, and ``{record, history}``
        is a standard reconciliation envelope.
    rehearsal_id:
        Non-empty identifier for idempotent restart tracking and private hold scoping.

    Returns
    -------
    dict[str, Any]
        JSON-serializable aggregate report including ``held`` (int), counts by disposition,
        independent ``verification`` results, and ``recovery_held`` status.
    """
    _require_store(store)
    rid = _require_rehearsal_id(rehearsal_id)
    # Strictly validate ALL inputs BEFORE creating tables or mutating store.
    norm_projects, _, val_envelopes = _validate_inputs(projects, envelopes)
    _ensure_schema(store)

    now = migration._now_iso()
    request_base = f"pi-{rid}-{uuid4().hex[:8]}"

    # Group envelopes by (project_id, record_id) and resolve deterministically before writing.
    buckets: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for item in val_envelopes:
        buckets.setdefault((item["project_id"], item["record_id"]), []).append(item)

    resolutions = [
        _resolve_bucket(pid, rec_id, items)
        for (pid, rec_id), items in sorted(buckets.items())
    ]

    tombstones_count = 0
    tombstones_superseded_live = 0
    deduplicated_count = 0
    local_only_count = 0
    proved_descendants_count = 0
    projects_imported = 0
    workspaces_pending_imported = 0
    records_imported = 0
    tasks_imported = 0
    knowledge_imported = 0
    grants_inert_imported = 0
    secret_refs_imported = 0
    skipped_idempotent = 0
    erased_filtered = 0
    redacted_holds_count = 0
    holds_summary: list[dict[str, Any]] = []

    # Step 1: Enforce ALL tombstone erasure controls FIRST before writing any live content,
    # retaining exact (project_id, kind, record_id, tag) mappings even when no live copy exists.
    for res in resolutions:
        if res["status"] != "tombstone":
            continue
        pid = res["project_id"]
        rec_id = res["record_id"]
        erase_kinds = sorted(set(_TOMBSTONE_ERASE_KINDS) | set(res["observed_dest_kinds"]))
        for kind in erase_kinds:
            store.erase(pid, kind, rec_id)
        with store.transaction():
            store.db.executemany(
                """
                INSERT OR REPLACE INTO portfolio_import_erasures (
                    rehearsal_id, project_id, kind, record_id, tag, source, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (rid, pid, kind, rec_id, peer_revision.key(pid, kind, rec_id), "tombstone", now)
                    for kind in erase_kinds
                ],
            )
        tombstones_count += 1
        if res["superseded_live_count"] > 0:
            tombstones_superseded_live += 1

    # Step 2: Import official projects and pending workspaces (never active unverified workspaces).
    seen_ws_bindings: dict[str, str] = {}
    held_projects: set[str] = set()
    for p_idx, proj in enumerate(norm_projects):
        pid = proj["id"]
        proj_key = f"{pid}|project|{pid}"
        if proj["state"] not in portfolio.PROJECT_STATES:
            held_projects.add(pid)
            holds_summary.append(
                _record_hold(
                    store,
                    rehearsal_id=rid,
                    project_id=pid,
                    record_id=pid,
                    legacy_key=proj_key,
                    kind="project_state_unknown",
                    reason=f"unsupported legacy project state {proj['state']!r}",
                    origins=["cloud"],
                    payload={"project": proj},
                    created_at=now,
                )
            )
            continue

        proj_digest = migration._sha256_bytes(
            migration._canonical_bytes({
                "id": pid,
                "label": proj["label"],
                "description": proj["description"],
                "state": proj["state"],
                "is_nexus": proj["is_nexus"],
                "folderless": not bool(proj["workspaces"]),
                "revision": proj.get("revision"),
            })
        )
        proj_data: dict[str, Any] = {
            "title": proj["label"],
            "description": proj["description"],
            "state": proj["state"],
            "is_nexus": proj["is_nexus"] and proj["state"] != "archived",
            "legacy_is_nexus": proj["is_nexus"],
            "project_mode": "knowledge_only" if not proj["workspaces"] else "workspace_bound",
            "folderless": not bool(proj["workspaces"]),
            "legacy_registry_revision": proj.get("revision"),
            "_legacy": {
                "legacy_id": pid,
                "legacy_project_id": pid,
                "legacy_kind": "project",
                "legacy_digest": proj_digest,
                "base_known": True,
                "speculative_merge_prohibited": False,
                "rehearsal_id": rid,
            },
        }
        outcome = _put_idempotent(
            store,
            rehearsal_id=rid,
            legacy_key=proj_key,
            record_digest=proj_digest,
            project_id=pid,
            dest_kind="project",
            record_id=pid,
            data=proj_data,
            request_id=f"{request_base}:proj:{p_idx}",
            now=now,
        )
        if outcome == "imported":
            projects_imported += 1
        elif outcome == "skipped_idempotent":
            skipped_idempotent += 1
        elif outcome == "erased_filtered":
            erased_filtered += 1

        seen_ws_ids: dict[str, str] = {}
        for w_idx, ws in enumerate(proj["workspaces"]):
            ws_id = ws["id"]
            ws_key = f"{pid}|workspace_pending|{ws_id}"
            ws_digest = migration._sha256_bytes(migration._canonical_bytes(ws))
            if ws_id in seen_ws_ids:
                if hmac.compare_digest(seen_ws_ids[ws_id], ws_digest):
                    continue
                holds_summary.append(
                    _record_hold(
                        store,
                        rehearsal_id=rid,
                        project_id=pid,
                        record_id=ws_id,
                        legacy_key=ws_key,
                        kind="workspace_conflict",
                        reason=f"conflicting duplicate workspace entry for workspace_id '{ws_id}'",
                        origins=[ws_id],
                        payload={"workspace": ws},
                        created_at=now,
                    )
                )
                continue
            seen_ws_ids[ws_id] = ws_digest

            bind_key = f"{ws['machine_id'] or store.device_id}:{ws['path']}"
            prior_pid = seen_ws_bindings.get(bind_key)
            if prior_pid is not None and prior_pid != pid:
                holds_summary.append(
                    _record_hold(
                        store,
                        rehearsal_id=rid,
                        project_id=pid,
                        record_id=ws_id,
                        legacy_key=ws_key,
                        kind="workspace_conflict",
                        reason=f"conflicting workspace mapping '{bind_key}' between projects '{prior_pid}' and '{pid}'",
                        origins=[ws_id],
                        payload={"workspace": ws, "existing_project_id": prior_pid},
                        created_at=now,
                    )
                )
                continue
            seen_ws_bindings[bind_key] = pid

            ws_data = {
                "workspace_id": ws_id,
                "machine_id": ws["machine_id"],
                "path": ws["path"],
                "attached_at": ws.get("attached_at"),
                "last_sync": ws.get("last_sync"),
                "last_reconcile": ws.get("last_reconcile"),
                "legacy_status": ws.get("status"),
                "legacy_pending": ws.get("pending"),
                "status": "pending_rebind",
                "active": False,
                "requires_local_verification": True,
                "_legacy": {
                    "legacy_id": ws_id,
                    "legacy_project_id": pid,
                    "legacy_kind": "workspace",
                    "legacy_digest": ws_digest,
                    "base_known": True,
                    "speculative_merge_prohibited": False,
                    "rehearsal_id": rid,
                },
            }
            w_outcome = _put_idempotent(
                store,
                rehearsal_id=rid,
                legacy_key=ws_key,
                record_digest=ws_digest,
                project_id=pid,
                dest_kind="workspace_pending",
                record_id=ws_id,
                data=ws_data,
                request_id=f"{request_base}:ws:{p_idx}:{w_idx}",
                now=now,
            )
            if w_outcome == "imported":
                workspaces_pending_imported += 1
            elif w_outcome == "skipped_idempotent":
                skipped_idempotent += 1
            elif w_outcome == "erased_filtered":
                erased_filtered += 1

    # Step 3: Import resolved envelopes and persist ambiguous/unsupported records privately as holds.
    for r_idx, res in enumerate(resolutions):
        if res["status"] == "tombstone":
            continue
        pid = res["project_id"]
        rec_id = res["record_id"]
        lkey = f"{pid}|record|{rec_id}"

        if res["status"] == "hold":
            if res.get("redacted"):
                hold_entry = _record_hold(
                    store,
                    rehearsal_id=rid,
                    project_id=pid,
                    record_id=rec_id,
                    legacy_key=lkey,
                    kind=res["kind"],
                    reason=res["reason"],
                    origins=res["origins"],
                    payload=res["payload"],
                    created_at=now,
                )
                hold_entry["redacted"] = True
                hold_entry["envelope_digests"] = [e["envelope_digest"] for e in res["payload"]["envelopes"]]
                holds_summary.append(hold_entry)
                redacted_holds_count += 1
            else:
                holds_summary.append(
                    _record_hold(
                        store,
                        rehearsal_id=rid,
                        project_id=pid,
                        record_id=rec_id,
                        legacy_key=lkey,
                        kind=res["kind"],
                        reason=res["reason"],
                        origins=res["origins"],
                        payload={"branches": res["branches"]},
                        created_at=now,
                    )
                )
            continue

        if pid in held_projects:
            holds_summary.append(
                _record_hold(
                    store,
                    rehearsal_id=rid,
                    project_id=pid,
                    record_id=rec_id,
                    legacy_key=lkey,
                    kind="project_held",
                    reason=f"parent project '{pid}' was held; record retained privately as hold",
                    origins=res["origins"],
                    payload={"origins": res["origins"], "envelope": res["winner"].envelope},
                    created_at=now,
                )
            )
            continue

        deduplicated_count += int(res["duplicate_copies"])
        if res["is_local_only"]:
            local_only_count += 1
        if res["resolution"] == "proved_descendant":
            proved_descendants_count += 1

        converted = _convert_resolved_envelope(res, rehearsal_id=rid)
        if converted["status"] == "hold":
            holds_summary.append(
                _record_hold(
                    store,
                    rehearsal_id=rid,
                    project_id=pid,
                    record_id=rec_id,
                    legacy_key=lkey,
                    kind=converted["kind"],
                    reason=converted["reason"],
                    origins=res["origins"],
                    payload=converted["payload"],
                    created_at=now,
                )
            )
            continue

        dest_kind = converted["dest_kind"]
        outcome = _put_idempotent(
            store,
            rehearsal_id=rid,
            legacy_key=lkey,
            record_digest=converted["digest"],
            project_id=pid,
            dest_kind=dest_kind,
            record_id=rec_id,
            data=converted["data"],
            request_id=f"{request_base}:rec:{r_idx}",
            now=now,
        )
        if outcome == "imported":
            records_imported += 1
            if dest_kind == "task":
                tasks_imported += 1
            elif dest_kind == "knowledge":
                knowledge_imported += 1
            elif dest_kind == "execution_grant":
                grants_inert_imported += 1
            elif dest_kind == "secret_reference_legacy":
                secret_refs_imported += 1
        elif outcome == "skipped_idempotent":
            skipped_idempotent += 1
        elif outcome == "erased_filtered":
            erased_filtered += 1

    # Step 4: Independent read-back verification.
    verification = verify_portfolio(store, projects=projects, envelopes=envelopes, rehearsal_id=rid)

    total_held = len(holds_summary)
    result = {
        "rehearsal_id": rid,
        "projects": projects_imported,
        "workspaces_pending": workspaces_pending_imported,
        "imported": records_imported,
        "tasks": tasks_imported,
        "knowledge": knowledge_imported,
        "grants_inert": grants_inert_imported,
        "secret_references": secret_refs_imported,
        "deduplicated": deduplicated_count,
        "local_only": local_only_count,
        "proved_descendants": proved_descendants_count,
        "tombstones": tombstones_count,
        "tombstones_superseded_live": tombstones_superseded_live,
        "erased_filtered": erased_filtered,
        "skipped_idempotent": skipped_idempotent,
        "held": total_held,
        "held_count": total_held,
        "redacted_holds": redacted_holds_count,
        "holds": holds_summary,
        "verified": verification["passed"],
        "verification": verification,
        "recovery_held": verification["recovery_held"],
        "cutover_ready": bool(verification["passed"] and total_held == 0),
    }

    with store.transaction():
        store.db.execute(
            """
            INSERT OR REPLACE INTO portfolio_import_runs (rehearsal_id, summary_json, verified, updated_at)
            VALUES (?, ?, ?, ?)
            """,
            (rid, json.dumps(result, sort_keys=True), 1 if verification["passed"] else 0, now),
        )

    return result


def export_rollback(
    store: Any,
    *,
    rehearsal_id: str,
    supplement_path: str | Path,
    supplement_key: str,
    post_cutover_controls: list[dict[str, Any]] | None = None,
    external_actions: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Export deterministic legacy delta + AES-256-GCM encrypted MAVEN-only supplement offline.

    Does not touch ``migration_manifests`` or weaken synthetic RPC guards.
    """
    _require_store(store)
    rid = _require_rehearsal_id(rehearsal_id)
    _ensure_schema(store)
    supp_path = _check_safe_output_path(str(supplement_path), "supplement_path", store_root=store.root)
    supp_key = migration._require_nonempty_str(supplement_key, "supplement_key")

    erased_specs, erased_ids_flat, native_denials, erasure_digest = migration._collect_erasure_state(
        store, post_cutover_controls=post_cutover_controls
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
        rec_id = rec["id"]
        if pid in ("_recovery", migration.MIGRATION_PROJECT_ID):
            continue
        if migration._is_secret_record(kind):
            continue
        if migration._erasure_matches_with_aliases(
            store,
            pid,
            kind,
            rec_id,
            erased_specs,
            legacy_kind=(rec.get("data") or {}).get("legacy_kind") if isinstance(rec.get("data"), dict) else None,
            data=rec.get("data"),
        ):
            erased_excluded_count += 1
            continue

        raw_rec_data = rec["data"]
        if isinstance(raw_rec_data, dict) and raw_rec_data.get("requires_maven_state") is True:
            hold_reasons.append(
                f"record '{pid}/{kind}/{rec_id}' depends on MAVEN-only state; "
                "cannot safely reopen incomplete legacy system"
            )

        if migration._is_export_restricted(store, pid, kind, rec_id, raw_rec_data):
            restricted_excluded_count += 1
            continue

        data = json.loads(json.dumps(raw_rec_data))
        if migration._is_grant_record(kind, data):
            grants_excluded_count += 1
            continue

        is_hm_only = migration._is_maven_only_record(pid, kind, data)
        cred_keys, has_cred_value = migration._scan_rollback_credentials(data)
        if cred_keys or has_cred_value:
            credentials_excluded_count += 1
            redacted_credential_exclusions.append({
                "project_id": pid,
                "kind": kind,
                "id": rec_id,
                "revision": rec["revision"],
                "record_digest": migration._sha256_bytes(migration._canonical_bytes(data)),
                "maven_only": is_hm_only,
                "flagged_key_count": len(cred_keys),
                "has_credential_pattern": has_cred_value,
                "redacted": True,
            })
            if not is_hm_only:
                hold_reasons.append(
                    f"record '{pid}/{kind}/{rec_id}' withheld from legacy_delta due to credential/secret material (redacted)"
                )
            continue

        if is_hm_only:
            supplement_records.append({
                "project_id": pid,
                "kind": kind,
                "id": rec_id,
                "revision": rec["revision"],
                "data": data,
            })
            continue

        legacy_meta = data.pop("_legacy", {}) if isinstance(data, dict) else {}
        export_kind, data, hm_extra, local_holds = migration._downgrade_record_for_rollback(
            pid, kind, rec_id, data, legacy_meta
        )
        hold_reasons.extend(local_holds)

        if hm_extra:
            supplement_records.append({
                "project_id": pid,
                "kind": f"{export_kind}.maven_fields",
                "id": rec_id,
                "revision": rec["revision"],
                "data": hm_extra,
            })

        legacy_id = str(legacy_meta.get("legacy_id") or rec_id)
        legacy_delta.append({
            "project_id": pid,
            "kind": export_kind,
            "id": legacy_id,
            "legacy_digest": legacy_meta.get("legacy_digest"),
            "export_digest": migration._sha256_bytes(
                migration._canonical_bytes({"project_id": pid, "kind": export_kind, "id": legacy_id, "data": data})
            ),
            "maven_revision": rec["revision"],
            "data": data,
        })

    held_external_actions: list[dict[str, Any]] = []
    for act in external_actions or []:
        migration._require_dict(act, "external_action")
        migration._check_no_secrets(act, context="external_action")
        op_id = migration._require_nonempty_str(act.get("op_id"), "external_action.op_id")
        held_external_actions.append({
            "op_id": op_id,
            "provider_item_id": act.get("provider_item_id"),
            "status": str(act.get("status") or "held_uncertain"),
            "resend_allowed": False,
            "verify_provider_before_action": True,
        })

    rollback_id = f"pirb-{uuid4().hex}"
    supplement_id = f"pisupp-{uuid4().hex}"
    created_at = migration._now_iso()
    supplement_payload = {
        "format_version": FORMAT_VERSION,
        "supplement_id": supplement_id,
        "rollback_id": rollback_id,
        "rehearsal_id": rid,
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
    supp_bytes = migration._canonical_bytes(supplement_payload)
    supp_sha256 = migration._sha256_bytes(supp_bytes)
    header = {
        "format_version": FORMAT_VERSION,
        "supplement_id": supplement_id,
        "rollback_id": rollback_id,
        "rehearsal_id": rid,
        "created_at": created_at,
        "erasure_digest": erasure_digest,
        "record_count": len(supplement_records),
        "payload_sha256": supp_sha256,
        "key_embedded": False,
    }
    aad = b"maven-migration-supplement-v1:" + migration._canonical_bytes(header)
    envelope = migration._encrypt_supplement(supp_bytes, supp_key, aad)
    migration._atomic_write_json(supp_path, {"header": header, "envelope": envelope})

    safe_to_reopen_legacy = len(hold_reasons) == 0
    with store.transaction():
        store.db.execute(
            """
            INSERT INTO portfolio_import_rollbacks (
                rollback_id, rehearsal_id, legacy_delta_json,
                supplement_path, supplement_id, supplement_sha256,
                held_actions_json, safe_to_reopen_legacy, hold_reasons_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                rollback_id,
                rid,
                json.dumps(legacy_delta, sort_keys=True),
                str(supp_path),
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
        "rehearsal_id": rid,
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
        "supplement_path": str(supp_path),
        "supplement_id": supplement_id,
        "supplement_sha256": supp_sha256,
        "supplement_record_count": len(supplement_records),
        "held_external_actions": held_external_actions,
        "safe_to_reopen_legacy": safe_to_reopen_legacy,
        "hold_reasons": hold_reasons,
        "key_embedded": False,
        "recovery_held": recovery.held(store),
        "created_at": created_at,
    }


def verify_rollback_supplement(
    supplement_path: str | Path,
    *,
    supplement_key: str,
    expected_erased_ids: list[str] | set[str] | None = None,
) -> dict[str, Any]:
    """Decrypt and independently verify an encrypted rollback lossless supplement."""
    supp_path = _check_safe_output_path(str(supplement_path), "supplement_path")
    supp_key = migration._require_nonempty_str(supplement_key, "supplement_key")
    erased_ids = set(expected_erased_ids or ())

    if not supp_path.exists():
        raise ValueError(f"encrypted supplement not found: {supp_path}")
    try:
        package = json.loads(supp_path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise ValueError(f"corrupt supplement JSON: {exc}") from exc
    if not isinstance(package, dict) or not isinstance(package.get("header"), dict) or not isinstance(package.get("envelope"), dict):
        raise ValueError("corrupt supplement package structure")

    header = package["header"]
    migration._check_no_secrets(header, context="supplement header")
    aad = b"maven-migration-supplement-v1:" + migration._canonical_bytes(header)
    plaintext = migration._decrypt_supplement(package["envelope"], supp_key, aad)
    computed_sha = migration._sha256_bytes(plaintext)
    if not hmac.compare_digest(computed_sha, str(header.get("payload_sha256", ""))):
        raise ValueError("supplement integrity check failed: payload_sha256 mismatch")

    payload = json.loads(plaintext.decode("utf-8"))
    records = payload.get("records") or []
    leaked = [r["id"] for r in records if r.get("id") in erased_ids]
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


def apply_rollback(
    store: Any,
    *,
    rollback_id: str,
    legacy_target_path: str | Path,
    owner_confirmed: bool,
    post_cutover_controls: list[dict[str, Any]] | None = None,
    allow_incomplete_legacy: bool = False,
) -> dict[str, Any]:
    """Apply an exported rollback delta to an isolated legacy JSON copy and verify read-back."""
    _require_store(store)
    _ensure_schema(store)
    rb_id = migration._require_nonempty_str(rollback_id, "rollback_id")
    target_path = _check_safe_output_path(str(legacy_target_path), "legacy_target_path", store_root=store.root)
    if owner_confirmed is not True:
        raise ValueError("owner_confirmed must be True to apply rollback to isolated legacy copy")

    row = store.db.execute(
        "SELECT * FROM portfolio_import_rollbacks WHERE rollback_id = ?",
        (rb_id,),
    ).fetchone()
    if row is None:
        raise ValueError(f"unknown rollback_id: {rb_id}")

    hold_reasons = json.loads(row["hold_reasons_json"])
    if not bool(row["safe_to_reopen_legacy"]) and not bool(allow_incomplete_legacy):
        raise ValueError(
            "rollback blocked: safe operation depends on MAVEN-only state: " + "; ".join(hold_reasons)
        )

    legacy_delta = json.loads(row["legacy_delta_json"])
    held_actions = json.loads(row["held_actions_json"])
    erased_specs, _, native_denials, erasure_digest = migration._collect_erasure_state(
        store, post_cutover_controls=post_cutover_controls
    )

    if target_path.exists():
        legacy_copy = json.loads(target_path.read_text(encoding="utf-8"))
        if not isinstance(legacy_copy, dict):
            raise ValueError("isolated legacy target file must contain a JSON object")
    else:
        legacy_copy = {"records": {}, "held_external_actions": [], "erased_keys": []}

    existing_records: dict[str, Any] = legacy_copy.setdefault("records", {})
    collisions: list[dict[str, Any]] = []
    applied_count = 0
    erased_removed_count = 0

    for flat_key in list(existing_records.keys()):
        parts = flat_key.split("|", 2)
        if len(parts) == 3 and migration._erasure_matches_with_aliases(
            store, parts[0], parts[1], parts[2], erased_specs
        ):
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
            if (
                entry.get("legacy_digest")
                and cur_digest
                and cur_digest != entry["legacy_digest"]
                and cur_digest != entry["export_digest"]
            ):
                collisions.append({
                    "legacy_key": flat_key,
                    "legacy_target_digest": cur_digest,
                    "expected_base_digest": entry["legacy_digest"],
                    "reason": "legacy copy diverged since export; held for reconciliation",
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

    legacy_copy["held_external_actions"] = held_actions
    legacy_copy["last_rollback_id"] = rb_id
    legacy_copy["applied_at"] = migration._now_iso()
    legacy_copy["candidate_preserved"] = True
    migration._atomic_write_json(target_path, legacy_copy)

    # Independent verification read-back of written isolated legacy copy (counts + full data + erasures).
    verification = migration._verify_applied_rollback(
        store,
        target_path,
        legacy_delta,
        collisions,
        erased_specs,
        native_denials=native_denials,
        erasure_digest=erasure_digest,
    )

    return {
        "rollback_id": rb_id,
        "legacy_target_path": str(target_path),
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
