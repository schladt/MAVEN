"""Faithful read-only converter from legacy MAVEN local project stores and exports
into synthetic ``migration.manifest.create`` / ``migration.import.run`` inputs.

Public module exporting ``handle(store, op, args) -> dict`` for ``legacy.*`` ops.
- Strictly read-only on all legacy inputs (opens SQLite databases with ``?mode=ro``).
- Never accesses live user checkouts, real credentials, cloud APIs, or production paths.
- Uses existing ``tools.maven.migration`` helpers (no custom cryptography).
- Preserves canonical UUIDs, source provenance, history versions, and moved/erased
  identities; normalizes projects, tasks, and knowledge for ``portfolio.task_view``
  and ``portfolio.handle(..., "knowledge.search", ...)``; keeps grants inert and
  workspaces pending local verification; emits redaction/erasure controls before data;
  fails closed on unsupported gaps so incomplete rehearsals are never cutover-ready.
"""
from __future__ import annotations

import json
from pathlib import Path
import sqlite3
import stat
from typing import Any
from uuid import UUID

from . import migration, portfolio

# Legacy record kinds defined in tools/reconcile_records.py (v1 + v2).
_LEGACY_KNOWLEDGE_KINDS = frozenset({
    "decision",
    "risk",
    "plan",
    "reference",
    "outcome",
    "brief",
    "profile",
    "preference",
    "entity",
    "note",
    "research",
    "lesson",
    "question",
    "cheatsheet",
    "link",
    "fact",
    "relationship",
    "action",
    "skill",
    "setting",
})

_LEGACY_GRANT_KINDS = frozenset({
    "execution_grant",
    "grant",
    "lease",
    "procedure",
    "proposal",
    "approval_grant",
    "secret_grant",
    "secret_adapter",
})

_LEGACY_REDACTION_KINDS = frozenset({
    "record",
    "source",
    "page",
    "project",
    "project_record",
    "proposal",
    "challenge",
    "publication",
    "instruction_receipt",
    "operation",
    "memory_receipt",
    "consumption",
    "cleanup",
    "lifecycle",
    "citation",
    "skill_bundle",
    "recovery_object",
})

_GRANT_MARKER_KINDS = frozenset({
    "proposal",
    "challenge",
    "publication",
    "instruction_receipt",
    "operation",
    "consumption",
})

_DECISION_STATUS_MAP = {
    "proposed": "proposed",
    "accepted": "accepted",
    "superseded": "superseded",
}
_REFERENCE_STATUS_MAP = {
    "active": "accepted",
    "retired": "historical",
}
_PLAN_STATUS_MAP = {
    "proposed": "proposed",
    "approved": "accepted",
    "done": "historical",
    "superseded": "superseded",
}


def _require_uuid(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a canonical UUID")
    try:
        if str(UUID(value)) != value:
            raise ValueError
    except ValueError:
        raise ValueError(f"{name} must be a canonical lowercase UUID: {value!r}") from None
    return value


def _check_safe_readonly_path(path_value: Any, name: str) -> Path:
    raw = migration._require_nonempty_str(path_value, name)
    norm = raw.replace("\\", "/")
    for marker in migration._LIVE_PATH_MARKERS:
        if marker in norm:
            raise ValueError(f"path '{raw}' targets a forbidden live credential/profile location")
    p = Path(raw).expanduser()
    if not p.exists():
        raise ValueError(f"{name} does not exist: {p}")
    if p.is_symlink():
        raise ValueError(f"{name} must not be a symlink: {p}")
    return p.resolve(strict=True)


def _open_sqlite_readonly(path: Path) -> sqlite3.Connection:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f"SQLite source must be a regular file: {path}")
    uri = path.absolute().as_uri() + "?mode=ro"
    db = sqlite3.connect(uri, uri=True, isolation_level=None, timeout=5.0)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA trusted_schema=OFF")
    db.execute("PRAGMA query_only=ON")
    return db


def _envelope_digest(envelope: dict[str, Any]) -> str:
    return migration._sha256_bytes(migration._canonical_bytes(envelope))


def _synthesize_knowledge_title_and_body(legacy_kind: str, data: dict[str, Any], record_id: str) -> tuple[str, str]:
    title_candidates = [
        data.get("title"),
        data.get("name"),
        data.get("key"),
        data.get("summary"),
        data.get("question"),
        data.get("purpose"),
    ]
    title = next((str(v).strip() for v in title_candidates if isinstance(v, str) and v.strip()), "")
    if not title:
        if legacy_kind == "brief":
            title = "Project Orientation Brief"
        elif legacy_kind == "profile":
            title = "Owner Profile"
        else:
            title = f"Legacy {legacy_kind} {record_id[:8]}"

    body_parts: list[str] = []
    for fld in (
        "body",
        "body_markdown",
        "rationale",
        "summary",
        "observed",
        "when_to_use",
        "description",
        "text",
        "answer",
        "notes",
        "completion_check",
        "verification",
        "read_when",
        "url",
        "path",
    ):
        val = data.get(fld)
        if isinstance(val, str) and val.strip():
            body_parts.append(val.strip())
    if isinstance(data.get("steps"), list) and data["steps"]:
        steps_text = "; ".join(str(s).strip() for s in data["steps"] if str(s).strip())
        if steps_text:
            body_parts.append(f"Steps: {steps_text}")
    if "value" in data and data["value"] is not None:
        val = data["value"]
        body_parts.append(val.strip() if isinstance(val, str) else json.dumps(val, sort_keys=True))
    if not body_parts:
        body_parts.append(json.dumps(data, sort_keys=True, ensure_ascii=False))
    return title, "\n".join(dict.fromkeys(body_parts))


def _knowledge_status(legacy_kind: str, data: dict[str, Any]) -> str:
    raw = str(data.get("state") or data.get("status") or "").strip().lower()
    if legacy_kind == "decision" and raw in _DECISION_STATUS_MAP:
        return _DECISION_STATUS_MAP[raw]
    if legacy_kind == "reference" and raw in _REFERENCE_STATUS_MAP:
        return _REFERENCE_STATUS_MAP[raw]
    if legacy_kind == "plan" and raw in _PLAN_STATUS_MAP:
        return _PLAN_STATUS_MAP[raw]
    if raw in ("proposed", "accepted", "superseded", "historical"):
        return raw
    if raw in ("closed", "mitigated", "retired", "archived"):
        return "historical"
    return "accepted"


def _is_legacy_secret_ref_setting(legacy_kind: str, data: dict[str, Any]) -> bool:
    if legacy_kind != "setting":
        return False
    key = data.get("key")
    if isinstance(key, str) and key.startswith("secret:"):
        return True
    if "secret_ref" in data:
        return True
    return False


def _is_legacy_grant_or_procedure(legacy_kind: str, data: dict[str, Any]) -> bool:
    if legacy_kind in _LEGACY_GRANT_KINDS:
        return True
    if migration._is_grant_record(legacy_kind, data):
        return True
    slug = data.get("slug")
    if isinstance(slug, str) and slug.startswith(("secret-grant-", "secret-adapter-")):
        return True
    return False


def _convert_envelope_record(
    *,
    project_id: str,
    envelope: dict[str, Any],
    source_id: str,
    source_type: str,
    records_out: list[dict[str, Any]],
    controls_out: list[dict[str, Any]],
    unsupported_gaps: list[dict[str, Any]],
) -> None:
    """Convert one legacy reconcile/cloud envelope into migration manifest record(s) or erasure control."""
    if not isinstance(envelope, dict) or not isinstance(envelope.get("record"), dict):
        unsupported_gaps.append({
            "source_id": source_id,
            "reason": "malformed legacy envelope missing 'record' object",
        })
        return

    rec = envelope["record"]
    history = envelope.get("history")
    if history is None:
        history = []
    if not isinstance(history, list):
        unsupported_gaps.append({
            "source_id": source_id,
            "record_id": rec.get("id"),
            "reason": "malformed legacy envelope 'history' is not a list",
        })
        return

    # Fail closed on any secret material inside legacy envelope.
    migration._check_no_secrets(envelope, context=f"legacy envelope in {source_id}")

    try:
        rid = _require_uuid(rec.get("id"), "record.id")
    except ValueError as exc:
        unsupported_gaps.append({"source_id": source_id, "record_id": rec.get("id"), "reason": str(exc)})
        return

    written_at = rec.get("written_at")
    env_digest = _envelope_digest(envelope)

    # Erased tombstone -> emit erasure control BEFORE data and skip live content.
    if rec.get("erased") is True or rec.get("kind") == "erased":
        controls_out.append({
            "control_id": f"legacy-tombstone-{project_id}-{rid}",
            "control_type": "erasure",
            "target": {"project_id": project_id, "kind": "*", "record_id": rid},
            "created_at": str(written_at or migration._now_iso()),
            "provenance": {"source_id": source_id, "source_type": source_type, "tombstone_digest": env_digest},
        })
        return

    legacy_kind = rec.get("kind")
    raw_data = rec.get("data")
    if not isinstance(legacy_kind, str) or not legacy_kind.strip() or not isinstance(raw_data, dict):
        unsupported_gaps.append({
            "source_id": source_id,
            "record_id": rid,
            "reason": f"invalid legacy record kind/data ({legacy_kind!r})",
        })
        return

    # Extract provenance and version history cleanly (never dropping prior wording/reasons).
    history_versions: list[dict[str, Any]] = []
    parent_revision: str | None = None
    for entry in history:
        if not isinstance(entry, dict) or not isinstance(entry.get("record"), dict):
            unsupported_gaps.append({
                "source_id": source_id,
                "record_id": rid,
                "reason": "malformed history entry in legacy envelope",
            })
            return
        hrec = entry["record"]
        h_digest = migration._sha256_bytes(migration._canonical_bytes(hrec))
        history_versions.append({
            "written_at": hrec.get("written_at"),
            "kind": hrec.get("kind"),
            "reason": entry.get("reason"),
            "digest": h_digest,
            "data": json.loads(json.dumps(hrec.get("data") or {})),
        })
        parent_revision = h_digest

    provenance = {
        "source_id": source_id,
        "source_type": source_type,
        "legacy_kind": legacy_kind,
        "written_at": written_at,
        "history_count": len(history_versions),
        "envelope_digest": env_digest,
    }

    # 1. Legacy grant / lease / approval procedure -> strictly inactive historical record.
    if _is_legacy_grant_or_procedure(legacy_kind, raw_data):
        grant_data = json.loads(json.dumps(raw_data))
        grant_data["active"] = False
        grant_data["executable"] = False
        grant_data["imported_as_history"] = True
        grant_data["legacy_provenance"] = provenance
        grant_data["legacy_history"] = history_versions
        records_out.append({
            "project_id": project_id,
            "kind": "execution_grant",
            "id": rid,
            "data": grant_data,
            "parent_revision": parent_revision,
            "base_known": bool(parent_revision is not None or len(history_versions) == 0),
            "legacy_digest": env_digest,
        })
        return

    # 2. Legacy secret catalog reference setting -> reference-only, never plaintext.
    if _is_legacy_secret_ref_setting(legacy_kind, raw_data):
        ref_data = {
            "key": raw_data.get("key"),
            "scope": raw_data.get("scope", "project"),
            "metadata": json.loads(json.dumps(raw_data.get("value"))) if isinstance(raw_data.get("value"), dict) else None,
            "rebind_required": True,
            "active": False,
            "legacy_provenance": provenance,
        }
        records_out.append({
            "project_id": project_id,
            "kind": "secret_reference_legacy",
            "id": rid,
            "data": ref_data,
            "parent_revision": parent_revision,
            "base_known": True,
            "legacy_digest": env_digest,
        })
        return

    # 3. Legacy task -> normalized portfolio task preserving UUID, history, moved provenance.
    if legacy_kind == "task":
        tdata = json.loads(json.dumps(raw_data))
        defaulted_fields: dict[str, Any] = {}
        normalized_prio: int | None = None
        # Preserve original priority string if present; normalize urgent/high/medium/low, P1..P4, 1..4 to integer 1..4.
        if "priority" in tdata:
            try:
                norm_prio, orig_prio = migration._normalize_priority(tdata["priority"])
                tdata["priority"] = norm_prio
                normalized_prio = norm_prio
                if orig_prio is not None:
                    tdata["legacy_priority"] = orig_prio
            except ValueError:
                # Pass invalid priority through so migration.import.run holds it explicitly (fail closed).
                pass
        else:
            tdata["priority"] = 3
            defaulted_fields["priority"] = 3
        if "owner" not in tdata:
            tdata["owner"] = "owner"
            defaulted_fields["owner"] = "owner"
        # Normalize moved task markers from tools/portfolio_records.py.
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
        if defaulted_fields:
            provenance["defaulted_fields"] = defaulted_fields
        if normalized_prio is not None:
            provenance["normalized_priority"] = normalized_prio
        tdata["legacy_provenance"] = provenance
        if history_versions:
            tdata["legacy_history"] = history_versions
        records_out.append({
            "project_id": project_id,
            "kind": "task",
            "id": rid,
            "data": tdata,
            "parent_revision": parent_revision,
            "base_known": True,
            "legacy_digest": env_digest,
        })
        return

    # 4. Legacy knowledge kinds -> normalized portfolio 'knowledge' record for working knowledge.search.
    if legacy_kind in _LEGACY_KNOWLEDGE_KINDS:
        title, body = _synthesize_knowledge_title_and_body(legacy_kind, raw_data, rid)
        kdata: dict[str, Any] = {
            "title": title,
            "body": body,
            "status": _knowledge_status(legacy_kind, raw_data),
            "legacy_kind": legacy_kind,
            "legacy_fields": json.loads(json.dumps(raw_data)),
            "legacy_provenance": provenance,
        }
        if history_versions:
            kdata["legacy_history"] = history_versions
        records_out.append({
            "project_id": project_id,
            "kind": "knowledge",
            "id": rid,
            "data": kdata,
            "parent_revision": parent_revision,
            "base_known": True,
            "legacy_digest": env_digest,
        })
        return

    # 5. Any unknown/unsupported legacy kind -> FAIL CLOSED!
    unsupported_gaps.append({
        "source_id": source_id,
        "project_id": project_id,
        "record_id": rid,
        "legacy_kind": legacy_kind,
        "reason": f"unsupported legacy record kind {legacy_kind!r}; fail closed",
    })


def read_local_store_readonly(
    db_path: Path | str,
    *,
    project_id: str | None = None,
    source_id: str | None = None,
) -> dict[str, Any]:
    """Read a legacy ``tools.reconcile_local.LocalStore`` SQLite DB strictly read-only."""
    resolved = _check_safe_readonly_path(str(db_path), "db_path")
    src_id = source_id or f"legacy-local-sqlite:{resolved.name}"
    db = _open_sqlite_readonly(resolved)
    try:
        user_version = db.execute("PRAGMA user_version").fetchone()[0]
        stop_conditions: list[str] = []
        unsupported_gaps: list[dict[str, Any]] = []
        if user_version == 2:
            stop_conditions.append(f"retired legacy project identity (PRAGMA user_version=2) in {resolved.name}")
            unsupported_gaps.append({
                "source_id": src_id,
                "reason": "retired project identity (user_version=2); offline work cannot be replayed",
            })
        elif user_version != 1:
            raise ValueError(f"unsupported legacy LocalStore schema user_version={user_version}")

        proj_row = db.execute("SELECT id, token FROM project LIMIT 2").fetchall()
        if len(proj_row) != 1:
            raise ValueError(f"legacy LocalStore must contain exactly one project row (found {len(proj_row)})")
        db_project_id = _require_uuid(proj_row[0]["id"], "project.id")
        db_token = str(proj_row[0]["token"])
        if project_id is not None and _require_uuid(project_id, "project_id") != db_project_id:
            raise ValueError(f"LocalStore project_id {db_project_id!r} does not match expected {project_id!r}")

        records_out: list[dict[str, Any]] = []
        controls_out: list[dict[str, Any]] = []
        rows = db.execute("SELECT id, kind, item, record, history FROM records ORDER BY id").fetchall()
        for row in rows:
            try:
                rec_obj = json.loads(row["record"])
                hist_obj = json.loads(row["history"])
            except Exception as exc:
                unsupported_gaps.append({
                    "source_id": src_id,
                    "record_id": row["id"],
                    "reason": f"corrupt JSON in legacy LocalStore row: {exc}",
                })
                continue
            _convert_envelope_record(
                project_id=db_project_id,
                envelope={"record": rec_obj, "history": hist_obj},
                source_id=src_id,
                source_type="legacy_local_store",
                records_out=records_out,
                controls_out=controls_out,
                unsupported_gaps=unsupported_gaps,
            )

        # Check optional applied_handoff table as provenance metadata (read-only).
        handoff_count = 0
        has_ho = db.execute(
            "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='applied_handoff'"
        ).fetchone()
        if has_ho is not None:
            handoff_count = int(db.execute("SELECT COUNT(*) FROM applied_handoff").fetchone()[0])

        return {
            "source_id": src_id,
            "source_type": "legacy_local_store",
            "schema_version": f"local-store-v{user_version}",
            "export_boundary": f"token:{db_token}",
            "project_id": db_project_id,
            "records": records_out,
            "controls": controls_out,
            "objects": [],
            "known_omissions": [g["reason"] for g in unsupported_gaps],
            "stop_conditions": stop_conditions,
            "unsupported_gaps": unsupported_gaps,
            "applied_handoff_count": handoff_count,
        }
    finally:
        db.close()


def read_redaction_replica_readonly(
    db_path: Path | str,
    *,
    source_id: str | None = None,
) -> dict[str, Any]:
    """Read a legacy ``tools.reconcile_redaction.Replica`` SQLite DB strictly read-only."""
    resolved = _check_safe_readonly_path(str(db_path), "redaction_db_path")
    src_id = source_id or f"legacy-redactions:{resolved.name}"
    db = _open_sqlite_readonly(resolved)
    try:
        has_markers = db.execute(
            "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='markers'"
        ).fetchone()
        if has_markers is None:
            raise ValueError(f"legacy redaction DB missing 'markers' table: {resolved.name}")

        controls_out: list[dict[str, Any]] = []
        unsupported_gaps: list[dict[str, Any]] = []
        rows = db.execute("SELECT kind, id, scope FROM markers ORDER BY kind, scope, id").fetchall()
        for idx, row in enumerate(rows):
            mkind = str(row["kind"])
            mid = _require_uuid(row["id"], f"markers[{idx}].id")
            mscope = str(row["scope"] or "")
            if mkind not in _LEGACY_REDACTION_KINDS:
                unsupported_gaps.append({
                    "source_id": src_id,
                    "marker_kind": mkind,
                    "marker_id": mid,
                    "reason": f"unsupported legacy redaction marker kind {mkind!r}",
                })
                continue
            cid = f"legacy-redaction-{mkind}-{mscope or 'global'}-{mid}"
            if mkind == "project_record":
                if not mscope:
                    unsupported_gaps.append({
                        "source_id": src_id,
                        "marker_id": mid,
                        "reason": "project_record redaction marker missing project scope",
                    })
                    continue
                _require_uuid(mscope, "marker.scope")
                controls_out.append({
                    "control_id": cid,
                    "control_type": "erasure",
                    "target": {"project_id": mscope, "kind": "*", "record_id": mid},
                })
            elif mkind == "project":
                controls_out.append({
                    "control_id": cid,
                    "control_type": "erasure",
                    "target": {"project_id": mid, "kind": "*", "record_id": "*"},
                })
            elif mkind == "record":
                controls_out.append({
                    "control_id": cid,
                    "control_type": "erasure",
                    "target": {"project_id": "*", "kind": "*", "record_id": mid},
                })
            elif mkind in _GRANT_MARKER_KINDS:
                controls_out.append({
                    "control_id": cid,
                    "control_type": "grant_invalidation",
                    "target": {"grant_id": mid, "marker_kind": mkind},
                })
            else:
                controls_out.append({
                    "control_id": cid,
                    "control_type": "erasure",
                    "target": {"project_id": mscope or "*", "kind": mkind, "record_id": mid},
                })

        boundary_digest = migration._sha256_bytes(migration._canonical_bytes(controls_out))[:16]
        return {
            "source_id": src_id,
            "source_type": "legacy_redactions",
            "schema_version": "redaction-replica-v1",
            "export_boundary": f"markers:{len(controls_out)}:{boundary_digest}",
            "records": [],
            "controls": controls_out,
            "objects": [],
            "known_omissions": [g["reason"] for g in unsupported_gaps],
            "stop_conditions": [],
            "unsupported_gaps": unsupported_gaps,
        }
    finally:
        db.close()


def _read_local_project_dir(spec: dict[str, Any]) -> dict[str, Any]:
    root = _check_safe_readonly_path(spec.get("path"), "local_project_dir.path")
    if not root.is_dir():
        raise ValueError(f"local_project_dir is not a directory: {root}")
    maven_dir = root / ".maven"
    proj_file = maven_dir / "project.json"
    if not proj_file.exists() or proj_file.is_symlink():
        raise ValueError(f"missing or unsafe .maven/project.json in {root}")
    proj_cfg = json.loads(proj_file.read_text(encoding="utf-8"))
    migration._check_no_secrets(proj_cfg, context="legacy project.json")
    schema = proj_cfg.get("schema")
    if type(schema) is not int or schema not in (1, 2):
        raise ValueError(f"unsupported legacy project.json schema: {schema!r}")
    pid = _require_uuid(proj_cfg.get("project_id"), "project.json.project_id")

    # Optional display label from .maven/project-name.json (matching tools/project.py).
    title = spec.get("title")
    name_file = maven_dir / "project-name.json"
    if not title and name_file.is_file() and not name_file.is_symlink():
        cached = json.loads(name_file.read_text(encoding="utf-8"))
        migration._check_no_secrets(cached, context="legacy project-name.json")
        if cached.get("project_id") == pid and isinstance(cached.get("name"), str) and cached["name"].strip():
            title = cached["name"].strip()
    if not title:
        title = root.name or pid

    src_id = str(spec.get("source_id") or f"legacy-project-dir:{pid}")
    records_out: list[dict[str, Any]] = []
    controls_out: list[dict[str, Any]] = []
    stop_conditions: list[str] = []
    unsupported_gaps: list[dict[str, Any]] = []

    # Emit normalized portfolio project record.
    records_out.append({
        "project_id": pid,
        "kind": "project",
        "id": pid,
        "data": {
            "title": str(title),
            "state": "active",
            "project_mode": "workspace_bound",
            "git_enabled": bool(proj_cfg.get("git_enabled", False)),
            "legacy_schema": schema,
            "legacy_instance_id": proj_cfg.get("instance_id"),
            "legacy_recovery_epoch": proj_cfg.get("recovery_epoch"),
        },
        "base_known": True,
    })

    # Emit workspace strictly as pending local verification (never active unverified workspace).
    ws_id = str(spec.get("workspace_id") or f"ws-legacy-{pid}")
    ws_data: dict[str, Any] = {
        "workspace_id": ws_id,
        "path": str(proj_cfg.get("root") or root),
        "machine_id": str(spec.get("machine_id") or "legacy-local"),
        "git_enabled": bool(proj_cfg.get("git_enabled", False)),
        "remote": proj_cfg.get("remote"),
        "accepted_url": proj_cfg.get("accepted_url"),
        "branch": proj_cfg.get("branch"),
        "status": "pending_rebind",
        "active": False,
        "requires_local_verification": True,
    }
    records_out.append({
        "project_id": pid,
        "kind": "workspace_pending",
        "id": ws_id,
        "data": ws_data,
        "base_known": True,
    })

    # Read local reconcile SQLite DB if present.
    db_file = maven_dir / "reconcile" / f"{pid}.sqlite3"
    export_boundary = f"project-schema-v{schema}"
    if db_file.exists():
        ls = read_local_store_readonly(db_file, project_id=pid, source_id=src_id)
        records_out.extend(ls["records"])
        controls_out.extend(ls["controls"])
        stop_conditions.extend(ls["stop_conditions"])
        unsupported_gaps.extend(ls["unsupported_gaps"])
        export_boundary = ls["export_boundary"]
    else:
        unsupported_gaps.append({
            "source_id": src_id,
            "project_id": pid,
            "reason": f"local reconcile database absent at {db_file.name}; only project metadata converted",
        })

    return {
        "source_id": src_id,
        "source_type": "legacy_local_project",
        "schema_version": f"project-v{schema}",
        "export_boundary": export_boundary,
        "records": records_out,
        "controls": controls_out,
        "objects": [],
        "known_omissions": [g["reason"] for g in unsupported_gaps],
        "stop_conditions": stop_conditions,
        "unsupported_gaps": unsupported_gaps,
    }


def _read_portfolio_registry_export(spec: dict[str, Any]) -> dict[str, Any]:
    if spec.get("path") is not None:
        p = _check_safe_readonly_path(spec["path"], "portfolio_registry_export.path")
        payload = json.loads(p.read_text(encoding="utf-8"))
    elif isinstance(spec.get("data"), dict):
        payload = spec["data"]
    else:
        raise ValueError("portfolio_registry_export requires 'path' or 'data'")
    migration._check_no_secrets(payload, context="legacy portfolio registry export")

    projects = payload.get("projects")
    if not isinstance(projects, list):
        raise ValueError("portfolio registry export must contain a 'projects' list")

    src_id = str(spec.get("source_id") or "legacy-portfolio-registry")
    records_out: list[dict[str, Any]] = []
    unsupported_gaps: list[dict[str, Any]] = []

    for p_item in projects:
        if not isinstance(p_item, dict):
            unsupported_gaps.append({"source_id": src_id, "reason": "malformed project entry in registry export"})
            continue
        try:
            pid = _require_uuid(p_item.get("id"), "project.id")
        except ValueError as exc:
            unsupported_gaps.append({"source_id": src_id, "reason": str(exc)})
            continue
        label = p_item.get("label") or p_item.get("title") or p_item.get("name")
        if not isinstance(label, str) or not label.strip():
            unsupported_gaps.append({"source_id": src_id, "project_id": pid, "reason": "registry project missing label"})
            continue
        workspaces = p_item.get("workspaces") or []
        if not isinstance(workspaces, list):
            unsupported_gaps.append({"source_id": src_id, "project_id": pid, "reason": "registry workspaces is not a list"})
            continue

        records_out.append({
            "project_id": pid,
            "kind": "project",
            "id": pid,
            "data": {
                "title": label.strip(),
                "description": str(p_item.get("description") or ""),
                "state": str(p_item.get("state") or "active"),
                "is_nexus": bool(p_item.get("is_nexus", False)),
                "project_mode": "cloud_only" if not workspaces else "workspace_bound",
                "folderless": not bool(workspaces),
                "legacy_registry_revision": p_item.get("revision"),
            },
            "base_known": True,
        })

        for ws in workspaces:
            if not isinstance(ws, dict) or not ws.get("id") or not ws.get("path"):
                unsupported_gaps.append({"source_id": src_id, "project_id": pid, "reason": "malformed workspace entry in registry"})
                continue
            ws_id = _require_uuid(ws["id"], "workspace.id")
            records_out.append({
                "project_id": pid,
                "kind": "workspace_pending",
                "id": ws_id,
                "data": {
                    "workspace_id": ws_id,
                    "machine_id": str(ws.get("machine_id") or ""),
                    "path": str(ws["path"]),
                    "attached_at": ws.get("attached_at"),
                    "last_sync": ws.get("last_sync"),
                    "last_reconcile": ws.get("last_reconcile"),
                    "legacy_status": ws.get("status"),
                    "legacy_pending": ws.get("pending"),
                    "status": "pending_rebind",
                    "active": False,
                    "requires_local_verification": True,
                },
                "base_known": True,
            })

    boundary = str(spec.get("export_boundary") or f"registry:{len(projects)}:{migration._sha256_bytes(migration._canonical_bytes(projects))[:12]}")
    return {
        "source_id": src_id,
        "source_type": "legacy_portfolio_registry",
        "schema_version": "portfolio-registry-v1",
        "export_boundary": boundary,
        "records": records_out,
        "controls": [],
        "objects": [],
        "known_omissions": [g["reason"] for g in unsupported_gaps],
        "stop_conditions": [],
        "unsupported_gaps": unsupported_gaps,
    }


def _read_cloud_export(spec: dict[str, Any]) -> dict[str, Any]:
    if spec.get("path") is not None:
        p = _check_safe_readonly_path(spec["path"], "cloud_export.path")
        payload = json.loads(p.read_text(encoding="utf-8"))
    elif isinstance(spec.get("data"), dict):
        payload = spec["data"]
    else:
        raise ValueError("cloud_export requires 'path' or 'data'")
    migration._check_no_secrets(payload, context="legacy cloud export")

    pid = _require_uuid(payload.get("project_id") or spec.get("project_id"), "cloud_export.project_id")
    src_id = str(spec.get("source_id") or f"legacy-cloud-export:{pid}")
    records_out: list[dict[str, Any]] = []
    controls_out: list[dict[str, Any]] = []
    unsupported_gaps: list[dict[str, Any]] = []

    envelopes = payload.get("envelopes")
    formatted = payload.get("records")
    if envelopes is not None:
        if not isinstance(envelopes, list):
            raise ValueError("cloud_export.envelopes must be a list")
        for env in envelopes:
            _convert_envelope_record(
                project_id=pid,
                envelope=env,
                source_id=src_id,
                source_type="legacy_cloud_export",
                records_out=records_out,
                controls_out=controls_out,
                unsupported_gaps=unsupported_gaps,
            )
    if formatted is not None:
        if not isinstance(formatted, list):
            raise ValueError("cloud_export.records must be a list")
        for item in formatted:
            if not isinstance(item, dict):
                unsupported_gaps.append({"source_id": src_id, "reason": "malformed formatted record in cloud_export"})
                continue
            env = {
                "record": {
                    "id": item.get("id"),
                    "written_at": item.get("written_at") or "1970-01-01T00:00:00Z",
                    **({"erased": True} if item.get("erased") or item.get("kind") == "erased" else {
                        "kind": item.get("kind"),
                        "data": item.get("data"),
                    }),
                },
                "history": item.get("history") or [],
            }
            _convert_envelope_record(
                project_id=pid,
                envelope=env,
                source_id=src_id,
                source_type="legacy_cloud_export",
                records_out=records_out,
                controls_out=controls_out,
                unsupported_gaps=unsupported_gaps,
            )

    boundary = str(payload.get("export_boundary") or spec.get("export_boundary") or f"cloud:{len(records_out)}:{len(controls_out)}")
    return {
        "source_id": src_id,
        "source_type": "legacy_cloud_export",
        "schema_version": str(payload.get("schema_version") or "cloud-export-v1"),
        "export_boundary": boundary,
        "records": records_out,
        "controls": controls_out,
        "objects": list(payload.get("objects") or []),
        "known_omissions": [g["reason"] for g in unsupported_gaps],
        "stop_conditions": [],
        "unsupported_gaps": unsupported_gaps,
    }


def convert_legacy_sources(raw_sources: list[dict[str, Any]], *, rehearsal_id: str) -> dict[str, Any]:
    """Read-only conversion of legacy source descriptors into migration.manifest.create inputs."""
    if not isinstance(raw_sources, list) or not raw_sources:
        raise ValueError("legacy_sources must be a non-empty list")

    converted_sources: list[dict[str, Any]] = []
    all_stop_conditions: list[str] = []
    all_unsupported_gaps: list[dict[str, Any]] = []
    expected_scopes: list[str] = []
    summary = {
        "projects": 0,
        "tasks": 0,
        "moved_tasks": 0,
        "knowledge": 0,
        "workspaces_pending": 0,
        "grants_inert": 0,
        "secret_references": 0,
        "erasure_controls": 0,
        "grant_invalidation_controls": 0,
    }

    for idx, spec in enumerate(raw_sources):
        if not isinstance(spec, dict):
            raise ValueError(f"legacy_sources[{idx}] must be a dict")
        migration._check_no_secrets(spec, context=f"legacy_sources[{idx}]")
        kind = migration._require_nonempty_str(spec.get("kind"), f"legacy_sources[{idx}].kind")
        if kind == "local_project_dir":
            part = _read_local_project_dir(spec)
        elif kind == "local_sqlite_copy":
            part = read_local_store_readonly(
                spec.get("path"),
                project_id=spec.get("project_id"),
                source_id=spec.get("source_id"),
            )
            if spec.get("title") and part.get("project_id"):
                pid = part["project_id"]
                part["records"].insert(0, {
                    "project_id": pid,
                    "kind": "project",
                    "id": pid,
                    "data": {"title": str(spec["title"]), "state": "active", "project_mode": "knowledge_only", "folderless": True},
                    "base_known": True,
                })
        elif kind == "redaction_replica_db":
            part = read_redaction_replica_readonly(spec.get("path"), source_id=spec.get("source_id"))
        elif kind == "portfolio_registry_export":
            part = _read_portfolio_registry_export(spec)
        elif kind == "cloud_export":
            part = _read_cloud_export(spec)
        else:
            # Fail closed on any unsupported legacy source kind!
            gap = {"source_index": idx, "kind": kind, "reason": f"unsupported legacy source kind {kind!r}; fail closed"}
            all_unsupported_gaps.append(gap)
            all_stop_conditions.append(gap["reason"])
            continue

        all_stop_conditions.extend(part.get("stop_conditions") or [])
        all_unsupported_gaps.extend(part.get("unsupported_gaps") or [])
        if part.get("unsupported_gaps"):
            for g in part["unsupported_gaps"]:
                msg = g.get("reason") or str(g)
                if msg not in all_stop_conditions:
                    all_stop_conditions.append(f"unsupported gap: {msg}")

        # Count converted records and controls for transparent reporting.
        for rec in part["records"]:
            rk = rec["kind"]
            if rk == "project":
                summary["projects"] += 1
            elif rk == "task":
                summary["tasks"] += 1
                if (rec.get("data") or {}).get("moved_to"):
                    summary["moved_tasks"] += 1
            elif rk == "knowledge":
                summary["knowledge"] += 1
            elif rk == "workspace_pending":
                summary["workspaces_pending"] += 1
            elif rk == "execution_grant":
                summary["grants_inert"] += 1
            elif rk == "secret_reference_legacy":
                summary["secret_references"] += 1
        for ctrl in part["controls"]:
            if ctrl.get("control_type") == "erasure":
                summary["erasure_controls"] += 1
            elif ctrl.get("control_type") == "grant_invalidation":
                summary["grant_invalidation_controls"] += 1

        if part["source_type"] not in expected_scopes:
            expected_scopes.append(part["source_type"])

        # Order redaction sources first in converted_sources so controls always lead.
        manifest_source = {
            "source_id": part["source_id"],
            "source_type": part["source_type"],
            "schema_version": part["schema_version"],
            "export_boundary": part["export_boundary"],
            "records": part["records"],
            "controls": part["controls"],
            "objects": part["objects"],
            "known_omissions": part["known_omissions"],
            **({"missing_unique_source": True} if part.get("stop_conditions") else {}),
        }
        if part["source_type"] == "legacy_redactions":
            converted_sources.insert(0, manifest_source)
        else:
            converted_sources.append(manifest_source)

    cutover_ready = len(all_stop_conditions) == 0 and len(all_unsupported_gaps) == 0 and len(converted_sources) > 0
    return {
        "rehearsal_id": rehearsal_id,
        "synthetic": True,
        "read_only": True,
        "sources": converted_sources,
        "expected_scopes": expected_scopes,
        "summary": summary,
        "unsupported_gaps": all_unsupported_gaps,
        "stop_conditions": all_stop_conditions,
        "cutover_ready": cutover_ready,
    }


def _op_inspect(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    migration._check_synthetic_guard(args)
    rehearsal_id = str(args.get("rehearsal_id") or "inspect-only")
    converted = convert_legacy_sources(args.get("legacy_sources"), rehearsal_id=rehearsal_id)
    return {
        "rehearsal_id": rehearsal_id,
        "read_only": True,
        "source_count": len(converted["sources"]),
        "expected_scopes": converted["expected_scopes"],
        "summary": converted["summary"],
        "unsupported_gaps": converted["unsupported_gaps"],
        "stop_conditions": converted["stop_conditions"],
        "cutover_ready": converted["cutover_ready"],
    }


def _op_convert(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    migration._check_synthetic_guard(args)
    rehearsal_id = migration._require_nonempty_str(args.get("rehearsal_id"), "rehearsal_id")
    return convert_legacy_sources(args.get("legacy_sources"), rehearsal_id=rehearsal_id)


def _op_rehearse(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    """End-to-end isolated synthetic rehearsal: convert -> manifest -> import -> compare -> portfolio check."""
    migration._check_synthetic_guard(args)
    rehearsal_id = migration._require_nonempty_str(args.get("rehearsal_id"), "rehearsal_id")
    converted = convert_legacy_sources(args.get("legacy_sources"), rehearsal_id=rehearsal_id)

    if not converted["sources"]:
        raise ValueError("legacy rehearsal failed closed: no convertible sources; gaps: " + "; ".join(converted["stop_conditions"]))

    manifest = migration.handle(store, "migration.manifest.create", {
        "rehearsal_id": rehearsal_id,
        "sources": converted["sources"],
        "expected_scopes": converted["expected_scopes"],
    })

    # Fail closed if conversion or manifest reported stop conditions / unsupported gaps!
    if converted["stop_conditions"] or manifest.get("stop_conditions"):
        return {
            "rehearsal_id": rehearsal_id,
            "cutover_ready": False,
            "imported": False,
            "manifest": manifest,
            "unsupported_gaps": converted["unsupported_gaps"],
            "stop_conditions": sorted(set(converted["stop_conditions"] + (manifest.get("stop_conditions") or []))),
            "summary": converted["summary"],
        }

    imported = migration.handle(store, "migration.import.run", {
        "rehearsal_id": rehearsal_id,
        "manifest_id": manifest["manifest_id"],
        "segment_id": str(args.get("segment_id") or "seg-legacy-1"),
        "candidate_isolated": True,
    })
    compared = migration.handle(store, "migration.compare", {
        "rehearsal_id": rehearsal_id,
        "manifest_id": manifest["manifest_id"],
    })

    # Verify portfolio.task_view and portfolio knowledge.search work cleanly over the imported Store!
    task_items = portfolio.task_view(store)
    search_query = args.get("verify_search_query")
    search_hits = None
    if isinstance(search_query, str) and search_query.strip():
        search_hits = portfolio.handle(store, "knowledge.search", {"query": search_query})["items"]

    cutover_ready = bool(
        converted["cutover_ready"]
        and compared["cutover_ready"]
        and imported["held_count"] == 0
    )
    return {
        "rehearsal_id": rehearsal_id,
        "cutover_ready": cutover_ready,
        "imported": True,
        "summary": converted["summary"],
        "manifest": manifest,
        "import_result": imported,
        "compare": compared,
        "portfolio_task_view_count": len(task_items),
        "search_hit_count": len(search_hits) if search_hits is not None else None,
        "unsupported_gaps": converted["unsupported_gaps"],
        "stop_conditions": [],
    }


_HANDLERS = {
    "legacy.inspect": _op_inspect,
    "legacy.convert": _op_convert,
    "legacy.rehearse": _op_rehearse,
}

SUPPORTED_OPS: tuple[str, ...] = tuple(sorted(_HANDLERS))


def handle(store: Any, op: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
    """Dispatch a typed ``legacy.*`` read-only conversion/rehearsal operation."""
    if not isinstance(op, str) or op not in _HANDLERS:
        raise ValueError(f"unknown legacy operation: {op!r}")
    if args is None:
        payload: dict[str, Any] = {}
    elif isinstance(args, dict):
        payload = dict(args)
    else:
        raise ValueError("args must be a dict or None")
    return _HANDLERS[op](store, payload)
