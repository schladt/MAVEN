"""Signed clean-machine restore receipt for operator transition verification.

Public API:
- ``drill(*, run_id, manifest, approval_key: bytes, **restore_args) -> dict``:
  Directly executes ``independent_backup.clean_machine_restore`` with strict
  production arguments only (no caller hooks, no custom key resolver, no
  alternate ``op`` path, no quarantine, no older backup override, real external
  witness required), verifies post-restore hold and witness invariants, and
  returns a compact HMAC-SHA256 receipt bound to ``approval_key``.
- ``validate_restore(receipt, *, run_id, manifest, approval_key: bytes, backup_sha256: str) -> dict``:
  Verifies the receipt's HMAC, exact bindings, restore hold, independent witness
  proof, 24-hour maximum TTL, and that the drill host differs from the validator
  host. Raises ``ValueError`` on any failure.

Note on independence:
- Neither a user-supplied boolean nor distinct hostnames prove physical,
  keychain, 1Password, or storage independence. The owner must separately
  evaluate clean-machine independence before relying on a restore receipt.
"""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
import hashlib
import hmac
import json
from pathlib import Path
import platform
import re
import socket
import sys
import tempfile
from typing import Any

from . import independent_backup, recovery
from .store import Store

RECEIPT_FORMAT_VERSION = 1
_RECEIPT_TYPE = "maven_clean_restore_seal"
_RECEIPT_HMAC_DOMAIN = b"maven-restore-seal-v1:"
MAX_RECEIPT_TTL_SECONDS = 24 * 60 * 60
_MAX_FUTURE_SKEW_SECONDS = 300

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")

_ALLOWED_RESTORE_ARGS = frozenset({
    "backup_dir",
    "target_profile",
    "backup_key_ref",
    "control_log_path",
    "control_key_ref",
    "witness_path",
    "witness_ref",
    "mode",
    "op_account",
})

_REQUIRED_CORE_KEYS = frozenset({
    "format_version",
    "receipt_type",
    "run_id",
    "manifest",
    "backup_id",
    "backup_manifest_sha256",
    "verified_at",
    "machine",
    "restore_hold",
    "witness",
    "owner_independence_review_required",
    "independence_proven_by_hostname",
})
_REQUIRED_RECEIPT_KEYS = _REQUIRED_CORE_KEYS | {"receipt_sha256", "hmac_sha256"}


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _canonical_bytes(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode("utf-8")


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _is_sha256(value: Any) -> bool:
    return isinstance(value, str) and bool(_SHA256_RE.fullmatch(value))


def _require_nonempty_str(value: Any, name: str, max_len: int = 256) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > max_len or "\x00" in value:
        raise ValueError(f"{name} must be a non-empty string (max {max_len} chars)")
    return value


def _require_approval_key(approval_key: Any) -> bytes:
    if not isinstance(approval_key, bytes) or not approval_key:
        raise ValueError("approval_key must be non-empty bytes")
    return approval_key


def _machine_identity() -> dict[str, Any]:
    """Read local host identity facts from OS primitives (not proof of physical independence)."""
    hostname = socket.gethostname().strip()
    fqdn = socket.getfqdn().strip()
    node = platform.node().strip()
    primary = hostname or node or fqdn
    host_key = primary.casefold()
    if not host_key:
        raise ValueError("unable to determine local machine host identity")
    return {
        "hostname": primary,
        "fqdn": fqdn or primary,
        "host_key": host_key,
        "platform": sys.platform,
        "machine": platform.machine(),
    }


def _host_tokens(ident: Any) -> set[str]:
    if not isinstance(ident, dict):
        raise ValueError("machine identity must be a dict")
    tokens: set[str] = set()
    for field in ("hostname", "fqdn", "host_key"):
        val = ident.get(field)
        if isinstance(val, str) and val.strip():
            low = val.strip().casefold()
            tokens.add(low)
            short = low.split(".", 1)[0]
            if short:
                tokens.add(short)
    if not tokens:
        raise ValueError("machine identity contains no valid host identifiers")
    return tokens


def _sign_core(core: dict[str, Any], approval_key: bytes) -> tuple[str, str]:
    canonical = _canonical_bytes(core)
    receipt_sha256 = _sha256_bytes(canonical)
    sig = hmac.new(approval_key, _RECEIPT_HMAC_DOMAIN + canonical, hashlib.sha256).hexdigest()
    return receipt_sha256, sig


def _parse_utc_timestamp(value: Any) -> datetime:
    raw = _require_nonempty_str(value, "verified_at", max_len=64)
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"invalid verified_at timestamp: {exc}") from exc
    if dt.tzinfo is None:
        raise ValueError("verified_at timestamp must include UTC timezone offset")
    return dt.astimezone(timezone.utc)


def drill(
    *,
    run_id: str,
    manifest: str,
    approval_key: bytes,
    allow_service_account: bool = False,
    **restore_args: Any,
) -> dict[str, Any]:
    """Run a strict clean-machine restore and emit a compact HMAC-sealed receipt.

    Directly calls ``independent_backup.clean_machine_restore`` with:
    - no caller hooks / ``key_resolver``
    - no alternate ``op_bin`` path
    - no ``allow_quarantine`` or ``allow_older_backup`` overrides
    - interactive by default; ``allow_service_account=True`` requires the
      service token exclusively, without an account selector or desktop unlock
    - no caller-supplied independence booleans
    - a real external control witness pin (``witness_path`` and/or ``witness_ref``)
    """
    rid = _require_nonempty_str(run_id, "run_id", max_len=200)
    trans_manifest = _require_nonempty_str(manifest, "manifest", max_len=256)
    key = _require_approval_key(approval_key)

    disallowed = set(restore_args) - _ALLOWED_RESTORE_ARGS
    if disallowed:
        raise ValueError(
            "disallowed restore_args for sealed clean-machine drill: "
            + ", ".join(sorted(disallowed))
        )

    independent_backup._service_token(allow_service_account, restore_args.get("op_account"))

    for required_arg in ("backup_dir", "backup_key_ref", "control_log_path", "control_key_ref"):
        if restore_args.get(required_arg) is None:
            raise ValueError(f"{required_arg} is required for sealed clean-machine drill")

    witness_path = restore_args.get("witness_path")
    witness_ref = restore_args.get("witness_ref")
    if witness_path is None and witness_ref is None:
        raise ValueError("a real external control witness (witness_path or witness_ref) is required")

    mode = restore_args.get("mode", "total_loss")
    if mode not in recovery._RESTORE_MODES:
        raise ValueError(f"unsupported restore mode: {mode!r}")

    explicit_target = restore_args.get("target_profile")
    bdir = Path(restore_args["backup_dir"])

    def _execute(target_profile: str | Path) -> dict[str, Any]:
        res = independent_backup.clean_machine_restore(
            backup_dir=restore_args["backup_dir"],
            target_profile=target_profile,
            backup_key_ref=restore_args["backup_key_ref"],
            control_log_path=restore_args["control_log_path"],
            control_key_ref=restore_args["control_key_ref"],
            witness_path=witness_path,
            witness_ref=witness_ref,
            mode=mode,
            allow_quarantine=False,
            allow_older_backup=False,
            key_resolver=None,
            op_bin=None,
            op_account=restore_args.get("op_account"),
            allow_service_account=allow_service_account,
        )

        # Verify restored profile directly before sealing (never trust caller claims).
        restored_root = Path(res["target_profile"])
        with closing(Store(restored_root)) as restored_store:
            if (
                not recovery.held(restored_store)
                or not recovery.held(restored_store, capability="jobs")
                or not recovery.held(restored_store, capability="network")
            ):
                raise ValueError("restored profile did not remain in full recovery hold")
            restored_controls_count = len(restored_store.controls())

        restore_info = res.get("restore") or {}
        independent_backup._require_pinned_vault(restore_info["unpinned_references"])
        witness_info = res.get("witness") or {}
        witness_summary = witness_info.get("summary") or {}
        latest_backup = witness_summary.get("latest_backup") or {}

        if (
            res.get("held") is not True
            or res.get("jobs_held") is not True
            or res.get("network_held") is not True
            or restore_info.get("held") is not True
            or restore_info.get("network_effects_enabled") is not False
            or restore_info.get("jobs_enabled") is not False
        ):
            raise ValueError("clean-machine restore did not satisfy required post-restore hold state")

        if (
            restore_info.get("coverage_complete") is not True
            or restore_info.get("prefix_only") is not False
            or int(restore_info.get("quarantined_count", -1)) != 0
            or int(restore_info.get("missing_originals_count", -1)) != 0
        ):
            raise ValueError("clean-machine restore did not establish complete controls and zero missing originals")

        if (
            witness_info.get("status") != "matched"
            or witness_info.get("independent_of_profile_and_keychain") is not True
            or witness_info.get("backup_matches_latest_witness_pin") is not True
            or not witness_info.get("sources")
        ):
            raise ValueError("clean-machine restore lacked a matched external witness pinning the latest backup")

        backup_manifest_sha256 = latest_backup.get("manifest_sha256")
        backup_id = str(restore_info.get("backup_id") or "")
        if not _is_sha256(backup_manifest_sha256) or backup_id != latest_backup.get("backup_id"):
            raise ValueError("verified backup identity does not match external witness latest_backup pin")

        # Cross-check backup_dir/manifest.json digest against the witness-verified digest.
        disk_manifest = json.loads((bdir.resolve() / "manifest.json").read_text(encoding="utf-8"))
        if not hmac.compare_digest(str(disk_manifest.get("manifest_sha256", "")), backup_manifest_sha256):
            raise ValueError("backup manifest digest mismatch after clean-machine restore")

        tip_seq = witness_summary.get("tip_seq")
        tip_hash = witness_summary.get("tip_hash")
        control_log_id = witness_summary.get("control_log_id")
        empty_baseline = bool(witness_summary.get("empty_baseline", False))
        if type(tip_seq) is not int or tip_seq < 0:
            raise ValueError("clean-machine restore witness has invalid tip_seq")
        if tip_seq == 0:
            if (
                empty_baseline is not True
                or control_log_id is not None
                or tip_hash != "0" * 64
                or restored_controls_count != 0
            ):
                raise ValueError(
                    "clean-machine restore zero-control witness requires explicit empty_baseline with zero restored controls"
                )
        else:
            if empty_baseline is not False or not _is_sha256(control_log_id) or not _is_sha256(tip_hash):
                raise ValueError("clean-machine restore witness lacks valid control_log_id or tip_hash")

        verified_at = _now_utc().isoformat()
        machine_ident = _machine_identity()

        core: dict[str, Any] = {
            "format_version": RECEIPT_FORMAT_VERSION,
            "receipt_type": _RECEIPT_TYPE,
            "run_id": rid,
            "manifest": trans_manifest,
            "backup_id": backup_id,
            "backup_manifest_sha256": backup_manifest_sha256,
            "verified_at": verified_at,
            "machine": machine_ident,
            "restore_hold": {
                "held": True,
                "jobs_held": True,
                "network_held": True,
                "authority_generation": str(restore_info["authority_generation"]),
                "effect_generation": int(restore_info["effect_generation"]),
                "release_preview_digest": str(restore_info["release_preview_digest"]),
            },
            "witness": {
                "status": "matched",
                "sources": list(witness_info["sources"]),
                "independent_of_profile_and_keychain": True,
                "independent_of_storage": bool(witness_info.get("independent_of_storage", False)),
                "control_log_id": control_log_id,
                "tip_seq": tip_seq,
                "tip_hash": str(tip_hash),
                "pin_hash": str(witness_summary["pin_hash"]),
                "empty_baseline": empty_baseline,
            },
            "owner_independence_review_required": True,
            "independence_proven_by_hostname": False,
        }
        recovery._check_no_secrets(core, context="restore_seal receipt")
        receipt_sha256, sig = _sign_core(core, key)
        return {**core, "receipt_sha256": receipt_sha256, "hmac_sha256": sig}

    if explicit_target is not None:
        return _execute(explicit_target)

    with tempfile.TemporaryDirectory(prefix="hm_restore_seal_") as tmpdir:
        return _execute(Path(tmpdir) / "clean_profile")


def validate_restore(
    receipt: Any,
    *,
    run_id: str,
    manifest: str,
    approval_key: bytes,
    backup_sha256: str,
) -> dict[str, Any]:
    """Validate an HMAC-sealed clean-machine restore receipt.

    Enforces:
    - Exact receipt schema and constant-time HMAC-SHA256 verification
    - Exact ``run_id``, ``manifest`` (transition digest), and ``backup_sha256`` binding
    - Verified post-restore hold and matched independent external witness
    - Maximum 24-hour TTL (and rejects future-dated timestamps)
    - Rejects receipts produced on the same host as the validator

    Never accepts a user-supplied boolean as proof of independence; explicitly
    marks ``independence_proven_by_hostname=False`` and
    ``owner_independence_review_required=True``.
    """
    rid = _require_nonempty_str(run_id, "run_id", max_len=200)
    trans_manifest = _require_nonempty_str(manifest, "manifest", max_len=256)
    key = _require_approval_key(approval_key)
    if not _is_sha256(backup_sha256):
        raise ValueError("backup_sha256 must be a valid 64-hex SHA-256 digest")

    if not isinstance(receipt, dict):
        raise ValueError("receipt must be a dict")
    if set(receipt.keys()) != _REQUIRED_RECEIPT_KEYS:
        raise ValueError("receipt has unexpected or missing fields")
    if receipt.get("format_version") != RECEIPT_FORMAT_VERSION:
        raise ValueError(
            f"unsupported receipt format_version: {receipt.get('format_version')!r} (expected {RECEIPT_FORMAT_VERSION})"
        )
    if receipt.get("receipt_type") != _RECEIPT_TYPE:
        raise ValueError(f"unsupported receipt_type: {receipt.get('receipt_type')!r}")
    recovery._check_no_secrets(receipt, context="restore_seal receipt")

    core = {k: receipt[k] for k in _REQUIRED_CORE_KEYS}
    expected_sha, expected_sig = _sign_core(core, key)
    if not hmac.compare_digest(expected_sha, str(receipt.get("receipt_sha256", ""))):
        raise ValueError("receipt integrity failed: receipt_sha256 mismatch (tampered)")
    if not hmac.compare_digest(expected_sig, str(receipt.get("hmac_sha256", ""))):
        raise ValueError("receipt authentication failed: invalid approval_key or tampered receipt")

    if not hmac.compare_digest(str(receipt["run_id"]), rid):
        raise ValueError("receipt run_id does not match expected run_id")
    if not hmac.compare_digest(str(receipt["manifest"]), trans_manifest):
        raise ValueError("receipt manifest digest does not match expected transition manifest")
    if not _is_sha256(receipt["backup_manifest_sha256"]) or not hmac.compare_digest(
        str(receipt["backup_manifest_sha256"]), backup_sha256
    ):
        raise ValueError("receipt backup_manifest_sha256 does not match expected backup_sha256")
    _require_nonempty_str(receipt["backup_id"], "receipt.backup_id", max_len=128)

    # Verify post-restore hold state recorded in the sealed receipt.
    hold = receipt["restore_hold"]
    if (
        not isinstance(hold, dict)
        or hold.get("held") is not True
        or hold.get("jobs_held") is not True
        or hold.get("network_held") is not True
        or not isinstance(hold.get("authority_generation"), str)
        or not hold["authority_generation"].strip()
        or type(hold.get("effect_generation")) is not int
        or hold["effect_generation"] < 1
        or not _is_sha256(hold.get("release_preview_digest"))
    ):
        raise ValueError("receipt restore_hold does not prove full post-restore recovery hold")

    # Verify independent external witness proof recorded in the sealed receipt.
    witness = receipt["witness"]
    w_tip_seq = witness.get("tip_seq") if isinstance(witness, dict) else None
    w_log_id = witness.get("control_log_id") if isinstance(witness, dict) else None
    w_tip_hash = witness.get("tip_hash") if isinstance(witness, dict) else None
    w_empty = witness.get("empty_baseline") if isinstance(witness, dict) else None
    valid_nonempty = (
        type(w_tip_seq) is int
        and w_tip_seq >= 1
        and w_empty is False
        and _is_sha256(w_log_id)
        and _is_sha256(w_tip_hash)
    )
    valid_empty_baseline = (
        type(w_tip_seq) is int
        and w_tip_seq == 0
        and w_empty is True
        and w_log_id is None
        and w_tip_hash == "0" * 64
    )
    if (
        not isinstance(witness, dict)
        or set(witness.keys()) != {
            "status",
            "sources",
            "independent_of_profile_and_keychain",
            "independent_of_storage",
            "control_log_id",
            "tip_seq",
            "tip_hash",
            "pin_hash",
            "empty_baseline",
        }
        or witness.get("status") != "matched"
        or witness.get("independent_of_profile_and_keychain") is not True
        or type(witness.get("independent_of_storage")) is not bool
        or not isinstance(witness.get("sources"), list)
        or not witness["sources"]
        or not all(isinstance(s, str) and s.strip() for s in witness["sources"])
        or not (valid_nonempty or valid_empty_baseline)
        or not _is_sha256(witness.get("pin_hash"))
    ):
        raise ValueError("receipt witness does not prove matched independent external control coverage")

    if receipt.get("owner_independence_review_required") is not True or receipt.get("independence_proven_by_hostname") is not False:
        raise ValueError("receipt independence metadata is invalid")

    # Enforce maximum 24-hour TTL and reject future-dated timestamps.
    verified_dt = _parse_utc_timestamp(receipt["verified_at"])
    now = _now_utc()
    age_seconds = (now - verified_dt).total_seconds()
    if age_seconds < -_MAX_FUTURE_SKEW_SECONDS:
        raise ValueError("receipt verified_at timestamp is in the future")
    if age_seconds > MAX_RECEIPT_TTL_SECONDS:
        raise ValueError(
            f"receipt expired: age {int(age_seconds)}s exceeds maximum 24h TTL ({MAX_RECEIPT_TTL_SECONDS}s)"
        )

    # Reject receipts produced on the same host as the validator.
    clean_machine = receipt["machine"]
    clean_tokens = _host_tokens(clean_machine)
    validator_machine = _machine_identity()
    validator_tokens = _host_tokens(validator_machine)
    if clean_tokens & validator_tokens:
        raise ValueError(
            "receipt rejected: clean-machine restore drill ran on the same host as the validator"
        )

    return {
        "valid": True,
        "run_id": receipt["run_id"],
        "manifest": receipt["manifest"],
        "backup_id": receipt["backup_id"],
        "backup_manifest_sha256": receipt["backup_manifest_sha256"],
        "verified_at": receipt["verified_at"],
        "age_seconds": round(max(0.0, age_seconds), 3),
        "ttl_max_seconds": MAX_RECEIPT_TTL_SECONDS,
        "receipt_sha256": receipt["receipt_sha256"],
        "clean_machine": dict(clean_machine),
        "validator_machine": validator_machine,
        "host_distinct_from_validator": True,
        "restore_hold": dict(hold),
        "witness": dict(witness),
        "independence_proven_by_hostname": False,
        "owner_independence_review_required": True,
        "independence_note": (
            "Distinct hostnames do not prove physical, keychain, 1Password, or storage independence; "
            "the owner must separately evaluate clean-machine independence."
        ),
    }
