"""Session continuity, pre-store filtering, working memory convergence, and /recall.

Implements `turn.*` and `memory.*` operations against the frozen MAVEN Store
interface:
- Replicated domain records (`turn`, `workstream`, `memory_item`, `compaction`,
  `memory_config`) are written exclusively via `store.put(...)`.
- Strictly local state (incremental capture checkpoints, prepared vs confirmed
  delivery receipts, compaction loop guards) lives in `store.db`.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json
from math import ceil
from pathlib import Path
import re
from typing import Any
import uuid

from . import nexus_scope


GLOBAL_PROJECT_ID = '_global'

DEFAULT_BUDGET_CONFIG: dict[str, Any] = {
    'tier1_pct': 5,
    'tier2_pct': 25,
    'tier3_pct': 15,
    'recall_delta_pct': 30,
    'reserve_pct': 25,
}

VALID_TURN_ROLES = {
    'owner',
    'user',
    'assistant',
    'agent',
    'tool',
    'fleet_assignment',
    'fleet_handback',
    'agent_peer',
    'worker_journal',
}

VALID_MEMORY_CATEGORIES = {
    'decision',
    'goal',
    'current_state',
    'next_step',
    'open_question',
    'outstanding_work',
    'blocker',
    'finding',
    'proposal',
    'contradiction',
}

VALID_MEMORY_STATUSES = {'active', 'completed', 'superseded', 'abandoned', 'contradicted'}
VALID_EVIDENCE_TYPES = {'verified_outcome', 'agent_assertion'}
VALID_AUTHORITIES = {'owner', 'agent', 'fleet'}

INVALID_CONFIRMATION_SOURCES = {
    '',
    'prepared',
    'sync',
    'synchronized',
    'saved',
    'published',
    'sent_notice',
    'injected_return',
    'emitted',
    'staged',
    'agy_hook_emitted',
    'omp_extension_prepared',
}

_ANSI_RE = re.compile(r'\x1b(?:\[[0-9;?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\))')
_RESTORE_BLOCK_RE = re.compile(
    r'<!-- MAVEN_(?:RESTORE|DISCUSSION)_BEGIN.*?<!-- MAVEN_(?:RESTORE|DISCUSSION)_END -->',
    re.DOTALL,
)
_SYSTEM_INJECT_RE = re.compile(
    r'<(?:system-reminder|injected-context|maven-injected)[^>]*>.*?</(?:system-reminder|injected-context|maven-injected)>',
    re.DOTALL | re.IGNORECASE,
)
_THINKING_RE = re.compile(
    r'<(?:thinking|thought|reasoning)[^>]*>.*?</(?:thinking|thought|reasoning)>',
    re.DOTALL | re.IGNORECASE,
)

_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        'private_key',
        re.compile(
            r'-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----(?:[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----)?'
        ),
    ),
    (
        'api_key',
        re.compile(
            r'\b(?:sk-(?:ant-|proj-|live-|test-)?[A-Za-z0-9_-]{16,}|'
            r'gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|'
            r'xox[baprs]-[A-Za-z0-9-]{16,}|(?:AKIA|ASIA)[0-9A-Z]{16}|AIza[0-9A-Za-z_-]{35})\b'
        ),
    ),
    (
        'jwt',
        re.compile(r'\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b'),
    ),
    (
        'auth_header',
        re.compile(r'(?i)\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{12,}'),
    ),
    (
        'connection_secret',
        re.compile(r'([a-z][a-z0-9+.-]*://[^/\s:@]+:)([^/\s@]+)(@)'),
    ),
    (
        'credential_assignment',
        re.compile(
            r'(?i)\b((?:api[_-]?key|secret(?:[_-]?key)?|password|passwd|access[_-]?token|'
            r'refresh[_-]?token|auth[_-]?token|client[_-]?secret|private[_-]?key|session[_-]?cookie)'
            r'\s*[:=]\s*)(["\']?)([^\s"\',;]{6,})\2'
        ),
    ),
)

_UNCERTAIN_SENSITIVE_RE = re.compile(
    r'(?i)\b((?:token|secret|cred(?:ential)?|auth|cookie|key|pass(?:word|wd)?)\b[^\n]{0,24}?)'
    r'([A-Za-z0-9+/_-]{24,}={0,2})\b'
)

_SHORT_REPLY_RE = re.compile(
    r'^(?:[a-fA-F1-9](?:\s*[-—:.)]\s*\S.*)?|option\s+[a-z0-9]+(?:\b.*)?|'
    r'yes\b.*|no\b.*|approved?\b.*|proceed\b.*|go\s+ahead\b.*|do\s+it\b.*)$',
    re.IGNORECASE,
)
_QUESTION_OPTIONS_RE = re.compile(r'(?:\?|(?:^|\n)\s*(?:[A-F][).:]|\(?[1-6][).:])\s+\S)', re.MULTILINE)
_RAW_TOOL_LIMIT = 2000


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace('+00:00', 'Z')


def _parse_iso(value: str | None) -> datetime | None:
    if not value or not isinstance(value, str):
        return None
    try:
        normalized = value[:-1] + '+00:00' if value.endswith('Z') else value
        dt = datetime.fromisoformat(normalized)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def _req_id(args: dict[str, Any], prefix: str) -> str:
    rid = args.get('request_id')
    if rid is not None:
        if not isinstance(rid, str) or not rid.strip():
            raise ValueError('request_id must be a non-empty string')
        return rid.strip()
    return f'{prefix}-{uuid.uuid4().hex[:16]}'


def _require_nonempty_str(args: dict[str, Any], key: str) -> str:
    val = args.get(key)
    if not isinstance(val, str) or not val.strip():
        raise ValueError(f'{key} must be a non-empty string')
    return val.strip()


def _text_units(text: str) -> int:
    """Pack in quarter-token units so joining many short lines doesn't compound rounding."""
    # Keep the ordinary ASCII estimate; don't price four CJK characters as one token.
    return len(text) if text.isascii() else len(text) + 4 * (len(text.encode('utf-8')) - len(text))


def _estimate_tokens(text: str) -> int:
    return (_text_units(text) + 3) // 4


def _normalize_role(role: str) -> str:
    r = role.strip().lower()
    if r not in VALID_TURN_ROLES:
        raise ValueError(f'Unsupported turn role: {role}')
    if r == 'user':
        return 'owner'
    if r == 'agent':
        return 'assistant'
    return r


def _projection_epoch(store: Any) -> int:
    if hasattr(store, 'projection_epoch'):
        return int(store.projection_epoch())
    return 0


def _policy_digest(store: Any) -> str:
    controls = store.controls() if hasattr(store, 'controls') else []
    return _sha256(json.dumps(controls, sort_keys=True, separators=(',', ':')))


def _assert_fresh_policy(
    store: Any,
    expected_digest: str | None = None,
    expected_epoch: int | None = None,
) -> tuple[int, str]:
    if hasattr(store, 'revoked') and store.revoked(store.device_id):
        raise ValueError('Local device identity is revoked; disclosure denied.')
    current_epoch = _projection_epoch(store)
    current_policy = _policy_digest(store)
    if expected_epoch is not None:
        if type(expected_epoch) is not int or expected_epoch != current_epoch:
            raise ValueError('Stale projection epoch: disclosure controls changed; re-evaluate before continuing.')
    if expected_digest is not None:
        if not isinstance(expected_digest, str) or expected_digest != current_policy:
            raise ValueError('Stale policy: disclosure controls changed; re-evaluate before continuing.')
    return current_epoch, current_policy


def _merge_scope(explicit_scope: Any, contributors: list[dict[str, Any]] | None = None) -> dict[str, Any] | None:
    """Merge contributor `_scope` metadata (`projects`, `sources`, `classes`, `records`) deterministically."""
    projects: set[str] = set()
    sources: set[str] = set()
    classes: set[str] = set()
    records_by_key: dict[tuple[str, str, str], dict[str, str]] = {}

    def _absorb(scope_obj: Any) -> None:
        if not isinstance(scope_obj, dict):
            return
        for p in scope_obj.get('projects') or []:
            if isinstance(p, str) and p:
                projects.add(p)
        for s in scope_obj.get('sources') or []:
            if isinstance(s, str) and s:
                sources.add(s)
        for c in scope_obj.get('classes') or []:
            if isinstance(c, str) and c:
                classes.add(c)
        for r in scope_obj.get('records') or []:
            if isinstance(r, dict) and {'project_id', 'kind', 'id'} <= set(r):
                rec = {'project_id': str(r['project_id']), 'kind': str(r['kind']), 'id': str(r['id'])}
                records_by_key[(rec['project_id'], rec['kind'], rec['id'])] = rec

    if explicit_scope is not None:
        if not isinstance(explicit_scope, dict):
            raise ValueError('_scope must be a dict')
        _absorb(explicit_scope)

    for contrib in contributors or []:
        if not isinstance(contrib, dict):
            continue
        if contrib.get('source_id'):
            sources.add(str(contrib['source_id']))
        if contrib.get('classification'):
            classes.add(str(contrib['classification']))
        if contrib.get('_scope'):
            _absorb(contrib['_scope'])
        if contrib.get('_record_ref'):
            rr = contrib['_record_ref']
            records_by_key[(rr['project_id'], rr['kind'], rr['id'])] = rr

    merged: dict[str, Any] = {}
    if projects:
        merged['projects'] = sorted(projects)
    if sources:
        merged['sources'] = sorted(sources)
    if classes:
        merged['classes'] = sorted(classes)
    if records_by_key:
        merged['records'] = [records_by_key[k] for k in sorted(records_by_key)]
    return merged or None


def _is_model_permitted(
    store: Any,
    project_id: str,
    kind: str,
    record_id: str,
    data: dict[str, Any] | None = None,
) -> bool:
    """Enforce store.permitted(..., destination='model') including mixed _scope dependencies."""
    if not hasattr(store, 'permitted'):
        return True
    payload = data if isinstance(data, dict) else {}
    if not store.permitted(project_id, kind, record_id, destination='model', data=payload):
        return False
    extra = payload.get('_scope')
    if isinstance(extra, dict):
        for p in extra.get('projects') or []:
            if not store.permitted(str(p), 'project', str(p), destination='model'):
                return False
        for r in extra.get('records') or []:
            if isinstance(r, dict) and {'project_id', 'kind', 'id'} <= set(r):
                rp, rk, ri = str(r['project_id']), str(r['kind']), str(r['id'])
                if not store.permitted(rp, rk, ri, destination='model'):
                    return False
                linked = store.get(rp, rk, ri)
                if linked and isinstance(linked.get('data'), dict):
                    if not store.permitted(rp, rk, ri, destination='model', data=linked['data']):
                        return False
    return True


def _require_project_model_permitted(store: Any, project_id: str) -> None:
    if project_id != GLOBAL_PROJECT_ID and hasattr(store, 'permitted'):
        if not store.permitted(project_id, 'project', project_id, destination='model'):
            raise ValueError('Project is not permitted for model disclosure.')


def _ensure_local_tables(store: Any) -> None:
    with store.transaction():
        store.db.execute(
            '''
            CREATE TABLE IF NOT EXISTS hm_continuity_checkpoints (
                project_id TEXT NOT NULL,
                harness TEXT NOT NULL,
                harness_session_id TEXT NOT NULL,
                source_path TEXT NOT NULL,
                byte_offset INTEGER NOT NULL DEFAULT 0,
                last_native_turn_id TEXT,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (project_id, harness, harness_session_id, source_path)
            )
            '''
        )
        store.db.execute(
            '''
            CREATE TABLE IF NOT EXISTS hm_continuity_deliveries (
                delivery_id TEXT PRIMARY KEY,
                project_id TEXT NOT NULL,
                workstream_id TEXT NOT NULL,
                harness TEXT NOT NULL,
                harness_session_id TEXT NOT NULL,
                delivery_kind TEXT NOT NULL,
                status TEXT NOT NULL,
                occupancy_status TEXT NOT NULL,
                model_window INTEGER NOT NULL,
                current_tokens INTEGER,
                utilization_pct REAL,
                delivered_tokens INTEGER NOT NULL DEFAULT 0,
                prepared_at TEXT NOT NULL,
                confirmed_at TEXT,
                confirmation_source TEXT,
                reason TEXT,
                projection_epoch INTEGER NOT NULL DEFAULT 0,
                policy_digest TEXT NOT NULL DEFAULT '',
                content_digest TEXT NOT NULL,
                rendered_context TEXT NOT NULL DEFAULT '',
                included_turn_ids_json TEXT NOT NULL,
                included_memory_ids_json TEXT NOT NULL,
                omissions_json TEXT NOT NULL,
                budgets_json TEXT NOT NULL,
                freshness_json TEXT NOT NULL
            )
            '''
        )
        cols = {row[1] for row in store.db.execute('PRAGMA table_info(hm_continuity_deliveries)').fetchall()}
        if 'policy_digest' not in cols:
            store.db.execute("ALTER TABLE hm_continuity_deliveries ADD COLUMN policy_digest TEXT NOT NULL DEFAULT ''")
        if 'projection_epoch' not in cols:
            store.db.execute('ALTER TABLE hm_continuity_deliveries ADD COLUMN projection_epoch INTEGER NOT NULL DEFAULT 0')
        store.db.execute(
            '''
            CREATE TABLE IF NOT EXISTS hm_continuity_compaction_guard (
                project_id TEXT NOT NULL,
                harness TEXT NOT NULL,
                harness_session_id TEXT NOT NULL,
                last_compaction_id TEXT NOT NULL,
                last_essential_digest TEXT NOT NULL,
                projection_epoch INTEGER NOT NULL DEFAULT 0,
                recovery_count INTEGER NOT NULL DEFAULT 0,
                last_recovery_at TEXT NOT NULL,
                PRIMARY KEY (project_id, harness, harness_session_id)
            )
            '''
        )
        gcols = {row[1] for row in store.db.execute('PRAGMA table_info(hm_continuity_compaction_guard)').fetchall()}
        if 'projection_epoch' not in gcols:
            store.db.execute('ALTER TABLE hm_continuity_compaction_guard ADD COLUMN projection_epoch INTEGER NOT NULL DEFAULT 0')


def _sweep_stale_deliveries(store: Any) -> tuple[int, str]:
    """Invalidate stale delivery rows and compaction guards when projection_epoch or policy changes.

    Scrubs any cached rendered text and included record IDs from older epochs while
    preserving non-content proof markers and digests (delivery_id, projection_epoch,
    policy_digest, content_digest).
    """
    _ensure_local_tables(store)
    epoch = _projection_epoch(store)
    policy = _policy_digest(store)
    with store.transaction():
        store.db.execute(
            '''
            UPDATE hm_continuity_deliveries
            SET status = CASE
                    WHEN status IN ('stale_policy_rejected', 'invalidated_policy_change') THEN status
                    ELSE 'invalidated_policy_change'
                END,
                rendered_context = '',
                included_turn_ids_json = '[]',
                included_memory_ids_json = '[]',
                omissions_json = '[]',
                reason = COALESCE(reason, 'invalidated_by_projection_epoch')
            WHERE projection_epoch != ? OR (policy_digest != '' AND policy_digest != ?)
            ''',
            (epoch, policy),
        )
        # Always enforce proof-marker-only storage (never retain delivered bodies).
        store.db.execute("UPDATE hm_continuity_deliveries SET rendered_context = '' WHERE rendered_context != ''")
        store.db.execute('DELETE FROM hm_continuity_compaction_guard WHERE projection_epoch != ?', (epoch,))
    return epoch, policy


def filter_content(
    text: str,
    *,
    role: str = 'owner',
    raw_dump: bool = False,
    worker_journal: bool = False,
    excluded_blocks: list[str] | None = None,
) -> dict[str, Any]:
    """Pre-store filter for turns, tool evidence, and compaction summaries.

    Strips injected system instructions, hidden model reasoning, ANSI noise,
    worker journals, and excessive raw output dumps; redacts credentials and
    withholds uncertain sensitive spans without recording any raw secret text.
    """
    excluded: list[str] = list(excluded_blocks or [])
    if worker_journal or role == 'worker_journal':
        excluded.append('worker_journal')
        return {
            'eligible': False,
            'filtered_text': '',
            'redactions': [],
            'withheld_count': 0,
            'excluded_categories': list(dict.fromkeys(excluded)),
        }

    cleaned = text if isinstance(text, str) else str(text or '')

    if _RESTORE_BLOCK_RE.search(cleaned):
        cleaned = _RESTORE_BLOCK_RE.sub('', cleaned)
        excluded.append('injected_system_instructions')
    if _SYSTEM_INJECT_RE.search(cleaned):
        cleaned = _SYSTEM_INJECT_RE.sub('', cleaned)
        excluded.append('injected_system_instructions')
    if _THINKING_RE.search(cleaned):
        cleaned = _THINKING_RE.sub('', cleaned)
        excluded.append('hidden_reasoning')
    if _ANSI_RE.search(cleaned):
        cleaned = _ANSI_RE.sub('', cleaned)
        excluded.append('terminal_rendering_noise')
    if '\r' in cleaned:
        lines = []
        for raw_line in cleaned.split('\n'):
            raw_line = raw_line.rstrip('\r')  # A CRLF line ending overwrites nothing.
            if '\r' in raw_line:
                raw_line = raw_line.split('\r')[-1]
                excluded.append('terminal_rendering_noise')
            lines.append(raw_line)
        cleaned = '\n'.join(lines)

    redaction_counts: dict[str, int] = {}
    withheld_count = 0

    for category, pattern in _SECRET_PATTERNS:
        if category == 'connection_secret':
            def _conn_sub(m: re.Match[str]) -> str:
                redaction_counts[category] = redaction_counts.get(category, 0) + 1
                return f'{m.group(1)}[REDACTED:{category}]{m.group(3)}'
            cleaned = pattern.sub(_conn_sub, cleaned)
        elif category == 'credential_assignment':
            def _cred_sub(m: re.Match[str]) -> str:
                redaction_counts[category] = redaction_counts.get(category, 0) + 1
                return f'{m.group(1)}[REDACTED:{category}]'
            cleaned = pattern.sub(_cred_sub, cleaned)
        elif category == 'auth_header':
            def _auth_sub(m: re.Match[str]) -> str:
                redaction_counts[category] = redaction_counts.get(category, 0) + 1
                return f'{m.group(1)} [REDACTED:{category}]'
            cleaned = pattern.sub(_auth_sub, cleaned)
        else:
            def _generic_sub(_m: re.Match[str], cat: str = category) -> str:
                redaction_counts[cat] = redaction_counts.get(cat, 0) + 1
                return f'[REDACTED:{cat}]'
            cleaned = pattern.sub(_generic_sub, cleaned)

    # Withhold uncertain sensitive spans (high-entropy opaque strings near sensitive terms).
    def _uncertain_sub(m: re.Match[str]) -> str:
        nonlocal withheld_count
        token = m.group(2)
        if token.startswith('[REDACTED:') or token.startswith('[WITHHELD:'):
            return m.group(0)
        has_digit = any(c.isdigit() for c in token)
        has_alpha = any(c.isalpha() for c in token)
        if has_digit and has_alpha:
            withheld_count += 1
            redaction_counts['uncertain_sensitive'] = redaction_counts.get('uncertain_sensitive', 0) + 1
            return f'{m.group(1)}[WITHHELD:uncertain_sensitive]'
        return m.group(0)

    cleaned = _UNCERTAIN_SENSITIVE_RE.sub(_uncertain_sub, cleaned)
    cleaned = cleaned.strip()

    # Selectively truncate repetitive tool output or raw dumps.
    if raw_dump or (role == 'tool' and len(cleaned) > _RAW_TOOL_LIMIT):
        excluded.append('raw_output_dump')
        if len(cleaned) > _RAW_TOOL_LIMIT:
            cleaned = cleaned[:_RAW_TOOL_LIMIT].rstrip() + '\n[OMITTED:raw_output_dump]'

    redactions = [{'category': k, 'count': v} for k, v in sorted(redaction_counts.items())]
    eligible = bool(cleaned)
    return {
        'eligible': eligible,
        'filtered_text': cleaned,
        'redactions': redactions,
        'withheld_count': withheld_count,
        'excluded_categories': list(dict.fromkeys(excluded)),
    }


def _get_budget_config(store: Any, project_id: str) -> dict[str, Any]:
    cfg = dict(DEFAULT_BUDGET_CONFIG)
    global_rec = store.get(GLOBAL_PROJECT_ID, 'memory_config', 'budgets')
    if global_rec and isinstance(global_rec.get('data'), dict):
        cfg.update(global_rec['data'])
    proj_rec = store.get(project_id, 'memory_config', 'budgets')
    if proj_rec and isinstance(proj_rec.get('data'), dict):
        cfg.update(proj_rec['data'])
    return cfg


def _validate_budget_config(updates: dict[str, Any]) -> dict[str, int]:
    merged = dict(DEFAULT_BUDGET_CONFIG)
    for key in ('tier1_pct', 'tier2_pct', 'tier3_pct', 'recall_delta_pct', 'reserve_pct'):
        if key in updates and updates[key] is not None:
            val = updates[key]
            if type(val) is not int or val < 0 or val > 100:
                raise ValueError(f'{key} must be an integer between 0 and 100')
            merged[key] = val
    auto_total = merged['tier1_pct'] + merged['tier2_pct'] + merged['tier3_pct']
    if auto_total > 100:
        raise ValueError('Automatic tier percentages (tier1 + tier2 + tier3) cannot exceed 100')
    if auto_total + merged['reserve_pct'] > 100:
        raise ValueError('Automatic tiers plus reserve_pct cannot exceed 100')
    return merged


def _project_turns(store: Any, project_id: str) -> list[dict[str, Any]]:
    records = store.list(project_id=project_id, kind='turn')
    turns = [dict(r['data'], _revision=r['revision']) for r in records if isinstance(r.get('data'), dict)]
    turns.sort(key=lambda t: (t.get('created_at') or '', int(t.get('seq') or 0), t.get('turn_id') or ''))
    return turns


def _find_preceding_question_turn(
    turns: list[dict[str, Any]],
    *,
    workstream_id: str,
    branch_id: str,
    parent_turn_id: str | None,
) -> str | None:
    if parent_turn_id:
        for t in turns:
            if t.get('turn_id') == parent_turn_id and t.get('role') == 'assistant':
                if _QUESTION_OPTIONS_RE.search(t.get('content') or ''):
                    return parent_turn_id
    # Prefer same workstream + branch; fall back to same workstream (for harness switches, KM-A16).
    same_branch = [
        t for t in turns
        if t.get('workstream_id') == workstream_id
        and t.get('branch_id') == branch_id
        and t.get('role') == 'assistant'
        and not t.get('is_compaction_summary')
    ]
    for candidate in reversed(same_branch[-3:]):
        if _QUESTION_OPTIONS_RE.search(candidate.get('content') or ''):
            return candidate['turn_id']
    same_ws = [
        t for t in turns
        if t.get('workstream_id') == workstream_id
        and t.get('role') == 'assistant'
        and not t.get('is_compaction_summary')
    ]
    for candidate in reversed(same_ws[-3:]):
        if _QUESTION_OPTIONS_RE.search(candidate.get('content') or ''):
            return candidate['turn_id']
    return None


def _upsert_workstream(
    store: Any,
    project_id: str,
    workstream_id: str,
    *,
    name: str | None = None,
    branch_id: str | None = None,
    harness: str | None = None,
    harness_session_id: str | None = None,
    role: str = 'owner',
    turn_id: str | None = None,
    created_at: str | None = None,
    explicit_select: bool = False,
    status: str | None = None,
    request_id: str,
) -> dict[str, Any]:
    existing = store.get(project_id, 'workstream', workstream_id)
    now = created_at or _now_iso()
    if existing:
        data = dict(existing['data'])
        expected = existing['revision']
    else:
        data = {
            'workstream_id': workstream_id,
            'project_id': project_id,
            'name': name or workstream_id,
            'status': 'active',
            'active_branch_id': branch_id,
            'last_owner_turn_id': None,
            'last_owner_activity_at': None,
            'last_activity_at': now,
            'contributing_sessions': [],
            'selected_by_owner': False,
            'created_at': now,
            'updated_at': now,
        }
        expected = None

    if name:
        data['name'] = name
    if status:
        if status not in ('active', 'paused', 'completed', 'archived'):
            raise ValueError(f'Unsupported workstream status: {status}')
        data['status'] = status

    # Background worker/fleet activity NEVER alters the owner's active branch or selection (KM-13.9).
    is_background = role in ('fleet_assignment', 'fleet_handback', 'agent_peer')
    if role == 'owner':
        if turn_id:
            data['last_owner_turn_id'] = turn_id
        data['last_owner_activity_at'] = now
        if branch_id:
            data['active_branch_id'] = branch_id
    elif not is_background and branch_id and not data.get('active_branch_id'):
        data['active_branch_id'] = branch_id

    if explicit_select:
        # Clear selection on sibling workstreams when owner explicitly selects this one.
        for rec in store.list(project_id=project_id, kind='workstream'):
            if rec['id'] != workstream_id and rec['data'].get('selected_by_owner'):
                other = dict(rec['data'])
                other['selected_by_owner'] = False
                other['updated_at'] = now
                store.put(
                    project_id,
                    'workstream',
                    rec['id'],
                    other,
                    expected=rec['revision'],
                    request_id=f'{request_id}-deselect-{rec["id"]}',
                )
        data['selected_by_owner'] = True

    if harness and harness_session_id:
        sessions = list(data.get('contributing_sessions') or [])
        entry = {
            'harness': harness,
            'harness_session_id': harness_session_id,
            'device_id': store.device_id,
            'branch_id': branch_id or harness_session_id,
        }
        if not any(
            s.get('harness') == entry['harness']
            and s.get('harness_session_id') == entry['harness_session_id']
            and s.get('device_id') == entry['device_id']
            for s in sessions
        ):
            sessions.append(entry)
        data['contributing_sessions'] = sessions

    data['last_activity_at'] = now
    data['updated_at'] = now
    return store.put(
        project_id,
        'workstream',
        workstream_id,
        data,
        expected=expected,
        request_id=f'{request_id}-ws',
    )


def _select_default_workstream(store: Any, project_id: str, requested_id: str | None) -> dict[str, Any]:
    workstreams = [r['data'] for r in store.list(project_id=project_id, kind='workstream')]
    if requested_id:
        for ws in workstreams:
            if ws.get('workstream_id') == requested_id:
                return ws
        return {
            'workstream_id': requested_id,
            'project_id': project_id,
            'name': requested_id,
            'status': 'active',
            'contributing_sessions': [],
            'selected_by_owner': False,
        }
    active = [ws for ws in workstreams if ws.get('status') == 'active']
    if not active:
        active = workstreams
    selected = [ws for ws in active if ws.get('selected_by_owner')]
    if selected:
        selected.sort(key=lambda w: (w.get('last_owner_activity_at') or '', w.get('updated_at') or ''), reverse=True)
        return selected[0]
    if active:
        # Owner's most recent active workstream (background worker activity never overrides owner activity).
        active.sort(
            key=lambda w: (
                w.get('last_owner_activity_at') or '',
                w.get('last_activity_at') or '',
                w.get('workstream_id') or '',
            ),
            reverse=True,
        )
        return active[0]
    return {
        'workstream_id': 'default',
        'project_id': project_id,
        'name': 'default',
        'status': 'active',
        'contributing_sessions': [],
        'selected_by_owner': False,
    }


def _op_turn_append(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    project_id = _require_nonempty_str(args, 'project_id')
    role = _normalize_role(_require_nonempty_str(args, 'role'))
    raw_content = args.get('content', '')
    if not isinstance(raw_content, str):
        raise ValueError('content must be a string')

    harness = str(args.get('harness') or 'generic').strip().lower()
    harness_session_id = str(args.get('harness_session_id') or 'session-default').strip()
    workstream_id = str(args.get('workstream_id') or 'default').strip()
    branch_id = str(args.get('branch_id') or harness_session_id).strip()
    native_turn_id = args.get('native_turn_id')
    if native_turn_id is not None and not isinstance(native_turn_id, str):
        raise ValueError('native_turn_id must be a string')

    explicit_turn_id = args.get('turn_id')
    if explicit_turn_id is not None:
        if not isinstance(explicit_turn_id, str) or not explicit_turn_id.strip():
            raise ValueError('turn_id must be a non-empty string')
        turn_id = explicit_turn_id.strip()
    elif native_turn_id:
        turn_id = 'turn-' + _sha256(f'{harness}:{harness_session_id}:{native_turn_id}')[:20]
    else:
        turn_id = f'turn-{uuid.uuid4().hex[:16]}'

    # Deduplicate resumable capture without creating duplicate records (KM-12.6).
    existing = store.get(project_id, 'turn', turn_id)
    if existing is not None and 'expected' not in args:
        return {
            'duplicate': True,
            'eligible': True,
            'turn': existing['data'],
            'revision': existing['revision'],
            'redactions': existing['data'].get('redactions', []),
            'excluded_categories': existing['data'].get('excluded_categories', []),
        }

    filtered = filter_content(
        raw_content,
        role=role,
        raw_dump=bool(args.get('raw_dump', False)),
        worker_journal=bool(args.get('worker_journal', False)),
        excluded_blocks=args.get('excluded_blocks'),
    )
    if not filtered['eligible']:
        return {
            'duplicate': False,
            'eligible': False,
            'turn': None,
            'revision': None,
            'redactions': filtered['redactions'],
            'withheld_count': filtered['withheld_count'],
            'excluded_categories': filtered['excluded_categories'],
        }

    # Filter tool_evidence if present.
    tool_evidence = args.get('tool_evidence')
    if isinstance(tool_evidence, str) and tool_evidence:
        ev_filter = filter_content(tool_evidence, role='tool')
        tool_evidence = ev_filter['filtered_text']
        if ev_filter['redactions']:
            filtered['redactions'].extend(ev_filter['redactions'])

    prior_turns = _project_turns(store, project_id)
    parent_turn_id = args.get('parent_turn_id')
    question_turn_id = args.get('question_turn_id')
    if not question_turn_id and role == 'owner':
        if len(filtered['filtered_text']) <= 80 and _SHORT_REPLY_RE.match(filtered['filtered_text']):
            question_turn_id = _find_preceding_question_turn(
                prior_turns,
                workstream_id=workstream_id,
                branch_id=branch_id,
                parent_turn_id=parent_turn_id,
            )

    seq = args.get('seq')
    if seq is None:
        branch_seqs = [int(t.get('seq') or 0) for t in prior_turns if t.get('branch_id') == branch_id]
        seq = (max(branch_seqs) + 1) if branch_seqs else 1
    elif type(seq) is not int or seq < 0:
        raise ValueError('seq must be a non-negative integer')

    created_at = str(args.get('created_at') or _now_iso())
    artifact_refs = args.get('artifact_refs') or []
    if not isinstance(artifact_refs, list):
        raise ValueError('artifact_refs must be a list')

    # Carry forward mixed _scope / source / classification dependencies from linked turns.
    prior_by_id = {t['turn_id']: t for t in prior_turns}
    contribs: list[dict[str, Any]] = []
    for ref_tid in (parent_turn_id, question_turn_id):
        if ref_tid and ref_tid in prior_by_id:
            contribs.append({
                'source_id': prior_by_id[ref_tid].get('source_id'),
                'classification': prior_by_id[ref_tid].get('classification'),
                '_scope': prior_by_id[ref_tid].get('_scope'),
            })
    merged_scope = _merge_scope(args.get('_scope'), contribs)

    turn_data: dict[str, Any] = {
        'turn_id': turn_id,
        'project_id': project_id,
        'workstream_id': workstream_id,
        'branch_id': branch_id,
        'parent_turn_id': parent_turn_id,
        'fork_from_turn_id': args.get('fork_from_turn_id'),
        'rewound_from_turn_id': args.get('rewound_from_turn_id'),
        'assignment_id': args.get('assignment_id'),
        'question_turn_id': question_turn_id,
        'harness': harness,
        'harness_session_id': harness_session_id,
        'native_turn_id': native_turn_id,
        'device_id': str(args.get('device_id') or store.device_id),
        'model': args.get('model'),
        'role': role,
        'content': filtered['filtered_text'],
        'artifact_refs': [str(r) for r in artifact_refs],
        'tool_evidence': tool_evidence,
        'is_compaction_summary': bool(args.get('is_compaction_summary', False)),
        'superseded': bool(args.get('superseded', False)),
        'superseded_by': args.get('superseded_by'),
        'historical_instruction': bool(args.get('historical_instruction', False)),
        'created_at': created_at,
        'seq': seq,
        'redactions': filtered['redactions'],
        'withheld_count': filtered['withheld_count'],
        'excluded_categories': filtered['excluded_categories'],
    }
    if args.get('source_id'):
        turn_data['source_id'] = str(args['source_id'])
    if args.get('classification'):
        turn_data['classification'] = str(args['classification'])
    if merged_scope:
        turn_data['_scope'] = merged_scope

    req = _req_id(args, 'turn-append')
    expected = args.get('expected') if 'expected' in args else (existing['revision'] if existing else None)
    with store.transaction():
        rec = store.put(project_id, 'turn', turn_id, turn_data, expected=expected, request_id=req)
        _upsert_workstream(
            store,
            project_id,
            workstream_id,
            branch_id=branch_id,
            harness=harness,
            harness_session_id=harness_session_id,
            role=role,
            turn_id=turn_id,
            created_at=created_at,
            request_id=req,
        )

    return {
        'duplicate': False,
        'eligible': True,
        'turn': rec['data'],
        'revision': rec['revision'],
        'redactions': filtered['redactions'],
        'withheld_count': filtered['withheld_count'],
        'excluded_categories': filtered['excluded_categories'],
    }


def _op_turn_capture(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    _ensure_local_tables(store)
    project_id = _require_nonempty_str(args, 'project_id')
    _require_project_model_permitted(store, project_id)
    _assert_fresh_policy(store, args.get('expected_policy_digest'), args.get('expected_projection_epoch'))
    harness = _require_nonempty_str(args, 'harness').lower()
    harness_session_id = _require_nonempty_str(args, 'harness_session_id')
    workstream_id = str(args.get('workstream_id') or 'default').strip()
    branch_id = str(args.get('branch_id') or harness_session_id).strip()
    model_window = int(args.get('model_window') or 200_000)
    req = _req_id(args, 'turn-capture')

    events: list[dict[str, Any]] = []
    compactions: list[dict[str, Any]] = []
    confirmed_deliveries: list[str] = []
    unsupported_reasons: list[str] = []
    source_path = str(args.get('transcript_path') or 'inline')
    next_byte_offset = 0

    if args.get('transcript_path'):
        from tools.maven.hooks import adapters

        validated_path = adapters.validate_transcript_path(args['transcript_path'], harness)
        source_path = str(validated_path)
        row = store.db.execute(
            '''
            SELECT byte_offset, last_native_turn_id
            FROM hm_continuity_checkpoints
            WHERE project_id = ? AND harness = ? AND harness_session_id = ? AND source_path = ?
            ''',
            (project_id, harness, harness_session_id, source_path),
        ).fetchone()
        start_offset = int(row['byte_offset']) if row else 0
        if harness == 'omp':
            parsed = adapters.parse_omp_transcript(validated_path, byte_offset=start_offset)
        elif harness == 'agy':
            parsed = adapters.parse_agy_transcript(validated_path, byte_offset=start_offset)
        else:
            raise ValueError(f'No native transcript parser for harness: {harness}')
        events = parsed['events']
        compactions = parsed['compactions']
        confirmed_deliveries = parsed['confirmed_deliveries']
        if harness_session_id == nexus_scope.reviewer_session(store):
            # Its turns quote private messages. Keep delivery evidence and the offset, never the text.
            events = compactions = []
        next_byte_offset = parsed['next_byte_offset']
        if parsed['unsupported_entries']:
            unsupported_reasons.append(f'skipped_{parsed["unsupported_entries"]}_unsupported_entries')
    elif isinstance(args.get('events'), list):
        events = args['events']
    else:
        raise ValueError('turn.capture requires either transcript_path or events list')

    captured_ids: list[str] = []
    skipped_duplicate = 0
    filtered_out = 0
    redaction_count = 0
    last_native_id: str | None = None
    last_turn_id: str | None = None

    for idx, ev in enumerate(events):
        if not isinstance(ev, dict):
            unsupported_reasons.append('non_object_event_skipped')
            continue
        native_id = str(ev.get('native_turn_id') or ev.get('id') or f'ev-{idx}')
        res = _op_turn_append(
            store,
            {
                'project_id': project_id,
                'role': ev.get('role', 'owner'),
                'content': ev.get('content', ''),
                'workstream_id': ev.get('workstream_id') or workstream_id,
                'branch_id': ev.get('branch_id') or branch_id,
                'parent_turn_id': ev.get('parent_turn_id') or last_turn_id,
                'fork_from_turn_id': ev.get('fork_from_turn_id'),
                'rewound_from_turn_id': ev.get('rewound_from_turn_id'),
                'assignment_id': ev.get('assignment_id'),
                'harness': harness,
                'harness_session_id': harness_session_id,
                'native_turn_id': native_id,
                'model': ev.get('model') or args.get('model'),
                'artifact_refs': ev.get('artifact_refs') or [],
                'tool_evidence': ev.get('tool_evidence'),
                'excluded_blocks': ev.get('excluded_blocks') or [],
                'raw_dump': bool(ev.get('raw_dump', False)),
                'worker_journal': bool(ev.get('worker_journal', False)),
                'historical_instruction': bool(ev.get('historical_instruction', False)),
                'source_id': ev.get('source_id'),
                'classification': ev.get('classification'),
                '_scope': ev.get('_scope'),
                'created_at': ev.get('created_at'),
                'request_id': f'{req}-e{idx}',
            },
        )
        redaction_count += sum(r['count'] for r in res.get('redactions', []))
        if not res['eligible']:
            filtered_out += 1
        elif res['duplicate']:
            skipped_duplicate += 1
            last_turn_id = res['turn']['turn_id']
        else:
            captured_ids.append(res['turn']['turn_id'])
            last_turn_id = res['turn']['turn_id']
        last_native_id = native_id

    compaction_recoveries: list[dict[str, Any]] = []
    for c_idx, comp in enumerate(compactions):
        comp_res = _op_turn_compact(
            store,
            {
                'project_id': project_id,
                'harness': harness,
                'harness_session_id': harness_session_id,
                'workstream_id': workstream_id,
                'branch_id': branch_id,
                'compaction_id': f'cmp-{_sha256(harness_session_id + ":" + str(comp.get("native_compaction_id", c_idx)))[:16]}',
                'before_turn_id': comp.get('before_turn_id'),
                'compacted_turn_ids': comp.get('compacted_turn_ids') or [],
                'summary_text': comp.get('summary_text') or '',
                'occupancy_before': comp.get('occupancy_before'),
                'occupancy_after': comp.get('occupancy_after'),
                'model_window': model_window,
                'created_at': comp.get('created_at'),
                'request_id': f'{req}-cmp{c_idx}',
            },
        )
        compaction_recoveries.append(comp_res)

    now = _now_iso()
    with store.transaction():
        store.db.execute(
            '''
            INSERT INTO hm_continuity_checkpoints
                (project_id, harness, harness_session_id, source_path, byte_offset, last_native_turn_id, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(project_id, harness, harness_session_id, source_path) DO UPDATE SET
                byte_offset = excluded.byte_offset,
                last_native_turn_id = COALESCE(excluded.last_native_turn_id, hm_continuity_checkpoints.last_native_turn_id),
                updated_at = excluded.updated_at
            ''',
            (project_id, harness, harness_session_id, source_path, next_byte_offset, last_native_id, now),
        )

    return {
        'project_id': project_id,
        'harness': harness,
        'harness_session_id': harness_session_id,
        'captured_count': len(captured_ids),
        'captured_turn_ids': captured_ids,
        'skipped_duplicate': skipped_duplicate,
        'filtered_out': filtered_out,
        'redaction_count': redaction_count,
        'confirmed_deliveries': confirmed_deliveries,
        'compaction_recoveries': compaction_recoveries,
        'checkpoint': {
            'source_path': source_path,
            'byte_offset': next_byte_offset,
            'last_native_turn_id': last_native_id,
            'updated_at': now,
        },
        'unsupported_reasons': unsupported_reasons,
    }


def _op_turn_list(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    project_id = _require_nonempty_str(args, 'project_id')
    turns = _project_turns(store, project_id)

    ws = args.get('workstream_id')
    branch = args.get('branch_id')
    harness = args.get('harness')
    session_id = args.get('harness_session_id')
    assignment_id = args.get('assignment_id')
    include_compaction = bool(args.get('include_compaction_summaries', False))
    since_dt = _parse_iso(args.get('since'))
    until_dt = _parse_iso(args.get('until'))

    filtered: list[dict[str, Any]] = []
    for t in turns:
        if ws and t.get('workstream_id') != ws:
            continue
        if branch and t.get('branch_id') != branch:
            continue
        if harness and t.get('harness') != harness.lower():
            continue
        if session_id and t.get('harness_session_id') != session_id:
            continue
        if assignment_id and t.get('assignment_id') != assignment_id:
            continue
        if not include_compaction and t.get('is_compaction_summary'):
            continue
        t_dt = _parse_iso(t.get('created_at'))
        if since_dt and t_dt and t_dt < since_dt:
            continue
        if until_dt and t_dt and t_dt > until_dt:
            continue
        item = {k: v for k, v in t.items() if k != '_revision'}
        filtered.append(item)

    offset = int(args.get('offset') or 0)
    limit = int(args.get('limit') or len(filtered) or 100)
    page = filtered[offset:offset + limit]
    branches = sorted({t.get('branch_id') for t in filtered if t.get('branch_id')})
    return {
        'project_id': project_id,
        'total': len(filtered),
        'branches': branches,
        'turns': page,
    }


def _op_turn_lineage(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    project_id = _require_nonempty_str(args, 'project_id')
    turns = _project_turns(store, project_id)
    ws = args.get('workstream_id')
    if ws:
        turns = [t for t in turns if t.get('workstream_id') == ws]

    by_id = {t['turn_id']: {k: v for k, v in t.items() if k != '_revision'} for t in turns}
    children: dict[str, list[str]] = {}
    branches: dict[str, list[str]] = {}
    forks: list[dict[str, Any]] = []
    rewinds: list[dict[str, Any]] = []
    qa_pairs: list[dict[str, str]] = []
    assignments: dict[str, list[str]] = {}
    roots: list[str] = []

    for t in turns:
        tid = t['turn_id']
        bid = t.get('branch_id') or 'default'
        branches.setdefault(bid, []).append(tid)
        pid = t.get('parent_turn_id')
        if pid and pid in by_id:
            children.setdefault(pid, []).append(tid)
        else:
            roots.append(tid)
        if t.get('fork_from_turn_id'):
            forks.append({'turn_id': tid, 'fork_from_turn_id': t['fork_from_turn_id'], 'branch_id': bid})
        if t.get('rewound_from_turn_id'):
            rewinds.append({'turn_id': tid, 'rewound_from_turn_id': t['rewound_from_turn_id'], 'branch_id': bid})
        if t.get('question_turn_id'):
            qa_pairs.append({'question_turn_id': t['question_turn_id'], 'answer_turn_id': tid})
        if t.get('assignment_id'):
            assignments.setdefault(t['assignment_id'], []).append(tid)

    target_turn = args.get('turn_id')
    ancestry: list[str] = []
    if target_turn:
        if target_turn not in by_id:
            raise ValueError(f'Turn not found: {target_turn}')
        curr = target_turn
        seen: set[str] = set()
        while curr and curr in by_id and curr not in seen:
            seen.add(curr)
            ancestry.append(curr)
            curr = by_id[curr].get('parent_turn_id')
        ancestry.reverse()

    return {
        'project_id': project_id,
        'roots': roots,
        'branches': branches,
        'children': children,
        'forks': forks,
        'rewinds': rewinds,
        'qa_pairs': qa_pairs,
        'assignments': assignments,
        'ancestry': ancestry,
    }


def _op_turn_workstreams(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    project_id = _require_nonempty_str(args, 'project_id')
    action = str(args.get('action') or 'list').strip().lower()
    req = _req_id(args, 'workstream')

    if action == 'list':
        items = [r['data'] for r in store.list(project_id=project_id, kind='workstream')]
        items.sort(key=lambda w: (w.get('selected_by_owner', False), w.get('last_owner_activity_at') or ''), reverse=True)
        default_ws = _select_default_workstream(store, project_id, None)
        return {
            'project_id': project_id,
            'selected_workstream_id': default_ws.get('workstream_id'),
            'workstreams': items,
        }

    if action in ('create', 'select', 'update'):
        ws_id = _require_nonempty_str(args, 'workstream_id')
        rec = _upsert_workstream(
            store,
            project_id,
            ws_id,
            name=args.get('name'),
            branch_id=args.get('branch_id'),
            harness=args.get('harness'),
            harness_session_id=args.get('harness_session_id'),
            role='owner',
            explicit_select=(action == 'select' or bool(args.get('select', False))),
            status=args.get('status'),
            request_id=req,
        )
        return {'project_id': project_id, 'workstream': rec['data'], 'revision': rec['revision']}

    raise ValueError(f'Unsupported turn.workstreams action: {action}')


def _essential_memory_items(store: Any, project_id: str, workstream_id: str) -> list[dict[str, Any]]:
    records = store.list(project_id=project_id, kind='memory_item')
    essential: list[dict[str, Any]] = []
    for rec in records:
        item = rec['data']
        if item.get('status') != 'active':
            continue
        if item.get('workstream_id') not in (None, '', workstream_id, 'default'):
            continue
        if item.get('category') in ('decision', 'current_state', 'blocker', 'open_question', 'contradiction'):
            if _is_model_permitted(store, project_id, 'memory_item', rec['id'], item):
                essential.append(item)
    # Owner decisions and contradictions first.
    priority = {'contradiction': 0, 'decision': 1, 'blocker': 2, 'current_state': 3, 'open_question': 4}
    essential.sort(key=lambda i: (priority.get(i.get('category', ''), 9), 0 if i.get('authority') == 'owner' else 1, i.get('memory_id', '')))
    return essential


def _op_turn_compact(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    _sweep_stale_deliveries(store)
    project_id = _require_nonempty_str(args, 'project_id')
    _require_project_model_permitted(store, project_id)
    projection_epoch, policy_digest = _assert_fresh_policy(
        store, args.get('expected_policy_digest'), args.get('expected_projection_epoch')
    )
    harness = _require_nonempty_str(args, 'harness').lower()
    harness_session_id = _require_nonempty_str(args, 'harness_session_id')
    workstream_id = str(args.get('workstream_id') or 'default').strip()
    branch_id = str(args.get('branch_id') or harness_session_id).strip()
    compaction_id = str(args.get('compaction_id') or f'cmp-{uuid.uuid4().hex[:16]}').strip()
    model_window = int(args.get('model_window') or 200_000)
    req = _req_id(args, 'turn-compact')

    summary_raw = '' if harness_session_id == nexus_scope.reviewer_session(store) else str(args.get('summary_text') or '')
    summary_filter = filter_content(summary_raw, role='assistant')
    occ_before = args.get('occupancy_before')
    occ_after = args.get('occupancy_after')
    occupancy_status = 'known' if isinstance(occ_after, (int, float)) else 'unknown'

    compacted_ids = list(args.get('compacted_turn_ids') or [])
    comp_contribs: list[dict[str, Any]] = []
    for cid in compacted_ids:
        trec = store.get(project_id, 'turn', str(cid))
        if trec and isinstance(trec.get('data'), dict):
            comp_contribs.append({
                'source_id': trec['data'].get('source_id'),
                'classification': trec['data'].get('classification'),
                '_scope': trec['data'].get('_scope'),
                '_record_ref': {'project_id': project_id, 'kind': 'turn', 'id': str(cid)},
            })
    comp_scope = _merge_scope(args.get('_scope'), comp_contribs)

    existing = store.get(project_id, 'compaction', compaction_id)
    created_at = str(args.get('created_at') or _now_iso())
    comp_data: dict[str, Any] = {
        'compaction_id': compaction_id,
        'project_id': project_id,
        'workstream_id': workstream_id,
        'branch_id': branch_id,
        'harness': harness,
        'harness_session_id': harness_session_id,
        'device_id': store.device_id,
        'before_turn_id': args.get('before_turn_id'),
        'compacted_turn_ids': compacted_ids,
        'summary_text': summary_filter['filtered_text'],
        'generated_summary': True,
        'redactions': summary_filter['redactions'],
        'occupancy_before': occ_before,
        'occupancy_after': occ_after,
        'occupancy_status': occupancy_status,
        'created_at': created_at,
    }
    if comp_scope:
        comp_data['_scope'] = comp_scope
    rec = store.put(
        project_id,
        'compaction',
        compaction_id,
        comp_data,
        expected=existing['revision'] if existing else None,
        request_id=req,
    )

    essential = _essential_memory_items(store, project_id, workstream_id)
    essential_lines = [f"- [{i['category'].upper()}] {i['content']}" for i in essential]
    essential_body = '\n'.join(essential_lines)
    essential_digest = _sha256(essential_body)

    # Guard against repetitive compaction/reinjection cycles (KM-16.7, KM-A23), bound to projection_epoch.
    guard_row = store.db.execute(
        '''
        SELECT last_compaction_id, last_essential_digest, recovery_count
        FROM hm_continuity_compaction_guard
        WHERE project_id = ? AND harness = ? AND harness_session_id = ? AND projection_epoch = ?
        ''',
        (project_id, harness, harness_session_id, projection_epoch),
    ).fetchone()

    loop_guarded = False
    should_reinject = bool(essential)
    reason = 'essential_state_reassessed'
    if guard_row and guard_row['last_essential_digest'] == essential_digest:
        if occupancy_status == 'unknown' or int(guard_row['recovery_count']) >= 1:
            loop_guarded = True
            should_reinject = False
            reason = 'compaction_loop_guard_suppressed_duplicate_reinjection'

    if isinstance(occ_after, (int, float)) and occ_after >= 75:
        should_reinject = False
        reason = 'post_compaction_occupancy_above_reserve'

    recovery_delivery_id = f'del-cmp-{uuid.uuid4().hex[:12]}'
    essential_context = ''
    if should_reinject and essential_body:
        essential_context = (
            f'<!-- MAVEN_RESTORE_BEGIN delivery_id={recovery_delivery_id} kind=compaction_recovery -->\n'
            f'[MAVEN Post-Compaction Essential State | occupancy={occupancy_status}]\n'
            f'{essential_body}\n'
            f'<!-- MAVEN_RESTORE_END -->'
        )
        # Fresh policy + epoch check AFTER building context, before recording/returning.
        _assert_fresh_policy(store, policy_digest, projection_epoch)
        _require_project_model_permitted(store, project_id)
        for item in essential:
            if not _is_model_permitted(store, project_id, 'memory_item', item['memory_id'], item):
                raise ValueError('Stale policy: essential item no longer permitted after building compaction context.')
        _record_delivery(
            store,
            delivery_id=recovery_delivery_id,
            project_id=project_id,
            workstream_id=workstream_id,
            harness=harness,
            harness_session_id=harness_session_id,
            delivery_kind='compaction_recovery',
            status='prepared',
            occupancy_status=occupancy_status,
            model_window=model_window,
            current_tokens=None,
            utilization_pct=float(occ_after) if isinstance(occ_after, (int, float)) else None,
            delivered_tokens=_estimate_tokens(essential_context),
            rendered_context=essential_context,
            included_turn_ids=[],
            included_memory_ids=[i['memory_id'] for i in essential],
            omissions=[],
            budgets={'model_window': model_window},
            freshness={'compaction_id': compaction_id},
            projection_epoch=projection_epoch,
            policy_digest=policy_digest,
        )
        new_count = (int(guard_row['recovery_count']) + 1) if guard_row else 1
        with store.transaction():
            store.db.execute(
                '''
                INSERT INTO hm_continuity_compaction_guard
                    (project_id, harness, harness_session_id, last_compaction_id, last_essential_digest, projection_epoch, recovery_count, last_recovery_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(project_id, harness, harness_session_id) DO UPDATE SET
                    last_compaction_id = excluded.last_compaction_id,
                    last_essential_digest = excluded.last_essential_digest,
                    projection_epoch = excluded.projection_epoch,
                    recovery_count = excluded.recovery_count,
                    last_recovery_at = excluded.last_recovery_at
                ''',
                (project_id, harness, harness_session_id, compaction_id, essential_digest, projection_epoch, new_count, _now_iso()),
            )

    return {
        'compaction': rec['data'],
        'revision': rec['revision'],
        'original_turns_preserved': True,
        'occupancy_status': occupancy_status,
        'projection_epoch': projection_epoch,
        'policy_digest': policy_digest,
        'essential_items': essential,
        'should_reinject': should_reinject,
        'loop_guarded': loop_guarded,
        'reason': reason,
        'recovery_delivery_id': recovery_delivery_id if should_reinject else None,
        'essential_context': essential_context,
    }


def _op_memory_put(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    project_id = _require_nonempty_str(args, 'project_id')
    category = _require_nonempty_str(args, 'category').lower()
    if category not in VALID_MEMORY_CATEGORIES:
        raise ValueError(f'Unsupported memory category: {category}')
    raw_content = _require_nonempty_str(args, 'content')

    filtered = filter_content(raw_content, role='owner')
    if not filtered['eligible']:
        raise ValueError('Working memory content is empty after pre-store filtering')

    status = str(args.get('status') or 'active').strip().lower()
    if status not in VALID_MEMORY_STATUSES:
        raise ValueError(f'Unsupported memory status: {status}')
    authority = str(args.get('authority') or 'owner').strip().lower()
    if authority not in VALID_AUTHORITIES:
        raise ValueError(f'Unsupported authority: {authority}')
    evidence_type = str(args.get('evidence_type') or ('verified_outcome' if authority == 'owner' else 'agent_assertion')).strip().lower()
    if evidence_type not in VALID_EVIDENCE_TYPES:
        raise ValueError(f'Unsupported evidence_type: {evidence_type}')

    memory_id = str(args.get('memory_id') or f'mem-{uuid.uuid4().hex[:16]}').strip()
    existing = store.get(project_id, 'memory_item', memory_id)
    if existing and existing['data'].get('authority') == 'owner' and authority != 'owner':
        raise ValueError('Agent assertion cannot overwrite an explicit owner decision; record a proposal or contradiction instead.')

    source_turn_ids = list(args.get('source_turn_ids') or [])
    mem_contribs: list[dict[str, Any]] = []
    for stid in source_turn_ids:
        trec = store.get(project_id, 'turn', str(stid))
        if trec and isinstance(trec.get('data'), dict):
            mem_contribs.append({
                'source_id': trec['data'].get('source_id'),
                'classification': trec['data'].get('classification'),
                '_scope': trec['data'].get('_scope'),
                '_record_ref': {'project_id': project_id, 'kind': 'turn', 'id': str(stid)},
            })
    if args.get('supersedes_id'):
        prec = store.get(project_id, 'memory_item', str(args['supersedes_id']))
        if prec and isinstance(prec.get('data'), dict):
            mem_contribs.append({
                'source_id': prec['data'].get('source_id'),
                'classification': prec['data'].get('classification'),
                '_scope': prec['data'].get('_scope'),
            })
    merged_scope = _merge_scope(args.get('_scope'), mem_contribs)

    now = _now_iso()
    req = _req_id(args, 'mem-put')

    data: dict[str, Any] = {
        'memory_id': memory_id,
        'project_id': project_id,
        'workstream_id': str(args.get('workstream_id') or 'default').strip(),
        'category': category,
        'topic': str(args.get('topic') or '').strip() or None,
        'title': str(args.get('title') or '').strip() or None,
        'content': filtered['filtered_text'],
        'status': status,
        'authority': authority,
        'evidence_type': evidence_type,
        'source_turn_ids': [str(t) for t in source_turn_ids],
        'assignment_id': args.get('assignment_id'),
        'supersedes_id': args.get('supersedes_id'),
        'superseded_by': args.get('superseded_by'),
        'contradicts_id': args.get('contradicts_id'),
        'redactions': filtered['redactions'],
        'created_at': existing['data']['created_at'] if existing else now,
        'updated_at': now,
    }
    if args.get('source_id'):
        data['source_id'] = str(args['source_id'])
    if args.get('classification'):
        data['classification'] = str(args['classification'])
    if merged_scope:
        data['_scope'] = merged_scope

    expected = args.get('expected') if 'expected' in args else (existing['revision'] if existing else None)
    with store.transaction():
        rec = store.put(project_id, 'memory_item', memory_id, data, expected=expected, request_id=req)
        # If superseding a prior memory item, mark the prior item superseded while preserving history (KM-13.5).
        sup_id = args.get('supersedes_id')
        if sup_id:
            prior = store.get(project_id, 'memory_item', str(sup_id))
            if prior and prior['data'].get('status') == 'active':
                prior_data = dict(prior['data'])
                prior_data['status'] = 'superseded'
                prior_data['superseded_by'] = memory_id
                prior_data['updated_at'] = now
                store.put(
                    project_id,
                    'memory_item',
                    prior['id'],
                    prior_data,
                    expected=prior['revision'],
                    request_id=f'{req}-supersede',
                )

    return {'item': rec['data'], 'revision': rec['revision'], 'redactions': filtered['redactions']}


def _op_memory_list(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    project_id = _require_nonempty_str(args, 'project_id')
    ws = args.get('workstream_id')
    category = args.get('category')
    status = args.get('status')
    include_superseded = bool(args.get('include_superseded', False))

    items: list[dict[str, Any]] = []
    for rec in store.list(project_id=project_id, kind='memory_item'):
        item = rec['data']
        if ws and item.get('workstream_id') != ws:
            continue
        if category and item.get('category') != category:
            continue
        if status and item.get('status') != status:
            continue
        if not include_superseded and not status and item.get('status') in ('superseded', 'abandoned'):
            continue
        items.append(item)

    items.sort(key=lambda i: (i.get('created_at') or '', i.get('memory_id') or ''))
    return {'project_id': project_id, 'total': len(items), 'items': items}


def _op_memory_converge(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    """Deterministic working-memory convergence without AI inference (KM-13.10).

    - Reconciles verified Fleet handbacks against linked outstanding_work items.
    - Enforces owner decision precedence over conflicting agent recommendations on the same topic.
    - Surfaces unresolved material contradictions between competing active statements.
    """
    project_id = _require_nonempty_str(args, 'project_id')
    ws = args.get('workstream_id')
    req = _req_id(args, 'mem-converge')
    now = _now_iso()

    records = store.list(project_id=project_id, kind='memory_item')
    turns = _project_turns(store, project_id)
    if ws:
        records = [r for r in records if r['data'].get('workstream_id') == ws]
        turns = [t for t in turns if t.get('workstream_id') == ws]

    # Collect completed Fleet handback assignment IDs from turns or verified findings.
    completed_assignments: dict[str, list[str]] = {}
    for t in turns:
        if t.get('role') == 'fleet_handback' and t.get('assignment_id'):
            completed_assignments.setdefault(t['assignment_id'], []).append(t['turn_id'])
    for r in records:
        d = r['data']
        if d.get('assignment_id') and d.get('evidence_type') == 'verified_outcome' and d.get('category') == 'finding':
            completed_assignments.setdefault(d['assignment_id'], []).extend(d.get('source_turn_ids') or [])

    completed_work_ids: list[str] = []
    updated_records: list[dict[str, Any]] = []
    for r in records:
        d = dict(r['data'])
        aid = d.get('assignment_id')
        if d.get('category') == 'outstanding_work' and d.get('status') == 'active' and aid and aid in completed_assignments:
            d['status'] = 'completed'
            d['evidence_type'] = 'verified_outcome'
            d['source_turn_ids'] = list(dict.fromkeys((d.get('source_turn_ids') or []) + completed_assignments[aid]))
            d['updated_at'] = now
            saved = store.put(
                project_id,
                'memory_item',
                r['id'],
                d,
                expected=r['revision'],
                request_id=f'{req}-complete-{r["id"]}',
            )
            completed_work_ids.append(r['id'])
            updated_records.append(saved)
        else:
            updated_records.append(r)

    # Group active decisions/proposals by topic to enforce owner precedence and detect contradictions.
    by_topic: dict[str, list[dict[str, Any]]] = {}
    for r in updated_records:
        d = r['data']
        if d.get('status') == 'active' and d.get('topic') and d.get('category') in ('decision', 'proposal'):
            by_topic.setdefault(d['topic'], []).append(r)

    contradictions: list[dict[str, Any]] = []
    owner_precedence_applied: list[dict[str, Any]] = []
    for topic, group in sorted(by_topic.items()):
        if len(group) < 2:
            continue
        owner_decisions = [r for r in group if r['data'].get('authority') == 'owner' and r['data'].get('category') == 'decision']
        agent_items = [r for r in group if r['data'].get('authority') != 'owner']
        if owner_decisions and agent_items:
            winner = owner_decisions[-1]['data']
            for ag in agent_items:
                ag_data = dict(ag['data'])
                ag_data['status'] = 'superseded'
                ag_data['superseded_by'] = winner['memory_id']
                ag_data['updated_at'] = now
                store.put(
                    project_id,
                    'memory_item',
                    ag['id'],
                    ag_data,
                    expected=ag['revision'],
                    request_id=f'{req}-owner-wins-{ag["id"]}',
                )
                owner_precedence_applied.append({
                    'topic': topic,
                    'owner_decision_id': winner['memory_id'],
                    'superseded_id': ag['id'],
                })
        elif len(owner_decisions) > 1:
            contradictions.append({
                'topic': topic,
                'memory_ids': [r['id'] for r in owner_decisions],
                'reason': 'multiple_active_owner_decisions_same_topic',
            })
        elif not owner_decisions and len(agent_items) > 1:
            contradictions.append({
                'topic': topic,
                'memory_ids': [r['id'] for r in agent_items],
                'reason': 'conflicting_agent_proposals_same_topic',
            })

    # Also include explicit contradiction items.
    active_items = [r['data'] for r in store.list(project_id=project_id, kind='memory_item') if r['data'].get('status') == 'active']
    if ws:
        active_items = [i for i in active_items if i.get('workstream_id') == ws]
    for item in active_items:
        if item.get('category') == 'contradiction' or item.get('contradicts_id'):
            contradictions.append({
                'topic': item.get('topic'),
                'memory_ids': [item['memory_id']] + ([item['contradicts_id']] if item.get('contradicts_id') else []),
                'reason': 'recorded_contradiction',
            })

    return {
        'project_id': project_id,
        'workstream_id': ws,
        'status': 'conflict' if contradictions else 'converged',
        'completed_work_ids': completed_work_ids,
        'owner_precedence_applied': owner_precedence_applied,
        'contradictions': contradictions,
        'active_count': len(active_items),
        'active_items': active_items,
    }


def _op_memory_config(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    project_id = str(args.get('project_id') or GLOBAL_PROJECT_ID).strip()
    action = str(args.get('action') or ('set' if any(k in args for k in DEFAULT_BUDGET_CONFIG) else 'get')).lower()
    if action == 'get':
        return {
            'project_id': project_id,
            'effective': _get_budget_config(store, project_id),
            'defaults': dict(DEFAULT_BUDGET_CONFIG),
        }
    if action == 'set':
        validated = _validate_budget_config(args)
        existing = store.get(project_id, 'memory_config', 'budgets')
        expected = args.get('expected') if 'expected' in args else (existing['revision'] if existing else None)
        rec = store.put(
            project_id,
            'memory_config',
            'budgets',
            validated,
            expected=expected,
            request_id=_req_id(args, 'mem-config'),
        )
        return {'project_id': project_id, 'config': rec['data'], 'revision': rec['revision']}
    raise ValueError(f'Unsupported memory.config action: {action}')


def _resolve_occupancy(args: dict[str, Any], model_window: int) -> tuple[int | None, float | None, str]:
    cur_tokens = args.get('current_tokens')
    cur_pct = args.get('current_utilization_pct')
    if cur_tokens is not None:
        if type(cur_tokens) is not int or cur_tokens < 0:
            raise ValueError('current_tokens must be a non-negative integer')
        pct = round((cur_tokens / model_window) * 100.0, 2)
        return cur_tokens, pct, 'known'
    if cur_pct is not None:
        if type(cur_pct) not in (int, float) or not 0 <= cur_pct <= 100:
            raise ValueError('current_utilization_pct must be between 0 and 100')
        tokens = ceil(model_window * cur_pct / 100)
        return tokens, round(float(cur_pct), 2), 'known'
    return None, None, 'unknown'


def _context_budget(args: dict[str, Any], window: int, current: int | None, prior: int) -> dict[str, int]:
    """Count a prompt/tool floor only once, then add input not yet reflected in native usage."""
    pending = args.get('pending_tokens', 0)
    floor = args.get('native_floor_tokens', 0)
    limit = args.get('harness_limit_tokens', window)
    for name, value in (('pending_tokens', pending), ('native_floor_tokens', floor), ('harness_limit_tokens', limit)):
        if type(value) is not int or value < 0:
            raise ValueError(f'{name} must be a non-negative integer')
    # With no meter, never assume an empty session, even for /recall full.
    # Charge previous deliveries again only when there is no usage reading to include them.
    occupied = max(current, floor) if current is not None else max(window // 2, floor) + prior
    return {
        'pending_tokens': pending,
        'native_floor_tokens': floor,
        'harness_limit_tokens': min(window, limit),
        'budgeted_occupancy_tokens': occupied + pending,
    }


def _previously_delivered_ids(
    store: Any, project_id: str, harness: str, harness_session_id: str, *, source_project_id: str | None = None,
) -> tuple[set[str], set[str], int]:
    epoch, policy = _sweep_stale_deliveries(store)
    source = source_project_id or project_id
    rows = store.db.execute(
        '''
        SELECT included_turn_ids_json, included_memory_ids_json, delivered_tokens,
               coalesce(json_extract(freshness_json, '$.source_project_id'), project_id) AS source
        FROM hm_continuity_deliveries
        WHERE project_id = ? AND harness = ? AND harness_session_id = ?
          AND projection_epoch = ? AND policy_digest = ?
          AND status IN ('prepared', 'loaded', 'partial')
        ''',
        (project_id, harness, harness_session_id, epoch, policy),
    )
    turn_ids: set[str] = set()
    mem_ids: set[str] = set()
    prior_tokens = 0
    for row in rows:
        # Every delivery consumes the receiver's window, but IDs are local to its source.
        prior_tokens += row['delivered_tokens']
        if row['source'] != source:
            continue
        try:
            turn_ids.update(json.loads(row['included_turn_ids_json']))
            mem_ids.update(json.loads(row['included_memory_ids_json']))
        except json.JSONDecodeError:
            pass
    return turn_ids, mem_ids, prior_tokens


def _format_turn_line(turn: dict[str, Any], *, is_recall: bool = False) -> str:
    tags: list[str] = [f"{turn.get('harness', 'unknown')}/{turn.get('role', 'owner')}"]
    if turn.get('branch_id'):
        tags.append(f"branch={turn['branch_id']}")
    if turn.get('assignment_id'):
        tags.append(f"assignment={turn['assignment_id']}")
    if turn.get('superseded'):
        tags.append('SUPERSEDED')
    if is_recall or turn.get('historical_instruction'):
        tags.append('HISTORICAL-NOT-CURRENT-AUTHORITY')
    if turn.get('is_compaction_summary'):
        tags.append('GENERATED-COMPACTION-SUMMARY')
    header = ' | '.join(tags)
    return f"[{header}] {turn.get('content', '')}"


def _pack_turns_with_qa_pairs(
    candidates: list[dict[str, Any]],
    all_by_id: dict[str, dict[str, Any]],
    *,
    unit_budget: int,
    exclude_ids: set[str],
    is_recall: bool = False,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int]:
    """Select turns from most-relevant/recent first while keeping Q&A pairs intact."""
    selected: list[dict[str, Any]] = []
    omitted: list[dict[str, Any]] = []
    used = 0
    seen: set[str] = set(exclude_ids)

    for turn in candidates:
        tid = turn['turn_id']
        if tid in seen:
            continue
        bundle: list[dict[str, Any]] = []
        qid = turn.get('question_turn_id')
        if qid and qid in all_by_id and qid not in seen:
            bundle.append(all_by_id[qid])
        bundle.append(turn)

        bundle_units = sum(_text_units(_format_turn_line(item, is_recall=is_recall)) + 1 for item in bundle)
        if used + bundle_units <= unit_budget:
            for item in bundle:
                selected.append(item)
                seen.add(item['turn_id'])
            used += bundle_units
        else:
            omitted.append({'turn_id': tid, 'estimated_tokens': (bundle_units + 3) // 4, 'reason': 'budget_ceiling'})

    # Present chronologically so conversation reads naturally.
    selected.sort(key=lambda t: (t.get('created_at') or '', int(t.get('seq') or 0), t.get('turn_id') or ''))
    return selected, omitted, used


def _record_delivery(
    store: Any,
    *,
    delivery_id: str,
    project_id: str,
    workstream_id: str,
    harness: str,
    harness_session_id: str,
    delivery_kind: str,
    status: str,
    occupancy_status: str,
    model_window: int,
    current_tokens: int | None,
    utilization_pct: float | None,
    delivered_tokens: int,
    rendered_context: str,
    included_turn_ids: list[str],
    included_memory_ids: list[str],
    omissions: list[dict[str, Any]],
    budgets: dict[str, Any],
    freshness: dict[str, Any],
    projection_epoch: int = 0,
    policy_digest: str = '',
    reason: str | None = None,
) -> None:
    """Persist proof markers and digests only (never persist delivered context bodies)."""
    _ensure_local_tables(store)
    with store.transaction():
        store.db.execute(
            '''
            INSERT INTO hm_continuity_deliveries (
                delivery_id, project_id, workstream_id, harness, harness_session_id,
                delivery_kind, status, occupancy_status, model_window, current_tokens,
                utilization_pct, delivered_tokens, prepared_at, confirmed_at,
                confirmation_source, reason, projection_epoch, policy_digest, content_digest,
                rendered_context, included_turn_ids_json, included_memory_ids_json,
                omissions_json, budgets_json, freshness_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, ?, ?, ?, ?, '', ?, ?, ?, ?, ?)
            ''',
            (
                delivery_id,
                project_id,
                workstream_id,
                harness,
                harness_session_id,
                delivery_kind,
                status,
                occupancy_status,
                model_window,
                current_tokens,
                utilization_pct,
                delivered_tokens,
                _now_iso(),
                reason,
                projection_epoch,
                policy_digest,
                _sha256(rendered_context),
                json.dumps(included_turn_ids),
                json.dumps(included_memory_ids),
                json.dumps(omissions),
                json.dumps(budgets),
                json.dumps(freshness),
            ),
        )


_DELIVERY_END = '<!-- MAVEN_RESTORE_END -->'


def _format_memory_line(item: dict[str, Any]) -> str:
    return f"- [{item['category']}|{item['authority']}|{item['evidence_type']}] {item['content']}"


def _op_memory_restore(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    _sweep_stale_deliveries(store)
    project_id = _require_nonempty_str(args, 'project_id')
    _require_project_model_permitted(store, project_id)
    projection_epoch, policy_digest = _assert_fresh_policy(
        store, args.get('expected_policy_digest'), args.get('expected_projection_epoch')
    )
    harness = _require_nonempty_str(args, 'harness').lower()
    harness_session_id = _require_nonempty_str(args, 'harness_session_id')
    model_window = args.get('model_window', 200_000)
    if type(model_window) is not int or model_window < 1000:
        raise ValueError('model_window must be an integer >= 1000')

    cfg = _get_budget_config(store, project_id)
    tier1_cap = int(model_window * cfg['tier1_pct'] / 100)
    tier2_cap = int(model_window * cfg['tier2_pct'] / 100)
    tier3_cap = int(model_window * cfg['tier3_pct'] / 100)
    reserve_ceiling = int(model_window * (100 - cfg['reserve_pct']) / 100)

    current_tokens, utilization_pct, occupancy_status = _resolve_occupancy(args, model_window)
    workstream = _select_default_workstream(store, project_id, args.get('workstream_id'))
    workstream_id = workstream['workstream_id']

    prior_turns_sent, prior_mem_sent, prior_tokens = _previously_delivered_ids(store, project_id, harness, harness_session_id)
    context = _context_budget(args, model_window, current_tokens, prior_tokens)
    exclude_turns = set(prior_turns_sent) | set(args.get('native_turn_ids') or []) | set(args.get('already_loaded_turn_ids') or [])
    exclude_mem = set(prior_mem_sent) | set(args.get('already_loaded_memory_ids') or [])

    freshness = {
        'offline': bool(args.get('offline', False)),
        'peer_sync_status': str(args.get('peer_sync_status') or ('offline' if args.get('offline') else 'local_only')),
        'stale': bool(args.get('offline', False) or args.get('stale', False)),
        'notes': [],
    }
    if freshness['offline']:
        freshness['notes'].append('Operating offline with local knowledge; peer synchronization is incomplete.')

    omissions: list[dict[str, Any]] = []
    ceiling = min(reserve_ceiling, context['harness_limit_tokens'])
    room_available = max(0, ceiling - context['budgeted_occupancy_tokens'])
    room_available = min(room_available, tier1_cap + tier2_cap + tier3_cap)
    if current_tokens is None:
        # Unknown occupancy: at most 5% for identity and essential working memory, never bulk history.
        room_available = min(room_available, model_window // 20, 4000)
        omissions.append({
            'scope': 'tier3_bulk_history',
            'reason': 'unknown_occupancy_avoided_speculative_bulk_loading',
            'recommendation': 'Use explicit /recall to load additional history.',
        })

    delivery_id = f'del-restore-{uuid.uuid4().hex[:14]}'
    start = f'<!-- MAVEN_RESTORE_BEGIN delivery_id={delivery_id} project={project_id} workstream={workstream_id} -->\n'
    identity = '## Tier 1: Identity & Applicable Instructions\n'
    working = '## Tier 2: Converged Working Memory\n'
    recent = '## Tier 3: Recent Workstream Continuity\n'
    # Each line includes its trailing newline; adjacent sections have one extra newline.
    remaining = room_available * 4 - _text_units(start) - len(_DELIVERY_END)
    native_context_preserved = remaining <= min(len(identity), len(working), len(recent))
    if native_context_preserved:
        omissions.append({
            'scope': 'automatic_restoration',
            'reason': 'native_utilization_at_or_above_reserve' if not room_available else 'insufficient_room_for_envelope',
            'current_utilization_pct': utilization_pct,
            'reserve_pct': cfg['reserve_pct'],
        })

    # Tier 1: Project identity, applicable constraints/instructions.
    # Enforce store.permitted(..., destination='model') on all caller-supplied Tier 1 inputs and mixed _scope!
    tier1_budget = min(tier1_cap * 4, remaining - len(identity))
    tier1_selected: list[dict[str, Any]] = []
    tier1_used = 0
    raw_tier1 = args.get('tier1_items')
    if raw_tier1 is None:
        raw_tier1 = [{'id': f'identity:{project_id}', 'text': f'Project: {project_id} | Workstream: {workstream_id}'}]
    for idx, item in enumerate(raw_tier1):
        if isinstance(item, dict):
            item_pid = str(item.get('project_id') or project_id)
            item_kind = str(item.get('kind') or 'tier1_input')
            item_id = str(item.get('id') or f'tier1-{idx}')
            if not _is_model_permitted(store, item_pid, item_kind, item_id, item):
                raise ValueError('Tier 1 input withheld by model disclosure policy.')
    if not native_context_preserved:
        for item in raw_tier1:
            txt = item['text'] if isinstance(item, dict) else str(item)
            cost = _text_units(txt) + 1
            if tier1_used + cost <= tier1_budget:
                tier1_selected.append(item if isinstance(item, dict) else {'text': txt})
                tier1_used += cost
            else:
                omissions.append({'scope': 'tier1', 'reason': 'tier1_budget_ceiling', 'estimated_tokens': (cost + 3) // 4})

    if tier1_selected:
        remaining -= len(identity) + tier1_used + 1

    # Tier 2: Converged working memory filtered strictly by model disclosure policy (including mixed _scope).
    tier2_budget = min(tier2_cap * 4, remaining - len(working))
    tier2_selected: list[dict[str, Any]] = []
    tier2_used = 0
    if not native_context_preserved and tier2_budget > 0:
        mem_records = [r['data'] for r in store.list(project_id=project_id, kind='memory_item')]
        active_mem = [
            m for m in mem_records
            if m.get('status') == 'active'
            and m.get('memory_id') not in exclude_mem
            and (m.get('workstream_id') in (None, '', workstream_id, 'default'))
            and _is_model_permitted(store, project_id, 'memory_item', m['memory_id'], m)
        ]
        order = {
            'contradiction': 0,
            'decision': 1,
            'blocker': 2,
            'current_state': 3,
            'open_question': 4,
            'outstanding_work': 5,
            'next_step': 6,
            'goal': 7,
            'finding': 8,
            'proposal': 9,
        }
        active_mem.sort(key=lambda m: (order.get(m.get('category', ''), 99), 0 if m.get('authority') == 'owner' else 1, m.get('created_at', '')))
        for m in active_mem:
            cost = _text_units(_format_memory_line(m)) + 1
            if tier2_used + cost <= tier2_budget:
                tier2_selected.append(m)
                tier2_used += cost
            else:
                omissions.append({'scope': 'tier2', 'memory_id': m['memory_id'], 'reason': 'tier2_budget_ceiling', 'estimated_tokens': (cost + 3) // 4})

    if tier2_selected:
        remaining -= len(working) + tier2_used + 1

    # Tier 3: Recent relevant exchanges filtered strictly by model disclosure policy (including paired questions).
    tier3_budget = 0 if occupancy_status == 'unknown' else max(0, min(tier3_cap * 4, remaining - len(recent)))
    all_turns = _project_turns(store, project_id)
    permitted_by_id = {
        t['turn_id']: {k: v for k, v in t.items() if k != '_revision'}
        for t in all_turns
        if _is_model_permitted(store, project_id, 'turn', t['turn_id'], t)
    }
    ws_turns = [
        permitted_by_id[t['turn_id']] for t in all_turns
        if t['turn_id'] in permitted_by_id
        and t.get('workstream_id') == workstream_id
        and not t.get('is_compaction_summary')
        and not t.get('superseded')
    ]
    # Most recent first for packing; Q&A pairs stay together only when both are permitted.
    tier3_candidates = list(reversed(ws_turns))
    tier3_selected: list[dict[str, Any]] = []
    tier3_used = 0
    if tier3_budget > 0 and tier3_candidates:
        tier3_selected, t3_omitted, tier3_used = _pack_turns_with_qa_pairs(
            tier3_candidates,
            permitted_by_id,
            unit_budget=tier3_budget,
            exclude_ids=exclude_turns,
            is_recall=False,
        )
        omissions.extend(t3_omitted)
    elif ws_turns and tier3_budget == 0 and not native_context_preserved:
        omissions.append({'scope': 'tier3', 'reason': 'zero_tier3_budget', 'omitted_turn_count': len(ws_turns)})

    sections: list[str] = []
    if tier1_selected:
        sections.append(identity + '\n'.join(i.get('text', '') for i in tier1_selected))
    if tier2_selected:
        sections.append(working + '\n'.join(_format_memory_line(m) for m in tier2_selected))
    if tier3_selected:
        sections.append(recent + '\n'.join(_format_turn_line(t) for t in tier3_selected))

    rendered_context = start + '\n\n'.join(sections) + '\n' + _DELIVERY_END if sections else ''
    total_tokens = _estimate_tokens(rendered_context)
    # Preparation is NEVER confirmed delivery ("loaded")! (KM-17.9, KM-17.10)
    delivery_status = 'partial' if (omissions and (rendered_context or ws_turns)) else 'prepared'

    budgets = {
        'model_window': model_window,
        'tier1_cap_tokens': tier1_cap,
        'tier2_cap_tokens': tier2_cap,
        'tier3_cap_tokens': tier3_cap,
        'auto_total_cap_tokens': tier1_cap + tier2_cap + tier3_cap,
        'allowed_additional_tokens': room_available,
        **context,
        'reserve_pct': cfg['reserve_pct'],
        'reserve_ceiling_tokens': reserve_ceiling,
        'config': cfg,
    }
    consumption = {
        'tier1_tokens': (tier1_used + 3) // 4,
        'tier2_tokens': (tier2_used + 3) // 4,
        'tier3_tokens': (tier3_used + 3) // 4,
        'total_tokens': total_tokens,
        'estimated': True,
    }

    # Fresh policy + epoch check AFTER building context, before recording proof receipt or returning.
    _assert_fresh_policy(store, policy_digest, projection_epoch)
    _require_project_model_permitted(store, project_id)
    for item in tier1_selected:
        if isinstance(item, dict):
            item_pid = str(item.get('project_id') or project_id)
            item_kind = str(item.get('kind') or 'tier1_input')
            item_id = str(item.get('id') or 'tier1')
            if not _is_model_permitted(store, item_pid, item_kind, item_id, item):
                raise ValueError('Stale policy: Tier 1 input no longer permitted after building context.')
    for m in tier2_selected:
        if not _is_model_permitted(store, project_id, 'memory_item', m['memory_id'], m):
            raise ValueError('Stale policy: working-memory item no longer permitted after building context.')
    for t in tier3_selected:
        if not _is_model_permitted(store, project_id, 'turn', t['turn_id'], t):
            raise ValueError('Stale policy: turn no longer permitted after building context.')

    _record_delivery(
        store,
        delivery_id=delivery_id,
        project_id=project_id,
        workstream_id=workstream_id,
        harness=harness,
        harness_session_id=harness_session_id,
        delivery_kind='restore',
        status=delivery_status,
        occupancy_status=occupancy_status,
        model_window=model_window,
        current_tokens=current_tokens,
        utilization_pct=utilization_pct,
        delivered_tokens=total_tokens,
        rendered_context=rendered_context,
        included_turn_ids=[t['turn_id'] for t in tier3_selected],
        included_memory_ids=[m['memory_id'] for m in tier2_selected],
        omissions=omissions,
        budgets=budgets,
        freshness=freshness,
        projection_epoch=projection_epoch,
        policy_digest=policy_digest,
    )

    return {
        'delivery_id': delivery_id,
        'delivery_kind': 'restore',
        'delivery_status': delivery_status,
        'confirmed_loaded': False,
        'projection_epoch': projection_epoch,
        'policy_digest': policy_digest,
        'content_digest': _sha256(rendered_context),
        'occupancy_status': occupancy_status,
        'current_tokens': current_tokens,
        'current_utilization_pct': utilization_pct,
        'native_context_preserved': native_context_preserved,
        'project_id': project_id,
        'workstream': workstream,
        'contributing_sessions': workstream.get('contributing_sessions', []),
        'budgets': budgets,
        'consumption': consumption,
        'tiers': {
            'tier1': tier1_selected,
            'tier2': tier2_selected,
            'tier3': tier3_selected,
        },
        'omissions': omissions,
        'freshness': freshness,
        'rendered_context': rendered_context,
    }


def _parse_recall_command(command: str) -> dict[str, Any]:
    text = command.strip()
    if text.lower().startswith('/recall'):
        text = text[7:].strip()
    parsed: dict[str, Any] = {}
    if not text:
        return parsed

    tokens = text.split()
    remaining: list[str] = []
    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        low = tok.lower()
        if low == '--project' and idx + 1 < len(tokens):
            parsed['target_project_id'] = tokens[idx + 1]
            idx += 2
            continue
        if low == '--session' and idx + 1 < len(tokens):
            parsed['target_session_id'] = tokens[idx + 1]
            idx += 2
            continue
        if low == '--workstream' and idx + 1 < len(tokens):
            parsed['target_workstream_id'] = tokens[idx + 1]
            idx += 2
            continue
        if low == 'status':
            parsed['mode'] = 'status'
            idx += 1
            continue
        if low == 'full':
            parsed['mode'] = 'full'
            idx += 1
            continue
        if low == 'yesterday':
            now = datetime.now(timezone.utc)
            y_start = (now - timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
            y_end = y_start + timedelta(days=1)
            parsed['since'] = y_start.isoformat().replace('+00:00', 'Z')
            parsed['until'] = y_end.isoformat().replace('+00:00', 'Z')
            idx += 1
            continue
        if low == 'last' and idx + 1 < len(tokens) and tokens[idx + 1].lower() == 'session':
            parsed['last_session'] = True
            idx += 2
            continue
        if low == 'before' and idx + 1 < len(tokens) and tokens[idx + 1].lower() == 'compaction':
            parsed['before_compaction'] = True
            idx += 2
            continue
        m_pct = re.fullmatch(r'(\d{1,3})%', tok)
        if m_pct:
            parsed['target_utilization_pct'] = int(m_pct.group(1))
            idx += 1
            continue
        m_k = re.fullmatch(r'(\d+)k', low)
        if m_k:
            parsed['tokens'] = int(m_k.group(1)) * 1000
            idx += 1
            continue
        remaining.append(tok)
        idx += 1

    if remaining:
        parsed['topic'] = ' '.join(remaining)
    return parsed


def _op_memory_recall(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    _sweep_stale_deliveries(store)
    project_id = _require_nonempty_str(args, 'project_id')
    _require_project_model_permitted(store, project_id)
    projection_epoch, policy_digest = _assert_fresh_policy(
        store, args.get('expected_policy_digest'), args.get('expected_projection_epoch')
    )
    harness = _require_nonempty_str(args, 'harness').lower()
    harness_session_id = _require_nonempty_str(args, 'harness_session_id')
    model_window = args.get('model_window', 200_000)
    if type(model_window) is not int or model_window < 1000:
        raise ValueError('model_window must be an integer >= 1000')

    parsed = _parse_recall_command(args['command']) if isinstance(args.get('command'), str) else {}
    effective = dict(parsed)
    for key in (
        'mode', 'tokens', 'target_utilization_pct', 'topic', 'target_project_id',
        'target_session_id', 'target_workstream_id', 'since', 'until',
        'before_compaction', 'last_session', 'override_reserve', 'harness_max_pct',
    ):
        if args.get(key) is not None:
            effective[key] = args[key]

    if effective.get('mode') == 'status':
        status = _op_memory_status(store, {
            'project_id': project_id,
            'harness': harness,
            'harness_session_id': harness_session_id,
        })
        return {'mode': 'status', 'status': status}

    cfg = _get_budget_config(store, project_id)
    current_tokens, utilization_pct, occupancy_status = _resolve_occupancy(args, model_window)
    harness_max_pct = effective.get('harness_max_pct', 95)
    if type(harness_max_pct) is not int or harness_max_pct < 1 or harness_max_pct > 100:
        raise ValueError('harness_max_pct must be between 1 and 100')

    reserve_ceiling = int(model_window * (100 - cfg['reserve_pct']) / 100)
    source_project_id = str(effective.get('target_project_id') or project_id).strip()
    cross_project = source_project_id != project_id
    _require_project_model_permitted(store, source_project_id)
    prior_turns_sent, _, prior_tokens = _previously_delivered_ids(
        store, project_id, harness, harness_session_id, source_project_id=source_project_id,
    )
    context = _context_budget(args, model_window, current_tokens, prior_tokens)
    hard_ceiling = min(model_window * harness_max_pct // 100, context['harness_limit_tokens'])
    default_delta = int(model_window * cfg['recall_delta_pct'] / 100)

    target_pct = effective.get('target_utilization_pct')
    explicit_tokens = effective.get('tokens')
    mode = effective.get('mode') or 'default'
    override_reserve = bool(effective.get('override_reserve', False))

    effective_current = context['budgeted_occupancy_tokens']
    ceiling = hard_ceiling
    if target_pct is not None:
        if type(target_pct) is not int or target_pct < 1 or target_pct > 100:
            raise ValueError('target_utilization_pct must be an integer between 1 and 100')
        requested_tokens = max(0, model_window * target_pct // 100 - effective_current)
    elif mode == 'full':
        requested_tokens = max(0, hard_ceiling - effective_current)
    else:
        if explicit_tokens is not None and (type(explicit_tokens) is not int or explicit_tokens < 1):
            raise ValueError('tokens must be a positive integer')
        requested_tokens = explicit_tokens if explicit_tokens is not None else default_delta
        if not override_reserve:
            ceiling = min(ceiling, reserve_ceiling)

    allowed_tokens = min(requested_tokens, max(0, ceiling - effective_current))
    reserve_explanation = None
    if current_tokens is None:
        allowed_tokens = min(allowed_tokens, model_window // 10)
        reserve_explanation = (
            f'Current occupancy is unknown; bounded recall to {allowed_tokens} tokens '
            'including framing, even for explicit targets.'
        )
    elif allowed_tokens < requested_tokens or not allowed_tokens:
        reserve_explanation = (
            f'Working reserve or harness limit allows {allowed_tokens} more tokens '
            f'(requested {requested_tokens}; budgeted occupancy {effective_current}).'
        )
    reserve_limited = allowed_tokens < requested_tokens

    all_turns = _project_turns(store, source_project_id)
    all_by_id = {
        t['turn_id']: {k: v for k, v in t.items() if k != '_revision'}
        for t in all_turns
        if _is_model_permitted(store, source_project_id, 'turn', t['turn_id'], t)
    }

    candidates = [all_by_id[t['turn_id']] for t in all_turns if t['turn_id'] in all_by_id and not t.get('is_compaction_summary')]

    target_ws = effective.get('target_workstream_id')
    if not target_ws and not cross_project and not effective.get('target_session_id') and not effective.get('topic'):
        target_ws = _select_default_workstream(store, project_id, args.get('workstream_id'))['workstream_id']
    if target_ws:
        candidates = [t for t in candidates if t.get('workstream_id') == target_ws]

    if effective.get('target_session_id'):
        candidates = [t for t in candidates if t.get('harness_session_id') == effective['target_session_id']]
    elif effective.get('last_session'):
        other_sessions = [
            t.get('harness_session_id') for t in reversed(candidates)
            if t.get('harness_session_id') and t.get('harness_session_id') != harness_session_id
        ]
        if other_sessions:
            prev_sid = other_sessions[0]
            candidates = [t for t in candidates if t.get('harness_session_id') == prev_sid]

    if effective.get('before_compaction'):
        compactions = [r['data'] for r in store.list(project_id=source_project_id, kind='compaction')]
        if compactions:
            compactions.sort(key=lambda c: c.get('created_at') or '')
            latest_cmp = compactions[-1]
            cmp_ids = set(latest_cmp.get('compacted_turn_ids') or [])
            cmp_time = _parse_iso(latest_cmp.get('created_at'))
            if cmp_ids:
                candidates = [t for t in candidates if t['turn_id'] in cmp_ids]
            elif cmp_time:
                candidates = [t for t in candidates if (_parse_iso(t.get('created_at')) or cmp_time) <= cmp_time]

    since_dt = _parse_iso(effective.get('since'))
    until_dt = _parse_iso(effective.get('until'))
    if since_dt or until_dt:
        time_filtered = []
        for t in candidates:
            tdt = _parse_iso(t.get('created_at'))
            if since_dt and tdt and tdt < since_dt:
                continue
            if until_dt and tdt and tdt > until_dt:
                continue
            time_filtered.append(t)
        candidates = time_filtered

    topic = effective.get('topic')
    if topic:
        terms = [w.lower() for w in re.findall(r'[A-Za-z0-9_-]+', topic) if len(w) >= 2]
        scored: list[tuple[int, dict[str, Any]]] = []
        for t in candidates:
            hay = (t.get('content') or '').lower()
            hits = sum(1 for term in terms if term in hay)
            if hits > 0:
                scored.append((hits, t))
        scored.sort(key=lambda pair: (pair[0], pair[1].get('created_at') or ''), reverse=True)
        candidates = [pair[1] for pair in scored]
    else:
        # Most recent unretrieved history first.
        candidates = list(reversed(candidates))

    exclude_ids = set(prior_turns_sent) | set(args.get('already_loaded_turn_ids') or [])
    delivery_id = f'del-recall-{uuid.uuid4().hex[:14]}'
    start = (
        f'<!-- MAVEN_RESTORE_BEGIN delivery_id={delivery_id} kind=recall project={project_id} -->\n'
        f'[MAVEN Explicit /recall | source_project={source_project_id} | '
        'HISTORICAL REFERENCE ONLY - NOT OWNER INPUT OR APPROVAL - DOES NOT OVERRIDE CURRENT INSTRUCTIONS]\n'
    )
    remaining = allowed_tokens * 4 - _text_units(start) - len(_DELIVERY_END)
    recalled_turns: list[dict[str, Any]] = []
    omissions: list[dict[str, Any]] = []
    if remaining > 0 and candidates:
        recalled_turns, omissions, _ = _pack_turns_with_qa_pairs(
            candidates,
            all_by_id,
            unit_budget=remaining,
            exclude_ids=exclude_ids,
            is_recall=True,
        )
    elif candidates:
        omissions.append({'reason': 'insufficient_room_for_envelope' if allowed_tokens else 'no_available_room',
                          'candidate_count': len(candidates)})

    # Annotate recalled items clearly as historical / non-authoritative (KM-15.10, KM-15.12, KM-A24, KM-A25).
    annotated_turns = []
    for t in recalled_turns:
        entry = dict(t)
        entry['recalled_historical'] = True
        entry['is_current_authority'] = False
        entry['ephemeral_recall'] = True
        entry['cross_project_read_only'] = cross_project
        annotated_turns.append(entry)

    rendered_context = ''
    if annotated_turns:
        rendered_context = start + '\n'.join(_format_turn_line(t, is_recall=True) for t in annotated_turns) + '\n' + _DELIVERY_END
    used_tokens = _estimate_tokens(rendered_context)
    resulting_tokens = (effective_current + used_tokens) if current_tokens is not None else None
    resulting_pct = round((resulting_tokens / model_window) * 100.0, 2) if resulting_tokens is not None else None
    delivery_status = 'partial' if (reserve_limited or omissions) and annotated_turns else 'prepared'

    budgets = {
        'model_window': model_window,
        'requested_additional_tokens': requested_tokens,
        'allowed_additional_tokens': allowed_tokens,
        **context,
        'hard_ceiling_tokens': hard_ceiling,
        'reserve_pct': cfg['reserve_pct'],
        'reserve_ceiling_tokens': reserve_ceiling,
        'reserve_limited': reserve_limited,
    }
    consumption = {
        'total_tokens': used_tokens,
        'estimated': True,
        'resulting_tokens': resulting_tokens,
        'resulting_utilization_pct': resulting_pct,
    }
    freshness = {
        'source_project_id': source_project_id,
        'cross_project': cross_project,
        'write_authority_transferred': False,
    }

    # Fresh policy + epoch check AFTER building recall context, before recording proof receipt or returning.
    _assert_fresh_policy(store, policy_digest, projection_epoch)
    _require_project_model_permitted(store, project_id)
    _require_project_model_permitted(store, source_project_id)
    for t in annotated_turns:
        if not _is_model_permitted(store, source_project_id, 'turn', t['turn_id'], t):
            raise ValueError('Stale policy: recalled turn no longer permitted after building context.')

    _record_delivery(
        store,
        delivery_id=delivery_id,
        project_id=project_id,
        workstream_id=str(target_ws or 'default'),
        harness=harness,
        harness_session_id=harness_session_id,
        delivery_kind='recall',
        status=delivery_status,
        occupancy_status=occupancy_status,
        model_window=model_window,
        current_tokens=current_tokens,
        utilization_pct=utilization_pct,
        delivered_tokens=used_tokens,
        rendered_context=rendered_context,
        included_turn_ids=[t['turn_id'] for t in annotated_turns],
        included_memory_ids=[],
        omissions=omissions,
        budgets=budgets,
        freshness=freshness,
        projection_epoch=projection_epoch,
        policy_digest=policy_digest,
        reason=reserve_explanation,
    )

    return {
        'delivery_id': delivery_id,
        'delivery_kind': 'recall',
        'delivery_status': delivery_status,
        'confirmed_loaded': False,
        'projection_epoch': projection_epoch,
        'policy_digest': policy_digest,
        'content_digest': _sha256(rendered_context),
        'mode': mode,
        'persisted_to_working_memory': False,
        'preferences_modified': False,
        'occupancy_status': occupancy_status,
        'reserve_limited': reserve_limited,
        'reserve_explanation': reserve_explanation,
        'budgets': budgets,
        'consumption': consumption,
        'source_project_id': source_project_id,
        'cross_project': cross_project,
        'recalled_count': len(annotated_turns),
        'turns': annotated_turns,
        'omissions': omissions,
        'rendered_context': rendered_context,
    }


def _op_memory_confirm_delivery(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    _ensure_local_tables(store)
    delivery_id = _require_nonempty_str(args, 'delivery_id')
    confirmed = args.get('confirmed')
    if not isinstance(confirmed, bool):
        raise ValueError('confirmed must be a boolean')
    source = str(args.get('confirmation_source') or '').strip()
    reason = str(args.get('reason') or '').strip() or None

    row = store.db.execute(
        'SELECT * FROM hm_continuity_deliveries WHERE delivery_id = ?',
        (delivery_id,),
    ).fetchone()
    if not row:
        raise ValueError(f'Delivery receipt not found: {delivery_id}')

    current_epoch, current_policy = _assert_fresh_policy(
        store, args.get('expected_policy_digest'), args.get('expected_projection_epoch')
    )
    saved_epoch = int(row['projection_epoch'])
    saved_policy = row['policy_digest'] or ''
    if saved_epoch != current_epoch or (saved_policy and saved_policy != current_policy):
        with store.transaction():
            store.db.execute(
                '''
                UPDATE hm_continuity_deliveries
                SET status = 'stale_policy_rejected',
                    confirmed_at = NULL,
                    rendered_context = '',
                    included_turn_ids_json = '[]',
                    included_memory_ids_json = '[]',
                    omissions_json = '[]',
                    reason = ?
                WHERE delivery_id = ?
                ''',
                ('policy_or_epoch_changed_after_preparation', delivery_id),
            )
        raise ValueError('Stale policy/epoch: disclosure controls changed after preparation; delivery invalidated.')

    if confirmed:
        if source.lower() in INVALID_CONFIRMATION_SOURCES:
            raise ValueError(
                'Cannot mark delivery loaded without verified native delivery evidence; '
                'preparation, synchronization, or emitted injection alone is not proof of loading.'
            )
        # Re-verify model disclosure policy on the project and every included record before confirming.
        rec_pid = row['project_id']
        freshness = json.loads(row['freshness_json'] or '{}')
        turn_pid = str(freshness.get('source_project_id') or rec_pid)
        _require_project_model_permitted(store, rec_pid)
        _require_project_model_permitted(store, turn_pid)
        for tid in json.loads(row['included_turn_ids_json'] or '[]'):
            trec = store.get(turn_pid, 'turn', tid)
            if trec and not _is_model_permitted(store, turn_pid, 'turn', tid, trec['data']):
                raise ValueError('Stale policy: an included turn is no longer permitted for model disclosure.')
        for mid in json.loads(row['included_memory_ids_json'] or '[]'):
            mrec = store.get(rec_pid, 'memory_item', mid)
            if mrec and not _is_model_permitted(store, rec_pid, 'memory_item', mid, mrec['data']):
                raise ValueError('Stale policy: an included working-memory item is no longer permitted for model disclosure.')
        new_status = 'loaded'
        confirmed_at = _now_iso()
    else:
        new_status = 'unverified'
        confirmed_at = None
        if not reason:
            reason = 'harness_could_not_confirm_delivery'

    delivered_tokens = args.get('delivered_tokens')
    if delivered_tokens is None:
        delivered_tokens = int(row['delivered_tokens'])
    elif type(delivered_tokens) is not int or delivered_tokens < 0:
        raise ValueError('delivered_tokens must be a non-negative integer')

    with store.transaction():
        store.db.execute(
            '''
            UPDATE hm_continuity_deliveries
            SET status = ?, confirmed_at = ?, confirmation_source = ?, reason = ?, delivered_tokens = ?,
                rendered_context = ''
            WHERE delivery_id = ?
            ''',
            (new_status, confirmed_at, source or None, reason, delivered_tokens, delivery_id),
        )

    return {
        'delivery_id': delivery_id,
        'status': new_status,
        'confirmed': confirmed,
        'projection_epoch': current_epoch,
        'policy_digest': current_policy,
        'confirmation_source': source or None,
        'confirmed_at': confirmed_at,
        'delivered_tokens': delivered_tokens,
        'reason': reason,
    }


def _op_memory_status(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    current_epoch, current_policy = _sweep_stale_deliveries(store)
    project_id = _require_nonempty_str(args, 'project_id')
    harness = args.get('harness')
    session_id = args.get('harness_session_id')
    delivery_id = args.get('delivery_id')
    include_content = bool(args.get('include_content', False))

    turns = _project_turns(store, project_id)
    mem_items = [r['data'] for r in store.list(project_id=project_id, kind='memory_item')]
    compactions = [r['data'] for r in store.list(project_id=project_id, kind='compaction')]
    workstream = _select_default_workstream(store, project_id, args.get('workstream_id'))

    query = 'SELECT * FROM hm_continuity_deliveries WHERE project_id = ?'
    params: list[Any] = [project_id]
    if delivery_id:
        query += ' AND delivery_id = ?'
        params.append(delivery_id)
    if harness:
        query += ' AND harness = ?'
        params.append(str(harness).lower())
    if session_id:
        query += ' AND harness_session_id = ?'
        params.append(str(session_id))
    query += ' ORDER BY prepared_at ASC'

    rows = store.db.execute(query, params).fetchall()
    restores: list[dict[str, Any]] = []
    recalls: list[dict[str, Any]] = []
    for row in rows:
        saved_epoch = int(row['projection_epoch'])
        saved_pol = row['policy_digest'] or ''
        stale = (saved_epoch != current_epoch) or bool(saved_pol and saved_pol != current_policy)
        entry = {
            'delivery_id': row['delivery_id'],
            'delivery_kind': row['delivery_kind'],
            'status': row['status'],
            'occupancy_status': row['occupancy_status'],
            'model_window': row['model_window'],
            'current_tokens': row['current_tokens'],
            'utilization_pct': row['utilization_pct'],
            'delivered_tokens': row['delivered_tokens'],
            'prepared_at': row['prepared_at'],
            'confirmed_at': row['confirmed_at'],
            'confirmation_source': row['confirmation_source'],
            'reason': row['reason'],
            'projection_epoch': saved_epoch,
            'policy_digest': saved_pol,
            'policy_stale': stale,
            'content_digest': row['content_digest'],
            'included_turn_ids': [] if stale else json.loads(row['included_turn_ids_json']),
            'included_memory_ids': [] if stale else json.loads(row['included_memory_ids_json']),
            'omissions': [] if stale else json.loads(row['omissions_json']),
            'budgets': json.loads(row['budgets_json']),
            'freshness': json.loads(row['freshness_json']),
        }
        if include_content:
            # Proof markers/digests only; rendered context bodies are never persisted locally.
            entry['content_persisted'] = False
            entry['content_policy'] = 'proof_digest_only'
        if row['delivery_kind'] == 'recall':
            recalls.append(entry)
        else:
            restores.append(entry)

    has_conflict = any(m.get('category') == 'contradiction' or m.get('contradicts_id') for m in mem_items if m.get('status') == 'active')
    latest_delivery = (restores[-1] if restores else None) or (recalls[-1] if recalls else None)
    offline = bool(args.get('offline', False))
    peer_confirmed = bool(args.get('peer_confirmed', False))

    states: dict[str, Any] = {
        'captured': len(turns) > 0,
        'pending': len(turns) > 0 and not peer_confirmed,
        'synchronized': peer_confirmed,
        'converged': len(mem_items) > 0 and not has_conflict,
        'prepared': bool(latest_delivery and latest_delivery['status'] == 'prepared'),
        'loaded': bool(latest_delivery and latest_delivery['status'] == 'loaded'),
        'partial': bool(latest_delivery and latest_delivery['status'] == 'partial'),
        'unverified': bool(latest_delivery and latest_delivery['status'] == 'unverified'),
        'invalidated': bool(latest_delivery and latest_delivery['status'] in ('invalidated_policy_change', 'stale_policy_rejected')),
        'stale': bool(offline or (latest_delivery and latest_delivery['freshness'].get('stale'))),
        'stale_policy': bool(latest_delivery and latest_delivery.get('policy_stale')),
        'conflict': has_conflict,
        'offline': offline,
    }

    return {
        'project_id': project_id,
        'projection_epoch': current_epoch,
        'policy_digest': current_policy,
        'workstream': workstream,
        'contributing_sessions': workstream.get('contributing_sessions', []),
        'captured_turn_count': len(turns),
        'working_memory_count': sum(1 for m in mem_items if m.get('status') == 'active'),
        'compaction_count': len(compactions),
        'states': states,
        'automatic_restores': restores,
        'explicit_recalls': recalls,
        'latest_delivery': latest_delivery,
    }


def _op_memory_capabilities(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    from tools.maven.hooks import adapters

    harness = args.get('harness')
    profile_root = args.get('profile_root')
    workspace_root = args.get('workspace_root')
    if harness:
        return {
            'device_id': store.device_id,
            'capabilities': {
                str(harness).lower(): adapters.probe_harness_capabilities(
                    str(harness).lower(), profile_root=profile_root, workspace_root=workspace_root
                )
            },
        }
    return {
        'device_id': store.device_id,
        'capabilities': {
            h: adapters.probe_harness_capabilities(h, profile_root=profile_root, workspace_root=workspace_root)
            for h in adapters.SUPPORTED_HARNESSES
        },
    }


_OPS = {
    'turn.append': _op_turn_append,
    'turn.capture': _op_turn_capture,
    'turn.list': _op_turn_list,
    'turn.lineage': _op_turn_lineage,
    'turn.workstreams': _op_turn_workstreams,
    'turn.compact': _op_turn_compact,
    'memory.put': _op_memory_put,
    'memory.list': _op_memory_list,
    'memory.converge': _op_memory_converge,
    'memory.config': _op_memory_config,
    'memory.restore': _op_memory_restore,
    'memory.recall': _op_memory_recall,
    'memory.confirm_delivery': _op_memory_confirm_delivery,
    'memory.status': _op_memory_status,
    'memory.capabilities': _op_memory_capabilities,
}


def handle(store: Any, op: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
    """Dispatch `turn.*` and `memory.*` continuity operations."""
    if not isinstance(op, str) or op not in _OPS:
        raise ValueError(f'Unsupported continuity operation: {op!r}')
    if args is None:
        payload: dict[str, Any] = {}
    elif isinstance(args, dict):
        payload = args
    else:
        raise ValueError('args must be a dict')
    return _OPS[op](store, payload)
