"""Loopback mutual-secret WebSocket UI adapter (websockets.asyncio) and local UI handlers."""
from __future__ import annotations

import asyncio
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import hmac
import http
import json
from pathlib import Path
import secrets
import threading
import time
from typing import Any, Callable
import urllib.parse

PROTOCOL_VERSION = "maven-ui/1"
WS_PATH = "/ws"
BIND_HOST = "127.0.0.1"

DEFAULT_TICKET_TTL = 15
MIN_TICKET_TTL = 1
MAX_TICKET_TTL = 60
MAX_PENDING_TICKETS = 128
MAX_FRAME_BYTES = 1024 * 1024  # 1 MiB
MAX_OUTCOME_CACHE = 512

ALLOWED_SCOPES = frozenset({"ui.read", "ui.read_write", "ui.companion"})
READ_OPS = frozenset({
    "view.snapshot",
    "project.list",
    "project.get",
    "project.history",
    "container.list",
    "container.get",
    "container.history",
    "task.list",
    "task.get",
    "task.history",
    "knowledge.list",
    "knowledge.get",
    "knowledge.history",
    "knowledge.search",
    "workspace.list",
    "workspace.get",
    "workspace.history",
    "focus.list",
    "focus.get",
    "focus.history",
    "changes.read",
    "operation.lookup",
    "activity.undo",
    "system.status",
    "peer.status",
    "peer.conflicts",
    "machine.status",
    "machine.list",
    "machine.health",
    "machine.diagnose",
    "machine.policy",
    "machine.rollout.status",
    "workforce.list",
    "calendar.list",
    "calendar.freshness",
    "calendar.availability",
    "calendar.source.list",
    "calendar.conflicts",
    "calendar.why_busy",
    "inbox.list",
    "inbox.get",
    "inbox.history",
    "inbox.preview",
    "inbox.reverse_preview",
    "inbox.rule_list",
    "planning.today",
    "planning.week",
    "planning.capacity",
    "inventory.asset.list",
    "inventory.project.view",
    "inventory.health",
    "inventory.global.view",
    "inventory.conflict.list",
    "local_binding.capabilities",
    "local_binding.readiness",
    "calendar_adapter.capabilities",
    "calendar_adapter.sources",
    "mail_adapter.capabilities",
    "mail_adapter.readiness",
    "skill.list",
    "rule.list",
    "vault.source_list",
    "vault.gaps",
    "collect.status",
    "recovery.authority.status",
    "recovery.protection.check",
    "recovery.backup.list",
    "secret.os_store.status",
    "secret.config.get",
    "local_binding.capabilities",
    "local_binding.readiness",
    "calendar_adapter.capabilities",
    "calendar_adapter.sources",
    "mail_adapter.capabilities",
    "mail_adapter.readiness",
    "effect.list",
    "job.list",
    "job.exceptions",
    "turn.workstreams",
    "memory.capabilities",
    "ui.state.get",
    "ui.context.resolve",
    "ui.discuss.preview",
    "ui.approval.preview",
    "ui.outcome.get",
    "ui.templates.info",
})
# Note: ui.discuss.receipt is intentionally excluded from wire WRITE_OPS;
# only verified native receipt paths calling ui.handle(store, ...) may set it.
WRITE_OPS = frozenset({
    "project.save",
    "container.save",
    "task.save",
    "knowledge.save",
    "focus.save",
    "inbox.open",
    "inbox.decide",
    "inbox.analyze_request",
    "ui.state.save",
    "ui.discuss.request",
})
COMPANION_FORBIDDEN_WRITE_OPS = frozenset({
    "project.save",
    "container.save",
    "inbox.open",
    "inbox.decide",
    "inbox.analyze_request",
})
COMPANION_FORBIDDEN_READ_OPS = frozenset({
    "inventory.global.view",
    "inbox.list",
    "inbox.get",
    "inbox.history",
    "inbox.preview",
    "inbox.reverse_preview",
    "inbox.rule_list",
    "calendar.list",
    "calendar.freshness",
    "calendar.availability",
    "calendar.source.list",
    "calendar.conflicts",
    "calendar.why_busy",
    "planning.today",
    "planning.week",
    "planning.capacity",
    "machine.list",
    "machine.health",
    "machine.diagnose",
    "machine.policy",
    "machine.rollout.status",
    "peer.status",
    "vault.source_list",
    "vault.gaps",
    "collect.status",
    "recovery.authority.status",
    "recovery.protection.check",
    "recovery.backup.list",
    "secret.os_store.status",
    "secret.config.get",
    "local_binding.capabilities",
    "local_binding.readiness",
    "calendar_adapter.capabilities",
    "calendar_adapter.sources",
    "mail_adapter.capabilities",
    "mail_adapter.readiness",
    "effect.list",
    "job.list",
    "job.exceptions",
})
COMPANION_PROJECT_SCOPED_OPS = frozenset({
    "project.get",
    "project.history",
    "task.list",
    "task.get",
    "task.history",
    "knowledge.list",
    "knowledge.get",
    "knowledge.history",
    "knowledge.search",
    "workspace.list",
    "workspace.get",
    "workspace.history",
    "focus.list",
    "focus.get",
    "focus.history",
    "view.snapshot",
    "inventory.asset.list",
    "inventory.project.view",
    "inventory.health",
    "inventory.conflict.list",
    "peer.conflicts",
    "workforce.list",
    "activity.undo",
})
ALLOWED_OPS = READ_OPS | WRITE_OPS

VALID_PROJECTIONS = frozenset({
    "projects",
    "tasks",
    "inbox",
    "calendar",
    "plan",
    "workers",
    "health",
    "ui",
})

KIND_TO_PROJECTION = {
    "project": "projects",
    "container": "projects",
    "knowledge": "projects",
    "workspace": "projects",
    "task": "tasks",
    "assignment": "workers",
    "inbox": "inbox",
    "inbox_row": "inbox",
    "message": "inbox",
    "calendar": "calendar",
    "event": "calendar",
    "focus": "plan",
    "plan": "plan",
    "inventory.asset": "health",
    "inventory.location": "health",
    "inventory.conflict": "health",
    "inventory.sync_rule": "health",
    "machine_sample": "health",
}

FORBIDDEN_STATE_KEYS = frozenset({
    "server_secret",
    "client_secret",
    "ticket_key",
    "master_key",
    "session_key",
    "password",
    "passwd",
    "secret",
    "token",
    "api_key",
    "access_token",
    "refresh_token",
    "private_key",
    "authorization",
    "cookie",
})

FORBIDDEN_AUTHORITY_KEYS = frozenset({
    "owner_proof",
    "os_owner_verified",
    "approved",
    "approval_grant",
    "bypass_approval",
    "force_approve",
})

# Only safe, non-sensitive record kinds may be resolved for UI context / Discuss handoffs.
SAFE_CONTEXT_KINDS = frozenset({
    "project",
    "task",
    "knowledge",
    "container",
    "focus",
    "inbox_row",
    "inventory.asset",
})

# In-process registry of running UI hubs keyed by resolved root path (zero tokens on disk).
_REGISTRY_LOCK = threading.Lock()
_ACTIVE_HUBS: dict[Path, _UIHub] = {}


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _store_epoch(store: Any) -> int:
    """Read live Store.projection_epoch() -> int (via peer_policy.Policy)."""
    val = store.projection_epoch()
    if type(val) is not int or val < 0:
        raise ValueError("Store.projection_epoch() must return a nonnegative integer")
    return val


def _validate_root(root: Path | str) -> Path:
    if isinstance(root, str):
        if not root.strip():
            raise ValueError("root path must be non-empty")
        path = Path(root)
    elif isinstance(root, Path):
        path = root
    else:
        raise ValueError("root must be a Path or string")
    if not path.is_absolute():
        raise ValueError("root path must be absolute")
    resolved = path.resolve()
    if resolved.exists() and not resolved.is_dir():
        raise ValueError("root path must be a directory")
    return resolved


def _check_no_forbidden_keys(obj: Any, forbidden: frozenset[str], *, context: str) -> None:
    if isinstance(obj, dict):
        for k, v in obj.items():
            if isinstance(k, str) and k.strip().lower() in forbidden:
                raise ValueError(f"Forbidden key {k!r} in {context}")
            _check_no_forbidden_keys(v, forbidden, context=context)
    elif isinstance(obj, list):
        for item in obj:
            _check_no_forbidden_keys(item, forbidden, context=context)


def _normalize_str_list(value: Any, *, field: str, max_items: int = 200) -> list[str]:
    if not isinstance(value, list):
        raise ValueError(f"{field} must be a list of non-empty strings")
    if len(value) > max_items:
        raise ValueError(f"{field} exceeds maximum length ({max_items})")
    out: list[str] = []
    seen: set[str] = set()
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise ValueError(f"{field} entries must be non-empty strings")
        clean = item.strip()
        if clean not in seen:
            seen.add(clean)
            out.append(clean)
    return out


def _compute_approval_preview(args: dict[str, Any]) -> dict[str, Any]:
    action_op = args.get("action_op")
    target = args.get("target")
    expected = args.get("expected")
    summary = args.get("summary", "")
    if not isinstance(action_op, str) or not action_op.strip():
        raise ValueError("action_op must be a non-empty string")
    if not isinstance(target, dict) or not target:
        raise ValueError("target must be a non-empty JSON object")
    if expected is not None and (not isinstance(expected, str) or not expected.strip()):
        raise ValueError("expected must be None or a non-empty revision string")
    if not isinstance(summary, str):
        raise ValueError("summary must be a string")
    _check_no_forbidden_keys(target, FORBIDDEN_STATE_KEYS, context="approval preview target")
    canonical = {
        "action_op": action_op.strip(),
        "target": target,
        "expected": expected,
        "summary": summary.strip(),
    }
    return {
        **canonical,
        "preview_digest": _sha256_hex(_canonical_json(canonical)),
        "owner_proof": False,
        "authority": "local-ui-client",
        "approved": False,
        "requires_independent_presence": True,
        "note": "Preview bound to exact target and revision; independent owner confirmation is required for protected effects.",
    }


def _templates_dir() -> Path:
    return Path(__file__).resolve().parents[2] / "maven_resources" / "templates" / "maven"


def _templates_info(kind: str = "all") -> dict[str, Any]:
    if kind not in {"all", "nexus", "companion", "layout", "theme"}:
        raise ValueError(f"Unsupported template kind: {kind!r}")
    base = _templates_dir()
    info = {
        "base_dir": str(base),
        "layout": str(base / "layouts" / "maven-nexus.json"),
        "theme": str(base / "themes" / "maven-nexus.json"),
        "mods": {
            "maven-nexus": str(base / "mods" / "maven-nexus"),
            "maven-companion": str(base / "mods" / "maven-companion"),
        },
        "exists": {
            "layout": (base / "layouts" / "maven-nexus.json").is_file(),
            "theme": (base / "themes" / "maven-nexus.json").is_file(),
            "maven-nexus": (base / "mods" / "maven-nexus" / "main.js").is_file(),
            "maven-companion": (base / "mods" / "maven-companion" / "main.js").is_file(),
        },
    }
    if kind == "nexus":
        return {"mod": "maven-nexus", "path": info["mods"]["maven-nexus"], "exists": info["exists"]["maven-nexus"]}
    if kind == "companion":
        return {"mod": "maven-companion", "path": info["mods"]["maven-companion"], "exists": info["exists"]["maven-companion"]}
    if kind == "layout":
        return {"layout": "maven-nexus", "path": info["layout"], "exists": info["exists"]["layout"]}
    if kind == "theme":
        return {"theme": "maven-nexus", "path": info["theme"], "exists": info["exists"]["theme"]}
    return info


# ---------------------------------------------------------------------------
# Strictly local SQLite schema, policy-epoch scrubbing & handle(store, op, args)
# ---------------------------------------------------------------------------

def _ensure_ui_tables(store: Any) -> None:
    with store.transaction():
        store.db.execute(
            """
            CREATE TABLE IF NOT EXISTS ui_view_state (
                view_id TEXT PRIMARY KEY,
                activity TEXT NOT NULL,
                project_id TEXT,
                selection_json TEXT NOT NULL,
                pinned_json TEXT NOT NULL,
                filters_json TEXT NOT NULL,
                draft_json TEXT NOT NULL,
                layout_overrides_json TEXT NOT NULL,
                policy_epoch INTEGER NOT NULL DEFAULT 0,
                revision INTEGER NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        store.db.execute(
            """
            CREATE TABLE IF NOT EXISTS ui_discuss_handoffs (
                handoff_id TEXT PRIMARY KEY,
                request_id TEXT NOT NULL UNIQUE,
                input_digest TEXT NOT NULL,
                target_kind TEXT NOT NULL,
                device_id TEXT NOT NULL,
                project_id TEXT,
                target_session_id TEXT,
                selection_json TEXT NOT NULL,
                note TEXT NOT NULL,
                preview_digest TEXT NOT NULL,
                policy_epoch INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL,
                created_at TEXT NOT NULL,
                expires_at INTEGER NOT NULL,
                receipt_json TEXT
            )
            """
        )
        # Upgrade existing local tables lacking policy_epoch cleanly.
        for table in ("ui_view_state", "ui_discuss_handoffs"):
            cols = {row["name"] for row in store.db.execute(f"PRAGMA table_info({table})").fetchall()}
            if "policy_epoch" not in cols:
                store.db.execute(f"ALTER TABLE {table} ADD COLUMN policy_epoch INTEGER NOT NULL DEFAULT 0")


def _enforce_policy_epoch(store: Any) -> int:
    """Scrub persisted drafts, selections, and handoff content from prior policy epochs.

    Retains handoff request_id and input_digest rows (marked 'withdrawn') so replay is impossible.
    """
    epoch = _store_epoch(store)
    now = _utc_now()
    with store.transaction():
        stale_views = store.db.execute(
            "SELECT 1 FROM ui_view_state WHERE policy_epoch < ? LIMIT 1", (epoch,)
        ).fetchone()
        if stale_views is not None:
            store.db.execute(
                """
                UPDATE ui_view_state
                SET project_id = NULL,
                    selection_json = '[]',
                    pinned_json = '[]',
                    filters_json = '{}',
                    draft_json = '{}',
                    policy_epoch = ?,
                    revision = revision + 1,
                    updated_at = ?
                WHERE policy_epoch < ?
                """,
                (epoch, now, epoch),
            )
        stale_handoffs = store.db.execute(
            "SELECT 1 FROM ui_discuss_handoffs WHERE policy_epoch < ? LIMIT 1", (epoch,)
        ).fetchone()
        if stale_handoffs is not None:
            store.db.execute(
                """
                UPDATE ui_discuss_handoffs
                SET project_id = NULL,
                    target_session_id = NULL,
                    selection_json = '[]',
                    note = '',
                    receipt_json = NULL,
                    status = 'withdrawn',
                    policy_epoch = ?
                WHERE policy_epoch < ?
                """,
                (epoch, epoch),
            )
    return epoch


def _row_to_view_state(row: Any, view_id: str, epoch: int) -> dict[str, Any]:
    if row is None:
        return {
            "view_id": view_id,
            "activity": "today",
            "project_id": None,
            "selection": [],
            "pinned_ids": [],
            "filters": {},
            "draft": {},
            "layout_overrides": {},
            "policy_epoch": epoch,
            "revision": 0,
            "updated_at": None,
        }
    return {
        "view_id": row["view_id"],
        "activity": row["activity"],
        "project_id": row["project_id"],
        "selection": json.loads(row["selection_json"]),
        "pinned_ids": json.loads(row["pinned_json"]),
        "filters": json.loads(row["filters_json"]),
        "draft": json.loads(row["draft_json"]),
        "layout_overrides": json.loads(row["layout_overrides_json"]),
        "policy_epoch": int(row["policy_epoch"]),
        "revision": int(row["revision"]),
        "updated_at": row["updated_at"],
    }


def _is_record_permitted(store: Any, rec: dict[str, Any]) -> bool:
    fn = getattr(store, "permitted", None)
    if not callable(fn):
        return True
    try:
        return bool(fn(rec["project_id"], rec["kind"], rec["id"], data=rec.get("data")))
    except TypeError:
        return bool(fn(rec["project_id"], rec["kind"], rec["id"]))


def _resolve_row_number(rec: dict[str, Any], *, fallback_rank: int, saved_rows: dict[str, int]) -> int:
    """Return integer row number: stored inbox_row.data.number for inbox_row; preserved integer for tasks/others."""
    if rec.get("kind") == "inbox_row":
        raw_num = (rec.get("data") or {}).get("number")
        if isinstance(raw_num, bool) or raw_num is None:
            raise ValueError(f"inbox_row {rec.get('id')!r} is missing stored numeric row number")
        try:
            num = int(str(raw_num).strip())
        except ValueError as exc:
            raise ValueError(f"inbox_row {rec.get('id')!r} has invalid row number: {raw_num!r}") from exc
        if num < 1:
            raise ValueError(f"inbox_row {rec.get('id')!r} row number must be >= 1")
        return num
    saved = saved_rows.get(rec["id"])
    if type(saved) is int and saved >= 1:
        return saved
    return fallback_rank


def _resolve_context(store: Any, args: dict[str, Any], epoch: int, *, for_model: bool = False) -> dict[str, Any]:
    from .discussion import _is_model_permitted
    view_id = str(args.get("view_id") or "nexus").strip()
    if not view_id:
        raise ValueError("view_id must be non-empty")
    project_filter = args.get("project_id")
    if project_filter is not None and (not isinstance(project_filter, str) or not project_filter.strip()):
        raise ValueError("project_id must be a non-empty string or None")

    row = store.db.execute("SELECT * FROM ui_view_state WHERE view_id = ?", (view_id,)).fetchone()
    state = _row_to_view_state(row, view_id, epoch)

    saved_rows: dict[str, int] = {}
    for item in state["selection"]:
        if isinstance(item, dict) and isinstance(item.get("id"), str):
            r = item.get("row")
            if type(r) is int and r >= 1:
                saved_rows[item["id"].strip()] = r
    raw_row_map = args.get("row_numbers")
    if isinstance(raw_row_map, dict):
        for k, v in raw_row_map.items():
            if isinstance(k, str) and type(v) is int and v >= 1:
                saved_rows[k.strip()] = v

    explicit_ids = args.get("selection_ids")
    pinned_mode = False
    if explicit_ids is not None:
        requested_ids = _normalize_str_list(explicit_ids, field="selection_ids")
    elif state["pinned_ids"]:
        requested_ids = list(state["pinned_ids"])
        pinned_mode = True
    else:
        requested_ids = [
            item["id"] for item in state["selection"]
            if isinstance(item, dict) and isinstance(item.get("id"), str) and item["id"].strip()
        ]

    records = store.list(project_id=project_filter) if project_filter else store.list()
    by_id: dict[str, list[dict[str, Any]]] = {}
    wanted = set(requested_ids)
    for rec in records:
        kind = rec.get("kind")
        rec_id = rec.get("id")
        if kind not in SAFE_CONTEXT_KINDS or rec_id not in wanted:
            continue
        if not _is_record_permitted(store, rec):
            continue
        by_id.setdefault(rec_id, []).append(rec)

    loaded: list[dict[str, Any]] = []
    missing: list[str] = []
    ambiguous: list[str] = []
    row_numbers: list[int] = []
    for idx, rec_id in enumerate(requested_ids, start=1):
        matches = by_id.get(rec_id)
        if not matches or (for_model and len(matches) == 1 and not _is_model_permitted(
            store, matches[0]["project_id"], matches[0]["kind"], rec_id, matches[0]["data"]
        )):
            missing.append(rec_id)
            continue
        if len(matches) > 1:
            # Never silently pick the first match when an ID is ambiguous across projects/kinds.
            ambiguous.append(rec_id)
            continue
        rec = matches[0]
        row_num = _resolve_row_number(rec, fallback_rank=idx, saved_rows=saved_rows)
        # Return only safe structured reference metadata — never raw private record payloads.
        loaded.append({
            "id": rec["id"],
            "kind": rec["kind"],
            "project_id": rec["project_id"],
            "revision": rec["revision"],
            "row": row_num,
        })
        row_numbers.append(row_num)

    if not requested_ids:
        status = "empty"
    elif not loaded:
        status = "failed"
    elif missing or ambiguous:
        status = "partial"
    else:
        status = "loaded"

    return {
        "view_id": view_id,
        "pinned": pinned_mode,
        "requested_ids": requested_ids,
        "loaded": loaded,
        "missing_ids": missing,
        "ambiguous_ids": ambiguous,
        "row_numbers": row_numbers,
        "count": len(loaded),
        "status": status,
        "policy_epoch": epoch,
        "read_only": True,
    }


def _build_discuss_preview(store: Any, args: dict[str, Any], epoch: int) -> dict[str, Any]:
    target_kind = args.get("target_kind", "nexus")
    if target_kind not in {"nexus", "project"}:
        raise ValueError("target_kind must be 'nexus' or 'project'")

    project_id = args.get("project_id")
    if target_kind == "project":
        if not isinstance(project_id, str) or not project_id.strip():
            raise ValueError("project_id is required for target_kind='project'")
        project_id = project_id.strip()
        if project_id == "nexus:inbox":
            raise ValueError("Global Inbox discussions must target the verified Nexus leader (target_kind='nexus')")
    elif project_id is not None:
        if not isinstance(project_id, str) or not project_id.strip():
            raise ValueError("project_id must be a non-empty string or None")
        project_id = project_id.strip()

    target_device_id = args.get("target_device_id") or store.device_id
    if not isinstance(target_device_id, str) or not target_device_id.strip():
        raise ValueError("target_device_id must be a non-empty string")
    if target_kind == "nexus" and target_device_id != store.device_id:
        raise ValueError("Global Nexus discussion must target the current machine's verified Nexus leader")

    target_session_id = args.get("target_session_id")
    if target_session_id is not None and (not isinstance(target_session_id, str) or not target_session_id.strip()):
        raise ValueError("target_session_id must be a non-empty string or None")

    note = args.get("note", "")
    if not isinstance(note, str) or len(note) > 8192:
        raise ValueError("note must be a string up to 8192 characters")

    ctx = _resolve_context(
        store,
        {
            "view_id": args.get("view_id", "nexus"),
            "selection_ids": args.get("selection_ids"),
            "row_numbers": args.get("row_numbers"),
            "project_id": project_id if target_kind == "project" else None,
        },
        epoch,
        for_model=True,
    )

    # Global Inbox rows route exclusively to the verified Nexus leader.
    if target_kind != "nexus" and any(
        item["kind"] == "inbox_row" or item["project_id"] == "nexus:inbox"
        for item in ctx["loaded"]
    ):
        raise ValueError("Global Inbox discussions must target the verified Nexus leader (target_kind='nexus')")

    canonical = {
        "target_kind": target_kind,
        "device_id": target_device_id,
        "project_id": project_id,
        "target_session_id": target_session_id,
        "selection": ctx["loaded"],
        "selection_ids": ctx["requested_ids"],
        "note": note,
        "policy_epoch": epoch,
    }
    return {
        **canonical,
        "loaded_count": ctx["count"],
        "missing_ids": ctx["missing_ids"],
        "ambiguous_ids": ctx["ambiguous_ids"],
        "row_numbers": ctx["row_numbers"],
        "resolution_status": ctx["status"],
        "preview_digest": _sha256_hex(_canonical_json(canonical)),
        "read_only": True,
        "owner_proof": False,
        "expires_in": 300,
    }


def handle(store: Any, op: str, args: dict[str, Any] | None) -> dict[str, Any]:
    """Handle ui.* operations against strictly local state in store.db."""
    if not isinstance(op, str) or not op.startswith("ui."):
        raise ValueError(f"Unsupported ui operation: {op!r}")
    if args is None:
        args = {}
    if not isinstance(args, dict):
        raise ValueError("args must be a JSON object")

    _check_no_forbidden_keys(args, FORBIDDEN_AUTHORITY_KEYS, context=op)

    if op == "ui.ticket":
        return ticket(
            store.root,
            scope=args.get("scope", "ui.read_write"),
            project_id=args.get("project_id"),
            ttl=args.get("ttl", DEFAULT_TICKET_TTL),
        )

    if op == "ui.templates.info":
        return _templates_info(args.get("kind", "all"))

    if op == "ui.approval.preview":
        return _compute_approval_preview(args)

    _ensure_ui_tables(store)
    epoch = _enforce_policy_epoch(store)

    if op == "ui.state.get":
        view_id = str(args.get("view_id") or "nexus").strip()
        if not view_id:
            raise ValueError("view_id must be non-empty")
        row = store.db.execute("SELECT * FROM ui_view_state WHERE view_id = ?", (view_id,)).fetchone()
        return _row_to_view_state(row, view_id, epoch)

    if op == "ui.state.save":
        _check_no_forbidden_keys(args, FORBIDDEN_STATE_KEYS, context="ui.state.save")
        view_id = str(args.get("view_id") or "nexus").strip()
        if not view_id:
            raise ValueError("view_id must be non-empty")
        with store.transaction():
            row = store.db.execute("SELECT * FROM ui_view_state WHERE view_id = ?", (view_id,)).fetchone()
            current = _row_to_view_state(row, view_id, epoch)

            activity = args.get("activity", current["activity"])
            if not isinstance(activity, str) or not activity.strip():
                raise ValueError("activity must be a non-empty string")
            activity = activity.strip()

            project_id = args.get("project_id", current["project_id"])
            if project_id is not None and (not isinstance(project_id, str) or not project_id.strip()):
                raise ValueError("project_id must be a non-empty string or None")

            selection = args.get("selection", current["selection"])
            if not isinstance(selection, list) or len(selection) > 500:
                raise ValueError("selection must be a list (max 500 items)")

            pinned_ids = (
                _normalize_str_list(args["pinned_ids"], field="pinned_ids")
                if "pinned_ids" in args
                else current["pinned_ids"]
            )
            filters = args.get("filters", current["filters"])
            if not isinstance(filters, dict):
                raise ValueError("filters must be a JSON object")
            draft = args.get("draft", current["draft"])
            if not isinstance(draft, dict):
                raise ValueError("draft must be a JSON object")
            layout_overrides = args.get("layout_overrides", current["layout_overrides"])
            if not isinstance(layout_overrides, dict):
                raise ValueError("layout_overrides must be a JSON object")

            revision = current["revision"] + 1
            now = _utc_now()
            store.db.execute(
                """
                INSERT INTO ui_view_state (
                    view_id, activity, project_id, selection_json, pinned_json,
                    filters_json, draft_json, layout_overrides_json, policy_epoch, revision, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(view_id) DO UPDATE SET
                    activity = excluded.activity,
                    project_id = excluded.project_id,
                    selection_json = excluded.selection_json,
                    pinned_json = excluded.pinned_json,
                    filters_json = excluded.filters_json,
                    draft_json = excluded.draft_json,
                    layout_overrides_json = excluded.layout_overrides_json,
                    policy_epoch = excluded.policy_epoch,
                    revision = excluded.revision,
                    updated_at = excluded.updated_at
                """,
                (
                    view_id,
                    activity,
                    project_id,
                    _canonical_json(selection),
                    _canonical_json(pinned_ids),
                    _canonical_json(filters),
                    _canonical_json(draft),
                    _canonical_json(layout_overrides),
                    epoch,
                    revision,
                    now,
                ),
            )
        return {
            "view_id": view_id,
            "activity": activity,
            "project_id": project_id,
            "selection": selection,
            "pinned_ids": pinned_ids,
            "filters": filters,
            "draft": draft,
            "layout_overrides": layout_overrides,
            "policy_epoch": epoch,
            "revision": revision,
            "updated_at": now,
        }

    if op == "ui.context.resolve":
        return _resolve_context(store, args, epoch)

    if op == "ui.discuss.preview":
        return _build_discuss_preview(store, args, epoch)

    if op == "ui.discuss.request":
        request_id = args.get("request_id")
        if not isinstance(request_id, str) or not request_id.strip():
            raise ValueError("request_id must be a non-empty string")
        request_id = request_id.strip()

        expected_digest = args.get("expected_preview_digest")
        if not isinstance(expected_digest, str) or not expected_digest.strip():
            raise ValueError("expected_preview_digest must be a non-empty string")

        ttl = args.get("ttl", 300)
        if not isinstance(ttl, int) or isinstance(ttl, bool) or not (10 <= ttl <= 3600):
            raise ValueError("ttl must be an integer between 10 and 3600")

        preview = _build_discuss_preview(store, args, epoch)
        input_digest = _sha256_hex(
            _canonical_json({
                "target_kind": preview["target_kind"],
                "device_id": preview["device_id"],
                "project_id": preview["project_id"],
                "target_session_id": preview["target_session_id"],
                "selection_ids": preview["selection_ids"],
                "note": preview["note"],
                "expected_preview_digest": expected_digest.strip(),
            })
        )

        # Check existing request_id FIRST so withdrawn/conflicting replays are caught even if preview changed.
        existing = store.db.execute(
            "SELECT * FROM ui_discuss_handoffs WHERE request_id = ?", (request_id,)
        ).fetchone()
        if existing is not None:
            if existing["status"] == "withdrawn":
                raise ValueError("Discussion request was invalidated by a policy withdrawal or scope change; create a new request_id")
            if existing["input_digest"] != input_digest:
                raise ValueError("request_id reused with different discussion inputs")
            if int(existing["expires_at"]) < int(time.time()):
                raise ValueError("Discussion handoff has expired; create a new request_id")
            stored_sel = json.loads(existing["selection_json"])
            return {
                "handoff_id": existing["handoff_id"],
                "request_id": existing["request_id"],
                "status": existing["status"],
                "target_kind": existing["target_kind"],
                "device_id": existing["device_id"],
                "project_id": existing["project_id"],
                "target_session_id": existing["target_session_id"],
                "selection": stored_sel,
                "selection_ids": [e["id"] if isinstance(e, dict) else e for e in stored_sel],
                "note": existing["note"],
                "preview_digest": existing["preview_digest"],
                "policy_epoch": int(existing["policy_epoch"]),
                "created_at": existing["created_at"],
                "expires_at": int(existing["expires_at"]),
                "read_only": True,
                "owner_proof": False,
                "receipt": json.loads(existing["receipt_json"]) if existing["receipt_json"] else None,
            }

        # Never stage partial, ambiguous, or empty discussion handoffs.
        if preview["missing_ids"]:
            raise ValueError(f"Cannot stage partial discussion handoff; missing records: {', '.join(preview['missing_ids'])}")
        if preview["ambiguous_ids"]:
            raise ValueError(f"Cannot stage discussion handoff with ambiguous record IDs: {', '.join(preview['ambiguous_ids'])}")
        if not preview["selection"]:
            raise ValueError("Cannot stage empty discussion handoff; select at least one permitted record")

        if not hmac.compare_digest(preview["preview_digest"], expected_digest.strip()):
            raise ValueError("Discussion target, selection, revisions, or policy epoch changed since preview; preserve selection and re-preview")

        with store.transaction():
            handoff_id = f"hdl-{secrets.token_hex(12)}"
            now_iso = _utc_now()
            expires_at = int(time.time()) + ttl
            store.db.execute(
                """
                INSERT INTO ui_discuss_handoffs (
                    handoff_id, request_id, input_digest, target_kind, device_id,
                    project_id, target_session_id, selection_json, note, preview_digest,
                    policy_epoch, status, created_at, expires_at, receipt_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)
                """,
                (
                    handoff_id,
                    request_id,
                    input_digest,
                    preview["target_kind"],
                    preview["device_id"],
                    preview["project_id"],
                    preview["target_session_id"],
                    _canonical_json(preview["selection"]),
                    preview["note"],
                    preview["preview_digest"],
                    epoch,
                    "requested",
                    now_iso,
                    expires_at,
                ),
            )

        return {
            "handoff_id": handoff_id,
            "request_id": request_id,
            "status": "requested",
            "target_kind": preview["target_kind"],
            "device_id": preview["device_id"],
            "project_id": preview["project_id"],
            "target_session_id": preview["target_session_id"],
            "selection": preview["selection"],
            "selection_ids": list(preview["selection_ids"]),
            "note": preview["note"],
            "preview_digest": preview["preview_digest"],
            "policy_epoch": epoch,
            "created_at": now_iso,
            "expires_at": expires_at,
            "read_only": True,
            "owner_proof": False,
            "receipt": None,
        }

    if op == "ui.discuss.receipt":
        handoff_id = args.get("handoff_id")
        if not isinstance(handoff_id, str) or not handoff_id.strip():
            raise ValueError("handoff_id must be a non-empty string")
        source = args.get("source")
        if not isinstance(source, str) or not source.strip():
            raise ValueError("source must be a non-empty string")
        loaded_ids = _normalize_str_list(args.get("loaded_ids", []), field="loaded_ids")
        missing_ids = _normalize_str_list(args.get("missing_ids", []), field="missing_ids")
        row_numbers = args.get("row_numbers", [])
        if not isinstance(row_numbers, list) or not all(
            isinstance(n, int) and not isinstance(n, bool) and n >= 1 for n in row_numbers
        ):
            raise ValueError("row_numbers must be a list of positive integers")

        claimed_status = args.get("status")
        if claimed_status is None:
            if missing_ids and loaded_ids:
                claimed_status = "partial"
            elif missing_ids and not loaded_ids:
                claimed_status = "failed"
            else:
                claimed_status = "loaded"
        if claimed_status not in {"loaded", "partial", "failed"}:
            raise ValueError("status must be 'loaded', 'partial', or 'failed'")
        if missing_ids and claimed_status == "loaded":
            raise ValueError("Cannot report full 'loaded' receipt when missing_ids is non-empty")

        with store.transaction():
            row = store.db.execute(
                "SELECT * FROM ui_discuss_handoffs WHERE handoff_id = ?", (handoff_id.strip(),)
            ).fetchone()
            if row is None:
                raise ValueError(f"Unknown handoff_id: {handoff_id!r}")
            if row["status"] == "withdrawn" or int(row["policy_epoch"]) < epoch:
                raise ValueError("Discussion handoff was withdrawn by a policy or scope change; receipt refused")
            if int(row["expires_at"]) < int(time.time()):
                raise ValueError("Discussion handoff has expired; receipt refused")
            stored_sel = json.loads(row["selection_json"])
            requested = {e["id"] if isinstance(e, dict) else e for e in stored_sel}
            if requested and not set(loaded_ids).issubset(requested):
                raise ValueError("loaded_ids must be a subset of the requested selection_ids")
            if requested and len(loaded_ids) < len(requested) and claimed_status == "loaded":
                raise ValueError("Cannot report full 'loaded' receipt when not all requested items loaded")

            receipt = {
                "source": source.strip(),
                "loaded_ids": loaded_ids,
                "missing_ids": missing_ids,
                "row_numbers": row_numbers,
                "count": len(loaded_ids),
                "status": claimed_status,
                "confirmed_at": _utc_now(),
            }
            store.db.execute(
                "UPDATE ui_discuss_handoffs SET status = ?, receipt_json = ? WHERE handoff_id = ?",
                (claimed_status, _canonical_json(receipt), handoff_id.strip()),
            )

        return {
            "handoff_id": row["handoff_id"],
            "request_id": row["request_id"],
            "status": claimed_status,
            "policy_epoch": epoch,
            "receipt": receipt,
        }

    raise ValueError(f"Unknown ui operation: {op!r}")


# ---------------------------------------------------------------------------
# In-process single-use 15s tickets + websockets.asyncio typed UI server
# ---------------------------------------------------------------------------

class _Session:
    def __init__(
        self,
        ws: Any,
        *,
        session_id: str,
        scope: str,
        bound_project_id: str | None,
    ) -> None:
        self.ws = ws
        self.session_id = session_id
        self.scope = scope
        self.bound_project_id = bound_project_id
        self.projections: set[str] = set()
        self.delivered_sequence = 0
        self.filter_project_id: str | None = bound_project_id
        self.send_lock = asyncio.Lock()

    async def send_json(self, payload: dict[str, Any]) -> None:
        raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
        async with self.send_lock:
            await self.ws.send(raw)


class _UIHub:
    def __init__(
        self,
        *,
        root: Path,
        port: int,
        instance_id: str,
        dispatch: Callable[[str, dict[str, Any]], dict[str, Any]],
    ) -> None:
        self.root = root
        self.host = BIND_HOST
        self.port = port
        self.instance_id = instance_id
        self.dispatch = dispatch

        self._ticket_lock = threading.Lock()
        self._tickets: dict[str, dict[str, Any]] = {}
        self._sessions: dict[str, _Session] = {}
        # Outcomes cache: request_id -> {scope, project_id, policy_epoch, input_digest, op, ok, result, invalidated, recorded_at}
        self._outcomes: dict[str, dict[str, Any]] = {}
        self._store_seq: int = 0
        self._policy_epoch: int = 0

    def _read_store_state(self) -> tuple[int, int]:
        """Read live (projection_epoch, sequence) directly from the profile's Store."""
        from .store import Store
        with closing(Store(self.root)) as store:
            seq = int(store.sequence())
            return _store_epoch(store), max(0, seq)

    def _read_policy_epoch(self) -> int:
        """Read live Store.projection_epoch() directly from the profile's Store (no fallback)."""
        epoch, _seq = self._read_store_state()
        return epoch

    def _sync_policy_epoch(self, epoch: int) -> bool:
        """If policy epoch advanced, purge all older outcome payloads while retaining request_id digests."""
        if epoch <= self._policy_epoch:
            return False
        self._policy_epoch = epoch
        for entry in self._outcomes.values():
            if entry["policy_epoch"] < epoch:
                entry["result"] = None
                entry["invalidated"] = True
        return True

    def issue_ticket(
        self,
        *,
        scope: str = "ui.read_write",
        project_id: str | None = None,
        ttl: int = DEFAULT_TICKET_TTL,
    ) -> dict[str, Any]:
        if not isinstance(scope, str) or scope not in ALLOWED_SCOPES:
            raise ValueError(f"Invalid UI ticket scope: {scope!r}")
        if project_id is not None:
            if not isinstance(project_id, str) or not project_id.strip():
                raise ValueError("project_id must be a non-empty string when provided")
            project_id = project_id.strip()
        if scope == "ui.companion" and project_id is None:
            raise ValueError("project_id is required for ui.companion scope")
        if scope != "ui.companion" and project_id is not None:
            raise ValueError("project_id binding is only valid for ui.companion scope")
        if not isinstance(ttl, int) or isinstance(ttl, bool) or not (MIN_TICKET_TTL <= ttl <= MAX_TICKET_TTL):
            raise ValueError(f"ttl must be an integer between {MIN_TICKET_TTL} and {MAX_TICKET_TTL}")

        now_mono = time.monotonic()
        now_wall = int(time.time())
        ticket_id = secrets.token_hex(16)
        server_secret = secrets.token_hex(32)
        client_secret = secrets.token_hex(32)

        with self._ticket_lock:
            expired = [tid for tid, entry in self._tickets.items() if entry["expires_mono"] <= now_mono]
            for tid in expired:
                del self._tickets[tid]
            while len(self._tickets) >= MAX_PENDING_TICKETS:
                oldest = next(iter(self._tickets))
                del self._tickets[oldest]
            self._tickets[ticket_id] = {
                "server_secret": server_secret,
                "client_secret": client_secret,
                "scope": scope,
                "project_id": project_id,
                "expires_mono": now_mono + ttl,
            }

        return {
            "protocol": PROTOCOL_VERSION,
            "url": f"ws://{self.host}:{self.port}{WS_PATH}",
            "host": self.host,
            "port": self.port,
            "instance_id": self.instance_id,
            "ticket_id": ticket_id,
            "server_secret": server_secret,
            "client_secret": client_secret,
            "scope": scope,
            "project_id": project_id,
            "expires_at": now_wall + ttl,
            "owner_proof": False,
            "authority": "local-ui-client",
        }

    def consume_ticket(self, ticket_id: str) -> dict[str, Any] | None:
        now_mono = time.monotonic()
        with self._ticket_lock:
            entry = self._tickets.pop(ticket_id, None)
        if entry is None or entry["expires_mono"] <= now_mono:
            return None
        return entry

    def _record_outcome(
        self,
        *,
        request_id: str,
        scope: str,
        project_id: str | None,
        policy_epoch: int,
        op: str,
        input_digest: str,
        ok: bool,
        result: dict[str, Any],
    ) -> None:
        if len(self._outcomes) >= MAX_OUTCOME_CACHE and request_id not in self._outcomes:
            oldest = next(iter(self._outcomes))
            del self._outcomes[oldest]
        self._outcomes[request_id] = {
            "request_id": request_id,
            "scope": scope,
            "project_id": project_id,
            "policy_epoch": policy_epoch,
            "op": op,
            "input_digest": input_digest,
            "ok": ok,
            "result": result,
            "invalidated": False,
            "recorded_at": _utc_now(),
        }

    async def _send_auth_error(self, ws: Any, code_str: str, message: str, *, close_code: int = 4401) -> None:
        try:
            await ws.send(json.dumps({"type": "auth.error", "code": code_str, "message": message}, separators=(",", ":")))
        except Exception:
            pass
        try:
            await ws.close(close_code, code_str)
        except Exception:
            pass

    async def _authenticate(self, ws: Any) -> _Session | None:
        try:
            raw_hello = await asyncio.wait_for(ws.recv(), timeout=10.0)
        except asyncio.TimeoutError:
            await self._send_auth_error(ws, "auth_timeout", "Authentication timed out", close_code=4408)
            return None
        if not isinstance(raw_hello, str):
            await self._send_auth_error(ws, "invalid_frame", "Text auth frame required", close_code=4400)
            return None
        try:
            hello = json.loads(raw_hello)
        except ValueError:
            await self._send_auth_error(ws, "invalid_json", "Malformed auth JSON", close_code=4400)
            return None
        if not isinstance(hello, dict) or hello.get("type") != "auth.hello":
            await self._send_auth_error(ws, "auth_required", "Mutual authentication required before data exchange", close_code=4401)
            return None
        if hello.get("protocol") != PROTOCOL_VERSION:
            await self._send_auth_error(ws, "protocol_mismatch", "Unsupported UI protocol", close_code=4400)
            return None
        ticket_id = hello.get("ticket_id")
        if not isinstance(ticket_id, str) or len(ticket_id) < 16:
            await self._send_auth_error(ws, "invalid_ticket", "Invalid ticket_id", close_code=4401)
            return None

        entry = self.consume_ticket(ticket_id)
        if entry is None:
            await self._send_auth_error(ws, "invalid_or_expired_ticket", "Ticket unknown, expired, or already used", close_code=4403)
            return None

        await ws.send(
            json.dumps(
                {
                    "type": "auth.server",
                    "protocol": PROTOCOL_VERSION,
                    "instance_id": self.instance_id,
                    "server_secret": entry["server_secret"],
                },
                separators=(",", ":"),
            )
        )

        try:
            raw_client = await asyncio.wait_for(ws.recv(), timeout=10.0)
        except asyncio.TimeoutError:
            await self._send_auth_error(ws, "auth_timeout", "Client proof timed out", close_code=4408)
            return None
        if not isinstance(raw_client, str):
            await self._send_auth_error(ws, "invalid_frame", "Text auth frame required", close_code=4400)
            return None
        try:
            client_msg = json.loads(raw_client)
        except ValueError:
            await self._send_auth_error(ws, "invalid_json", "Malformed auth JSON", close_code=4400)
            return None
        if not isinstance(client_msg, dict) or client_msg.get("type") != "auth.client":
            await self._send_auth_error(ws, "auth_required", "Expected auth.client response", close_code=4401)
            return None
        presented = client_msg.get("client_secret")
        if not isinstance(presented, str) or not hmac.compare_digest(presented, entry["client_secret"]):
            await self._send_auth_error(ws, "client_secret_mismatch", "Mutual authentication failed", close_code=4403)
            return None

        session_id = secrets.token_hex(16)
        await ws.send(
            json.dumps(
                {
                    "type": "auth.ok",
                    "protocol": PROTOCOL_VERSION,
                    "session_id": session_id,
                    "instance_id": self.instance_id,
                    "scope": entry["scope"],
                    "project_id": entry["project_id"],
                    "owner_proof": False,
                    "authority": "local-ui-client",
                    "sequence": self._store_seq,
                },
                separators=(",", ":"),
            )
        )
        return _Session(
            ws,
            session_id=session_id,
            scope=entry["scope"],
            bound_project_id=entry["project_id"],
        )

    async def handle_connection(self, ws: Any) -> None:
        from websockets.exceptions import ConnectionClosed

        session: _Session | None = None
        try:
            session = await self._authenticate(ws)
            if session is None:
                return
            self._sessions[session.session_id] = session

            async for raw in ws:
                if not isinstance(raw, str):
                    await ws.close(1003, "Text JSON frames only")
                    return
                try:
                    msg = json.loads(raw)
                except ValueError:
                    await ws.close(1003, "Invalid JSON")
                    return
                if not isinstance(msg, dict):
                    await ws.close(1003, "JSON object required")
                    return
                await self._handle_message(session, msg)
        except (ConnectionClosed, ConnectionError, OSError):
            pass
        finally:
            if session is not None:
                self._sessions.pop(session.session_id, None)

    async def _handle_message(self, session: _Session, msg: dict[str, Any]) -> None:
        msg_type = msg.get("type")
        msg_id = msg.get("id")

        if msg_type == "ping":
            await session.send_json({"type": "pong", "id": msg_id, "sequence": self._store_seq, "server_time": int(time.time())})
            return

        if msg_type == "subscribe":
            raw_projs = msg.get("projections", [])
            if not isinstance(raw_projs, list) or not all(isinstance(p, str) for p in raw_projs):
                await session.send_json({"type": "res", "id": msg_id, "ok": False, "error": {"code": "invalid_args", "message": "projections must be a list of strings"}})
                return
            invalid = [p for p in raw_projs if p not in VALID_PROJECTIONS]
            if invalid:
                await session.send_json({"type": "res", "id": msg_id, "ok": False, "error": {"code": "invalid_projection", "message": f"Unknown projections: {invalid}"}})
                return

            filter_pid = msg.get("project_id")
            if session.bound_project_id:
                if filter_pid is not None and filter_pid != session.bound_project_id:
                    await session.send_json({"type": "res", "id": msg_id, "ok": False, "error": {"code": "scope_violation", "message": "Companion session is bound to another project"}})
                    return
                filter_pid = session.bound_project_id

            # Do not interleave a watcher broadcast with subscription catch-up.
            session.projections.clear()
            from_seq = msg.get("sequence", msg.get("from_seq"))
            snapshot_required = self._sync_policy_epoch(await asyncio.to_thread(self._read_policy_epoch))
            replay_items: list[dict[str, Any]] = []
            current_seq = self._store_seq

            if isinstance(from_seq, int) and not isinstance(from_seq, bool) and from_seq >= 0:
                try:
                    res = await asyncio.to_thread(self.dispatch, "changes.read", {"sequence": from_seq, "wait": 0})
                    if isinstance(res, dict) and isinstance(res.get("sequence"), int):
                        current_seq = res["sequence"]
                        if res.get("reset") or res.get("more"):
                            snapshot_required = True
                        else:
                            replay_items = list(res.get("items") or [])
                except ValueError:
                    snapshot_required = True

            if current_seq < self._store_seq:
                current_seq = self._store_seq
                snapshot_required = True
            elif current_seq > self._store_seq:
                self._store_seq = current_seq
            session.delivered_sequence = current_seq
            session.filter_project_id = filter_pid
            session.projections = set(raw_projs)
            await session.send_json({
                "type": "res",
                "id": msg_id,
                "ok": True,
                "result": {
                    "subscribed": sorted(session.projections),
                    "project_id": session.filter_project_id,
                    "sequence": current_seq,
                    "snapshot_required": snapshot_required,
                },
            })
            if snapshot_required:
                await session.send_json({"type": "event", "sequence": current_seq, "projection": "*", "kind": "gap", "reason": "sequence_gap"})
            elif replay_items:
                await self._send_matching(session, current_seq, replay_items)
            return

        if msg_type == "unsubscribe":
            raw_projs = msg.get("projections")
            if raw_projs is None:
                session.projections.clear()
            elif isinstance(raw_projs, list):
                for p in raw_projs:
                    if isinstance(p, str):
                        session.projections.discard(p)
            await session.send_json({"type": "res", "id": msg_id, "ok": True, "result": {"subscribed": sorted(session.projections), "sequence": self._store_seq}})
            return

        if msg_type == "req":
            await self._handle_request(session, msg_id, msg.get("op"), msg.get("args"))
            return

        await session.send_json({"type": "res", "id": msg_id, "ok": False, "error": {"code": "unknown_message_type", "message": f"Unsupported message type: {msg_type!r}"}})

    async def _handle_request(self, session: _Session, msg_id: Any, op: Any, args: Any) -> None:
        if not isinstance(op, str) or op not in ALLOWED_OPS:
            await session.send_json({"type": "res", "id": msg_id, "ok": False, "error": {"code": "forbidden_op", "message": f"Operation not permitted over UI adapter: {op!r}"}})
            return
        if args is None:
            args = {}
        if not isinstance(args, dict):
            await session.send_json({"type": "res", "id": msg_id, "ok": False, "error": {"code": "invalid_args", "message": "args must be a JSON object"}})
            return

        try:
            _check_no_forbidden_keys(args, FORBIDDEN_AUTHORITY_KEYS, context=op)
        except ValueError as err:
            await session.send_json({"type": "res", "id": msg_id, "ok": False, "error": {"code": "authority_rejected", "message": str(err)}})
            return

        if op in WRITE_OPS and session.scope == "ui.read":
            await session.send_json({"type": "res", "id": msg_id, "ok": False, "error": {"code": "read_only_scope", "message": f"Write op {op!r} requires a write-capable UI scope"}})
            return

        # Always refresh policy epoch and invalidate stale cached outcomes BEFORE reusing any data.
        current_epoch = await asyncio.to_thread(self._read_policy_epoch)
        self._sync_policy_epoch(current_epoch)

        # Never allow applying undo over the UI wire; only preview is permitted without owner console review.
        if op == "activity.undo" and "preview" in args:
            await session.send_json({
                "type": "res",
                "id": msg_id,
                "ok": False,
                "error": {
                    "code": "owner_review_required",
                    "message": "Applying activity.undo requires independent owner console review; UI supports preview only",
                },
            })
            return

        # Enforce companion project isolation strictly on server side.
        if session.bound_project_id:
            if op in COMPANION_FORBIDDEN_WRITE_OPS or op in COMPANION_FORBIDDEN_READ_OPS:
                await session.send_json({"type": "res", "id": msg_id, "ok": False, "error": {"code": "scope_violation", "message": f"Operation {op!r} is not permitted in companion scope"}})
                return
            if op in {"task.save", "focus.save", "knowledge.save"} and args.get("project_id") != session.bound_project_id:
                await session.send_json({"type": "res", "id": msg_id, "ok": False, "error": {"code": "scope_violation", "message": "Companion session cannot modify records outside its bound project"}})
                return
            if op in COMPANION_PROJECT_SCOPED_OPS:
                if args.get("project_id") is not None and args.get("project_id") != session.bound_project_id:
                    await session.send_json({"type": "res", "id": msg_id, "ok": False, "error": {"code": "scope_violation", "message": "Companion session cannot query another project"}})
                    return
                args = {**args, "project_id": session.bound_project_id}

        if op == "task.save":
            req_id = args.get("request_id")
            if (
                not isinstance(args.get("project_id"), str)
                or not args["project_id"].strip()
                or not isinstance(args.get("id"), str)
                or not args["id"].strip()
                or not isinstance(args.get("data"), dict)
                or not isinstance(req_id, str)
                or not req_id.strip()
                or "expected" not in args
                or (args["expected"] is not None and not isinstance(args["expected"], str))
            ):
                await session.send_json({
                    "type": "res",
                    "id": msg_id,
                    "ok": False,
                    "error": {"code": "invalid_args", "message": "task.save requires project_id, id, data (dict), expected (str|None), and request_id"},
                })
                return

        if op == "ui.outcome.get":
            req_id = args.get("request_id")
            if not isinstance(req_id, str) or not req_id.strip():
                await session.send_json({"type": "res", "id": msg_id, "ok": False, "error": {"code": "invalid_args", "message": "request_id must be a non-empty string"}})
                return
            clean_id = req_id.strip()
            cached = self._outcomes.get(clean_id)
            if cached is not None:
                same_binding = (
                    cached["scope"] == session.scope
                    and cached["project_id"] == session.bound_project_id
                    and cached["policy_epoch"] == current_epoch
                    and not cached["invalidated"]
                )
                if same_binding:
                    await session.send_json({
                        "type": "res",
                        "id": msg_id,
                        "ok": True,
                        "result": {
                            "found": True,
                            "request_id": clean_id,
                            "op": cached["op"],
                            "ok": cached["ok"],
                            "result": cached["result"],
                            "policy_epoch": current_epoch,
                            "recorded_at": cached["recorded_at"],
                        },
                    })
                    return
                # Different scope/project or invalidated epoch: NEVER reuse cached payload!
                await session.send_json({
                    "type": "res",
                    "id": msg_id,
                    "ok": True,
                    "result": {
                        "found": False,
                        "request_id": clean_id,
                        "invalidated": bool(cached["invalidated"] or cached["policy_epoch"] < current_epoch),
                        "policy_epoch": current_epoch,
                    },
                })
                return
            # Fallback to non-payload receipt lookup (operation.lookup returns status/revision only, no payload).
            try:
                lookup = await asyncio.to_thread(self.dispatch, "operation.lookup", {"request_id": clean_id})
                if isinstance(lookup, dict) and lookup.get("status") not in (None, "unknown"):
                    result = {"found": True, "request_id": clean_id, "ok": True, "result": lookup, "policy_epoch": current_epoch}
                else:
                    result = {"found": False, "request_id": clean_id, "policy_epoch": current_epoch}
            except ValueError:
                result = {"found": False, "request_id": clean_id, "policy_epoch": current_epoch}
            await session.send_json({"type": "res", "id": msg_id, "ok": True, "result": result})
            return

        if op == "ui.approval.preview":
            try:
                result = await asyncio.to_thread(self.dispatch, op, args)
            except ValueError:
                try:
                    result = _compute_approval_preview(args)
                except ValueError as err:
                    await session.send_json({"type": "res", "id": msg_id, "ok": False, "error": {"code": "rejected", "message": str(err)}})
                    return
            await session.send_json({"type": "res", "id": msg_id, "ok": True, "result": result})
            return

        request_id = args.get("request_id") if op in WRITE_OPS and isinstance(args.get("request_id"), str) else None
        input_digest = _sha256_hex(_canonical_json({"op": op, "args": args})) if request_id else None
        if request_id and request_id in self._outcomes:
            prev = self._outcomes[request_id]
            if prev["input_digest"] != input_digest:
                await session.send_json({"type": "res", "id": msg_id, "ok": False, "error": {"code": "request_id_conflict", "message": "request_id reused with different payload"}})
                return
            if prev["invalidated"] or prev["policy_epoch"] < current_epoch:
                await session.send_json({"type": "res", "id": msg_id, "ok": False, "error": {"code": "policy_epoch_changed", "message": "Request outcome was invalidated by a policy change; do not replay"}})
                return
            if prev["scope"] == session.scope and prev["project_id"] == session.bound_project_id:
                await session.send_json({"type": "res", "id": msg_id, "ok": prev["ok"], "result" if prev["ok"] else "error": prev["result"]})
                return
            # Different client scope/project: refuse cross-scope cached payload reuse.
            await session.send_json({"type": "res", "id": msg_id, "ok": False, "error": {"code": "scope_violation", "message": "request_id belongs to a different UI scope or project"}})
            return

        try:
            result = await asyncio.to_thread(self.dispatch, op, args)
            if not isinstance(result, dict):
                raise TypeError("dispatch must return a dict")
        except ValueError as err:
            await session.send_json({"type": "res", "id": msg_id, "ok": False, "error": {"code": "rejected", "message": str(err)}})
            return
        except Exception:
            await session.send_json({"type": "res", "id": msg_id, "ok": False, "error": {"code": "internal_error", "message": "Operation failed"}})
            return

        if op == "view.snapshot":
            snap_seq = result.get("sequence")
            if isinstance(snap_seq, int) and snap_seq > self._store_seq:
                self._store_seq = snap_seq
            result = {
                **result,
                "sequence": result.get("sequence", self._store_seq),
                "policy_epoch": current_epoch,
                "instance_id": self.instance_id,
                "owner_proof": False,
            }

        if request_id and input_digest:
            self._record_outcome(
                request_id=request_id,
                scope=session.scope,
                project_id=session.bound_project_id,
                policy_epoch=current_epoch,
                op=op,
                input_digest=input_digest,
                ok=True,
                result=result,
            )

        await session.send_json({"type": "res", "id": msg_id, "ok": True, "result": result})

    async def _deliver_items_to_session(self, session: _Session, sequence: int, items: list[dict[str, Any]]) -> None:
        # A newly subscribed client can be ahead of the shared watcher. changes_since
        # returns one unfiltered item per log position, in sequence order.
        fresh = sequence - session.delivered_sequence
        if fresh <= 0:
            return
        session.delivered_sequence = sequence
        await self._send_matching(session, sequence, items[-fresh:] if fresh < len(items) else items)

    async def _send_matching(self, session: _Session, sequence: int, items: list[dict[str, Any]]) -> None:
        matched: list[dict[str, Any]] = []
        projections: set[str] = set()
        for item in items:
            proj = KIND_TO_PROJECTION.get(item.get("kind"), "health")
            if proj not in session.projections:
                continue
            if session.filter_project_id and item.get("project_id") != session.filter_project_id:
                continue
            matched.append(item)
            projections.add(proj)
        if not matched:
            return
        await session.send_json({
            "type": "event",
            "sequence": sequence,
            "projections": sorted(projections),
            "kind": "changed",
            "items": matched,
        })

    async def watch_store_changes(self, stop_event: Any) -> None:
        """Watch real store log via dispatch('changes.read', {'sequence': n, 'wait': 1}) in worker thread."""
        epoch, live_seq = await asyncio.to_thread(self._read_store_state)
        self._sync_policy_epoch(epoch)
        if live_seq > self._store_seq:
            self._store_seq = live_seq
        watcher_epoch = self._policy_epoch
        while not stop_event.is_set():
            if not any(s.projections for s in self._sessions.values()):
                await asyncio.sleep(0.05)
                continue
            try:
                res = await asyncio.to_thread(self.dispatch, "changes.read", {"sequence": self._store_seq, "wait": 1})
            except ValueError:
                return
            except Exception:
                await asyncio.sleep(0.25)
                continue
            if not isinstance(res, dict) or not isinstance(res.get("sequence"), int):
                continue

            self._sync_policy_epoch(await asyncio.to_thread(self._read_policy_epoch))
            epoch_changed = self._policy_epoch != watcher_epoch
            watcher_epoch = self._policy_epoch
            new_seq = res["sequence"]
            reset = bool(res.get("reset"))
            items = list(res.get("items") or [])
            if reset or epoch_changed:
                self._store_seq = new_seq
                await self._broadcast_gap(new_seq, "policy_epoch_changed" if epoch_changed else "store_reset")
            elif items or new_seq != self._store_seq:
                self._store_seq = new_seq
                if items:
                    await self._broadcast_items(new_seq, items)

    async def _broadcast_gap(self, sequence: int, reason: str) -> None:
        stale: list[str] = []
        for sid, sess in list(self._sessions.items()):
            if not sess.projections:
                continue
            try:
                sess.delivered_sequence = sequence
                await sess.send_json({"type": "event", "sequence": sequence, "projection": "*", "kind": "gap", "reason": reason})
            except Exception:
                stale.append(sid)
        for sid in stale:
            self._sessions.pop(sid, None)

    async def _broadcast_items(self, sequence: int, items: list[dict[str, Any]]) -> None:
        stale: list[str] = []
        for sid, sess in list(self._sessions.items()):
            if not sess.projections:
                continue
            try:
                await self._deliver_items_to_session(sess, sequence, items)
            except Exception:
                stale.append(sid)
        for sid in stale:
            self._sessions.pop(sid, None)

    async def close_all(self) -> None:
        for sess in list(self._sessions.values()):
            try:
                await sess.ws.close(1001, "Server shutting down")
            except Exception:
                pass
        self._sessions.clear()


def ticket(
    root: Path | str,
    scope: str = "ui.read_write",
    project_id: str | None = None,
    *,
    ttl: int = DEFAULT_TICKET_TTL,
) -> dict[str, Any]:
    """Mint a single-use, 15s in-memory mutual-secret ticket for the running UI server."""
    resolved = _validate_root(root)
    with _REGISTRY_LOCK:
        hub = _ACTIVE_HUBS.get(resolved)
    if hub is None:
        raise ValueError("UI runtime server is not running for this profile")
    return hub.issue_ticket(scope=scope, project_id=project_id, ttl=ttl)


def serve(
    root: Path | str,
    dispatch: Callable[[str, dict[str, Any]], dict[str, Any]],
    stop_event: Any,
    on_ready: Callable[[dict[str, Any]], None] | None = None,
) -> None:
    """Run the 127.0.0.1 ephemeral websockets.asyncio UI server until stop_event is set."""
    resolved = _validate_root(root)
    if not callable(dispatch):
        raise ValueError("dispatch must be callable")

    import websockets.asyncio.server as ws_server  # lazy optional dependency (websockets>=14,<17)

    instance_id = secrets.token_hex(16)

    async def _run() -> None:
        hub: _UIHub | None = None
        expected_host = ""

        def _process_request(connection: Any, request: Any) -> Any:
            remote = getattr(connection, "remote_address", None)
            peer_ip = remote[0] if isinstance(remote, tuple) and remote else None
            if peer_ip != BIND_HOST:
                return connection.respond(http.HTTPStatus.FORBIDDEN, "Loopback connections only\n")
            parsed = urllib.parse.urlsplit(request.path)
            if parsed.path != WS_PATH or parsed.query or parsed.fragment or "?" in request.path:
                return connection.respond(http.HTTPStatus.NOT_FOUND, "Invalid WebSocket path\n")
            headers: dict[str, list[str]] = {}
            items = request.headers.raw_items() if hasattr(request.headers, "raw_items") else request.headers.items()
            for k, v in items:
                headers.setdefault(k.lower(), []).append(v)
            hosts = headers.get("host", [])
            if len(hosts) != 1 or hosts[0].strip().lower() != expected_host:
                return connection.respond(http.HTTPStatus.FORBIDDEN, "Host header mismatch\n")
            if "origin" in headers:
                return connection.respond(http.HTTPStatus.FORBIDDEN, "Browser Origin rejected\n")
            if "authorization" in headers or "cookie" in headers:
                return connection.respond(http.HTTPStatus.FORBIDDEN, "Ambient credentials rejected\n")
            return None

        async def _handler(ws: Any) -> None:
            assert hub is not None
            await hub.handle_connection(ws)

        server = await ws_server.serve(
            _handler,
            BIND_HOST,
            0,
            process_request=_process_request,
            max_size=MAX_FRAME_BYTES,
            max_queue=64,
            ping_interval=20,
            ping_timeout=20,
        )
        bound_port = int(server.sockets[0].getsockname()[1])
        expected_host = f"{BIND_HOST}:{bound_port}"
        hub = _UIHub(root=resolved, port=bound_port, instance_id=instance_id, dispatch=dispatch)
        init_epoch, init_seq = await asyncio.to_thread(hub._read_store_state)
        hub._policy_epoch = init_epoch
        hub._store_seq = init_seq

        with _REGISTRY_LOCK:
            _ACTIVE_HUBS[resolved] = hub

        watcher = asyncio.create_task(hub.watch_store_changes(stop_event))
        if on_ready is not None:
            on_ready({
                "host": BIND_HOST,
                "port": bound_port,
                "url": f"ws://{expected_host}{WS_PATH}",
                "instance_id": instance_id,
            })

        try:
            while not stop_event.is_set():
                await asyncio.sleep(0.025)
        finally:
            with _REGISTRY_LOCK:
                if _ACTIVE_HUBS.get(resolved) is hub:
                    del _ACTIVE_HUBS[resolved]
            watcher.cancel()
            try:
                await watcher
            except asyncio.CancelledError:
                pass
            await hub.close_all()
            server.close()
            await server.wait_closed()

    asyncio.run(_run())
