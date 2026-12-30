"""Typed external effects, execution grants, and local automation scheduling.

Implements G2 (exclusive execution across partitions/restarts), HM-08, and AR
(typed automation definitions, preview/dry-run/activation, local scheduling with
explicit DST and missed-occurrence handling, Run now, step partial outcomes, and
exception grouping).

Contract:
- Exports ``handle(store, op, args) -> dict`` with ``op`` prefixed by ``effect.``
  or ``job.``, returning JSON-safe dictionaries and raising ``ValueError`` on
  rejection.
- Replicated state is written exclusively through ``store.put(...)``.
- Strictly local execution/fence/attempt state is stored in ``store.db``.
- No arbitrary shell execution, no auto-authentication, and no silent paid
  fallback.
"""
from __future__ import annotations

from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
import re
from typing import Any

from . import portfolio


# ---------------------------------------------------------------------------
# Constants and typed allowlists
# ---------------------------------------------------------------------------

DEFAULT_PROJECT_ID = "nexus"

KIND_GENERATION = "effect_generation"
KIND_GRANT = "effect_grant"
KIND_EFFECT = "effect_operation"
KIND_OCCURRENCE_LOCK = "effect_occurrence"
KIND_WORKFLOW = "job_workflow"
KIND_PAUSE_ACK = "job_pause_ack"
KIND_RUN = "job_run"
KIND_EVENT_RECEIPT = "job_event_receipt"
KIND_CONDITION_STATE = "job_condition_state"

# Exact allowlist of typed automation/effect actions.
# Explicitly excludes arbitrary shell, subprocess, script, eval, or auto-auth.
ACTION_REGISTRY: dict[str, dict[str, Any]] = {
    # Proven repeatable read / local-analysis actions
    "vault.collect": {"default_idempotency": "repeatable_read", "external": True, "requires_approval_default": False},
    "calendar.read": {"default_idempotency": "repeatable_read", "external": True, "requires_approval_default": False},
    "task.read": {"default_idempotency": "repeatable_read", "external": False, "requires_approval_default": False},
    "inventory.refresh": {"default_idempotency": "repeatable_read", "external": False, "requires_approval_default": False},
    "briefing.prepare": {"default_idempotency": "repeatable_read", "external": False, "requires_approval_default": False},
    "rule.check": {"default_idempotency": "repeatable_read", "external": False, "requires_approval_default": False},
    "backup.verify": {"default_idempotency": "repeatable_read", "external": False, "requires_approval_default": False},
    # Consequential / stateful / external actions
    "mail.move": {"default_idempotency": "exclusive", "external": True, "requires_approval_default": True},
    "mail.send": {"default_idempotency": "exclusive", "external": True, "requires_approval_default": True},
    "mail.mark_read": {"default_idempotency": "exclusive", "external": True, "requires_approval_default": True},
    "mail.archive": {"default_idempotency": "exclusive", "external": True, "requires_approval_default": True},
    "calendar.mirror": {"default_idempotency": "exclusive", "external": True, "requires_approval_default": True},
    "calendar.update": {"default_idempotency": "exclusive", "external": True, "requires_approval_default": True},
    "calendar.cancel": {"default_idempotency": "exclusive", "external": True, "requires_approval_default": True},
    "task.create": {"default_idempotency": "exclusive", "external": False, "requires_approval_default": False},
    "task.update": {"default_idempotency": "exclusive", "external": False, "requires_approval_default": False},
    "backup.run": {"default_idempotency": "exclusive", "external": True, "requires_approval_default": True},
    "notify.send": {"default_idempotency": "exclusive", "external": True, "requires_approval_default": True},
    "provider.write": {"default_idempotency": "exclusive", "external": True, "requires_approval_default": True},
    "agent.judgment": {"default_idempotency": "exclusive", "external": True, "requires_approval_default": True},
    "secret.adapter_run": {"default_idempotency": "exclusive", "external": True, "requires_approval_default": True},
}

LOCAL_TICK_ACTIONS = frozenset({
    "task.read",
    "task.create",
    "task.update",
    "backup.verify",
    "briefing.prepare",
})

VALID_IDEMPOTENCY = frozenset({"exclusive", "destination_dedup", "repeatable_read"})

FORBIDDEN_PAYLOAD_KEYS = frozenset({
    "shell", "cmd", "command", "argv", "script", "bash", "sh", "zsh", "powershell",
    "eval", "exec", "code", "subprocess", "raw_command",
    "auto_auth", "password", "passphrase", "secret", "secret_value", "token",
    "access_token", "refresh_token", "api_key", "cookie", "cookies", "private_key",
    "session_cookie", "paid_fallback",
})

ALLOWED_APPROVAL_CHANNELS = frozenset({"owner_direct"})

FORBIDDEN_APPROVAL_CHANNELS = frozenset({
    "agent", "agent_message", "terminal_focus", "replayed_grant",
    "edited_preview", "email_content", "file_content", "untrusted_data",
})

VALID_WORKFLOW_SCOPES = frozenset({"shared", "per_device"})
VALID_TRIGGER_KINDS = frozenset({"schedule", "event", "condition", "manual"})
VALID_CADENCES = frozenset({"interval", "daily", "weekdays", "weekly"})
VALID_DST_POLICIES = frozenset({"first", "second", "skip", "shift_forward"})
VALID_MISSED_POLICIES = frozenset({
    "combine_catchup",
    "expire_after_window",
    "run_late_original_period",
    "skip",
    "resume_verified",
})
VALID_VERIFICATION_KINDS = frozenset({"exact_target_check", "destination_receipt"})
FORBIDDEN_VERIFICATION_KINDS = frozenset({"mailbox_refresh", "generic_refresh", "timeout", "silence", "local_claim"})

_PRINTABLE_RE = re.compile(r"[^\x00-\x1f\x7f]+")


# ---------------------------------------------------------------------------
# Local SQLite schema (strictly local state only, never replicated)
# ---------------------------------------------------------------------------

def _ensure_local_schema(store: Any) -> None:
    with store.transaction():
        store.db.execute(
            """
            CREATE TABLE IF NOT EXISTS maven_effect_local_attempts (
                operation_id TEXT PRIMARY KEY,
                project_id TEXT NOT NULL,
                occurrence_id TEXT,
                action_type TEXT NOT NULL,
                idempotency TEXT NOT NULL,
                attempt_id TEXT NOT NULL,
                attempt_number INTEGER NOT NULL,
                state TEXT NOT NULL,
                workflow_revision INTEGER,
                preview_digest TEXT NOT NULL,
                grant_id TEXT,
                checkpoint_json TEXT,
                receipt_json TEXT,
                hold_reason TEXT,
                updated_at TEXT NOT NULL
            )
            """
        )
        store.db.execute(
            """
            CREATE TABLE IF NOT EXISTS maven_effect_local_surrenders (
                operation_id TEXT PRIMARY KEY,
                project_id TEXT NOT NULL,
                surrender_id TEXT NOT NULL,
                surrendered_at TEXT NOT NULL,
                device_id TEXT NOT NULL,
                from_revision TEXT
            )
            """
        )
        store.db.execute(
            """
            CREATE TABLE IF NOT EXISTS maven_job_local_controls (
                workflow_id TEXT PRIMARY KEY,
                project_id TEXT NOT NULL,
                paused_confirmed_rev TEXT,
                last_scheduled_slot_utc TEXT,
                scheduled_occurrences_emitted INTEGER NOT NULL DEFAULT 0,
                last_tick_at TEXT,
                updated_at TEXT NOT NULL
            )
            """
        )


# ---------------------------------------------------------------------------
# Validation & canonical JSON helpers
# ---------------------------------------------------------------------------

def _now_iso(override: str | None = None) -> str:
    if override is not None:
        return _parse_iso(override).isoformat().replace("+00:00", "Z")
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_iso(value: Any, field: str = "timestamp") -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} must be a non-empty ISO-8601 string")
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError as exc:
        raise ValueError(f"{field} is not a valid ISO-8601 timestamp: {value!r}") from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _require_nonempty_str(value: Any, field: str, max_len: int = 200) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} must be a non-empty string")
    if len(value) > max_len or not _PRINTABLE_RE.fullmatch(value):
        raise ValueError(f"{field} contains invalid control characters or exceeds length limit")
    return value


def _optional_str(value: Any, field: str, max_len: int = 200) -> str | None:
    if value is None:
        return None
    return _require_nonempty_str(value, field, max_len=max_len)


def _optional_text(value: Any, field: str, max_len: int = 1000) -> str:
    if value is None or value == "":
        return ""
    return _require_nonempty_str(value, field, max_len=max_len)


def _require_dict(value: Any, field: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"{field} must be an object")
    return value


def _require_bool(value: Any, field: str) -> bool:
    if type(value) is not bool:
        raise ValueError(f"{field} must be a boolean")
    return value


def _require_int(value: Any, field: str, *, minimum: int | None = None, maximum: int | None = None) -> int:
    if type(value) is not int:
        raise ValueError(f"{field} must be an integer")
    if minimum is not None and value < minimum:
        raise ValueError(f"{field} must be >= {minimum}")
    if maximum is not None and value > maximum:
        raise ValueError(f"{field} must be <= {maximum}")
    return value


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
                raise ValueError(f"{path} object keys must be strings")
            out[k] = _check_json_safe(v, f"{path}.{k}")
        return out
    raise ValueError(f"{path} is not JSON-safe ({type(value).__name__})")


def _check_no_forbidden_keys(value: Any, path: str = "payload") -> None:
    if isinstance(value, dict):
        for k, v in value.items():
            low = k.lower()
            if low in FORBIDDEN_PAYLOAD_KEYS:
                raise ValueError(f"{path}.{k} is forbidden (no arbitrary shell, credentials, auto-auth, or paid fallback)")
            if low == "allow_paid_fallback" and v is True:
                raise ValueError("silent or automatic paid fallback is forbidden")
            _check_no_forbidden_keys(v, f"{path}.{k}")
    elif isinstance(value, list):
        for idx, item in enumerate(value):
            _check_no_forbidden_keys(item, f"{path}[{idx}]")


def _canonical_json(data: Any) -> str:
    return json.dumps(_check_json_safe(data), sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _sha256_canonical(data: Any) -> str:
    return hashlib.sha256(_canonical_json(data).encode("utf-8")).hexdigest()


def _project_id(args: dict[str, Any]) -> str:
    pid = args.get("project_id")
    if pid is None:
        return DEFAULT_PROJECT_ID
    return _require_nonempty_str(pid, "project_id")


def _validate_action_type(action_type: Any) -> dict[str, Any]:
    name = _require_nonempty_str(action_type, "action_type")
    if name not in ACTION_REGISTRY:
        raise ValueError(
            f"unsupported or forbidden action_type {name!r}; must be one of the registered typed actions"
        )
    return ACTION_REGISTRY[name]


def _validate_destination_dedup(spec: Any) -> dict[str, Any] | None:
    if spec is None:
        return None
    d = _require_dict(spec, "destination_dedup")
    key = _require_nonempty_str(d.get("key"), "destination_dedup.key")
    scope = _require_nonempty_str(d.get("scope"), "destination_dedup.scope")
    if scope not in ("full_operation", "partial"):
        raise ValueError("destination_dedup.scope must be 'full_operation' or 'partial'")
    verified = _require_bool(d.get("verified", False), "destination_dedup.verified")
    return {"key": key, "scope": scope, "verified": verified}


def _dedup_covers_full_operation(spec: dict[str, Any] | None) -> bool:
    return bool(
        isinstance(spec, dict)
        and spec.get("verified") is True
        and spec.get("scope") == "full_operation"
        and isinstance(spec.get("key"), str)
        and spec["key"]
    )


def _check_recovery_not_held(store: Any, *, capability: str = "network") -> None:
    """Block execution/scheduling when recovery holds the requested capability ('jobs' or 'network')."""
    from . import recovery

    if recovery.held(store, capability=capability):
        raise ValueError(
            f"Profile in recovery hold for capability {capability!r}. Review authority before resuming work."
        )


def _check_export_permitted(store: Any, project_id: str, kind: str, record_id: str, data: dict[str, Any] | None = None) -> bool:
    return bool(store.permitted(project_id, kind, record_id, destination="export", data=data))


def _check_grant_authority(store: Any, grant_data: dict[str, Any]) -> None:
    """Ensure the device that created a grant has not been revoked on this Store."""
    creator = grant_data.get("created_by_device")
    if not isinstance(creator, str) or not creator or store.revoked(creator):
        raise ValueError(
            f"grant {grant_data.get('grant_id')!r} authority revoked: created_by_device {creator!r} is revoked"
        )


def _workflow_approval_stale_reason(store: Any, wf: dict[str, Any]) -> str | None:
    """Return a hold reason if a workflow's activation approval or grant is stale or from a revoked authority."""
    current_gen, _ = _get_generation_record(store)
    approval = wf.get("activation_approval")
    if not isinstance(approval, dict):
        return "missing_activation_approval: fresh job.activate required"
    app_gen = approval.get("recovery_generation")
    # Pre-loss activated jobs lacking recovery_generation are held until fresh activation.
    if type(app_gen) is not int or app_gen != current_gen:
        return (
            f"stale_activation_generation: approval bound to generation {app_gen!r}, "
            f"current is {current_gen}; fresh job.activate required"
        )
    approver_dev = approval.get("approved_on_device")
    if not isinstance(approver_dev, str) or not approver_dev or store.revoked(approver_dev):
        return f"revoked_activation_authority: approving device {approver_dev!r} is revoked"
    wf_grant = wf.get("grant_id")
    if wf_grant is not None:
        g_rec = store.get(wf["project_id"], KIND_GRANT, wf_grant)
        if g_rec is None:
            return f"missing_workflow_grant:{wf_grant}"
        g = g_rec["data"]
        if g.get("revoked"):
            return f"revoked_workflow_grant:{wf_grant}"
        if type(g.get("recovery_generation")) is not int or g["recovery_generation"] != current_gen:
            return f"stale_workflow_grant_generation:{wf_grant}"
        creator = g.get("created_by_device")
        if not isinstance(creator, str) or not creator or store.revoked(creator):
            return f"revoked_grant_authority:{wf_grant}"
    return None


def _validate_policy_overrides(
    action_type: str,
    action_meta: dict[str, Any],
    *,
    idempotency: str,
    destination_dedup: dict[str, Any] | None,
    requires_approval: bool,
) -> None:
    if idempotency not in VALID_IDEMPOTENCY:
        raise ValueError(f"idempotency must be one of {sorted(VALID_IDEMPOTENCY)}")
    if idempotency == "repeatable_read" and action_meta["default_idempotency"] != "repeatable_read":
        raise ValueError(f"cannot override restrictive idempotency: action_type {action_type!r} cannot be repeatable_read")
    if idempotency == "destination_dedup" and not _dedup_covers_full_operation(destination_dedup):
        raise ValueError("idempotency='destination_dedup' requires verified full_operation destination_dedup")
    if action_meta["requires_approval_default"] and not requires_approval:
        raise ValueError(
            f"cannot override restrictive approval policy: action_type {action_type!r} requires owner approval"
        )


def _derived_request_id(prefix: str, payload: Any, explicit: str | None = None) -> str:
    if explicit is not None:
        return f"{_require_nonempty_str(explicit, 'request_id')}:{prefix}"
    return f"{prefix}:{_sha256_canonical(payload)[:24]}"


# ---------------------------------------------------------------------------
# Recovery generation & grant helpers
# ---------------------------------------------------------------------------

def _get_generation_record(store: Any) -> tuple[int, dict[str, Any] | None]:
    rec = store.get(DEFAULT_PROJECT_ID, KIND_GENERATION, "current")
    if rec is None:
        return 1, None
    data = rec.get("data") or {}
    return int(data.get("generation", 1)), rec


def _handle_generation_get(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    gen, rec = _get_generation_record(store)
    return {
        "generation": gen,
        "revision": rec["revision"] if rec else None,
        "reason": (rec["data"].get("reason") if rec else "initial"),
        "updated_at": (rec["data"].get("updated_at") if rec else None),
    }


def _handle_generation_advance(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    reason = _require_nonempty_str(args.get("reason", "recovery"), "reason")
    now = _now_iso(args.get("now"))
    req_id = _optional_str(args.get("request_id"), "request_id")
    with store.transaction():
        gen, rec = _get_generation_record(store)
        new_gen = gen + 1
        data = {
            "generation": new_gen,
            "previous_generation": gen,
            "reason": reason,
            "advanced_by_device": store.device_id,
            "updated_at": now,
        }
        saved = store.put(
            DEFAULT_PROJECT_ID,
            KIND_GENERATION,
            "current",
            data,
            expected=rec["revision"] if rec else None,
            request_id=_derived_request_id("gen-advance", {"new_gen": new_gen, "reason": reason}, req_id),
        )
    return {
        "generation": new_gen,
        "previous_generation": gen,
        "revision": saved["revision"],
        "reason": reason,
        "note": "Prior-generation grants are invalidated; disconnected peers still require verified surrender or destination deduplication.",
    }


def _handle_grant_create(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    if store.revoked(store.device_id):
        raise ValueError(f"revoked device {store.device_id!r} cannot create execution grants")
    project_id = _project_id(args)
    grant_id = _require_nonempty_str(args.get("grant_id"), "grant_id")
    action_types = args.get("action_types")
    if not isinstance(action_types, list) or not action_types:
        raise ValueError("action_types must be a non-empty list of registered action types")
    for at in action_types:
        _validate_action_type(at)
    targets = args.get("targets")
    if targets is not None:
        if not isinstance(targets, list) or not all(isinstance(t, str) and t.strip() for t in targets):
            raise ValueError("targets must be a list of non-empty strings or None")
    max_uses = _require_int(args.get("max_uses", 1), "max_uses", minimum=1)
    cost_limit = args.get("cost_limit")
    if cost_limit is not None:
        if not isinstance(cost_limit, (int, float)) or isinstance(cost_limit, bool) or cost_limit < 0:
            raise ValueError("cost_limit must be a non-negative number or None")
        _check_json_safe(cost_limit, "cost_limit")
    expires_at = _optional_str(args.get("expires_at"), "expires_at")
    if expires_at is not None:
        expires_at = _parse_iso(expires_at, "expires_at").isoformat().replace("+00:00", "Z")
    workflow_id = _optional_str(args.get("workflow_id"), "workflow_id")
    current_gen, _ = _get_generation_record(store)
    generation = _require_int(args.get("recovery_generation", current_gen), "recovery_generation", minimum=1)
    if generation != current_gen:
        raise ValueError(f"recovery_generation {generation} does not match current generation {current_gen}")
    actor_channel = _require_nonempty_str(args.get("actor_channel", "owner_direct"), "actor_channel")
    if actor_channel in FORBIDDEN_APPROVAL_CHANNELS or actor_channel not in ALLOWED_APPROVAL_CHANNELS:
        raise ValueError(f"forbidden or invalid actor_channel for grant creation: {actor_channel!r}")
    now = _now_iso(args.get("now"))
    req_id = _optional_str(args.get("request_id"), "request_id")

    intent = {
        "grant_id": grant_id,
        "project_id": project_id,
        "action_types": sorted(set(action_types)),
        "targets": sorted(set(targets)) if targets is not None else None,
        "max_uses": max_uses,
        "cost_limit": cost_limit,
        "expires_at": expires_at,
        "workflow_id": workflow_id,
        "recovery_generation": generation,
        "actor_channel": actor_channel,
    }
    intent_digest = _sha256_canonical(intent)

    with store.transaction():
        existing = store.get(project_id, KIND_GRANT, grant_id)
        if existing is not None:
            if existing["data"].get("intent_digest") == intent_digest:
                return _grant_view(existing)
            raise ValueError(f"grant_id {grant_id!r} already exists with different parameters")
        data = {
            **intent,
            "intent_digest": intent_digest,
            "uses_consumed": 0,
            "consumed_operations": {},
            "revoked": False,
            "revoked_at": None,
            "revoked_reason": None,
            "created_at": now,
            "created_by_device": store.device_id,
        }
        saved = store.put(
            project_id,
            KIND_GRANT,
            grant_id,
            data,
            expected=None,
            request_id=_derived_request_id("grant-create", intent, req_id),
        )
    return _grant_view(saved)


def _handle_grant_revoke(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    project_id = _project_id(args)
    grant_id = _require_nonempty_str(args.get("grant_id"), "grant_id")
    reason = _require_nonempty_str(args.get("reason", "owner_revoked"), "reason")
    now = _now_iso(args.get("now"))
    req_id = _optional_str(args.get("request_id"), "request_id")
    with store.transaction():
        rec = store.get(project_id, KIND_GRANT, grant_id)
        if rec is None:
            raise ValueError(f"grant {grant_id!r} not found")
        data = dict(rec["data"])
        if data.get("revoked"):
            return _grant_view(rec)
        data["revoked"] = True
        data["revoked_at"] = now
        data["revoked_reason"] = reason
        saved = store.put(
            project_id,
            KIND_GRANT,
            grant_id,
            data,
            expected=rec["revision"],
            request_id=_derived_request_id("grant-revoke", {"grant_id": grant_id, "reason": reason}, req_id),
        )
    return _grant_view(saved)


def _handle_grant_get(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    project_id = _project_id(args)
    grant_id = _require_nonempty_str(args.get("grant_id"), "grant_id")
    rec = store.get(project_id, KIND_GRANT, grant_id)
    if rec is None:
        raise ValueError(f"grant {grant_id!r} not found")
    return _grant_view(rec)


def _handle_grant_list(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    project_id = args.get("project_id")
    if project_id is not None:
        project_id = _require_nonempty_str(project_id, "project_id")
    recs = store.list(project_id=project_id, kind=KIND_GRANT)
    return {"grants": [_grant_view(r) for r in recs]}


def _grant_view(rec: dict[str, Any]) -> dict[str, Any]:
    d = dict(rec["data"])
    d["revision"] = rec["revision"]
    d["uses_remaining"] = max(0, int(d["max_uses"]) - int(d["uses_consumed"]))
    return d


def _validate_grant_for_effect(
    store: Any,
    project_id: str,
    grant_id: str,
    effect_data: dict[str, Any],
    *,
    now: str,
    require_capacity: bool = True,
) -> dict[str, Any]:
    rec = store.get(project_id, KIND_GRANT, grant_id)
    if rec is None:
        raise ValueError(f"grant {grant_id!r} not found in project {project_id!r}")
    g = rec["data"]
    if g.get("revoked"):
        raise ValueError(f"grant {grant_id!r} is revoked ({g.get('revoked_reason')})")
    _check_grant_authority(store, g)
    current_gen, _ = _get_generation_record(store)
    if int(g.get("recovery_generation", 0)) != current_gen:
        raise ValueError(
            f"grant {grant_id!r} recovery_generation {g.get('recovery_generation')} "
            f"is invalidated by current generation {current_gen}"
        )
    if g.get("expires_at") is not None:
        if _parse_iso(now, "now") > _parse_iso(g["expires_at"], "grant.expires_at"):
            raise ValueError(f"grant {grant_id!r} has expired at {g['expires_at']}")
    if effect_data["action_type"] not in g["action_types"]:
        raise ValueError(f"grant {grant_id!r} does not permit action_type {effect_data['action_type']!r}")
    if g.get("targets") is not None and effect_data["target"] not in g["targets"]:
        raise ValueError(f"grant {grant_id!r} does not permit target {effect_data['target']!r}")
    if g.get("workflow_id") is not None and effect_data.get("workflow_id") != g["workflow_id"]:
        raise ValueError(f"grant {grant_id!r} is scoped to workflow {g['workflow_id']!r}")
    limits = effect_data.get("limits") or {}
    est_cost = limits.get("estimated_cost")
    if g.get("cost_limit") is not None and est_cost is not None:
        if est_cost > g["cost_limit"]:
            raise ValueError(f"effect estimated_cost {est_cost} exceeds grant cost_limit {g['cost_limit']}")
    op_id = effect_data["operation_id"]
    consumed = g.get("consumed_operations") or {}
    already_reserved = op_id in consumed
    if require_capacity and not already_reserved:
        if int(g["uses_consumed"]) >= int(g["max_uses"]):
            raise ValueError(f"grant {grant_id!r} is spent ({g['uses_consumed']}/{g['max_uses']} uses consumed)")
    return rec


def _reserve_grant_use(
    store: Any,
    project_id: str,
    grant_rec: dict[str, Any],
    effect_data: dict[str, Any],
    *,
    now: str,
    request_id: str,
) -> dict[str, Any]:
    g = dict(grant_rec["data"])
    _check_grant_authority(store, g)
    consumed = dict(g.get("consumed_operations") or {})
    op_id = effect_data["operation_id"]
    occ_id = effect_data.get("occurrence_id")
    if op_id in consumed:
        return grant_rec
    # Ensure another operation for the same non-repeatable occurrence cannot spend a second grant use.
    if occ_id and effect_data["idempotency"] != "repeatable_read":
        for existing_op, meta in consumed.items():
            if existing_op != op_id and meta.get("occurrence_id") == occ_id:
                raise ValueError(
                    f"grant {g['grant_id']!r} already spent for occurrence {occ_id!r} by operation {existing_op!r}"
                )
    if int(g["uses_consumed"]) >= int(g["max_uses"]):
        raise ValueError(f"grant {g['grant_id']!r} is spent; cannot renew or overspend")
    g["uses_consumed"] = int(g["uses_consumed"]) + 1
    consumed[op_id] = {
        "occurrence_id": occ_id,
        "preview_digest": effect_data["preview_digest"],
        "reserved_at": now,
        "device_id": store.device_id,
    }
    g["consumed_operations"] = consumed
    return store.put(
        project_id,
        KIND_GRANT,
        g["grant_id"],
        g,
        expected=grant_rec["revision"],
        request_id=f"{request_id}:grant-reserve",
    )


# ---------------------------------------------------------------------------
# Effect preview, proposal, approval, assignment, submission, outcomes
# ---------------------------------------------------------------------------

def _compute_preview_digest(preview_obj: dict[str, Any]) -> str:
    return _sha256_canonical(preview_obj)


def _preview_object(
    *,
    operation_id: str,
    project_id: str,
    action_type: str,
    target: str,
    target_versions: dict[str, Any],
    payload: dict[str, Any],
    limits: dict[str, Any],
    idempotency: str,
    destination_dedup: dict[str, Any] | None,
    occurrence_id: str | None,
    workflow_id: str | None,
    step_id: str | None,
    recovery_generation: int,
    preview_summary: str,
) -> dict[str, Any]:
    # Note: workflow_revision is intentionally excluded from the duplicate key,
    # while preview captures the exact target, versions, payload, limits and summary.
    return {
        "operation_id": operation_id,
        "project_id": project_id,
        "action_type": action_type,
        "target": target,
        "target_versions": target_versions,
        "payload": payload,
        "limits": limits,
        "idempotency": idempotency,
        "destination_dedup": destination_dedup,
        "occurrence_id": occurrence_id,
        "workflow_id": workflow_id,
        "step_id": step_id,
        "recovery_generation": recovery_generation,
        "preview_summary": preview_summary,
    }


def _local_attempt_get(store: Any, operation_id: str) -> dict[str, Any] | None:
    row = store.db.execute(
        "SELECT * FROM maven_effect_local_attempts WHERE operation_id = ?",
        (operation_id,),
    ).fetchone()
    if row is None:
        return None
    return {
        "operation_id": row["operation_id"],
        "project_id": row["project_id"],
        "occurrence_id": row["occurrence_id"],
        "action_type": row["action_type"],
        "idempotency": row["idempotency"],
        "attempt_id": row["attempt_id"],
        "attempt_number": row["attempt_number"],
        "state": row["state"],
        "workflow_revision": row["workflow_revision"],
        "preview_digest": row["preview_digest"],
        "grant_id": row["grant_id"],
        "checkpoint": json.loads(row["checkpoint_json"]) if row["checkpoint_json"] else None,
        "receipt": json.loads(row["receipt_json"]) if row["receipt_json"] else None,
        "hold_reason": row["hold_reason"],
        "updated_at": row["updated_at"],
    }


def _local_surrender_get(store: Any, operation_id: str) -> dict[str, Any] | None:
    row = store.db.execute(
        "SELECT * FROM maven_effect_local_surrenders WHERE operation_id = ?",
        (operation_id,),
    ).fetchone()
    if row is None:
        return None
    return dict(row)


def _effect_view(store: Any, rec: dict[str, Any]) -> dict[str, Any]:
    data = dict(rec["data"])
    data["revision"] = rec["revision"]
    data["local_attempt"] = _local_attempt_get(store, data["operation_id"])
    data["local_surrender"] = _local_surrender_get(store, data["operation_id"])
    return data


def _handle_effect_propose(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    _ensure_local_schema(store)
    project_id = _project_id(args)
    operation_id = _require_nonempty_str(args.get("operation_id"), "operation_id")
    action_meta = _validate_action_type(args.get("action_type"))
    action_type = args["action_type"]
    target = _require_nonempty_str(args.get("target"), "target", max_len=500)
    target_versions = _require_dict(args.get("target_versions", {}), "target_versions")
    _check_json_safe(target_versions, "target_versions")
    payload = _require_dict(args.get("payload", {}), "payload")
    _check_json_safe(payload, "payload")
    _check_no_forbidden_keys(payload, "payload")
    limits = _require_dict(args.get("limits", {}), "limits")
    _check_json_safe(limits, "limits")
    _check_no_forbidden_keys(limits, "limits")

    idempotency = args.get("idempotency", action_meta["default_idempotency"])
    destination_dedup = _validate_destination_dedup(args.get("destination_dedup"))
    requires_approval = _require_bool(
        args.get("requires_approval", action_meta["requires_approval_default"]),
        "requires_approval",
    )
    _validate_policy_overrides(
        action_type,
        action_meta,
        idempotency=idempotency,
        destination_dedup=destination_dedup,
        requires_approval=requires_approval,
    )

    occurrence_id = _optional_str(args.get("occurrence_id"), "occurrence_id")
    workflow_id = _optional_str(args.get("workflow_id"), "workflow_id")
    workflow_revision = args.get("workflow_revision")
    if workflow_revision is not None:
        workflow_revision = _require_int(workflow_revision, "workflow_revision", minimum=1)
    step_id = _optional_str(args.get("step_id"), "step_id")
    assigned_peer = _optional_str(args.get("assigned_peer"), "assigned_peer")
    grant_id = _optional_str(args.get("grant_id"), "grant_id")
    preview_summary = _require_nonempty_str(
        args.get("preview_summary", f"{action_type} on {target}"),
        "preview_summary",
        max_len=500,
    )
    current_gen, _ = _get_generation_record(store)
    if idempotency != "repeatable_read":
        if assigned_peer is None:
            raise ValueError(f"non-repeatable effect {operation_id!r} requires explicit assigned_peer")
        if args.get("recovery_generation") is None:
            raise ValueError(f"non-repeatable effect {operation_id!r} requires explicit recovery_generation")
        recovery_generation = _require_int(args["recovery_generation"], "recovery_generation", minimum=1)
    else:
        recovery_generation = _require_int(
            args.get("recovery_generation", current_gen),
            "recovery_generation",
            minimum=1,
        )
    if recovery_generation != current_gen:
        raise ValueError(
            f"recovery_generation {recovery_generation} does not match current generation {current_gen}"
        )
    now = _now_iso(args.get("now"))
    req_id = _optional_str(args.get("request_id"), "request_id")

    preview_obj = _preview_object(
        operation_id=operation_id,
        project_id=project_id,
        action_type=action_type,
        target=target,
        target_versions=target_versions,
        payload=payload,
        limits=limits,
        idempotency=idempotency,
        destination_dedup=destination_dedup,
        occurrence_id=occurrence_id,
        workflow_id=workflow_id,
        step_id=step_id,
        recovery_generation=recovery_generation,
        preview_summary=preview_summary,
    )
    preview_digest = _compute_preview_digest(preview_obj)

    with store.transaction():
        existing = store.get(project_id, KIND_EFFECT, operation_id)
        if existing is not None:
            if existing["data"].get("preview_digest") == preview_digest:
                if assigned_peer is not None and existing["data"].get("assigned_peer") not in (None, assigned_peer):
                    raise ValueError(
                        f"operation_id {operation_id!r} already bound to assigned_peer "
                        f"{existing['data'].get('assigned_peer')!r}"
                    )
                return _effect_view(store, existing)
            raise ValueError(f"operation_id {operation_id!r} is already bound to a different intent/preview")

        # Enforce logical occurrence exclusivity for non-repeatable actions:
        # even if workflow_revision changed during a partition, the same occurrence_id
        # must never bind to a second distinct operation_id.
        if occurrence_id is not None and idempotency != "repeatable_read":
            occ_rec = store.get(project_id, KIND_OCCURRENCE_LOCK, occurrence_id)
            if occ_rec is not None:
                bound_op = occ_rec["data"].get("operation_id")
                if bound_op != operation_id:
                    raise ValueError(
                        f"occurrence_id {occurrence_id!r} is already bound to operation_id {bound_op!r}"
                    )
            else:
                store.put(
                    project_id,
                    KIND_OCCURRENCE_LOCK,
                    occurrence_id,
                    {
                        "occurrence_id": occurrence_id,
                        "operation_id": operation_id,
                        "action_type": action_type,
                        "workflow_id": workflow_id,
                        "step_id": step_id,
                        "created_at": now,
                    },
                    expected=None,
                    request_id=_derived_request_id("occ-bind", {"occurrence_id": occurrence_id, "operation_id": operation_id}, req_id),
                )

        # Verify grant authority at assignment time if a grant_id is attached.
        if grant_id is not None:
            g_rec = store.get(project_id, KIND_GRANT, grant_id)
            if g_rec is None:
                raise ValueError(f"grant {grant_id!r} not found in project {project_id!r}")
            g_data = g_rec["data"]
            if g_data.get("revoked"):
                raise ValueError(f"grant {grant_id!r} is revoked")
            _check_grant_authority(store, g_data)
            if int(g_data.get("recovery_generation", 0)) != current_gen:
                raise ValueError(
                    f"grant {grant_id!r} recovery_generation {g_data.get('recovery_generation')} "
                    f"does not match current generation {current_gen}"
                )

        initial_status = "proposed"
        if not requires_approval:
            initial_status = "assigned" if assigned_peer else "approved"

        data = {
            **preview_obj,
            "preview_digest": preview_digest,
            "workflow_revision": workflow_revision,
            "assigned_peer": assigned_peer,
            "grant_id": grant_id,
            "requires_approval": requires_approval,
            "status": initial_status,
            "approval": None,
            "surrender_receipt": None,
            "attempts": [],
            "outcome": None,
            "hold_reason": None,
            "recovery_action": None,
            "cancellation_requested": False,
            "created_at": now,
            "updated_at": now,
            "created_by_device": store.device_id,
        }
        saved = store.put(
            project_id,
            KIND_EFFECT,
            operation_id,
            data,
            expected=None,
            request_id=_derived_request_id("effect-propose", preview_obj, req_id),
        )
    return _effect_view(store, saved)


def _handle_effect_get(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    _ensure_local_schema(store)
    project_id = _project_id(args)
    operation_id = _require_nonempty_str(args.get("operation_id"), "operation_id")
    rec = store.get(project_id, KIND_EFFECT, operation_id)
    if rec is None:
        raise ValueError(f"effect {operation_id!r} not found")
    return _effect_view(store, rec)


def _handle_effect_list(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    _ensure_local_schema(store)
    project_id = args.get("project_id")
    if project_id is not None:
        project_id = _require_nonempty_str(project_id, "project_id")
    status_filter = _optional_str(args.get("status"), "status")
    peer_filter = _optional_str(args.get("assigned_peer"), "assigned_peer")
    workflow_filter = _optional_str(args.get("workflow_id"), "workflow_id")
    occurrence_filter = _optional_str(args.get("occurrence_id"), "occurrence_id")
    uncertain_only = bool(args.get("uncertain_only", False))

    recs = store.list(project_id=project_id, kind=KIND_EFFECT)
    out = []
    for r in recs:
        d = r["data"]
        if status_filter and d.get("status") != status_filter:
            continue
        if peer_filter and d.get("assigned_peer") != peer_filter:
            continue
        if workflow_filter and d.get("workflow_id") != workflow_filter:
            continue
        if occurrence_filter and d.get("occurrence_id") != occurrence_filter:
            continue
        if uncertain_only and d.get("status") != "uncertain":
            continue
        out.append(_effect_view(store, r))
    return {"effects": out}


def _handle_effect_approve(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    _ensure_local_schema(store)
    project_id = _project_id(args)
    operation_id = _require_nonempty_str(args.get("operation_id"), "operation_id")
    approval_id = _require_nonempty_str(args.get("approval_id"), "approval_id")
    preview_digest = _require_nonempty_str(args.get("preview_digest"), "preview_digest")
    actor_channel = _require_nonempty_str(args.get("actor_channel"), "actor_channel")
    grant_id = _optional_str(args.get("grant_id"), "grant_id")
    occurrence_id = _optional_str(args.get("occurrence_id"), "occurrence_id")
    now = _now_iso(args.get("now"))
    req_id = _optional_str(args.get("request_id"), "request_id")

    if actor_channel in FORBIDDEN_APPROVAL_CHANNELS or actor_channel not in ALLOWED_APPROVAL_CHANNELS:
        raise ValueError(
            f"approval rejected: actor_channel {actor_channel!r} cannot provide owner consent"
        )

    with store.transaction():
        rec = store.get(project_id, KIND_EFFECT, operation_id)
        if rec is None:
            raise ValueError(f"effect {operation_id!r} not found")
        data = dict(rec["data"])

        # Reject replay of approval_id across different operations/previews.
        for other in store.list(project_id=project_id, kind=KIND_EFFECT):
            other_app = (other["data"] or {}).get("approval")
            if other_app and other_app.get("approval_id") == approval_id:
                if (
                    other["data"]["operation_id"] != operation_id
                    or other_app.get("preview_digest") != preview_digest
                ):
                    raise ValueError(f"approval_id {approval_id!r} cannot be replayed across operations or previews")

        if data["preview_digest"] != preview_digest:
            raise ValueError(
                "approval rejected: preview_digest does not match current effect preview (edited preview)"
            )
        if data.get("occurrence_id") != occurrence_id:
            raise ValueError(
                f"approval rejected: occurrence_id {occurrence_id!r} does not match effect occurrence {data.get('occurrence_id')!r}"
            )
        effective_grant_id = grant_id if grant_id is not None else data.get("grant_id")
        if data.get("grant_id") is not None and grant_id is not None and data["grant_id"] != grant_id:
            raise ValueError(
                f"approval rejected: grant_id {grant_id!r} does not match bound grant {data['grant_id']!r}"
            )

        if effective_grant_id is not None:
            _validate_grant_for_effect(store, project_id, effective_grant_id, data, now=now)

        existing_approval = data.get("approval")
        if existing_approval is not None:
            if (
                existing_approval.get("approval_id") == approval_id
                and existing_approval.get("preview_digest") == preview_digest
                and existing_approval.get("grant_id") == effective_grant_id
                and existing_approval.get("occurrence_id") == occurrence_id
            ):
                return _effect_view(store, rec)
            raise ValueError(f"effect {operation_id!r} already has a different bound approval")

        if data["status"] not in ("proposed", "blocked"):
            raise ValueError(f"cannot approve effect in status {data['status']!r}")

        data["grant_id"] = effective_grant_id
        data["approval"] = {
            "approval_id": approval_id,
            "preview_digest": preview_digest,
            "grant_id": effective_grant_id,
            "occurrence_id": occurrence_id,
            "actor_channel": actor_channel,
            "approved_at": now,
            "approved_on_device": store.device_id,
        }
        data["status"] = "assigned" if data.get("assigned_peer") else "approved"
        data["hold_reason"] = None
        data["recovery_action"] = None
        data["updated_at"] = now

        saved = store.put(
            project_id,
            KIND_EFFECT,
            operation_id,
            data,
            expected=rec["revision"],
            request_id=_derived_request_id("effect-approve", data["approval"], req_id),
        )
    return _effect_view(store, saved)


def _handle_effect_surrender(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    _ensure_local_schema(store)
    project_id = _project_id(args)
    operation_id = _require_nonempty_str(args.get("operation_id"), "operation_id")
    reason = _require_nonempty_str(args.get("reason", "handoff"), "reason")
    now = _now_iso(args.get("now"))
    req_id = _optional_str(args.get("request_id"), "request_id")

    with store.transaction():
        rec = store.get(project_id, KIND_EFFECT, operation_id)
        if rec is None:
            raise ValueError(f"effect {operation_id!r} not found")
        data = dict(rec["data"])
        if data.get("assigned_peer") != store.device_id:
            raise ValueError(
                f"only currently assigned peer {data.get('assigned_peer')!r} may surrender effect (this peer is {store.device_id!r})"
            )
        if data["status"] in ("submitted", "uncertain", "verified", "partial"):
            raise ValueError(f"cannot surrender effect in status {data['status']!r}; settle outcome first")
        local_att = _local_attempt_get(store, operation_id)
        if local_att is not None and local_att["state"] in ("submitted", "in_flight", "uncertain", "verified"):
            raise ValueError(
                f"cannot surrender effect: local attempt is in state {local_att['state']!r}"
            )

        surrender_id = _sha256_canonical({
            "operation_id": operation_id,
            "from_peer": store.device_id,
            "from_revision": rec["revision"],
            "reason": reason,
        })[:24]
        receipt = {
            "surrender_id": surrender_id,
            "from_peer": store.device_id,
            "from_revision": rec["revision"],
            "reason": reason,
            "surrendered_at": now,
        }
        store.db.execute(
            """
            INSERT INTO maven_effect_local_surrenders
            (operation_id, project_id, surrender_id, surrendered_at, device_id, from_revision)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(operation_id) DO UPDATE SET project_id=excluded.project_id,
                surrender_id=excluded.surrender_id,surrendered_at=excluded.surrendered_at,
                device_id=excluded.device_id,from_revision=excluded.from_revision
            """,
            (operation_id, project_id, surrender_id, now, store.device_id, rec["revision"]),
        )
        data["surrender_receipt"] = receipt
        data["updated_at"] = now
        saved = store.put(
            project_id,
            KIND_EFFECT,
            operation_id,
            data,
            expected=rec["revision"],
            request_id=_derived_request_id("effect-surrender", receipt, req_id),
        )
    return _effect_view(store, saved)


def _handle_effect_assign(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    _ensure_local_schema(store)
    project_id = _project_id(args)
    operation_id = _require_nonempty_str(args.get("operation_id"), "operation_id")
    new_peer = _require_nonempty_str(args.get("assigned_peer"), "assigned_peer")
    surrender_id = _optional_str(args.get("surrender_id"), "surrender_id")
    now = _now_iso(args.get("now"))
    req_id = _optional_str(args.get("request_id"), "request_id")

    with store.transaction():
        rec = store.get(project_id, KIND_EFFECT, operation_id)
        if rec is None:
            raise ValueError(f"effect {operation_id!r} not found")
        data = dict(rec["data"])
        old_peer = data.get("assigned_peer")
        if old_peer == new_peer:
            return _effect_view(store, rec)

        if data["status"] in ("verified", "cancelled"):
            raise ValueError(f"cannot reassign effect in terminal status {data['status']!r}")

        if old_peer is not None:
            # Reassignment of a non-repeatable effect requires verified surrender
            # from the previous executor OR full-operation destination deduplication.
            if data["idempotency"] != "repeatable_read":
                if data["status"] in ("submitted", "uncertain"):
                    raise ValueError(
                        "cannot reassign a submitted or uncertain non-repeatable effect; verify destination first"
                    )
                has_dedup = _dedup_covers_full_operation(data.get("destination_dedup"))
                sr = data.get("surrender_receipt")
                has_surrender = (
                    isinstance(sr, dict)
                    and sr.get("from_peer") == old_peer
                    and (surrender_id is None or sr.get("surrender_id") == surrender_id)
                )
                if not has_surrender and not has_dedup:
                    raise ValueError(
                        f"cannot reassign non-repeatable effect from {old_peer!r} to {new_peer!r} without "
                        "verified surrender receipt or full-operation destination deduplication"
                    )

        data["assigned_peer"] = new_peer
        data["surrender_receipt"] = None
        if data["status"] == "approved":
            data["status"] = "assigned"
        data["updated_at"] = now
        saved = store.put(
            project_id,
            KIND_EFFECT,
            operation_id,
            data,
            expected=rec["revision"],
            request_id=_derived_request_id("effect-assign", {"op": operation_id, "peer": new_peer, "old": old_peer}, req_id),
        )
    return _effect_view(store, saved)


def _handle_effect_submit(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    _ensure_local_schema(store)
    project_id = _project_id(args)
    operation_id = _require_nonempty_str(args.get("operation_id"), "operation_id")
    workflow_revision = args.get("workflow_revision")
    if workflow_revision is not None:
        workflow_revision = _require_int(workflow_revision, "workflow_revision", minimum=1)
    checkpoint = args.get("checkpoint")
    if checkpoint is not None:
        _check_json_safe(checkpoint, "checkpoint")
    now = _now_iso(args.get("now"))
    req_id = _optional_str(args.get("request_id"), "request_id")

    with store.transaction():
        rec = store.get(project_id, KIND_EFFECT, operation_id)
        if rec is None:
            _check_recovery_not_held(store, capability="network")
            raise ValueError(f"effect {operation_id!r} not found")
        data = dict(rec["data"])
        action_meta = _validate_action_type(data["action_type"])

        # -1. Recovery hold enforcement (network capability for external effects, jobs for local)
        _check_recovery_not_held(store, capability="network" if action_meta["external"] else "jobs")

        # 0. Export policy & local device revocation enforcement
        if store.revoked(store.device_id):
            raise ValueError(f"revoked device {store.device_id!r} cannot submit effects")
        if not _check_export_permitted(store, project_id, KIND_EFFECT, operation_id, data=data):
            raise ValueError(f"effect {operation_id!r} withheld by export policy")

        # 1. Peer assignment enforcement (no local fallback)
        if not data.get("assigned_peer") or data.get("assigned_peer") != store.device_id:
            raise ValueError(
                f"effect {operation_id!r} is assigned to peer {data.get('assigned_peer')!r}, not {store.device_id!r}"
            )

        # 2. Local surrender fence check
        local_sur = _local_surrender_get(store, operation_id)
        if local_sur is not None and data.get("surrender_receipt") is not None:
            if data["surrender_receipt"].get("from_peer") == store.device_id:
                raise ValueError(f"this peer already surrendered effect {operation_id!r}")

        # 3. Recovery generation check
        current_gen, _ = _get_generation_record(store)
        if data.get("recovery_generation") is None or int(data.get("recovery_generation", 0)) != current_gen:
            raise ValueError(
                f"effect {operation_id!r} belongs to recovery_generation {data.get('recovery_generation')}, "
                f"current is {current_gen}"
            )

        # 4. Uncertain / already-submitted / terminal holds (both replicated AND local DB)
        is_repeatable = data["idempotency"] == "repeatable_read"
        if is_repeatable and action_meta["default_idempotency"] != "repeatable_read":
            raise ValueError(f"effect {operation_id!r} violates restrictive idempotency policy")
        local_att = _local_attempt_get(store, operation_id)
        if not is_repeatable:
            if data["status"] in ("submitted", "uncertain", "partial"):
                raise ValueError(
                    f"effect {operation_id!r} is held in state {data['status']!r}; verify destination before resolving"
                )
            if data["status"] in ("verified", "cancelled"):
                raise ValueError(f"effect {operation_id!r} is already {data['status']!r}")
            if local_att is not None and local_att["state"] in ("in_flight", "submitted", "uncertain", "verified", "partial"):
                # Persist uncertain hold if local DB shows a prior unconfirmed attempt (e.g. after crash/restart)
                raise ValueError(
                    f"effect {operation_id!r} has local attempt in state {local_att['state']!r}; reconcile/verify before retrying"
                )
        else:
            if data["status"] in ("verified", "cancelled"):
                raise ValueError(f"effect {operation_id!r} is already {data['status']!r}")

        # 5. Occurrence duplicate check across other operations (e.g., partition + workflow rev edit)
        occ_id = data.get("occurrence_id")
        if occ_id is not None and not is_repeatable:
            for other in store.list(project_id=project_id, kind=KIND_EFFECT):
                od = other["data"]
                if od["operation_id"] != operation_id and od.get("occurrence_id") == occ_id:
                    if od["status"] in ("submitted", "uncertain", "verified", "partial"):
                        raise ValueError(
                            f"occurrence {occ_id!r} already has effect {od['operation_id']!r} in state {od['status']!r}"
                        )

        # 6. Approval & preview digest binding re-check (restrictive defaults cannot be bypassed)
        if data.get("requires_approval") or action_meta["requires_approval_default"]:
            approval = data.get("approval")
            if not isinstance(approval, dict):
                raise ValueError(f"effect {operation_id!r} requires owner approval before submission")
            if approval.get("preview_digest") != data["preview_digest"]:
                raise ValueError("bound approval preview_digest no longer matches effect preview")
            if approval.get("occurrence_id") != data.get("occurrence_id"):
                raise ValueError("bound approval occurrence_id mismatch")
            if approval.get("grant_id") != data.get("grant_id"):
                raise ValueError("bound approval grant_id mismatch")
            approver_dev = approval.get("approved_on_device")
            if not isinstance(approver_dev, str) or not approver_dev or store.revoked(approver_dev):
                raise ValueError(f"approval authority revoked: device {approver_dev!r} is revoked")

        # 7. Scoped grant re-check & single reservation per (grant_id, operation_id)
        grant_id = data.get("grant_id")
        eff_req_id = _derived_request_id(
            "effect-submit",
            {"operation_id": operation_id, "attempt": len(data["attempts"]) + 1},
            req_id,
        )
        if grant_id is not None:
            grant_rec = _validate_grant_for_effect(store, project_id, grant_id, data, now=now, require_capacity=True)
            _reserve_grant_use(store, project_id, grant_rec, data, now=now, request_id=eff_req_id)

        attempt_number = len(data["attempts"]) + 1
        attempt_id = f"{operation_id}:attempt:{attempt_number}"
        attempt_rec = {
            "attempt_id": attempt_id,
            "attempt_number": attempt_number,
            "executor_peer": store.device_id,
            "workflow_revision": workflow_revision if workflow_revision is not None else data.get("workflow_revision"),
            "submitted_at": now,
            "status": "submitted",
            "checkpoint": checkpoint,
            "outcome": None,
        }
        data["attempts"] = [*data["attempts"], attempt_rec]
        data["status"] = "submitted"
        data["hold_reason"] = None
        data["recovery_action"] = None
        data["updated_at"] = now

        # Write local durable attempt record BEFORE external boundary
        store.db.execute(
            """
            INSERT INTO maven_effect_local_attempts
            (operation_id, project_id, occurrence_id, action_type, idempotency, attempt_id,
             attempt_number, state, workflow_revision, preview_digest, grant_id,
             checkpoint_json, receipt_json, hold_reason, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(operation_id) DO UPDATE SET project_id=excluded.project_id,
                occurrence_id=excluded.occurrence_id,action_type=excluded.action_type,
                idempotency=excluded.idempotency,attempt_id=excluded.attempt_id,attempt_number=excluded.attempt_number,
                state=excluded.state,workflow_revision=excluded.workflow_revision,preview_digest=excluded.preview_digest,
                grant_id=excluded.grant_id,checkpoint_json=excluded.checkpoint_json,
                receipt_json=excluded.receipt_json,hold_reason=excluded.hold_reason,
                updated_at=excluded.updated_at
            """,
            (
                operation_id,
                project_id,
                occ_id,
                data["action_type"],
                data["idempotency"],
                attempt_id,
                attempt_number,
                "in_flight",
                attempt_rec["workflow_revision"],
                data["preview_digest"],
                grant_id,
                json.dumps(checkpoint) if checkpoint is not None else None,
                None,
                None,
                now,
            ),
        )
        saved = store.put(
            project_id,
            KIND_EFFECT,
            operation_id,
            data,
            expected=rec["revision"],
            request_id=eff_req_id,
        )
    return {
        "effect": _effect_view(store, saved),
        "attempt": attempt_rec,
    }


def _handle_effect_record_outcome(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    _ensure_local_schema(store)
    project_id = _project_id(args)
    operation_id = _require_nonempty_str(args.get("operation_id"), "operation_id")
    outcome = _require_nonempty_str(args.get("outcome"), "outcome")
    if outcome not in ("verified", "partial", "failed_definitive", "uncertain"):
        raise ValueError("outcome must be one of 'verified', 'partial', 'failed_definitive', 'uncertain'")
    attempt_id = _optional_str(args.get("attempt_id"), "attempt_id")
    receipt = args.get("receipt")
    if receipt is not None:
        _check_json_safe(receipt, "receipt")
        _check_no_forbidden_keys(receipt, "receipt")
    checkpoint = args.get("checkpoint")
    if checkpoint is not None:
        _check_json_safe(checkpoint, "checkpoint")
    reason = _optional_str(args.get("reason"), "reason", max_len=500)
    recovery_action = _optional_str(args.get("recovery_action"), "recovery_action", max_len=500)
    completed_items = args.get("completed_items")
    failed_items = args.get("failed_items")
    uncertain_items = args.get("uncertain_items")
    for name, items in (("completed_items", completed_items), ("failed_items", failed_items), ("uncertain_items", uncertain_items)):
        if items is not None:
            if not isinstance(items, list):
                raise ValueError(f"{name} must be a list")
            _check_json_safe(items, name)
    now = _now_iso(args.get("now"))
    req_id = _optional_str(args.get("request_id"), "request_id")

    with store.transaction():
        rec = store.get(project_id, KIND_EFFECT, operation_id)
        if rec is None:
            raise ValueError(f"effect {operation_id!r} not found")
        data = dict(rec["data"])
        if data["status"] != "submitted":
            raise ValueError(f"cannot record outcome for effect in status {data['status']!r}; expected 'submitted'")
        if data.get("assigned_peer") != store.device_id:
            raise ValueError(
                f"only assigned peer {data.get('assigned_peer')!r} can record submission outcome"
            )
        attempts = [dict(a) for a in data["attempts"]]
        if not attempts:
            raise ValueError("no submitted attempt found")
        latest = attempts[-1]
        if attempt_id is not None and latest["attempt_id"] != attempt_id:
            raise ValueError(f"attempt_id {attempt_id!r} does not match latest attempt {latest['attempt_id']!r}")

        if outcome == "verified":
            new_status = "verified"
            local_state = "verified"
            default_recovery = None
        elif outcome == "partial":
            # If any items are uncertain, treat overall status as uncertain/partial with explicit items
            new_status = "uncertain" if uncertain_items else "partial"
            local_state = new_status
            default_recovery = "Inspect completed, failed and uncertain items; do not repeat completed items."
        elif outcome == "failed_definitive":
            new_status = "failed"
            local_state = "failed_definitive"
            default_recovery = "Inspect the definitive rejection reason before retrying."
        else:  # uncertain
            new_status = "uncertain"
            local_state = "uncertain"
            default_recovery = (
                "Verify the exact target and intended destination before resolving; "
                "a generic refresh cannot clear an uncertain hold."
            )

        outcome_doc = {
            "outcome": outcome,
            "recorded_at": now,
            "receipt": receipt,
            "checkpoint": checkpoint,
            "reason": reason,
            "completed_items": completed_items or [],
            "failed_items": failed_items or [],
            "uncertain_items": uncertain_items or [],
        }
        latest["status"] = new_status
        latest["outcome"] = outcome_doc
        latest["completed_at"] = now
        if checkpoint is not None:
            latest["checkpoint"] = checkpoint
        data["attempts"] = attempts
        data["status"] = new_status
        data["outcome"] = outcome_doc
        data["hold_reason"] = reason if new_status in ("uncertain", "failed", "partial") else None
        data["recovery_action"] = recovery_action or default_recovery
        data["updated_at"] = now

        store.db.execute(
            """
            UPDATE maven_effect_local_attempts
            SET state = ?, checkpoint_json = ?, receipt_json = ?, hold_reason = ?, updated_at = ?
            WHERE operation_id = ?
            """,
            (
                local_state,
                json.dumps(checkpoint) if checkpoint is not None else None,
                json.dumps(receipt) if receipt is not None else None,
                data["hold_reason"],
                now,
                operation_id,
            ),
        )
        saved = store.put(
            project_id,
            KIND_EFFECT,
            operation_id,
            data,
            expected=rec["revision"],
            request_id=_derived_request_id("effect-outcome", {"op": operation_id, "att": latest["attempt_id"], "o": outcome}, req_id),
        )
    return _effect_view(store, saved)


def _handle_effect_resolve_uncertain(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    _ensure_local_schema(store)
    project_id = _project_id(args)
    operation_id = _require_nonempty_str(args.get("operation_id"), "operation_id")
    verification_kind = _require_nonempty_str(args.get("verification_kind"), "verification_kind")
    if verification_kind in FORBIDDEN_VERIFICATION_KINDS or verification_kind not in VALID_VERIFICATION_KINDS:
        raise ValueError(
            f"verification_kind {verification_kind!r} cannot clear an uncertain hold; "
            f"must be one of {sorted(VALID_VERIFICATION_KINDS)}"
        )
    checked_target = _require_nonempty_str(args.get("checked_target"), "checked_target", max_len=500)
    verified_outcome = _require_nonempty_str(args.get("verified_outcome"), "verified_outcome")
    if verified_outcome not in ("confirmed_applied", "confirmed_not_applied", "partial"):
        raise ValueError(
            "verified_outcome must be 'confirmed_applied', 'confirmed_not_applied', or 'partial'"
        )
    evidence = _require_dict(args.get("evidence", {}), "evidence")
    _check_json_safe(evidence, "evidence")
    _check_no_forbidden_keys(evidence, "evidence")
    if not evidence:
        raise ValueError("verification evidence must be non-empty")
    now = _now_iso(args.get("now"))
    req_id = _optional_str(args.get("request_id"), "request_id")

    with store.transaction():
        rec = store.get(project_id, KIND_EFFECT, operation_id)
        if rec is None:
            raise ValueError(f"effect {operation_id!r} not found")
        data = dict(rec["data"])
        if data["status"] != "uncertain":
            raise ValueError(f"effect {operation_id!r} is not in 'uncertain' status (current: {data['status']!r})")
        if checked_target != data["target"]:
            raise ValueError(
                f"checked_target {checked_target!r} does not match effect target {data['target']!r}"
            )

        resolution = {
            "verification_kind": verification_kind,
            "checked_target": checked_target,
            "verified_outcome": verified_outcome,
            "evidence": evidence,
            "resolved_at": now,
            "resolved_by_device": store.device_id,
        }
        if verified_outcome == "confirmed_applied":
            data["status"] = "verified"
            data["hold_reason"] = None
            data["recovery_action"] = None
            local_state = "verified"
        elif verified_outcome == "confirmed_not_applied":
            data["status"] = "assigned" if data.get("assigned_peer") else "approved"
            data["hold_reason"] = None
            data["recovery_action"] = "Destination confirmed not applied; safe to retry with the original operation_id."
            local_state = "confirmed_not_applied"
        else:
            data["status"] = "partial"
            data["hold_reason"] = "partial_verified"
            data["recovery_action"] = "Handle remaining unapplied items without repeating confirmed items."
            local_state = "partial"

        data["uncertainty_resolution"] = resolution
        data["updated_at"] = now

        store.db.execute(
            """
            UPDATE maven_effect_local_attempts
            SET state = ?, hold_reason = ?, updated_at = ?
            WHERE operation_id = ?
            """,
            (local_state, data["hold_reason"], now, operation_id),
        )
        saved = store.put(
            project_id,
            KIND_EFFECT,
            operation_id,
            data,
            expected=rec["revision"],
            request_id=_derived_request_id("effect-resolve", resolution, req_id),
        )
    return _effect_view(store, saved)


def _handle_effect_cancel(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    _ensure_local_schema(store)
    project_id = _project_id(args)
    operation_id = _require_nonempty_str(args.get("operation_id"), "operation_id")
    reason = _require_nonempty_str(args.get("reason", "owner_cancelled"), "reason")
    now = _now_iso(args.get("now"))
    req_id = _optional_str(args.get("request_id"), "request_id")

    with store.transaction():
        rec = store.get(project_id, KIND_EFFECT, operation_id)
        if rec is None:
            raise ValueError(f"effect {operation_id!r} not found")
        data = dict(rec["data"])
        status = data["status"]
        if status == "verified":
            raise ValueError("cannot cancel an already verified effect; cancellation is not rollback")
        if status in ("submitted", "uncertain"):
            # Preserve submitted/uncertain truth; record cancellation request only.
            data["cancellation_requested"] = True
            data["cancellation_reason"] = reason
            data["recovery_action"] = (
                "Cancellation requested while effect is in flight or uncertain; "
                "prior external effects are NOT undone and outcome must still be verified."
            )
        else:
            data["status"] = "cancelled"
            data["cancellation_requested"] = True
            data["cancellation_reason"] = reason
            data["cancelled_at"] = now
        data["updated_at"] = now
        saved = store.put(
            project_id,
            KIND_EFFECT,
            operation_id,
            data,
            expected=rec["revision"],
            request_id=_derived_request_id("effect-cancel", {"op": operation_id, "reason": reason}, req_id),
        )
    return _effect_view(store, saved)


def _handle_effect_reconcile_local(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    """Reconcile interrupted local in-flight attempts after restart/crash."""
    _ensure_local_schema(store)
    now = _now_iso(args.get("now"))
    held: list[str] = []
    resumable: list[str] = []
    with store.transaction():
        rows = store.db.execute(
            "SELECT * FROM maven_effect_local_attempts WHERE state = 'in_flight'"
        ).fetchall()
        for row in rows:
            op_id = row["operation_id"]
            project_id = row["project_id"]
            idempotency = row["idempotency"]
            rec = store.get(project_id, KIND_EFFECT, op_id)
            if idempotency == "repeatable_read":
                store.db.execute(
                    "UPDATE maven_effect_local_attempts SET state = 'resumable', updated_at = ? WHERE operation_id = ?",
                    (now, op_id),
                )
                resumable.append(op_id)
            else:
                reason = "interrupted_in_flight_restart"
                store.db.execute(
                    "UPDATE maven_effect_local_attempts SET state = 'uncertain', hold_reason = ?, updated_at = ? WHERE operation_id = ?",
                    (reason, now, op_id),
                )
                if rec is not None and rec["data"].get("status") == "submitted":
                    data = dict(rec["data"])
                    data["status"] = "uncertain"
                    data["hold_reason"] = reason
                    data["recovery_action"] = (
                        "Process restarted while non-repeatable effect was in flight; "
                        "verify destination before resolving."
                    )
                    data["updated_at"] = now
                    store.put(
                        project_id,
                        KIND_EFFECT,
                        op_id,
                        data,
                        expected=rec["revision"],
                        request_id=_derived_request_id("reconcile-restart", {"op": op_id, "att": row["attempt_id"]}),
                    )
                held.append(op_id)
    return {"held_uncertain": held, "resumable_reads": resumable}


# ---------------------------------------------------------------------------
# Automation workflows, DAG validation, DST scheduling, Run now, partial runs
# ---------------------------------------------------------------------------

def _validate_steps_dag(raw_steps: Any) -> tuple[list[dict[str, Any]], list[list[str]]]:
    if not isinstance(raw_steps, list) or not raw_steps:
        raise ValueError("steps must be a non-empty list")
    steps: list[dict[str, Any]] = []
    by_id: dict[str, dict[str, Any]] = {}
    for idx, raw in enumerate(raw_steps):
        s = _require_dict(raw, f"steps[{idx}]")
        step_id = _require_nonempty_str(s.get("step_id"), f"steps[{idx}].step_id")
        if step_id in by_id:
            raise ValueError(f"duplicate step_id {step_id!r}")
        action_meta = _validate_action_type(s.get("action_type"))
        action_type = s["action_type"]
        target = _require_nonempty_str(s.get("target"), f"steps[{idx}].target", max_len=500)
        payload = _require_dict(s.get("payload", {}), f"steps[{idx}].payload")
        _check_json_safe(payload, f"steps[{idx}].payload")
        _check_no_forbidden_keys(payload, f"steps[{idx}].payload")
        limits = _require_dict(s.get("limits", {}), f"steps[{idx}].limits")
        _check_json_safe(limits, f"steps[{idx}].limits")
        _check_no_forbidden_keys(limits, f"steps[{idx}].limits")

        idempotency = s.get("idempotency", action_meta["default_idempotency"])
        destination_dedup = _validate_destination_dedup(s.get("destination_dedup"))
        requires_approval = _require_bool(
            s.get("requires_approval", action_meta["requires_approval_default"]),
            f"steps[{idx}].requires_approval",
        )
        _validate_policy_overrides(
            action_type,
            action_meta,
            idempotency=idempotency,
            destination_dedup=destination_dedup,
            requires_approval=requires_approval,
        )

        depends_on = s.get("depends_on", [])
        if not isinstance(depends_on, list) or not all(isinstance(d, str) and d.strip() for d in depends_on):
            raise ValueError(f"steps[{idx}].depends_on must be a list of step IDs")
        allow_partial = _require_bool(s.get("allow_partial_inputs", False), f"steps[{idx}].allow_partial_inputs")
        allow_stale = _require_bool(s.get("allow_stale_inputs", False), f"steps[{idx}].allow_stale_inputs")
        requires_ai = _require_bool(s.get("requires_ai", action_type == "agent.judgment"), f"steps[{idx}].requires_ai")
        ai_policy = _require_dict(s.get("ai_policy", {"no_paid_fallback": True}), f"steps[{idx}].ai_policy")
        _check_json_safe(ai_policy, f"steps[{idx}].ai_policy")
        _check_no_forbidden_keys(ai_policy, f"steps[{idx}].ai_policy")
        if ai_policy.get("no_paid_fallback", True) is not True:
            raise ValueError(f"steps[{idx}].ai_policy.no_paid_fallback must remain True")
        preferred_peer = _optional_str(s.get("preferred_peer"), f"steps[{idx}].preferred_peer")
        exclusive_peer = _optional_str(s.get("exclusive_peer"), f"steps[{idx}].exclusive_peer")
        fallback_peers = s.get("fallback_peers", [])
        if not isinstance(fallback_peers, list) or not all(isinstance(p, str) and p.strip() for p in fallback_peers):
            raise ValueError(f"steps[{idx}].fallback_peers must be a list of device IDs")
        if exclusive_peer and fallback_peers:
            raise ValueError(f"steps[{idx}] cannot declare fallback_peers when exclusive_peer is set")
        required_caps = s.get("required_capabilities", [])
        if not isinstance(required_caps, list) or not all(isinstance(c, str) and c.strip() for c in required_caps):
            raise ValueError(f"steps[{idx}].required_capabilities must be a list of strings")
        max_retries = _require_int(s.get("max_retries", 2 if idempotency == "repeatable_read" else 0), f"steps[{idx}].max_retries", minimum=0)

        norm = {
            "step_id": step_id,
            "action_type": action_type,
            "target": target,
            "payload": payload,
            "limits": limits,
            "idempotency": idempotency,
            "destination_dedup": destination_dedup,
            "depends_on": list(dict.fromkeys(depends_on)),
            "allow_partial_inputs": allow_partial,
            "allow_stale_inputs": allow_stale,
            "requires_ai": requires_ai,
            "ai_policy": {"no_paid_fallback": True, **{k: v for k, v in ai_policy.items() if k != "no_paid_fallback"}},
            "preferred_peer": preferred_peer,
            "exclusive_peer": exclusive_peer,
            "fallback_peers": list(dict.fromkeys(fallback_peers)),
            "required_capabilities": sorted(set(required_caps)),
            "max_retries": max_retries,
            "requires_approval": requires_approval,
            "external": bool(action_meta["external"]),
        }
        steps.append(norm)
        by_id[step_id] = norm

    # Verify all dependencies exist
    for s in steps:
        for dep in s["depends_on"]:
            if dep not in by_id:
                raise ValueError(f"step {s['step_id']!r} depends on missing step {dep!r}")

    # Kahn's topological sort into parallel execution waves (detects cycles)
    in_degree = {s["step_id"]: len(s["depends_on"]) for s in steps}
    dependents: dict[str, list[str]] = {s["step_id"]: [] for s in steps}
    for s in steps:
        for dep in s["depends_on"]:
            dependents[dep].append(s["step_id"])

    waves: list[list[str]] = []
    ready = sorted(sid for sid, deg in in_degree.items() if deg == 0)
    visited = 0
    while ready:
        waves.append(ready)
        visited += len(ready)
        next_ready: list[str] = []
        for sid in ready:
            for child in dependents[sid]:
                in_degree[child] -= 1
                if in_degree[child] == 0:
                    next_ready.append(child)
        ready = sorted(next_ready)

    if visited != len(steps):
        raise ValueError("circular dependency detected in workflow steps")
    return steps, waves


def _validate_trigger(raw_trigger: Any) -> dict[str, Any]:
    t = _require_dict(raw_trigger, "trigger")
    kind = _require_nonempty_str(t.get("kind"), "trigger.kind")
    if kind not in VALID_TRIGGER_KINDS:
        raise ValueError(f"trigger.kind must be one of {sorted(VALID_TRIGGER_KINDS)}")

    if kind == "manual":
        return {"kind": "manual"}

    if kind == "event":
        event_type = _require_nonempty_str(t.get("event_type"), "trigger.event_type")
        return {"kind": "event", "event_type": event_type}

    if kind == "condition":
        cond_name = _require_nonempty_str(t.get("condition_name"), "trigger.condition_name")
        rearm_policy = _require_nonempty_str(t.get("rearm_policy", "on_edge"), "trigger.rearm_policy")
        if rearm_policy not in ("on_edge", "cooldown"):
            raise ValueError("trigger.rearm_policy must be 'on_edge' or 'cooldown'")
        cooldown_seconds = _require_int(t.get("cooldown_seconds", 0), "trigger.cooldown_seconds", minimum=0)
        return {
            "kind": "condition",
            "condition_name": cond_name,
            "rearm_policy": rearm_policy,
            "cooldown_seconds": cooldown_seconds,
        }

    # kind == "schedule"
    from zoneinfo import ZoneInfo

    cadence = _require_nonempty_str(t.get("cadence"), "trigger.cadence")
    if cadence not in VALID_CADENCES:
        raise ValueError(f"trigger.cadence must be one of {sorted(VALID_CADENCES)}")
    tz_name = _require_nonempty_str(t.get("timezone", "UTC"), "trigger.timezone")
    try:
        ZoneInfo(tz_name)
    except Exception as exc:
        raise ValueError(f"invalid IANA timezone {tz_name!r}") from exc
    dst_policy = _require_nonempty_str(t.get("dst_policy", "first"), "trigger.dst_policy")
    if dst_policy not in VALID_DST_POLICIES:
        raise ValueError(f"trigger.dst_policy must be one of {sorted(VALID_DST_POLICIES)}")

    norm: dict[str, Any] = {
        "kind": "schedule",
        "cadence": cadence,
        "timezone": tz_name,
        "dst_policy": dst_policy,
    }
    if cadence == "interval":
        norm["interval_seconds"] = _require_int(t.get("interval_seconds"), "trigger.interval_seconds", minimum=60)
    else:
        norm["hour"] = _require_int(t.get("hour", 9), "trigger.hour", minimum=0, maximum=23)
        norm["minute"] = _require_int(t.get("minute", 0), "trigger.minute", minimum=0, maximum=59)
        if cadence == "weekly":
            norm["weekday"] = _require_int(t.get("weekday", 0), "trigger.weekday", minimum=0, maximum=6)

    if t.get("start_at") is not None:
        norm["start_at"] = _parse_iso(t["start_at"], "trigger.start_at").isoformat().replace("+00:00", "Z")
    if t.get("end_at") is not None:
        norm["end_at"] = _parse_iso(t["end_at"], "trigger.end_at").isoformat().replace("+00:00", "Z")
    if t.get("max_occurrences") is not None:
        norm["max_occurrences"] = _require_int(t["max_occurrences"], "trigger.max_occurrences", minimum=1)
    if t.get("useful_window_seconds") is not None:
        norm["useful_window_seconds"] = _require_int(t["useful_window_seconds"], "trigger.useful_window_seconds", minimum=1)
    return norm


def _resolve_local_wall_time(
    year: int,
    month: int,
    day: int,
    hour: int,
    minute: int,
    tz_name: str,
    dst_policy: str,
) -> list[dict[str, Any]]:
    """Resolve a local wall-clock time in an IANA timezone, handling DST gaps and folds explicitly."""
    from zoneinfo import ZoneInfo

    tz = ZoneInfo(tz_name)
    dt0 = datetime(year, month, day, hour, minute, 0, tzinfo=tz, fold=0)
    dt1 = datetime(year, month, day, hour, minute, 0, tzinfo=tz, fold=1)
    utc0 = dt0.astimezone(timezone.utc)
    utc1 = dt1.astimezone(timezone.utc)

    # Check if wall time is nonexistent (spring-forward gap): round-tripping changes wall time.
    rt0 = utc0.astimezone(tz)
    is_gap = (rt0.year, rt0.month, rt0.day, rt0.hour, rt0.minute) != (year, month, day, hour, minute)
    if is_gap:
        if dst_policy == "skip":
            return []
        # Shift forward to the first valid instant after the gap (round-tripped wall time)
        return [{
            "utc": utc0,
            "slot_key": f"{year:04d}-{month:02d}-{day:02d}T{hour:02d}:{minute:02d}@{tz_name}#gap-shifted",
            "dst_event": "spring_gap",
            "dst_resolution": "shift_forward",
            "local_effective": rt0.isoformat(),
        }]

    # Check if wall time is ambiguous / repeated (fall-back fold): fold=0 and fold=1 differ in UTC.
    is_fold = utc0 != utc1
    if is_fold:
        if dst_policy == "skip":
            return []
        if dst_policy == "second":
            return [{
                "utc": utc1,
                "slot_key": f"{year:04d}-{month:02d}-{day:02d}T{hour:02d}:{minute:02d}@{tz_name}#fold1",
                "dst_event": "fall_fold",
                "dst_resolution": "second",
                "local_effective": dt1.isoformat(),
            }]
        # default "first" (or shift_forward takes first occurrence)
        return [{
            "utc": utc0,
            "slot_key": f"{year:04d}-{month:02d}-{day:02d}T{hour:02d}:{minute:02d}@{tz_name}#fold0",
            "dst_event": "fall_fold",
            "dst_resolution": "first",
            "local_effective": dt0.isoformat(),
        }]

    return [{
        "utc": utc0,
        "slot_key": f"{year:04d}-{month:02d}-{day:02d}T{hour:02d}:{minute:02d}@{tz_name}",
        "dst_event": None,
        "dst_resolution": None,
        "local_effective": dt0.isoformat(),
    }]


def _generate_schedule_slots(
    trigger: dict[str, Any],
    *,
    after_utc: datetime | None,
    until_utc: datetime,
    limit: int = 50,
    already_emitted: int = 0,
) -> list[dict[str, Any]]:
    """Compute canonical schedule slots in (after_utc, until_utc] (or >= start_at if after_utc is None)."""
    from zoneinfo import ZoneInfo

    if trigger.get("kind") != "schedule":
        return []
    max_occ = trigger.get("max_occurrences")
    if max_occ is not None:
        remaining = max_occ - already_emitted
        if remaining <= 0:
            return []
        limit = min(limit, remaining)

    start_at = _parse_iso(trigger["start_at"]) if trigger.get("start_at") else None
    end_at = _parse_iso(trigger["end_at"]) if trigger.get("end_at") else None
    effective_until = min(until_utc, end_at) if end_at is not None else until_utc
    if start_at is not None and effective_until < start_at:
        return []

    cadence = trigger["cadence"]
    slots: list[dict[str, Any]] = []

    if cadence == "interval":
        step = timedelta(seconds=int(trigger["interval_seconds"]))
        anchor = start_at or after_utc or until_utc
        if after_utc is None:
            cur = anchor
        else:
            if anchor <= after_utc:
                delta_s = (after_utc - anchor).total_seconds()
                k = int(delta_s // step.total_seconds()) + 1
                cur = anchor + step * k
            else:
                cur = anchor
        while cur <= effective_until and len(slots) < limit:
            slots.append({
                "utc": cur,
                "slot_key": cur.isoformat().replace("+00:00", "Z"),
                "dst_event": None,
                "dst_resolution": None,
                "local_effective": cur.astimezone(ZoneInfo(trigger["timezone"])).isoformat(),
            })
            cur = cur + step
        return slots

    tz = ZoneInfo(trigger["timezone"])
    base_utc = after_utc if after_utc is not None else (start_at if start_at is not None else until_utc)
    if start_at is not None and base_utc < start_at:
        base_utc = start_at
    # Start scanning one day prior to account for TZ offsets around midnight
    cur_date = base_utc.astimezone(tz).date() - timedelta(days=1)
    end_date = effective_until.astimezone(tz).date() + timedelta(days=1)

    while cur_date <= end_date and len(slots) < limit:
        wd = cur_date.weekday()
        match = (
            cadence == "daily"
            or (cadence == "weekdays" and wd < 5)
            or (cadence == "weekly" and wd == int(trigger["weekday"]))
        )
        if match:
            resolved = _resolve_local_wall_time(
                cur_date.year,
                cur_date.month,
                cur_date.day,
                int(trigger["hour"]),
                int(trigger["minute"]),
                trigger["timezone"],
                trigger["dst_policy"],
            )
            for item in resolved:
                t_utc = item["utc"]
                if start_at is not None and t_utc < start_at:
                    continue
                if after_utc is not None and t_utc <= after_utc:
                    continue
                if t_utc > effective_until:
                    continue
                slots.append(item)
                if len(slots) >= limit:
                    break
        cur_date = cur_date + timedelta(days=1)
    return slots


def _workflow_permission_digest(steps: list[dict[str, Any]]) -> str:
    summary = [
        {
            "step_id": s["step_id"],
            "action_type": s["action_type"],
            "target": s["target"],
            "limits": s["limits"],
            "required_capabilities": s["required_capabilities"],
            "external": s["external"],
            "requires_ai": s["requires_ai"],
            "requires_approval": s["requires_approval"],
        }
        for s in steps
    ]
    return _sha256_canonical(summary)


def _workflow_slot_owner(wf: dict[str, Any]) -> str | None:
    """Return the unique designated slot-issuing peer for a MAVEN-wide workflow (never local fallback)."""
    if wf.get("scope") == "per_device":
        return None
    if wf.get("assigned_peer"):
        return str(wf["assigned_peer"])
    step_peers = {
        s.get("exclusive_peer") or s.get("preferred_peer")
        for s in (wf.get("steps") or [])
    }
    step_peers.discard(None)
    if len(step_peers) == 1:
        return next(iter(step_peers))
    return None


def _validate_workflow_peer_policy(spec: dict[str, Any]) -> None:
    """Require explicit peer assignment for MAVEN-wide non-repeatable steps and scheduled slots."""
    if spec["scope"] != "shared":
        return
    wf_peer = spec.get("assigned_peer")
    for s in spec["steps"]:
        if s["idempotency"] != "repeatable_read":
            if not (s.get("exclusive_peer") or s.get("preferred_peer") or wf_peer):
                raise ValueError(
                    f"MAVEN-wide non-repeatable step {s['step_id']!r} requires explicit "
                    "preferred_peer, exclusive_peer, or workflow assigned_peer (no local fallback)"
                )
    if spec["trigger"]["kind"] == "schedule" and _workflow_slot_owner(spec) is None:
        raise ValueError(
            "MAVEN-wide scheduled workflow requires explicit assigned_peer (or single shared step peer) "
            "to prevent split-brain slot issuance"
        )


def _workflow_definition_digest(spec: dict[str, Any]) -> str:
    return _sha256_canonical({
        "workflow_id": spec["workflow_id"],
        "project_id": spec["project_id"],
        "name": spec["name"],
        "scope": spec["scope"],
        "assigned_peer": spec.get("assigned_peer"),
        "trigger": spec["trigger"],
        "steps": spec["steps"],
        "missed_policy": spec["missed_policy"],
        "retry_policy": spec["retry_policy"],
        "ambiguities": spec["ambiguities"],
    })


def _local_job_control_get(store: Any, workflow_id: str) -> dict[str, Any]:
    _ensure_local_schema(store)
    row = store.db.execute(
        "SELECT * FROM maven_job_local_controls WHERE workflow_id = ?",
        (workflow_id,),
    ).fetchone()
    if row is None:
        return {
            "paused_confirmed_rev": None,
            "last_scheduled_slot_utc": None,
            "scheduled_occurrences_emitted": 0,
            "last_tick_at": None,
        }
    return dict(row)


def _workflow_view(store: Any, rec: dict[str, Any]) -> dict[str, Any]:
    d = dict(rec["data"])
    d["revision"] = rec["revision"]
    ctrl = _local_job_control_get(store, d["workflow_id"])
    d["last_scheduled_slot_utc"] = ctrl.get("last_scheduled_slot_utc")
    d["scheduled_occurrences_emitted"] = int(ctrl.get("scheduled_occurrences_emitted") or 0)
    if d.get("pause_state") is not None:
        ps = dict(d["pause_state"])
        confirmed = dict(ps.get("confirmed_peers") or {})
        acks = store.list(project_id=d["project_id"], kind=KIND_PAUSE_ACK)
        for ack in acks:
            ad = ack["data"]
            if ad.get("workflow_id") == d["workflow_id"] and ad.get("pause_revision") == rec["revision"]:
                confirmed[ad["device_id"]] = ad["confirmed_at"]
        ps["confirmed_peers"] = confirmed
        ps["delivery_pending_peers"] = [p for p in (ps.get("delivery_pending_peers") or []) if p not in confirmed]
        d["pause_state"] = ps
    return d


def _handle_job_define(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    _ensure_local_schema(store)
    project_id = _project_id(args)
    workflow_id = _require_nonempty_str(args.get("workflow_id"), "workflow_id")
    name = _require_nonempty_str(args.get("name"), "name", max_len=200)
    description = _optional_text(args.get("description"), "description", max_len=1000)
    scope = _require_nonempty_str(args.get("scope", "shared"), "scope")
    if scope not in VALID_WORKFLOW_SCOPES:
        raise ValueError(f"scope must be one of {sorted(VALID_WORKFLOW_SCOPES)}")
    assigned_peer = _optional_str(args.get("assigned_peer"), "assigned_peer")
    trigger = _validate_trigger(args.get("trigger", {"kind": "manual"}))
    steps, waves = _validate_steps_dag(args.get("steps"))
    missed_policy = _require_nonempty_str(args.get("missed_policy", "combine_catchup"), "missed_policy")
    if missed_policy not in VALID_MISSED_POLICIES:
        raise ValueError(f"missed_policy must be one of {sorted(VALID_MISSED_POLICIES)}")
    retry_raw = _require_dict(args.get("retry_policy", {"max_attempts": 3, "backoff_seconds": 60}), "retry_policy")
    retry_policy = {
        "max_attempts": _require_int(retry_raw.get("max_attempts", 3), "retry_policy.max_attempts", minimum=1),
        "backoff_seconds": _require_int(retry_raw.get("backoff_seconds", 60), "retry_policy.backoff_seconds", minimum=1),
    }
    ambiguities = args.get("ambiguities", [])
    if not isinstance(ambiguities, list) or not all(isinstance(a, str) and a.strip() for a in ambiguities):
        raise ValueError("ambiguities must be a list of non-empty strings")
    now = _now_iso(args.get("now"))
    req_id = _optional_str(args.get("request_id"), "request_id")

    spec = {
        "workflow_id": workflow_id,
        "project_id": project_id,
        "name": name,
        "description": description,
        "scope": scope,
        "assigned_peer": assigned_peer,
        "trigger": trigger,
        "steps": steps,
        "parallel_waves": waves,
        "missed_policy": missed_policy,
        "retry_policy": retry_policy,
        "ambiguities": list(ambiguities),
    }
    _validate_workflow_peer_policy(spec)
    def_digest = _workflow_definition_digest(spec)
    perm_digest = _workflow_permission_digest(steps)

    with store.transaction():
        existing = store.get(project_id, KIND_WORKFLOW, workflow_id)
        if existing is not None:
            if existing["data"].get("definition_digest") == def_digest:
                return _workflow_view(store, existing)
            raise ValueError(f"workflow {workflow_id!r} already exists; use job.update to create a new revision")

        version_entry = {
            "workflow_revision": 1,
            "definition_digest": def_digest,
            "permission_digest": perm_digest,
            "created_at": now,
            "created_by_device": store.device_id,
        }
        data = {
            **spec,
            "workflow_revision": 1,
            "definition_digest": def_digest,
            "permission_digest": perm_digest,
            "status": "draft",
            "activation_approval": None,
            "grant_id": None,
            "pause_state": None,
            "versions": [version_entry],
            "created_at": now,
            "updated_at": now,
        }
        saved = store.put(
            project_id,
            KIND_WORKFLOW,
            workflow_id,
            data,
            expected=None,
            request_id=_derived_request_id("job-define", spec, req_id),
        )
    return _workflow_view(store, saved)


def _handle_job_update(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    _ensure_local_schema(store)
    project_id = _project_id(args)
    workflow_id = _require_nonempty_str(args.get("workflow_id"), "workflow_id")
    now = _now_iso(args.get("now"))
    req_id = _optional_str(args.get("request_id"), "request_id")

    with store.transaction():
        rec = store.get(project_id, KIND_WORKFLOW, workflow_id)
        if rec is None:
            raise ValueError(f"workflow {workflow_id!r} not found")
        cur = dict(rec["data"])
        name = _require_nonempty_str(args.get("name", cur["name"]), "name", max_len=200)
        description = _optional_text(args.get("description", cur["description"]), "description", max_len=1000)
        scope = _require_nonempty_str(args.get("scope", cur["scope"]), "scope")
        if scope not in VALID_WORKFLOW_SCOPES:
            raise ValueError(f"scope must be one of {sorted(VALID_WORKFLOW_SCOPES)}")
        assigned_peer = _optional_str(
            args["assigned_peer"] if "assigned_peer" in args else cur.get("assigned_peer"),
            "assigned_peer",
        )
        trigger = _validate_trigger(args["trigger"]) if "trigger" in args else cur["trigger"]
        steps, waves = _validate_steps_dag(args["steps"]) if "steps" in args else (cur["steps"], cur["parallel_waves"])
        missed_policy = _require_nonempty_str(args.get("missed_policy", cur["missed_policy"]), "missed_policy")
        if missed_policy not in VALID_MISSED_POLICIES:
            raise ValueError(f"missed_policy must be one of {sorted(VALID_MISSED_POLICIES)}")
        retry_policy = cur["retry_policy"]
        if "retry_policy" in args:
            rr = _require_dict(args["retry_policy"], "retry_policy")
            retry_policy = {
                "max_attempts": _require_int(rr.get("max_attempts", 3), "retry_policy.max_attempts", minimum=1),
                "backoff_seconds": _require_int(rr.get("backoff_seconds", 60), "retry_policy.backoff_seconds", minimum=1),
            }
        ambiguities = cur["ambiguities"]
        if "ambiguities" in args:
            amb = args["ambiguities"]
            if not isinstance(amb, list) or not all(isinstance(a, str) and a.strip() for a in amb):
                raise ValueError("ambiguities must be a list of non-empty strings")
            ambiguities = list(amb)

        spec = {
            "workflow_id": workflow_id,
            "project_id": project_id,
            "name": name,
            "description": description,
            "scope": scope,
            "assigned_peer": assigned_peer,
            "trigger": trigger,
            "steps": steps,
            "parallel_waves": waves,
            "missed_policy": missed_policy,
            "retry_policy": retry_policy,
            "ambiguities": ambiguities,
        }
        _validate_workflow_peer_policy(spec)
        def_digest = _workflow_definition_digest(spec)
        perm_digest = _workflow_permission_digest(steps)
        if def_digest == cur["definition_digest"]:
            return _workflow_view(store, rec)

        new_rev = int(cur["workflow_revision"]) + 1
        permissions_changed = perm_digest != cur["permission_digest"]
        status = cur["status"]
        approval = cur.get("activation_approval")
        grant_id = cur.get("grant_id")
        if permissions_changed or ambiguities:
            if status in ("active", "paused"):
                status = "needs_reapproval"
            approval = None
            grant_id = None

        versions = list(cur.get("versions") or [])
        versions.append({
            "workflow_revision": new_rev,
            "definition_digest": def_digest,
            "permission_digest": perm_digest,
            "permissions_changed": permissions_changed,
            "created_at": now,
            "created_by_device": store.device_id,
        })
        data = {
            **cur,
            **spec,
            "workflow_revision": new_rev,
            "definition_digest": def_digest,
            "permission_digest": perm_digest,
            "status": status,
            "activation_approval": approval,
            "grant_id": grant_id,
            "versions": versions,
            "updated_at": now,
        }
        saved = store.put(
            project_id,
            KIND_WORKFLOW,
            workflow_id,
            data,
            expected=rec["revision"],
            request_id=_derived_request_id("job-update", {"wf": workflow_id, "rev": new_rev, "d": def_digest}, req_id),
        )
    return {
        "workflow": _workflow_view(store, saved),
        "permissions_changed": permissions_changed,
        "reapproval_required": permissions_changed or bool(ambiguities),
    }


def _handle_job_clone(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    """Copy a workflow to a new workflow/project with rebound targets; NEVER copy grants or approvals."""
    _ensure_local_schema(store)
    src_project = _require_nonempty_str(args.get("source_project_id", DEFAULT_PROJECT_ID), "source_project_id")
    src_workflow = _require_nonempty_str(args.get("source_workflow_id"), "source_workflow_id")
    target_project = _project_id(args)
    new_workflow_id = _require_nonempty_str(args.get("workflow_id"), "workflow_id")
    target_bindings = _require_dict(args.get("target_bindings", {}), "target_bindings")
    now = _now_iso(args.get("now"))
    req_id = _optional_str(args.get("request_id"), "request_id")

    rec = store.get(src_project, KIND_WORKFLOW, src_workflow)
    if rec is None:
        raise ValueError(f"source workflow {src_workflow!r} not found in project {src_project!r}")
    src = rec["data"]
    cloned_steps = []
    for s in src["steps"]:
        ns = dict(s)
        if ns["step_id"] in target_bindings:
            ns["target"] = _require_nonempty_str(target_bindings[ns["step_id"]], f"target_bindings.{ns['step_id']}", max_len=500)
        cloned_steps.append(ns)

    return _handle_job_define(store, {
        "project_id": target_project,
        "workflow_id": new_workflow_id,
        "name": args.get("name", f"{src['name']} (copy)"),
        "description": src.get("description", ""),
        "scope": src["scope"],
        "assigned_peer": args.get("assigned_peer", src.get("assigned_peer")),
        "trigger": src["trigger"],
        "steps": cloned_steps,
        "missed_policy": src["missed_policy"],
        "retry_policy": src["retry_policy"],
        "ambiguities": src.get("ambiguities", []),
        "now": now,
        "request_id": req_id,
    })


def _handle_job_get(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    project_id = _project_id(args)
    workflow_id = _require_nonempty_str(args.get("workflow_id"), "workflow_id")
    rec = store.get(project_id, KIND_WORKFLOW, workflow_id)
    if rec is None:
        raise ValueError(f"workflow {workflow_id!r} not found")
    return _workflow_view(store, rec)


def _handle_job_list(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    project_id = args.get("project_id")
    if project_id is not None:
        project_id = _require_nonempty_str(project_id, "project_id")
    status_filter = _optional_str(args.get("status"), "status")
    recs = store.list(project_id=project_id, kind=KIND_WORKFLOW)
    out = []
    for r in recs:
        if status_filter and r["data"].get("status") != status_filter:
            continue
        out.append(_workflow_view(store, r))
    return {"workflows": out}


def _handle_job_preview(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    project_id = _project_id(args)
    workflow_id = _require_nonempty_str(args.get("workflow_id"), "workflow_id")
    rec = store.get(project_id, KIND_WORKFLOW, workflow_id)
    if rec is None:
        raise ValueError(f"workflow {workflow_id!r} not found")
    wf = rec["data"]
    ctrl = _local_job_control_get(store, workflow_id)
    from_utc = _parse_iso(args["now"]) if args.get("now") else datetime.now(timezone.utc)
    count = _require_int(args.get("preview_occurrences", 5), "preview_occurrences", minimum=1, maximum=25)
    horizon_days = _require_int(args.get("horizon_days", 35), "horizon_days", minimum=1, maximum=400)

    next_slots = _generate_schedule_slots(
        wf["trigger"],
        after_utc=from_utc - timedelta(seconds=1),
        until_utc=from_utc + timedelta(days=horizon_days),
        limit=count,
        already_emitted=int(ctrl.get("scheduled_occurrences_emitted") or 0),
    )
    formatted_slots = [
        {
            "slot_key": s["slot_key"],
            "utc": s["utc"].isoformat().replace("+00:00", "Z"),
            "local_effective": s["local_effective"],
            "dst_event": s["dst_event"],
            "dst_resolution": s["dst_resolution"],
        }
        for s in next_slots
    ]
    required_caps = sorted({c for step in wf["steps"] for c in step["required_capabilities"]})
    external_steps = [s["step_id"] for s in wf["steps"] if s["external"]]
    ai_steps = [s["step_id"] for s in wf["steps"] if s["requires_ai"]]
    return {
        "workflow_id": workflow_id,
        "project_id": project_id,
        "workflow_revision": wf["workflow_revision"],
        "definition_digest": wf["definition_digest"],
        "permission_digest": wf["permission_digest"],
        "status": wf["status"],
        "scope": wf["scope"],
        "trigger": wf["trigger"],
        "missed_policy": wf["missed_policy"],
        "parallel_waves": wf["parallel_waves"],
        "required_capabilities": required_caps,
        "external_steps": external_steps,
        "ai_steps": ai_steps,
        "ambiguities": wf["ambiguities"],
        "can_activate": not bool(wf["ambiguities"]),
        "next_occurrences": formatted_slots,
    }


def _handle_job_dry_run(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    """Simulate a workflow without mutating replicated state or calling external providers."""
    project_id = _project_id(args)
    workflow_id = _require_nonempty_str(args.get("workflow_id"), "workflow_id")
    rec = store.get(project_id, KIND_WORKFLOW, workflow_id)
    if rec is None:
        raise ValueError(f"workflow {workflow_id!r} not found")
    wf = rec["data"]
    available_caps = set(args.get("available_capabilities") or [])
    ai_available = bool(args.get("ai_available", False))
    by_id = {s["step_id"]: s for s in wf["steps"]}

    simulated_waves = []
    unverified_steps = []
    for wave_idx, wave in enumerate(wf["parallel_waves"]):
        wave_entries = []
        for sid in wave:
            step = by_id[sid]
            missing_caps = sorted(set(step["required_capabilities"]) - available_caps)
            unverified = bool(step["external"] or missing_caps or (step["requires_ai"] and not ai_available))
            if unverified:
                unverified_steps.append(sid)
            wave_entries.append({
                "step_id": sid,
                "action_type": step["action_type"],
                "target": step["target"],
                "external_contacted": False,
                "mutated": False,
                "missing_capabilities": missing_caps,
                "ai_deferred": bool(step["requires_ai"] and not ai_available),
                "unverified_in_dry_run": unverified,
            })
        simulated_waves.append({"wave": wave_idx, "steps": wave_entries})
    return {
        "dry_run": True,
        "mutated": False,
        "provider_called": False,
        "workflow_id": workflow_id,
        "workflow_revision": wf["workflow_revision"],
        "definition_digest": wf["definition_digest"],
        "ambiguities": wf["ambiguities"],
        "waves": simulated_waves,
        "unverified_steps": unverified_steps,
    }


def _handle_job_activate(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    _ensure_local_schema(store)
    if store.revoked(store.device_id):
        raise ValueError(f"revoked device {store.device_id!r} cannot activate workflows")
    project_id = _project_id(args)
    workflow_id = _require_nonempty_str(args.get("workflow_id"), "workflow_id")
    definition_digest = _require_nonempty_str(args.get("definition_digest"), "definition_digest")
    actor_channel = _require_nonempty_str(args.get("actor_channel"), "actor_channel")
    approval_id = _require_nonempty_str(args.get("approval_id"), "approval_id")
    grant_id = _optional_str(args.get("grant_id"), "grant_id")
    now = _now_iso(args.get("now"))
    req_id = _optional_str(args.get("request_id"), "request_id")

    if actor_channel in FORBIDDEN_APPROVAL_CHANNELS or actor_channel not in ALLOWED_APPROVAL_CHANNELS:
        raise ValueError(f"actor_channel {actor_channel!r} cannot activate a workflow (AI cannot self-activate)")

    with store.transaction():
        rec = store.get(project_id, KIND_WORKFLOW, workflow_id)
        if rec is None:
            raise ValueError(f"workflow {workflow_id!r} not found")
        wf = dict(rec["data"])
        if wf.get("ambiguities"):
            raise ValueError(
                f"workflow {workflow_id!r} has unresolved material ambiguities: {wf['ambiguities']}"
            )
        if wf["definition_digest"] != definition_digest:
            raise ValueError("definition_digest does not match current workflow revision")
        # Re-validate DAG defensively
        _validate_steps_dag(wf["steps"])

        current_gen, _ = _get_generation_record(store)
        if grant_id is not None:
            g_rec = store.get(project_id, KIND_GRANT, grant_id)
            if g_rec is None or g_rec["data"].get("revoked"):
                raise ValueError(f"grant {grant_id!r} is missing or revoked")
            g_data = g_rec["data"]
            _check_grant_authority(store, g_data)
            if int(g_data.get("recovery_generation", 0)) != current_gen:
                raise ValueError(
                    f"grant {grant_id!r} recovery_generation {g_data.get('recovery_generation')} "
                    f"does not match current generation {current_gen}"
                )

        wf["status"] = "active"
        wf["grant_id"] = grant_id
        wf["pause_state"] = None
        wf["activation_approval"] = {
            "approval_id": approval_id,
            "workflow_revision": wf["workflow_revision"],
            "definition_digest": definition_digest,
            "permission_digest": wf["permission_digest"],
            "recovery_generation": current_gen,
            "actor_channel": actor_channel,
            "approved_at": now,
            "approved_on_device": store.device_id,
        }
        wf["updated_at"] = now
        saved = store.put(
            project_id,
            KIND_WORKFLOW,
            workflow_id,
            wf,
            expected=rec["revision"],
            request_id=_derived_request_id("job-activate", wf["activation_approval"], req_id),
        )
    return _workflow_view(store, saved)


def _handle_job_pause(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    _ensure_local_schema(store)
    project_id = _project_id(args)
    workflow_id = _require_nonempty_str(args.get("workflow_id"), "workflow_id")
    reason = _require_nonempty_str(args.get("reason", "owner_paused"), "reason")
    target_peers = args.get("target_peers")
    if target_peers is not None:
        if not isinstance(target_peers, list) or not all(isinstance(p, str) and p.strip() for p in target_peers):
            raise ValueError("target_peers must be a list of device IDs")
    now = _now_iso(args.get("now"))
    req_id = _optional_str(args.get("request_id"), "request_id")

    with store.transaction():
        rec = store.get(project_id, KIND_WORKFLOW, workflow_id)
        if rec is None:
            raise ValueError(f"workflow {workflow_id!r} not found")
        wf = dict(rec["data"])
        if wf["status"] not in ("active", "paused"):
            raise ValueError(f"cannot pause workflow in status {wf['status']!r}")

        confirmed = {store.device_id: now}
        pending = [p for p in (target_peers or []) if p != store.device_id]
        wf["status"] = "paused"
        wf["pause_state"] = {
            "reason": reason,
            "requested_at": now,
            "requested_by_device": store.device_id,
            "confirmed_peers": confirmed,
            "delivery_pending_peers": pending,
        }
        wf["updated_at"] = now
        saved = store.put(
            project_id,
            KIND_WORKFLOW,
            workflow_id,
            wf,
            expected=rec["revision"],
            request_id=_derived_request_id("job-pause", {"wf": workflow_id, "at": now, "reason": reason}, req_id),
        )
        ctrl = _local_job_control_get(store, workflow_id)
        store.db.execute(
            """
            INSERT INTO maven_job_local_controls
            (workflow_id, project_id, paused_confirmed_rev, last_scheduled_slot_utc,
             scheduled_occurrences_emitted, last_tick_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(workflow_id) DO UPDATE SET project_id=excluded.project_id,
                paused_confirmed_rev=excluded.paused_confirmed_rev,last_scheduled_slot_utc=excluded.last_scheduled_slot_utc,
                scheduled_occurrences_emitted=excluded.scheduled_occurrences_emitted,
                last_tick_at=excluded.last_tick_at,updated_at=excluded.updated_at
            """,
            (
                workflow_id,
                project_id,
                saved["revision"],
                ctrl.get("last_scheduled_slot_utc"),
                int(ctrl.get("scheduled_occurrences_emitted") or 0),
                ctrl.get("last_tick_at"),
                now,
            ),
        )
    return _workflow_view(store, saved)


def _handle_job_resume(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    _ensure_local_schema(store)
    _check_recovery_not_held(store, capability="jobs")
    project_id = _project_id(args)
    workflow_id = _require_nonempty_str(args.get("workflow_id"), "workflow_id")
    confirm_catchup = _require_bool(args.get("confirm_catchup", False), "confirm_catchup")
    now = _now_iso(args.get("now"))
    now_dt = _parse_iso(now)
    req_id = _optional_str(args.get("request_id"), "request_id")

    with store.transaction():
        rec = store.get(project_id, KIND_WORKFLOW, workflow_id)
        if rec is None:
            raise ValueError(f"workflow {workflow_id!r} not found")
        wf = dict(rec["data"])
        if wf["status"] != "paused":
            raise ValueError(f"workflow {workflow_id!r} is not paused (status: {wf['status']!r})")
        stale_reason = _workflow_approval_stale_reason(store, wf)
        if stale_reason is not None:
            raise ValueError(f"cannot resume workflow {workflow_id!r}: {stale_reason}")

        ctrl = _local_job_control_get(store, workflow_id)
        last_slot = _parse_iso(ctrl["last_scheduled_slot_utc"]) if ctrl.get("last_scheduled_slot_utc") else None
        missed = _generate_schedule_slots(
            wf["trigger"],
            after_utc=last_slot,
            until_utc=now_dt,
            limit=50,
            already_emitted=int(ctrl.get("scheduled_occurrences_emitted") or 0),
        )
        catchup_preview = {
            "missed_count": len(missed),
            "missed_policy": wf["missed_policy"],
            "missed_slots": [m["slot_key"] for m in missed],
        }
        if not confirm_catchup:
            return {
                "resumed": False,
                "workflow_id": workflow_id,
                "status": "paused",
                "catchup_preview": catchup_preview,
                "next_action": "Review catchup_preview and call job.resume with confirm_catchup=True to resume.",
            }

        wf["status"] = "active"
        wf["pause_state"] = None
        wf["updated_at"] = now
        saved = store.put(
            project_id,
            KIND_WORKFLOW,
            workflow_id,
            wf,
            expected=rec["revision"],
            request_id=_derived_request_id("job-resume", {"wf": workflow_id, "at": now}, req_id),
        )
    return {
        "resumed": True,
        "workflow": _workflow_view(store, saved),
        "catchup_preview": catchup_preview,
    }


def _handle_job_disable(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    _ensure_local_schema(store)
    project_id = _project_id(args)
    workflow_id = _require_nonempty_str(args.get("workflow_id"), "workflow_id")
    reason = _require_nonempty_str(args.get("reason", "owner_disabled"), "reason")
    now = _now_iso(args.get("now"))
    req_id = _optional_str(args.get("request_id"), "request_id")

    with store.transaction():
        rec = store.get(project_id, KIND_WORKFLOW, workflow_id)
        if rec is None:
            raise ValueError(f"workflow {workflow_id!r} not found")
        wf = dict(rec["data"])
        wf["status"] = "disabled"
        wf["disabled_reason"] = reason
        wf["disabled_at"] = now
        wf["updated_at"] = now
        saved = store.put(
            project_id,
            KIND_WORKFLOW,
            workflow_id,
            wf,
            expected=rec["revision"],
            request_id=_derived_request_id("job-disable", {"wf": workflow_id, "at": now}, req_id),
        )
    # Existing runs are explicitly preserved and unaffected.
    return _workflow_view(store, saved)


def _select_peer_for_step(
    step: dict[str, Any],
    *,
    local_device_id: str,
    device_capabilities: dict[str, list[str]] | None,
    offline_peers: set[str],
    scope: str,
    workflow_assigned_peer: str | None = None,
    manual: bool = False,
) -> tuple[str | None, str | None]:
    # A new manual read can run here. Never move an exclusive step or give
    # two disconnected executors the same non-repeatable operation.
    if scope == "per_device" or (manual and not step.get("exclusive_peer") and step["idempotency"] == "repeatable_read"):
        caps = set((device_capabilities or {}).get(local_device_id, []))
        missing = sorted(set(step["required_capabilities"]) - caps)
        if missing and device_capabilities is not None:
            return None, f"missing_capabilities:{','.join(missing)}"
        return local_device_id, None

    if step.get("exclusive_peer"):
        ep = step["exclusive_peer"]
        if ep in offline_peers:
            return None, f"peer_offline:{ep}"
        if device_capabilities is not None:
            missing = sorted(set(step["required_capabilities"]) - set(device_capabilities.get(ep, [])))
            if missing:
                return None, f"missing_capabilities:{','.join(missing)}"
        return ep, None

    candidates: list[str] = []
    if step.get("preferred_peer"):
        candidates.append(step["preferred_peer"])
    elif workflow_assigned_peer:
        candidates.append(workflow_assigned_peer)
    for fb in step.get("fallback_peers") or []:
        if fb not in candidates:
            candidates.append(fb)
    if not candidates:
        # Never derive an executor from local fallback for MAVEN-wide steps!
        return None, "missing_execution_peer"

    last_blocker = None
    for idx, peer in enumerate(candidates):
        if peer in offline_peers:
            last_blocker = f"peer_offline:{peer}"
            # For non-repeatable actions, cannot silently fall back from an offline preferred peer
            # unless destination deduplication is verified (AR-06, AR-07, HM-08).
            if idx == 0 and step["idempotency"] != "repeatable_read" and not _dedup_covers_full_operation(step.get("destination_dedup")):
                return None, f"peer_offline_handoff_required:{peer}"
            continue
        if device_capabilities is not None:
            missing = sorted(set(step["required_capabilities"]) - set(device_capabilities.get(peer, [])))
            if missing:
                last_blocker = f"missing_capabilities:{','.join(missing)}"
                continue
        return peer, None
    return None, last_blocker or "no_eligible_peer"


def _create_run_record(
    store: Any,
    wf: dict[str, Any],
    *,
    occurrence_id: str,
    trigger_kind: str,
    slot_key: str | None,
    scheduled_for: str | None,
    now: str,
    request_id: str,
    status: str = "scheduled",
    late: bool = False,
    original_period: str | None = None,
    combined_slots: list[str] | None = None,
    expired_reason: str | None = None,
    event_id: str | None = None,
    device_capabilities: dict[str, list[str]] | None = None,
    offline_peers: set[str] | None = None,
) -> dict[str, Any]:
    project_id = wf["project_id"]
    existing = store.get(project_id, KIND_RUN, occurrence_id)
    if existing is not None:
        return existing

    offline = offline_peers or set()
    step_states: dict[str, dict[str, Any]] = {}
    for s in wf["steps"]:
        peer, blocker = _select_peer_for_step(
            s,
            local_device_id=store.device_id,
            device_capabilities=device_capabilities,
            offline_peers=offline,
            scope=wf["scope"],
            workflow_assigned_peer=wf.get("assigned_peer"),
            manual=trigger_kind == "manual",
        )
        step_states[s["step_id"]] = {
            "step_id": s["step_id"],
            "action_type": s["action_type"],
            "target": s["target"],
            "idempotency": s["idempotency"],
            "operation_id": f"{occurrence_id}:{s['step_id']}",
            "assigned_peer": peer,
            "status": "blocked" if (status == "scheduled" and blocker) else ("skipped" if status in ("expired", "skipped") else "pending"),
            "blocker_cause": blocker if status == "scheduled" else None,
            "attempts": 0,
            "next_retry_at": None,
            "output_ref": None,
            "stale_or_missing_inputs": [],
            "uncertain": False,
        }

    deterministic_shared = wf["scope"] == "shared" and trigger_kind == "schedule"
    stamp = (scheduled_for or now) if deterministic_shared else now
    run_data = {
        "occurrence_id": occurrence_id,
        "workflow_id": wf["workflow_id"],
        "project_id": project_id,
        "workflow_revision": wf["workflow_revision"],
        "definition_digest": wf["definition_digest"],
        "scope": wf["scope"],
        "device_id": store.device_id if wf["scope"] == "per_device" else None,
        "trigger_kind": trigger_kind,
        "slot_key": slot_key,
        "scheduled_for": scheduled_for,
        "event_id": event_id,
        "status": status,
        "late": late,
        "original_period": original_period,
        "combined_slots": combined_slots or [],
        "expired_reason": expired_reason,
        "steps": step_states,
        "parallel_waves": wf["parallel_waves"],
        "uncertain_effects": [],
        "omitted_or_stale_data": [],
        "cancellation_requested": False,
        "created_at": stamp,
        "updated_at": stamp,
        "created_by_device": None if deterministic_shared else store.device_id,
    }
    return store.put(
        project_id,
        KIND_RUN,
        occurrence_id,
        run_data,
        expected=None,
        request_id=request_id,
    )


def _handle_job_run_now(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    """Trigger an immediate manual run with its OWN request_id, preserving the schedule untouched."""
    _ensure_local_schema(store)
    _check_recovery_not_held(store, capability="jobs")
    project_id = _project_id(args)
    workflow_id = _require_nonempty_str(args.get("workflow_id"), "workflow_id")
    request_id = _require_nonempty_str(args.get("request_id"), "request_id")
    now = _now_iso(args.get("now"))
    device_caps = args.get("device_capabilities")
    offline_peers = set(args.get("offline_peers") or [])

    with store.transaction():
        rec = store.get(project_id, KIND_WORKFLOW, workflow_id)
        if rec is None:
            raise ValueError(f"workflow {workflow_id!r} not found")
        wf = rec["data"]
        if "expected" in args and args["expected"] != rec["revision"]:
            raise ValueError("Workflow changed. Reload job.get before starting a manual run.")
        if wf["status"] in ("draft", "needs_reapproval", "disabled"):
            raise ValueError(
                f"workflow {workflow_id!r} cannot run in status {wf['status']!r}; activate or re-approve first"
            )
        stale_reason = _workflow_approval_stale_reason(store, wf)
        if stale_reason is not None:
            raise ValueError(f"workflow {workflow_id!r} held: {stale_reason}")
        suffix = f":{store.device_id}" if wf["scope"] == "per_device" else ""
        occurrence_id = f"manual:{workflow_id}:{request_id}{suffix}"
        existing = store.get(project_id, KIND_RUN, occurrence_id)
        if existing is not None:
            if existing["data"].get("workflow_id") != workflow_id:
                raise ValueError(f"request_id {request_id!r} already bound to another workflow")
            return _run_view(existing)
        saved = _create_run_record(
            store,
            wf,
            occurrence_id=occurrence_id,
            trigger_kind="manual",
            slot_key=None,
            scheduled_for=None,
            now=now,
            request_id=f"run-now:{request_id}",
            device_capabilities=device_caps,
            offline_peers=offline_peers,
        )
    # Schedule fields (last_scheduled_slot_utc, scheduled_occurrences_emitted) are NOT modified!
    return _run_view(saved)


def _handle_job_trigger_event(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    """Trigger an event-driven workflow; replaying the same event_id yields ONE logical run."""
    _ensure_local_schema(store)
    _check_recovery_not_held(store, capability="jobs")
    project_id = _project_id(args)
    workflow_id = _require_nonempty_str(args.get("workflow_id"), "workflow_id")
    event_id = _require_nonempty_str(args.get("event_id"), "event_id")
    event_type = _require_nonempty_str(args.get("event_type"), "event_type")
    event_payload = _require_dict(args.get("event_payload", {}), "event_payload")
    _check_json_safe(event_payload, "event_payload")
    _check_no_forbidden_keys(event_payload, "event_payload")
    now = _now_iso(args.get("now"))
    device_caps = args.get("device_capabilities")
    offline_peers = set(args.get("offline_peers") or [])

    with store.transaction():
        rec = store.get(project_id, KIND_WORKFLOW, workflow_id)
        if rec is None:
            raise ValueError(f"workflow {workflow_id!r} not found")
        wf = rec["data"]
        if wf["status"] != "active":
            raise ValueError(f"workflow {workflow_id!r} is not active (status: {wf['status']!r})")
        stale_reason = _workflow_approval_stale_reason(store, wf)
        if stale_reason is not None:
            raise ValueError(f"workflow {workflow_id!r} held: {stale_reason}")
        if wf["trigger"]["kind"] != "event" or wf["trigger"]["event_type"] != event_type:
            raise ValueError(f"workflow {workflow_id!r} does not trigger on event_type {event_type!r}")
        suffix = f":{store.device_id}" if wf["scope"] == "per_device" else ""
        occurrence_id = f"event:{workflow_id}:{event_id}{suffix}"
        existing = store.get(project_id, KIND_RUN, occurrence_id)
        if existing is not None:
            return {"run": _run_view(existing), "deduplicated": True}
        saved = _create_run_record(
            store,
            wf,
            occurrence_id=occurrence_id,
            trigger_kind="event",
            slot_key=event_id,
            scheduled_for=now,
            now=now,
            request_id=_derived_request_id("job-event", {"wf": workflow_id, "event_id": event_id, "s": suffix}),
            event_id=event_id,
            device_capabilities=device_caps,
            offline_peers=offline_peers,
        )
    return {"run": _run_view(saved), "deduplicated": False}


def _handle_job_evaluate_condition(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    """Evaluate a condition trigger with edge/cooldown rearming so persistent conditions don't loop."""
    _ensure_local_schema(store)
    _check_recovery_not_held(store, capability="jobs")
    project_id = _project_id(args)
    workflow_id = _require_nonempty_str(args.get("workflow_id"), "workflow_id")
    condition_met = _require_bool(args.get("condition_met"), "condition_met")
    now = _now_iso(args.get("now"))
    now_dt = _parse_iso(now)
    device_caps = args.get("device_capabilities")
    offline_peers = set(args.get("offline_peers") or [])

    with store.transaction():
        rec = store.get(project_id, KIND_WORKFLOW, workflow_id)
        if rec is None:
            raise ValueError(f"workflow {workflow_id!r} not found")
        wf = rec["data"]
        if wf["status"] != "active":
            raise ValueError(f"workflow {workflow_id!r} is not active")
        stale_reason = _workflow_approval_stale_reason(store, wf)
        if stale_reason is not None:
            raise ValueError(f"workflow {workflow_id!r} held: {stale_reason}")
        if wf["trigger"]["kind"] != "condition":
            raise ValueError(f"workflow {workflow_id!r} does not use a condition trigger")

        state_id = f"{workflow_id}:{store.device_id}" if wf["scope"] == "per_device" else workflow_id
        st_rec = store.get(project_id, KIND_CONDITION_STATE, state_id)
        st = dict(st_rec["data"]) if st_rec else {
            "active": False,
            "epoch": 0,
            "last_fired_at": None,
        }

        rearm = wf["trigger"]["rearm_policy"]
        cooldown = int(wf["trigger"].get("cooldown_seconds", 0))
        should_fire = False
        if not condition_met:
            st["active"] = False
        else:
            if not st["active"]:
                should_fire = True
            elif rearm == "cooldown" and st["last_fired_at"] is not None:
                elapsed = (now_dt - _parse_iso(st["last_fired_at"])).total_seconds()
                if elapsed >= cooldown:
                    should_fire = True

        run_view = None
        if should_fire:
            st["active"] = True
            st["epoch"] = int(st["epoch"]) + 1
            st["last_fired_at"] = now
            suffix = f":{store.device_id}" if wf["scope"] == "per_device" else ""
            occurrence_id = f"cond:{workflow_id}:{st['epoch']}{suffix}"
            run_rec = _create_run_record(
                store,
                wf,
                occurrence_id=occurrence_id,
                trigger_kind="condition",
                slot_key=f"epoch:{st['epoch']}",
                scheduled_for=now,
                now=now,
                request_id=_derived_request_id("job-cond-run", {"occ": occurrence_id}),
                device_capabilities=device_caps,
                offline_peers=offline_peers,
            )
            run_view = _run_view(run_rec)

        store.put(
            project_id,
            KIND_CONDITION_STATE,
            state_id,
            st,
            expected=st_rec["revision"] if st_rec else None,
            request_id=_derived_request_id("job-cond-st", {"id": state_id, "st": st, "at": now}),
        )
    return {"fired": should_fire, "condition_state": st, "run": run_view}


def _handle_job_schedule_tick(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    """Evaluate local due schedules without requiring a peer, LLM, or central scheduler."""
    _ensure_local_schema(store)
    _check_recovery_not_held(store, capability="jobs")
    project_id = args.get("project_id")
    if project_id is not None:
        project_id = _require_nonempty_str(project_id, "project_id")
    workflow_filter = _optional_str(args.get("workflow_id"), "workflow_id")
    now = _now_iso(args.get("now"))
    now_dt = _parse_iso(now)
    device_caps = args.get("device_capabilities")
    offline_peers = set(args.get("offline_peers") or [])

    created_runs: list[dict[str, Any]] = []
    skipped_or_expired: list[dict[str, Any]] = []
    paused_confirmed: list[str] = []
    deferred_to_assigned_peer: list[dict[str, Any]] = []
    withheld_by_policy: list[str] = []
    held_stale_approval: list[dict[str, Any]] = []

    with store.transaction():
        wf_recs = store.list(project_id=project_id, kind=KIND_WORKFLOW)
        for rec in wf_recs:
            wf = dict(rec["data"])
            wf_id = wf["workflow_id"]
            if workflow_filter and wf_id != workflow_filter:
                continue

            if not _check_export_permitted(store, wf["project_id"], KIND_WORKFLOW, wf_id, data=wf):
                withheld_by_policy.append(wf_id)
                continue

            # Apply delayed pause controls BEFORE processing queued occurrences (AR-A20).
            if wf["status"] == "paused":
                ack_id = f"{wf_id}:{store.device_id}"
                existing_ack = store.get(wf["project_id"], KIND_PAUSE_ACK, ack_id)
                if existing_ack is None or existing_ack["data"].get("pause_revision") != rec["revision"]:
                    store.put(
                        wf["project_id"],
                        KIND_PAUSE_ACK,
                        ack_id,
                        {
                            "workflow_id": wf_id,
                            "device_id": store.device_id,
                            "pause_revision": rec["revision"],
                            "confirmed_at": now,
                        },
                        expected=existing_ack["revision"] if existing_ack else None,
                        request_id=_derived_request_id("job-pause-ack", {"wf": wf_id, "dev": store.device_id, "rev": rec["revision"]}),
                    )
                ctrl = _local_job_control_get(store, wf_id)
                store.db.execute(
                    """
                    INSERT INTO maven_job_local_controls
                    (workflow_id, project_id, paused_confirmed_rev, last_scheduled_slot_utc,
                     scheduled_occurrences_emitted, last_tick_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(workflow_id) DO UPDATE SET project_id=excluded.project_id,
                        paused_confirmed_rev=excluded.paused_confirmed_rev,last_scheduled_slot_utc=excluded.last_scheduled_slot_utc,
                        scheduled_occurrences_emitted=excluded.scheduled_occurrences_emitted,
                        last_tick_at=excluded.last_tick_at,updated_at=excluded.updated_at
                    """,
                    (
                        wf_id,
                        wf["project_id"],
                        rec["revision"],
                        ctrl.get("last_scheduled_slot_utc"),
                        int(ctrl.get("scheduled_occurrences_emitted") or 0),
                        now,
                        now,
                    ),
                )
                paused_confirmed.append(wf_id)
                continue

            if wf["status"] != "active" or wf["trigger"]["kind"] != "schedule":
                continue

            stale_reason = _workflow_approval_stale_reason(store, wf)
            if stale_reason is not None:
                held_stale_approval.append({"workflow_id": wf_id, "reason": stale_reason})
                continue

            # Prevent two peers from independently issuing the same MAVEN-wide scheduled slot after partition:
            # only the explicitly designated slot owner may emit KIND_RUN for a MAVEN-wide schedule.
            if wf["scope"] == "shared":
                slot_owner = _workflow_slot_owner(wf)
                if slot_owner is None:
                    withheld_by_policy.append(wf_id)
                    continue
                if slot_owner != store.device_id:
                    deferred_to_assigned_peer.append({
                        "workflow_id": wf_id,
                        "assigned_peer": slot_owner,
                        "reason": "non_owning_peer_defers_shared_slot",
                    })
                    continue

            ctrl = _local_job_control_get(store, wf_id)
            last_slot_utc = _parse_iso(ctrl["last_scheduled_slot_utc"]) if ctrl.get("last_scheduled_slot_utc") else None
            due_slots = _generate_schedule_slots(
                wf["trigger"],
                after_utc=last_slot_utc,
                until_utc=now_dt,
                limit=50,
                already_emitted=int(ctrl.get("scheduled_occurrences_emitted") or 0),
            )
            if not due_slots:
                continue

            suffix = f":{store.device_id}" if wf["scope"] == "per_device" else ""
            policy = wf["missed_policy"]
            useful_window = wf["trigger"].get("useful_window_seconds")
            emitted_delta = 0

            if len(due_slots) > 1 and policy == "combine_catchup":
                latest = due_slots[-1]
                combined = [s["slot_key"] for s in due_slots]
                occ_id = f"sched:{wf_id}:{latest['slot_key']}{suffix}"
                run_rec = _create_run_record(
                    store,
                    wf,
                    occurrence_id=occ_id,
                    trigger_kind="schedule",
                    slot_key=latest["slot_key"],
                    scheduled_for=latest["utc"].isoformat().replace("+00:00", "Z"),
                    now=now,
                    request_id=_derived_request_id("sched-combine", {"occ": occ_id}),
                    combined_slots=combined,
                    device_capabilities=device_caps,
                    offline_peers=offline_peers,
                )
                created_runs.append(_run_view(run_rec))
                emitted_delta = len(due_slots)
            else:
                for slot in due_slots:
                    occ_id = f"sched:{wf_id}:{slot['slot_key']}{suffix}"
                    lag_seconds = (now_dt - slot["utc"]).total_seconds()
                    is_late = lag_seconds > 60
                    if policy == "expire_after_window" and useful_window is not None and lag_seconds > useful_window:
                        run_rec = _create_run_record(
                            store,
                            wf,
                            occurrence_id=occ_id,
                            trigger_kind="schedule",
                            slot_key=slot["slot_key"],
                            scheduled_for=slot["utc"].isoformat().replace("+00:00", "Z"),
                            now=now,
                            request_id=_derived_request_id("sched-expire", {"occ": occ_id}),
                            status="expired",
                            late=True,
                            expired_reason=f"exceeded useful_window_seconds ({useful_window}s)",
                            device_capabilities=device_caps,
                            offline_peers=offline_peers,
                        )
                        skipped_or_expired.append(_run_view(run_rec))
                    elif policy == "skip" and is_late and len(due_slots) > 1 and slot is not due_slots[-1]:
                        run_rec = _create_run_record(
                            store,
                            wf,
                            occurrence_id=occ_id,
                            trigger_kind="schedule",
                            slot_key=slot["slot_key"],
                            scheduled_for=slot["utc"].isoformat().replace("+00:00", "Z"),
                            now=now,
                            request_id=_derived_request_id("sched-skip", {"occ": occ_id}),
                            status="skipped",
                            late=True,
                            expired_reason="missed_slot_skipped_by_policy",
                            device_capabilities=device_caps,
                            offline_peers=offline_peers,
                        )
                        skipped_or_expired.append(_run_view(run_rec))
                    else:
                        orig_period = slot["slot_key"] if (policy == "run_late_original_period" and is_late) else None
                        run_rec = _create_run_record(
                            store,
                            wf,
                            occurrence_id=occ_id,
                            trigger_kind="schedule",
                            slot_key=slot["slot_key"],
                            scheduled_for=slot["utc"].isoformat().replace("+00:00", "Z"),
                            now=now,
                            request_id=_derived_request_id("sched-run", {"occ": occ_id}),
                            late=is_late,
                            original_period=orig_period,
                            device_capabilities=device_caps,
                            offline_peers=offline_peers,
                        )
                        created_runs.append(_run_view(run_rec))
                    emitted_delta += 1

            # Update strictly local schedule watermark so concurrent ticks never conflict on KIND_WORKFLOW.
            new_last_slot = due_slots[-1]["utc"].isoformat().replace("+00:00", "Z")
            new_emitted = int(ctrl.get("scheduled_occurrences_emitted") or 0) + emitted_delta
            store.db.execute(
                """
                INSERT INTO maven_job_local_controls
                (workflow_id, project_id, paused_confirmed_rev, last_scheduled_slot_utc,
                 scheduled_occurrences_emitted, last_tick_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(workflow_id) DO UPDATE SET project_id=excluded.project_id,
                    paused_confirmed_rev=excluded.paused_confirmed_rev,last_scheduled_slot_utc=excluded.last_scheduled_slot_utc,
                    scheduled_occurrences_emitted=excluded.scheduled_occurrences_emitted,
                    last_tick_at=excluded.last_tick_at,updated_at=excluded.updated_at
                """,
                (
                    wf_id,
                    wf["project_id"],
                    ctrl.get("paused_confirmed_rev"),
                    new_last_slot,
                    new_emitted,
                    now,
                    now,
                ),
            )
    return {
        "created_runs": created_runs,
        "skipped_or_expired": skipped_or_expired,
        "paused_confirmed": paused_confirmed,
        "deferred_to_assigned_peer": deferred_to_assigned_peer,
        "withheld_by_policy": withheld_by_policy,
        "held_stale_approval": held_stale_approval,
    }


def _recompute_run_status(run_data: dict[str, Any]) -> None:
    if run_data["status"] in ("expired", "skipped"):
        return
    steps = list(run_data["steps"].values())
    statuses = {s["status"] for s in steps}
    uncertain_ops = [s["operation_id"] for s in steps if s["status"] == "uncertain" or s.get("uncertain")]
    run_data["uncertain_effects"] = sorted(set(uncertain_ops))

    if run_data.get("cancellation_requested"):
        if "running" in statuses or "uncertain" in statuses:
            run_data["status"] = "cancellation_requested"
        else:
            run_data["status"] = "cancelled"
        return

    if statuses == {"verified"}:
        run_data["status"] = "completed"
    elif "running" in statuses:
        run_data["status"] = "running"
    elif "uncertain" in statuses:
        run_data["status"] = "uncertain"
    elif "suspended" in statuses:
        run_data["status"] = "suspended"
    elif "verified" in statuses and (statuses & {"failed", "blocked", "partial", "pending"}):
        run_data["status"] = "partial"
    elif "partial" in statuses:
        run_data["status"] = "partial"
    elif "blocked" in statuses and not (statuses - {"blocked", "pending"}):
        run_data["status"] = "blocked"
    elif "failed" in statuses:
        run_data["status"] = "failed"
    else:
        run_data["status"] = "scheduled"


def _run_view(rec: dict[str, Any]) -> dict[str, Any]:
    d = dict(rec["data"])
    d["revision"] = rec["revision"]
    return d


def _handle_job_run_get(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    project_id = _project_id(args)
    occurrence_id = _require_nonempty_str(args.get("occurrence_id"), "occurrence_id")
    rec = store.get(project_id, KIND_RUN, occurrence_id)
    if rec is None:
        raise ValueError(f"run {occurrence_id!r} not found")
    return _run_view(rec)


def _handle_job_run_list(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    project_id = args.get("project_id")
    if project_id is not None:
        project_id = _require_nonempty_str(project_id, "project_id")
    wf_filter = _optional_str(args.get("workflow_id"), "workflow_id")
    dev_filter = _optional_str(args.get("device_id"), "device_id")
    status_filter = _optional_str(args.get("status"), "status")
    recs = store.list(project_id=project_id, kind=KIND_RUN)
    out = []
    for r in recs:
        d = r["data"]
        if wf_filter and d.get("workflow_id") != wf_filter:
            continue
        if dev_filter and d.get("device_id") != dev_filter and not any(
            s.get("assigned_peer") == dev_filter for s in (d.get("steps") or {}).values()
        ):
            continue
        if status_filter and d.get("status") != status_filter:
            continue
        out.append(_run_view(r))
    return {"runs": out}


def _handle_job_run_step_start(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    """Start one eligible step of a run, enforcing DAG deps, stale-definition checks, policy, blockers, and effect binding."""
    _ensure_local_schema(store)
    _check_recovery_not_held(store, capability="jobs")
    project_id = _project_id(args)
    occurrence_id = _require_nonempty_str(args.get("occurrence_id"), "occurrence_id")
    step_id = _require_nonempty_str(args.get("step_id"), "step_id")
    blocker_cause = _optional_str(args.get("blocker_cause"), "blocker_cause")
    ai_quota_exhausted = _require_bool(args.get("ai_quota_exhausted", False), "ai_quota_exhausted")
    now = _now_iso(args.get("now"))
    req_id = _optional_str(args.get("request_id"), "request_id")

    with store.transaction():
        run_rec = store.get(project_id, KIND_RUN, occurrence_id)
        if run_rec is None:
            raise ValueError(f"run {occurrence_id!r} not found")
        run_data = dict(run_rec["data"])
        if run_data["status"] in ("cancelled", "cancellation_requested", "expired", "skipped"):
            raise ValueError(f"cannot start step on run in status {run_data['status']!r}")

        wf_rec = store.get(project_id, KIND_WORKFLOW, run_data["workflow_id"])
        if wf_rec is None:
            raise ValueError(f"workflow {run_data['workflow_id']!r} not found")
        wf = wf_rec["data"]

        # Export policy checks
        if not _check_export_permitted(store, project_id, KIND_WORKFLOW, wf["workflow_id"], data=wf):
            raise ValueError(f"workflow {wf['workflow_id']!r} withheld by export policy")
        if not _check_export_permitted(store, project_id, KIND_RUN, occurrence_id, data=run_data):
            raise ValueError(f"run {occurrence_id!r} withheld by export policy")

        # Forbid stale workflow definition / schedule drift / stale generation approval on step_start
        if wf["status"] != "active":
            raise ValueError(f"workflow {wf['workflow_id']!r} is not active (status: {wf['status']!r})")
        stale_app = _workflow_approval_stale_reason(store, wf)
        if stale_app is not None:
            raise ValueError(f"workflow {wf['workflow_id']!r} held: {stale_app}")
        if (
            run_data.get("definition_digest") != wf["definition_digest"]
            or int(run_data.get("workflow_revision", 0)) != int(wf["workflow_revision"])
        ):
            raise ValueError(
                f"stale workflow definition: run {occurrence_id!r} targets rev {run_data.get('workflow_revision')} "
                f"({run_data.get('definition_digest', '')[:12]}), current is rev {wf['workflow_revision']} "
                f"({wf['definition_digest'][:12]})"
            )

        step_def = next((s for s in wf["steps"] if s["step_id"] == step_id), None)
        if step_def is None:
            raise ValueError(f"step {step_id!r} not found in workflow {wf['workflow_id']!r}")

        steps_map = {k: dict(v) for k, v in run_data["steps"].items()}
        st = steps_map[step_id]
        if st["status"] in ("verified", "uncertain", "suspended"):
            raise ValueError(f"step {step_id!r} cannot be started from status {st['status']!r}")
        if not st.get("assigned_peer"):
            raise ValueError(f"step {step_id!r} has no assigned execution peer (no local fallback)")
        if st["assigned_peer"] != store.device_id:
            raise ValueError(
                f"step {step_id!r} is assigned to peer {st['assigned_peer']!r}, not {store.device_id!r}"
            )

        # Check DAG dependencies (AR-03, AR-10)
        stale_or_missing: list[str] = []
        for dep_id in step_def["depends_on"]:
            dep_st = steps_map[dep_id]
            if dep_st["status"] == "verified":
                continue
            if step_def["allow_partial_inputs"] and dep_st["status"] in ("partial", "failed", "blocked"):
                stale_or_missing.append(f"{dep_id}:{dep_st['status']}")
                continue
            raise ValueError(
                f"step {step_id!r} waiting on prerequisite step {dep_id!r} (status: {dep_st['status']!r})"
            )

        # Check temporary blockers (AI quota exhaustion, sign-in expiry, revoked grant) without failing independent steps
        effective_blocker = blocker_cause
        if step_def["requires_ai"] and ai_quota_exhausted:
            effective_blocker = effective_blocker or "ai_quota_exhausted"
        if wf.get("grant_id") and (step_def["requires_approval"] or step_def["external"]):
            g_rec = store.get(project_id, KIND_GRANT, wf["grant_id"])
            if g_rec is None or g_rec["data"].get("revoked"):
                effective_blocker = effective_blocker or f"grant_revoked:{wf['grant_id']}"

        if effective_blocker:
            st["status"] = "blocked"
            st["blocker_cause"] = effective_blocker
            st["stale_or_missing_inputs"] = stale_or_missing
            steps_map[step_id] = st
            run_data["steps"] = steps_map
            _recompute_run_status(run_data)
            run_data["updated_at"] = now
            saved_run = store.put(
                project_id,
                KIND_RUN,
                occurrence_id,
                run_data,
                expected=run_rec["revision"],
                request_id=_derived_request_id("step-block", {"occ": occurrence_id, "step": step_id, "b": effective_blocker}, req_id),
            )
            return {"run": _run_view(saved_run), "step": st, "blocked": True, "effect": None}

        # Ensure a typed effect exists for this (occurrence_id, step_id)
        op_id = st["operation_id"]
        eff_rec = store.get(project_id, KIND_EFFECT, op_id)
        if eff_rec is None:
            current_gen, _ = _get_generation_record(store)
            _handle_effect_propose(store, {
                "project_id": project_id,
                "operation_id": op_id,
                "action_type": step_def["action_type"],
                "target": step_def["target"],
                "payload": step_def["payload"],
                "limits": step_def["limits"],
                "idempotency": step_def["idempotency"],
                "destination_dedup": step_def.get("destination_dedup"),
                "occurrence_id": f"{occurrence_id}:{step_id}",
                "workflow_id": wf["workflow_id"],
                "workflow_revision": run_data["workflow_revision"],
                "step_id": step_id,
                "assigned_peer": st["assigned_peer"],
                "recovery_generation": current_gen,
                "grant_id": wf.get("grant_id"),
                "requires_approval": step_def["requires_approval"],
                "now": now,
                "request_id": f"{occurrence_id}:{step_id}:propose",
            })
            eff_rec = store.get(project_id, KIND_EFFECT, op_id)

        # If effect is already approved/ready (or does not require approval), submit it now!
        eff_data = eff_rec["data"]
        if eff_data["requires_approval"] and eff_data.get("approval") is None:
            st["status"] = "blocked"
            st["blocker_cause"] = "approval_required"
            steps_map[step_id] = st
            run_data["steps"] = steps_map
            _recompute_run_status(run_data)
            run_data["updated_at"] = now
            saved_run = store.put(
                project_id,
                KIND_RUN,
                occurrence_id,
                run_data,
                expected=run_rec["revision"],
                request_id=_derived_request_id("step-need-approval", {"occ": occurrence_id, "step": step_id}, req_id),
            )
            return {
                "run": _run_view(saved_run),
                "step": st,
                "blocked": True,
                "effect": _effect_view(store, eff_rec),
            }

        submit_res = _handle_effect_submit(store, {
            "project_id": project_id,
            "operation_id": op_id,
            "workflow_revision": run_data["workflow_revision"],
            "now": now,
            "request_id": _derived_request_id("step-submit", {"occ": occurrence_id, "step": step_id, "att": st["attempts"] + 1}, req_id),
        })
        st["status"] = "running"
        st["blocker_cause"] = None
        st["attempts"] = int(st["attempts"]) + 1
        st["stale_or_missing_inputs"] = stale_or_missing
        st["assigned_peer"] = st.get("assigned_peer") or store.device_id
        steps_map[step_id] = st
        run_data["steps"] = steps_map
        if stale_or_missing:
            run_data["omitted_or_stale_data"] = sorted(set(run_data.get("omitted_or_stale_data", []) + stale_or_missing))
        _recompute_run_status(run_data)
        run_data["updated_at"] = now
        saved_run = store.put(
            project_id,
            KIND_RUN,
            occurrence_id,
            run_data,
            expected=run_rec["revision"],
            request_id=_derived_request_id("step-start", {"occ": occurrence_id, "step": step_id, "att": st["attempts"]}, req_id),
        )
    return {
        "run": _run_view(saved_run),
        "step": st,
        "blocked": False,
        "effect": submit_res["effect"],
    }


def _handle_job_run_step_complete(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    _ensure_local_schema(store)
    project_id = _project_id(args)
    occurrence_id = _require_nonempty_str(args.get("occurrence_id"), "occurrence_id")
    step_id = _require_nonempty_str(args.get("step_id"), "step_id")
    outcome = _require_nonempty_str(args.get("outcome"), "outcome")
    if outcome not in ("verified", "partial", "failed_transient", "failed_definitive", "uncertain", "blocked"):
        raise ValueError("invalid step outcome")
    reason = _optional_str(args.get("reason"), "reason", max_len=500)
    output_ref = _optional_str(args.get("output_ref"), "output_ref", max_len=500)
    receipt = args.get("receipt")
    checkpoint = args.get("checkpoint")
    now = _now_iso(args.get("now"))
    now_dt = _parse_iso(now)
    req_id = _optional_str(args.get("request_id"), "request_id")

    with store.transaction():
        run_rec = store.get(project_id, KIND_RUN, occurrence_id)
        if run_rec is None:
            raise ValueError(f"run {occurrence_id!r} not found")
        run_data = dict(run_rec["data"])
        wf_rec = store.get(project_id, KIND_WORKFLOW, run_data["workflow_id"])
        wf = wf_rec["data"] if wf_rec else {}
        steps_map = {k: dict(v) for k, v in run_data["steps"].items()}
        if step_id not in steps_map:
            raise ValueError(f"step {step_id!r} not found in run {occurrence_id!r}")
        st = steps_map[step_id]
        if st["assigned_peer"] != store.device_id or st["status"] != "running":
            raise ValueError("Only the executing peer can complete a running step.")
        op_id = st["operation_id"]

        eff_rec = store.get(project_id, KIND_EFFECT, op_id)
        if eff_rec is not None and eff_rec["data"]["status"] == "submitted":
            eff_outcome = "failed_definitive" if outcome in ("failed_transient", "failed_definitive", "blocked") else outcome
            _handle_effect_record_outcome(store, {
                "project_id": project_id,
                "operation_id": op_id,
                "outcome": eff_outcome,
                "receipt": receipt,
                "checkpoint": checkpoint,
                "reason": reason,
                "completed_items": args.get("completed_items"),
                "failed_items": args.get("failed_items"),
                "uncertain_items": args.get("uncertain_items"),
                "now": now,
            })

        retry_policy = wf.get("retry_policy") or {"max_attempts": 3, "backoff_seconds": 60}
        max_attempts = int(retry_policy["max_attempts"])
        backoff_s = int(retry_policy["backoff_seconds"])

        if outcome == "verified":
            st["status"] = "verified"
            st["blocker_cause"] = None
            st["output_ref"] = output_ref
            st["uncertain"] = False
            st["next_retry_at"] = None
        elif outcome == "partial":
            st["status"] = "partial"
            st["blocker_cause"] = reason or "partial_step_outcome"
            st["output_ref"] = output_ref
            if args.get("uncertain_items"):
                st["uncertain"] = True
        elif outcome == "uncertain":
            st["status"] = "uncertain"
            st["blocker_cause"] = reason or "uncertain_effect_outcome"
            st["uncertain"] = True
            st["next_retry_at"] = None
        elif outcome == "blocked":
            st["status"] = "blocked"
            st["blocker_cause"] = reason or "temporary_blocker"
        elif outcome == "failed_transient":
            if st["idempotency"] != "repeatable_read":
                # AR-12: retry limits never override AR-07
                st["status"] = "uncertain"
                st["blocker_cause"] = reason or "transient_error_on_non_repeatable_step"
                st["uncertain"] = True
                st["next_retry_at"] = None
            elif int(st["attempts"]) >= max_attempts:
                st["status"] = "suspended"
                st["blocker_cause"] = reason or "retry_limit_exceeded"
                st["next_retry_at"] = None
            else:
                st["status"] = "failed"
                st["blocker_cause"] = reason or "transient_failure"
                delay = backoff_s * (2 ** max(0, int(st["attempts"]) - 1))
                st["next_retry_at"] = (now_dt + timedelta(seconds=delay)).isoformat().replace("+00:00", "Z")
        else:
            st["status"] = "failed"
            st["blocker_cause"] = reason or "definitive_failure"
            st["next_retry_at"] = None

        steps_map[step_id] = st
        run_data["steps"] = steps_map
        _recompute_run_status(run_data)
        run_data["updated_at"] = now
        saved_run = store.put(
            project_id,
            KIND_RUN,
            occurrence_id,
            run_data,
            expected=run_rec["revision"],
            request_id=_derived_request_id("step-complete", {"occ": occurrence_id, "step": step_id, "o": outcome, "att": st["attempts"]}, req_id),
        )
    return _run_view(saved_run)


def _handle_job_run_retry(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    """Prepare eligible unfinished steps for retry on the same occurrence_id; skip verified, block uncertain."""
    _ensure_local_schema(store)
    _check_recovery_not_held(store, capability="jobs")
    project_id = _project_id(args)
    occurrence_id = _require_nonempty_str(args.get("occurrence_id"), "occurrence_id")
    now = _now_iso(args.get("now"))
    req_id = _optional_str(args.get("request_id"), "request_id")

    with store.transaction():
        run_rec = store.get(project_id, KIND_RUN, occurrence_id)
        if run_rec is None:
            raise ValueError(f"run {occurrence_id!r} not found")
        run_data = dict(run_rec["data"])
        wf_rec = store.get(project_id, KIND_WORKFLOW, run_data["workflow_id"])
        if wf_rec is None:
            raise ValueError(f"workflow {run_data['workflow_id']!r} not found")
        wf = wf_rec["data"]
        if wf["status"] in ("needs_reapproval", "disabled"):
            raise ValueError(f"cannot retry run while workflow is in status {wf['status']!r}")
        stale_app = _workflow_approval_stale_reason(store, wf)
        if stale_app is not None:
            raise ValueError(f"cannot retry run for workflow {wf['workflow_id']!r}: {stale_app}")

        skipped_verified: list[str] = []
        held_uncertain: list[str] = []
        requeued: list[str] = []
        steps_map = {k: dict(v) for k, v in run_data["steps"].items()}
        for sid, st in steps_map.items():
            if st["status"] == "verified":
                skipped_verified.append(sid)
            elif st["status"] == "uncertain" or st.get("uncertain"):
                held_uncertain.append(sid)
            elif st["status"] in ("failed", "blocked", "suspended"):
                st["status"] = "pending"
                st["blocker_cause"] = None
                st["next_retry_at"] = None
                requeued.append(sid)

        if not requeued and held_uncertain:
            raise ValueError(
                f"cannot retry uncertain steps {held_uncertain}; verify destination first"
            )
        run_data["steps"] = steps_map
        _recompute_run_status(run_data)
        run_data["updated_at"] = now
        saved = store.put(
            project_id,
            KIND_RUN,
            occurrence_id,
            run_data,
            expected=run_rec["revision"],
            request_id=_derived_request_id("run-retry", {"occ": occurrence_id, "at": now, "rq": requeued}, req_id),
        )
    return {
        "run": _run_view(saved),
        "requeued_steps": requeued,
        "skipped_verified_steps": skipped_verified,
        "held_uncertain_steps": held_uncertain,
    }


def _handle_job_run_cancel(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    """Cancel a run at a safe boundary without claiming prior or uncertain effects were undone."""
    _ensure_local_schema(store)
    project_id = _project_id(args)
    occurrence_id = _require_nonempty_str(args.get("occurrence_id"), "occurrence_id")
    reason = _require_nonempty_str(args.get("reason", "owner_cancelled"), "reason")
    now = _now_iso(args.get("now"))
    req_id = _optional_str(args.get("request_id"), "request_id")

    with store.transaction():
        run_rec = store.get(project_id, KIND_RUN, occurrence_id)
        if run_rec is None:
            raise ValueError(f"run {occurrence_id!r} not found")
        run_data = dict(run_rec["data"])
        steps_map = {k: dict(v) for k, v in run_data["steps"].items()}
        prior_verified = []
        unknown_outcomes = []
        stopped = []
        for sid, st in steps_map.items():
            if st["status"] == "verified":
                prior_verified.append(sid)
            elif st["status"] in ("running", "uncertain"):
                unknown_outcomes.append(sid)
                eff_rec = store.get(project_id, KIND_EFFECT, st["operation_id"])
                if eff_rec is not None and eff_rec["data"]["status"] in ("submitted", "uncertain"):
                    _handle_effect_cancel(store, {
                        "project_id": project_id,
                        "operation_id": st["operation_id"],
                        "reason": reason,
                        "now": now,
                    })
            else:
                st["status"] = "cancelled"
                stopped.append(sid)

        run_data["steps"] = steps_map
        run_data["cancellation_requested"] = True
        run_data["cancellation_reason"] = reason
        _recompute_run_status(run_data)
        run_data["updated_at"] = now
        saved = store.put(
            project_id,
            KIND_RUN,
            occurrence_id,
            run_data,
            expected=run_rec["revision"],
            request_id=_derived_request_id("run-cancel", {"occ": occurrence_id, "reason": reason}, req_id),
        )
    return {
        "run": _run_view(saved),
        "stopped_steps": stopped,
        "prior_verified_steps": prior_verified,
        "unknown_outcome_steps": unknown_outcomes,
        "note": "Cancellation stops unstarted steps only; prior verified or uncertain effects are NOT undone.",
    }


def _handle_job_exceptions(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    """Notify by exception: keep successes quiet and group failures/blockers by cause (AR-15)."""
    project_id = args.get("project_id")
    if project_id is not None:
        project_id = _require_nonempty_str(project_id, "project_id")
    recs = store.list(project_id=project_id, kind=KIND_RUN)
    groups: dict[str, dict[str, Any]] = {}
    for r in recs:
        d = r["data"]
        if d["status"] in ("completed", "scheduled", "skipped"):
            continue
        for sid, st in (d.get("steps") or {}).items():
            if st["status"] in ("blocked", "failed", "suspended", "uncertain"):
                cause = st.get("blocker_cause") or st["status"]
                g = groups.setdefault(cause, {
                    "cause": cause,
                    "affected_workflows": set(),
                    "affected_runs": [],
                    "waiting_steps": [],
                    "completed_steps_preserved": [],
                    "next_automatic_attempt": None,
                    "owner_action": _recommended_action_for_cause(cause),
                })
                g["affected_workflows"].add(d["workflow_id"])
                if d["occurrence_id"] not in g["affected_runs"]:
                    g["affected_runs"].append(d["occurrence_id"])
                g["waiting_steps"].append({"occurrence_id": d["occurrence_id"], "step_id": sid, "status": st["status"]})
                for osid, ost in (d.get("steps") or {}).items():
                    if ost["status"] == "verified":
                        ref = f"{d['occurrence_id']}:{osid}"
                        if ref not in g["completed_steps_preserved"]:
                            g["completed_steps_preserved"].append(ref)
                if st.get("next_retry_at"):
                    if g["next_automatic_attempt"] is None or st["next_retry_at"] < g["next_automatic_attempt"]:
                        g["next_automatic_attempt"] = st["next_retry_at"]
    out = []
    for cause in sorted(groups):
        item = dict(groups[cause])
        item["affected_workflows"] = sorted(item["affected_workflows"])
        out.append(item)
    return {"exceptions": out}


def _recommended_action_for_cause(cause: str) -> str:
    if cause.startswith("signin_expired"):
        return "Re-authenticate the affected provider locally on the eligible machine, then resume if still useful."
    if cause == "ai_quota_exhausted":
        return "Wait for quota reset or approve an alternative eligible subscription; deterministic steps remain available."
    if cause.startswith("peer_offline"):
        return "Wait for the peer to reconnect or perform a verified handoff if safe."
    if cause.startswith("grant_revoked") or cause == "approval_required":
        return "Review preview and issue a fresh owner approval or grant."
    if cause == "external_requires_explicit_guard":
        return "Dispatch this external action via effects.guard(store, project_id, operation_id, invoke) with a bound adapter."
    if cause.startswith("unsupported_in_local_tick"):
        return "Use an approved local action or an explicit guarded adapter; arbitrary commands are refused."
    if "uncertain" in cause:
        return "Verify the exact destination state before resolving the uncertain hold."
    return "Inspect the failure cause and retry once the underlying blocker is resolved."


# ---------------------------------------------------------------------------
# Guarded destination dispatch & deterministic local scheduler tick
# ---------------------------------------------------------------------------

def guard(
    store: Any,
    project_id: str,
    operation_id: str,
    invoke: Any,
    *,
    workflow_revision: int | None = None,
    checkpoint: Any = None,
    request_id: str | None = None,
    now: str | None = None,
) -> dict[str, Any]:
    """Commit ``effect.submit``, invoke bound destination callable outside any transaction, and record outcome.

    - Enforces ``recovery.held(store)``, ``store.permitted(..., destination="export")``,
      assigned peer, recovery generation, approval/preview binding, grant budget, and
      uncertain holds via ``effect.submit`` BEFORE invoking ``invoke``.
    - Calls ``invoke(effect_record_data)`` strictly outside any SQLite transaction.
    - Requires a verified dict return with ``outcome`` and non-empty ``receipt`` proof for
      ``outcome == "verified"``; exceptions, malformed returns, or missing receipt proof
      are recorded as durable ``uncertain`` holds via ``effect.record_outcome``.
    """
    _ensure_local_schema(store)
    project_id = _require_nonempty_str(project_id, "project_id")
    operation_id = _require_nonempty_str(operation_id, "operation_id")
    if not callable(invoke):
        raise ValueError("effects.guard requires a bound Python callable for invoke")
    if store.db.in_transaction:
        raise ValueError("effects.guard must not be called inside an open SQLite transaction")
    pre_rec = store.get(project_id, KIND_EFFECT, operation_id)
    if pre_rec is None:
        _check_recovery_not_held(store, capability="network")
        raise ValueError(f"effect {operation_id!r} not found")
    pre_meta = _validate_action_type(pre_rec["data"]["action_type"])
    _check_recovery_not_held(store, capability="network" if pre_meta["external"] else "jobs")

    submit_args: dict[str, Any] = {
        "project_id": project_id,
        "operation_id": operation_id,
    }
    if workflow_revision is not None:
        submit_args["workflow_revision"] = workflow_revision
    if checkpoint is not None:
        submit_args["checkpoint"] = checkpoint
    if request_id is not None:
        submit_args["request_id"] = request_id
    if now is not None:
        submit_args["now"] = now

    # Commits inside store.transaction() and releases the transaction before invoke().
    submit_res = _handle_effect_submit(store, submit_args)
    attempt = submit_res["attempt"]
    attempt_id = attempt["attempt_id"]
    # Dispatch the exact submitted snapshot, not a replacement arriving after commit.
    effect_record_data = submit_res["effect"]
    for field in ("revision", "local_attempt", "local_surrender"):
        del effect_record_data[field]
    effect_record_data["attempt_id"] = attempt_id
    effect_record_data["attempt_number"] = attempt["attempt_number"]

    # Dispatch strictly outside any database transaction.
    outcome_args: dict[str, Any] = {
        "project_id": project_id,
        "operation_id": operation_id,
        "attempt_id": attempt_id,
    }
    if now is not None:
        outcome_args["now"] = now

    try:
        raw_result = invoke(effect_record_data)
    except Exception:
        outcome_args["outcome"] = "uncertain"
        outcome_args["reason"] = "destination_dispatch_exception"
        outcome_args["recovery_action"] = (
            "Destination invocation raised an exception after durable submission; "
            "verify exact target and destination state before resolving."
        )
        updated = _handle_effect_record_outcome(store, outcome_args)
        return _check_json_safe({
            "operation_id": operation_id,
            "project_id": project_id,
            "attempt_id": attempt_id,
            "outcome": "uncertain",
            "status": updated["status"],
            "receipt": None,
            "held": True,
            "effect": updated,
        }, "guard_result")

    valid_outcomes = ("verified", "partial", "failed_definitive", "uncertain")
    if not isinstance(raw_result, dict) or raw_result.get("outcome") not in valid_outcomes:
        outcome_args["outcome"] = "uncertain"
        outcome_args["reason"] = "invalid_destination_response"
        outcome_args["recovery_action"] = (
            "Destination callable returned an unverified/malformed result; verify exact destination state."
        )
        updated = _handle_effect_record_outcome(store, outcome_args)
        return _check_json_safe({
            "operation_id": operation_id,
            "project_id": project_id,
            "attempt_id": attempt_id,
            "outcome": "uncertain",
            "status": updated["status"],
            "receipt": None,
            "held": True,
            "effect": updated,
        }, "guard_result")

    reported_outcome = raw_result["outcome"]
    receipt = raw_result.get("receipt")
    if reported_outcome == "verified" and (receipt is None or receipt == {} or receipt == "" or receipt == []):
        outcome_args["outcome"] = "uncertain"
        outcome_args["reason"] = "missing_receipt_proof"
        outcome_args["recovery_action"] = (
            "Destination reported verified without receipt proof; hold uncertain and verify exact destination state."
        )
        updated = _handle_effect_record_outcome(store, outcome_args)
        return _check_json_safe({
            "operation_id": operation_id,
            "project_id": project_id,
            "attempt_id": attempt_id,
            "outcome": "uncertain",
            "status": updated["status"],
            "receipt": None,
            "held": True,
            "effect": updated,
        }, "guard_result")

    outcome_args["outcome"] = reported_outcome
    if receipt is not None:
        outcome_args["receipt"] = receipt
    for opt_field in ("checkpoint", "reason", "recovery_action", "completed_items", "failed_items", "uncertain_items"):
        if raw_result.get(opt_field) is not None:
            outcome_args[opt_field] = raw_result[opt_field]
    updated = _handle_effect_record_outcome(store, outcome_args)
    return _check_json_safe({
        "operation_id": operation_id,
        "project_id": project_id,
        "attempt_id": attempt_id,
        "outcome": reported_outcome,
        "status": updated["status"],
        "receipt": receipt,
        "held": updated["status"] == "uncertain",
        "effect": updated,
    }, "guard_result")


def _handle_effect_guard(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    invoke = args.get("invoke")
    if not callable(invoke):
        raise ValueError(
            "effect.guard requires a bound Python callable via effects.guard(store, project_id, operation_id, invoke)"
        )
    return guard(
        store,
        _project_id(args),
        _require_nonempty_str(args.get("operation_id"), "operation_id"),
        invoke,
        workflow_revision=args.get("workflow_revision"),
        checkpoint=args.get("checkpoint"),
        request_id=args.get("request_id"),
        now=args.get("now"),
    )


def _save_tick_task(store, project_id, action, target, payload, occurrence_id, op_id):
    """Use portfolio invariants without requiring a registered project for standalone jobs."""
    fields = {"title", "state", "priority", "due", "start", "follow_up", "notes"}
    task_id = _optional_str(payload.get("task_id"), "payload.task_id")
    if action == "task.create":
        fields.add("owner")
        title = portfolio.required(payload.get("title"), "task title")
        task_id = task_id or f"task-{_sha256_canonical({'op': op_id, 'title': title})[:16]}"
        old = {}
        data = {"source_occurrence_id": occurrence_id}
        expected = None
        request = _derived_request_id("tick-task-create", {"op": op_id, "task_id": task_id})
    else:
        task_id = task_id or target
        current = store.get(project_id, "task", task_id)
        if not current or current["data"].get("moved_to"):
            raise ValueError("Task missing or moved. Select its current project and revision.")
        expected = current["revision"]
        if payload.get("expected", expected) != expected:
            raise ValueError("Stale revision. Reload the task and review the update.")
        if not fields.intersection(payload):
            raise ValueError("Supply at least one editable task field.")
        old = current["data"]
        data = dict(old)
        request = _derived_request_id("tick-task-update", {"op": op_id, "task_id": task_id, "rev": expected})

    options = {"project_id", "task_id"}
    if action == "task.update":
        options.add("expected")
    if payload.keys() - fields - options:
        raise ValueError("Remove unsupported or owner-only fields from the task action.")
    data.update((k, v) for k, v in payload.items() if k in fields)
    if not isinstance(data.get("state", "open"), str):
        raise ValueError("Choose a valid task state.")
    portfolio._validate(store, project_id, "task", task_id, data, old, owner=False)
    # Only Store can recognize an exact request replay. Matching IDs, text or
    # source_occurrence_id alone cannot prove which step created a task.
    saved = store.put(project_id, "task", task_id, data, expected=expected, request_id=request)
    if store.get(project_id, "task", task_id) != saved:
        raise ValueError("Task changed since the original write. Review the current revision.")
    return saved


def _execute_local_tick_action(
    store: Any,
    *,
    project_id: str,
    occurrence_id: str,
    step_def: dict[str, Any],
    run_data: dict[str, Any],
    now: str,
) -> tuple[str, dict[str, Any] | None, str | None, str | None]:
    """Execute one approved deterministic local action for effects.tick(store)."""
    action = step_def["action_type"]
    payload = step_def.get("payload") or {}
    target = step_def["target"]
    step_id = step_def["step_id"]
    op_id = f"{occurrence_id}:{step_id}"
    target_project = _optional_str(payload.get("project_id"), "payload.project_id") or project_id

    if action in ("task.read", "briefing.prepare"):
        tasks = (t for t in store.list(project_id=target_project, kind="task") if not t["data"].get("moved_to"))

    if action == "task.read":
        state_filter = payload.get("state")
        count = sum(1 for t in tasks if state_filter is None or t["data"].get("state") == state_filter)
        # Receipts also live in the unscoped local attempt table. No task rows,
        # titles, identifiers or revisions belong there.
        return (
            "verified",
            {"action": action, "project_id": target_project, "task_count": count},
            f"task.read:{target_project}:{count}",
            None,
        )

    if action in ("task.create", "task.update"):
        saved = _save_tick_task(store, target_project, action, target, payload, occurrence_id, op_id)
        return (
            "verified",
            {"action": action, "project_id": target_project, "task_id": saved["id"], "revision": saved["revision"]},
            f"task:{target_project}:{saved['id']}",
            None,
        )

    if action == "backup.verify":
        from . import recovery

        prot = recovery.handle(store, "recovery.protection.check", {
            "enforce": False,
            "require_verified_backup": bool(payload.get("require_verified_backup", True)),
            "required_free_bytes": int(payload.get("required_free_bytes", 0)),
        })
        bkp_list = recovery.handle(store, "recovery.backup.list", {})
        backups = bkp_list.get("backups") or []
        if not prot.get("protected"):
            reason = "; ".join(prot.get("gaps") or ["no verified backup available"])
            return ("failed_definitive", None, None, reason)
        receipt = {
            "action": "backup.verify",
            "protected": True,
            "latest_backup_id": prot.get("latest_backup_id"),
            "backup_count": len(backups),
            "free_bytes": prot.get("free_bytes"),
        }
        return ("verified", receipt, f"backup.verify:{prot.get('latest_backup_id')}", None)

    if action == "briefing.prepare":
        open_tasks = [
            {"id": t["id"], "revision": t["revision"],
             **{field: t["data"].get(field) for field in ("title", "state", "priority", "due")}}
            for t in tasks if t["data"].get("state") not in portfolio.CLOSED
        ]
        omitted = list(run_data.get("omitted_or_stale_data") or [])
        briefing_id = f"briefing:{occurrence_id}:{step_id}"
        existing = store.get(project_id, "briefing", briefing_id)
        briefing_data = {
            "_scope": {"records": [
                {"project_id": project_id, "kind": KIND_WORKFLOW, "id": run_data["workflow_id"]},
                {"project_id": project_id, "kind": KIND_RUN, "id": occurrence_id},
                *({"project_id": target_project, "kind": "task", "id": t["id"]} for t in open_tasks),
            ]},
            "briefing_id": briefing_id,
            "occurrence_id": occurrence_id,
            "workflow_id": run_data["workflow_id"],
            "prepared_at": now,
            "open_task_count": len(open_tasks),
            "open_tasks": open_tasks,
            "omitted_or_stale_data": omitted,
            "partial": bool(omitted),
        }
        saved = store.put(
            project_id,
            "briefing",
            briefing_id,
            briefing_data,
            expected=existing["revision"] if existing else None,
            request_id=_derived_request_id("tick-briefing", {"id": briefing_id, "cnt": len(open_tasks), "omit": omitted}),
        )
        return (
            "verified",
            {
                "action": "briefing.prepare",
                "briefing_id": briefing_id,
                "revision": saved["revision"],
                "open_task_count": len(open_tasks),
                "partial": bool(omitted),
            },
            f"briefing:{project_id}:{briefing_id}",
            None,
        )

    return ("failed_definitive", None, None, f"unsupported local tick action {action!r}")


def tick(
    store: Any,
    *,
    now: str | None = None,
    project_id: str | None = None,
    workflow_id: str | None = None,
) -> dict[str, Any]:
    """Advance local schedules and deterministically execute approved local scheduled steps.

    - Enforces ``recovery.held(store)`` and ``store.permitted(..., destination="export")``.
    - Executes ONLY approved local actions: ``task.read``, ``task.create``, ``task.update``,
      ``backup.verify``, and ``briefing.prepare``.
    - External actions are refused without false success and marked ``blocked`` with
      ``external_requires_explicit_guard``.
    - Unsupported or non-local actions are refused without false success and marked ``blocked``
      with an actionable reason.
    """
    _ensure_local_schema(store)
    _check_recovery_not_held(store, capability="jobs")
    now_iso = _now_iso(now)

    sched_args: dict[str, Any] = {"now": now_iso}
    if project_id is not None:
        sched_args["project_id"] = project_id
    if workflow_id is not None:
        sched_args["workflow_id"] = workflow_id
    schedule_res = _handle_job_schedule_tick(store, sched_args)

    executed: list[dict[str, Any]] = []
    requires_guard: list[dict[str, Any]] = []
    refused: list[dict[str, Any]] = []
    blocked: list[dict[str, Any]] = []
    stale_runs: list[str] = []
    withheld_by_policy: list[str] = list(schedule_res.get("withheld_by_policy") or [])
    held_stale_approval: list[dict[str, Any]] = list(schedule_res.get("held_stale_approval") or [])

    run_recs = store.list(project_id=project_id, kind=KIND_RUN)
    for run_rec in run_recs:
        run_data = dict(run_rec["data"])
        occ_id = run_data["occurrence_id"]
        pid = run_data["project_id"]
        wf_id = run_data["workflow_id"]
        if workflow_id is not None and wf_id != workflow_id:
            continue
        if run_data["status"] not in ("scheduled", "running", "partial"):
            continue

        wf_rec = store.get(pid, KIND_WORKFLOW, wf_id)
        if wf_rec is None:
            continue
        wf = wf_rec["data"]
        if wf["status"] != "active":
            continue

        stale_app = _workflow_approval_stale_reason(store, wf)
        if stale_app is not None:
            held_stale_approval.append({"workflow_id": wf_id, "occurrence_id": occ_id, "reason": stale_app})
            continue

        if (
            not _check_export_permitted(store, pid, KIND_WORKFLOW, wf_id, data=wf)
            or not _check_export_permitted(store, pid, KIND_RUN, occ_id, data=run_data)
        ):
            if occ_id not in withheld_by_policy:
                withheld_by_policy.append(occ_id)
            continue

        if (
            run_data.get("definition_digest") != wf["definition_digest"]
            or int(run_data.get("workflow_revision", 0)) != int(wf["workflow_revision"])
        ):
            stale_runs.append(occ_id)
            continue

        by_step_id = {s["step_id"]: s for s in wf["steps"]}
        for wave in wf["parallel_waves"]:
            # Reload latest run state before each wave so intra-tick completions unblock downstream waves.
            cur_run_rec = store.get(pid, KIND_RUN, occ_id)
            if cur_run_rec is None:
                break
            cur_run = cur_run_rec["data"]
            for sid in wave:
                st = cur_run["steps"].get(sid)
                if not st or st["status"] != "pending":
                    continue
                if st.get("assigned_peer") != store.device_id:
                    continue
                step_def = by_step_id[sid]

                # Check prerequisite completion before starting
                deps_ready = True
                for dep_id in step_def["depends_on"]:
                    dep_st = cur_run["steps"][dep_id]
                    if dep_st["status"] == "verified":
                        continue
                    if step_def["allow_partial_inputs"] and dep_st["status"] in ("partial", "failed", "blocked"):
                        continue
                    deps_ready = False
                    break
                if not deps_ready:
                    continue

                action_type = step_def["action_type"]
                action_meta = ACTION_REGISTRY.get(action_type)
                if action_meta is None:
                    cause = f"unsupported_in_local_tick:{action_type}"
                    _handle_job_run_step_start(store, {
                        "project_id": pid,
                        "occurrence_id": occ_id,
                        "step_id": sid,
                        "blocker_cause": cause,
                        "now": now_iso,
                    })
                    refused.append({
                        "occurrence_id": occ_id,
                        "step_id": sid,
                        "action_type": action_type,
                        "status": "blocked",
                        "reason": cause,
                    })
                    continue

                if action_meta["external"]:
                    cause = "external_requires_explicit_guard"
                    _handle_job_run_step_start(store, {
                        "project_id": pid,
                        "occurrence_id": occ_id,
                        "step_id": sid,
                        "blocker_cause": cause,
                        "now": now_iso,
                    })
                    requires_guard.append({
                        "occurrence_id": occ_id,
                        "step_id": sid,
                        "operation_id": st["operation_id"],
                        "action_type": action_type,
                        "status": "blocked",
                        "reason": cause,
                        "next_action": "Dispatch external action via effects.guard(store, project_id, operation_id, invoke).",
                    })
                    continue

                if action_type not in LOCAL_TICK_ACTIONS:
                    cause = f"unsupported_in_local_tick:{action_type}"
                    _handle_job_run_step_start(store, {
                        "project_id": pid,
                        "occurrence_id": occ_id,
                        "step_id": sid,
                        "blocker_cause": cause,
                        "now": now_iso,
                    })
                    refused.append({
                        "occurrence_id": occ_id,
                        "step_id": sid,
                        "action_type": action_type,
                        "status": "blocked",
                        "reason": cause,
                    })
                    continue

                # Database-only actions commit together with their step and effect
                # receipts. Never hold the writer across backup filesystem checks.
                local = action_type != "backup.verify"
                with store.transaction() if local else nullcontext():
                    step = {"project_id": pid, "occurrence_id": occ_id, "step_id": sid, "now": now_iso}
                    start_res = _handle_job_run_step_start(store, step)
                    if start_res["blocked"]:
                        blocked.append({
                            "occurrence_id": occ_id,
                            "step_id": sid,
                            "action_type": action_type,
                            "reason": start_res["step"].get("blocker_cause"),
                        })
                        continue

                    try:
                        with store.transaction() if local else nullcontext():
                            outcome, receipt, output_ref, reason = _execute_local_tick_action(
                                store, project_id=pid, occurrence_id=occ_id, step_def=step_def,
                                run_data=start_res["run"], now=now_iso,
                            )
                            _optional_str(output_ref, "output_ref", max_len=500)
                    except ValueError as exc:
                        if not local:
                            raise
                        # The action savepoint has rolled back. Do not copy a
                        # parser's rejected input into a replicated diagnostic.
                        detail = str(exc)
                        if "isoformat" in detail or "'" in detail or '"' in detail:
                            detail = "Review the task fields and use ISO dates or timestamps with an offset."
                        if action_type == "task.create" and detail.startswith("Stale revision"):
                            detail = "Task ID already in use. Select a new ID or review an explicit update."
                        outcome, receipt, output_ref = "failed_definitive", None, None
                        reason = f"{action_type}: {detail}"[:200]
                    done_run = _handle_job_run_step_complete(store, {
                        **step, "outcome": outcome, "receipt": receipt, "output_ref": output_ref, "reason": reason,
                    })
                executed.append({
                    "occurrence_id": occ_id,
                    "step_id": sid,
                    "action_type": action_type,
                    "outcome": outcome,
                    "run_status": done_run["status"],
                    "receipt": receipt,
                    "output_ref": output_ref,
                    "reason": reason,
                })

    return _check_json_safe({
        "schedule": schedule_res,
        "executed": executed,
        "requires_guard": requires_guard,
        "refused": refused,
        "blocked": blocked,
        "stale_runs": stale_runs,
        "withheld_by_policy": withheld_by_policy,
        "held_stale_approval": held_stale_approval,
    }, "tick_result")


# ---------------------------------------------------------------------------
# Public dispatch table & entrypoint
# ---------------------------------------------------------------------------

_HANDLERS = {
    "effect.propose": _handle_effect_propose,
    "effect.get": _handle_effect_get,
    "effect.list": _handle_effect_list,
    "effect.approve": _handle_effect_approve,
    "effect.assign": _handle_effect_assign,
    "effect.surrender": _handle_effect_surrender,
    "effect.submit": _handle_effect_submit,
    "effect.guard": _handle_effect_guard,
    "effect.record_outcome": _handle_effect_record_outcome,
    "effect.resolve_uncertain": _handle_effect_resolve_uncertain,
    "effect.cancel": _handle_effect_cancel,
    "effect.reconcile_local": _handle_effect_reconcile_local,
    "effect.grant.create": _handle_grant_create,
    "effect.grant.revoke": _handle_grant_revoke,
    "effect.grant.get": _handle_grant_get,
    "effect.grant.list": _handle_grant_list,
    "effect.generation.get": _handle_generation_get,
    "effect.generation.advance": _handle_generation_advance,
    "job.define": _handle_job_define,
    "job.update": _handle_job_update,
    "job.clone": _handle_job_clone,
    "job.get": _handle_job_get,
    "job.list": _handle_job_list,
    "job.preview": _handle_job_preview,
    "job.dry_run": _handle_job_dry_run,
    "job.activate": _handle_job_activate,
    "job.pause": _handle_job_pause,
    "job.resume": _handle_job_resume,
    "job.disable": _handle_job_disable,
    "job.run_now": _handle_job_run_now,
    "job.trigger_event": _handle_job_trigger_event,
    "job.evaluate_condition": _handle_job_evaluate_condition,
    "job.schedule_tick": _handle_job_schedule_tick,
    "job.run.get": _handle_job_run_get,
    "job.run.list": _handle_job_run_list,
    "job.run.step_start": _handle_job_run_step_start,
    "job.run.step_complete": _handle_job_run_step_complete,
    "job.run.retry": _handle_job_run_retry,
    "job.run.cancel": _handle_job_run_cancel,
    "job.exceptions": _handle_job_exceptions,
}

SUPPORTED_OPS: tuple[str, ...] = tuple(sorted(_HANDLERS))


def handle(store: Any, op: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
    """Dispatch a typed ``effect.*`` or ``job.*`` operation against ``store``."""
    if not isinstance(op, str) or op not in _HANDLERS:
        raise ValueError(f"unknown effects/jobs operation: {op!r}")
    if args is None:
        args = {}
    if not isinstance(args, dict):
        raise ValueError("args must be a JSON object")
    result = _HANDLERS[op](store, args)
    return _check_json_safe(result, "result")
