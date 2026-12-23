"""Shared skill catalog (`skill.*`) and context/instruction rules (`rule.*`).

Implements SM-01..13 and CI-01..14 against the frozen MAVEN Store interface:
- Replicated domain records (`skill`, `skill_recommendation`, `rule`,
  `shared_context`, `rule_conflict_resolution`, `rule_recommendation`) are
  persisted exclusively through `store.put(...)`.
- Strictly local state (installed skill integrity/health snapshots, session
  activation deduplication, instruction delivery confirmation) lives in `store.db`.
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
from typing import Any
import uuid


GLOBAL_PROJECT_ID = '_global'

SKILL_CLASSIFICATIONS = {'public', 'private', 'project'}
SKILL_SCOPES = {'core', 'global', 'domain', 'project', 'personal'}
SKILL_STATUSES = {'active', 'development', 'retired'}
SKILL_REC_KINDS = {'new_skill', 'enhance_skill', 'generalize_skill', 'consolidate_skills', 'fix_deficiency'}
REC_DECISIONS = {'accept', 'reject', 'defer'}

RULE_CLASSIFICATIONS = {'preference', 'instruction', 'protected_constraint'}
RULE_SCOPES = {'global', 'organization', 'project', 'domain', 'workstream', 'role', 'machine', 'session', 'task'}
RULE_STATUSES = {'proposed', 'active', 'disabled', 'expired', 'superseded'}
UNTRUSTED_ORIGINS = {'email', 'external_document', 'historical_transcript', 'untrusted', 'agent_inference'}
SHARED_CONTEXT_CATEGORIES = {
    'professional', 'communication', 'technical', 'operating',
    'environmental', 'scheduling', 'presentation', 'terminology',
}
CONFIDENTIALITY_LEVELS = {'internal', 'private', 'external_safe'}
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

_SLUG_RE = re.compile(r'^[a-z0-9][a-z0-9._-]{0,79}$')
_SECRET_SCAN_RE = re.compile(
    r'(?:-----BEGIN (?:[A-Z0-9 ]* )?PRIVATE KEY-----|'
    r'\b(?:sk-(?:ant-|proj-|live-|test-)?[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|'
    r'github_pat_[A-Za-z0-9_]{20,}|xox[baprs]-[A-Za-z0-9-]{16,}|(?:AKIA|ASIA)[0-9A-Z]{16}|AIza[0-9A-Za-z_-]{35})\b|'
    r'\bBearer\s+[A-Za-z0-9._~+/=-]{12,}|'
    r'\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b|'
    r'(?i:\b(?:password|passwd|api[_-]?key|client[_-]?secret|access[_-]?token|private[_-]?key)\s*[:=]\s*["\']?[^\s"\',;]{6,}))'
)

# Scope inheritance hierarchy: scopes in STRICT_CHAIN have a strict parent->child relation.
# Peer scopes (domain, role, machine) outrank global, are outranked by session/task/workstream,
# and conflict with each other or with project/organization on the same topic unless resolved.
_SCOPE_RANK: dict[str, int] = {
    'global': 20,
    'organization': 50,
    'project': 60,
    'domain': 55,
    'role': 55,
    'machine': 55,
    'workstream': 70,
    'session': 80,
    'task': 90,
}

_STRICT_ANCESTORS: dict[str, set[str]] = {
    'global': set(),
    'organization': {'global'},
    'project': {'global', 'organization'},
    'domain': {'global'},
    'role': {'global'},
    'machine': {'global'},
    'workstream': {'global', 'organization', 'project', 'domain', 'role', 'machine'},
    'session': {'global', 'organization', 'project', 'domain', 'role', 'machine', 'workstream'},
    'task': {'global', 'organization', 'project', 'domain', 'role', 'machine', 'workstream', 'session'},
}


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


def _estimate_tokens(text: str) -> int:
    if not text:
        return 0
    return max(1, (len(text) + 3) // 4)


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


def _reject_secrets(text: str, label: str) -> None:
    if text and _SECRET_SCAN_RE.search(text):
        raise ValueError(f'{label} must not contain credentials or secret values')


def _policy_digest(store: Any) -> str:
    controls = store.controls() if hasattr(store, 'controls') else []
    return _sha256(json.dumps(controls, sort_keys=True, separators=(',', ':')))


def _assert_fresh_policy(store: Any, expected_digest: str | None) -> str:
    current = _policy_digest(store)
    if expected_digest is not None:
        if not isinstance(expected_digest, str) or expected_digest != current:
            raise ValueError('Stale policy: disclosure controls changed; re-evaluate before continuing.')
    return current


def _is_model_permitted(
    store: Any,
    project_id: str,
    kind: str,
    record_id: str,
    data: dict[str, Any] | None = None,
) -> bool:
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


def _ensure_local_tables(store: Any) -> None:
    with store.transaction():
        store.db.execute(
            '''
            CREATE TABLE IF NOT EXISTS hm_skill_installs (
                skill_id TEXT NOT NULL,
                harness TEXT NOT NULL,
                profile_root TEXT NOT NULL,
                installed_version TEXT,
                active_version TEXT,
                installed_sha256 TEXT,
                expected_sha256 TEXT,
                drift_status TEXT NOT NULL,
                restart_required INTEGER NOT NULL DEFAULT 0,
                locally_modified INTEGER NOT NULL DEFAULT 0,
                auth_status TEXT NOT NULL DEFAULT 'unknown',
                operational_verified INTEGER NOT NULL DEFAULT 0,
                details_json TEXT NOT NULL,
                checked_at TEXT NOT NULL,
                PRIMARY KEY (skill_id, harness, profile_root)
            )
            '''
        )
        store.db.execute(
            '''
            CREATE TABLE IF NOT EXISTS hm_skill_activations (
                project_id TEXT NOT NULL,
                harness TEXT NOT NULL,
                harness_session_id TEXT NOT NULL,
                skill_id TEXT NOT NULL,
                version TEXT NOT NULL,
                content_sha256 TEXT NOT NULL,
                activated_at TEXT NOT NULL,
                PRIMARY KEY (project_id, harness, harness_session_id, skill_id)
            )
            '''
        )
        store.db.execute(
            '''
            CREATE TABLE IF NOT EXISTS hm_rule_deliveries (
                delivery_id TEXT PRIMARY KEY,
                project_id TEXT NOT NULL,
                harness TEXT NOT NULL,
                harness_session_id TEXT NOT NULL,
                status TEXT NOT NULL,
                policy_digest TEXT NOT NULL DEFAULT '',
                effective_digest TEXT NOT NULL,
                rule_versions_json TEXT NOT NULL,
                prepared_at TEXT NOT NULL,
                confirmed_at TEXT,
                confirmation_source TEXT,
                reason TEXT
            )
            '''
        )
        cols = {row[1] for row in store.db.execute('PRAGMA table_info(hm_rule_deliveries)').fetchall()}
        if 'policy_digest' not in cols:
            store.db.execute("ALTER TABLE hm_rule_deliveries ADD COLUMN policy_digest TEXT NOT NULL DEFAULT ''")


# ---------------------------------------------------------------------------
# Skill helpers & operations (SM-01..13)
# ---------------------------------------------------------------------------

def _all_skill_records(store: Any) -> list[dict[str, Any]]:
    return [r for r in store.list(project_id=None, kind='skill') if isinstance(r.get('data'), dict)]


def _find_skill_record(store: Any, skill_id: str, project_id: str | None = None) -> dict[str, Any] | None:
    if project_id:
        rec = store.get(project_id, 'skill', skill_id)
        if rec:
            return rec
    rec = store.get(GLOBAL_PROJECT_ID, 'skill', skill_id)
    if rec:
        return rec
    for candidate in _all_skill_records(store):
        if candidate['id'] == skill_id:
            if project_id is None or candidate['project_id'] in (GLOBAL_PROJECT_ID, project_id):
                return candidate
    return None


def _skill_content_digest(instructions: str, files: dict[str, str]) -> str:
    payload = json.dumps({'instructions': instructions, 'files': files}, sort_keys=True, separators=(',', ':'))
    return _sha256(payload)


def _validate_public_skill_boundary(store: Any, classification: str, scope: str, instructions: str, dependencies: dict[str, Any]) -> None:
    _reject_secrets(instructions, 'skill instructions')
    if classification == 'public':
        if scope == 'project':
            raise ValueError('Public skills cannot use project-specific scope')
        req_deps = dependencies.get('skills') or dependencies.get('supporting_skills') or []
        for dep_id in req_deps:
            dep = _find_skill_record(store, str(dep_id))
            if dep and dep['data'].get('classification') != 'public':
                raise ValueError(
                    f'Public skill cannot depend on non-public skill {dep_id!r} '
                    f'({dep["data"].get("classification")})'
                )


def _skill_summary(data: dict[str, Any], *, project_id: str | None = None) -> dict[str, Any]:
    """Lightweight discoverable catalog entry (excludes full instructions body, SM-03.1)."""
    preferred = bool(project_id and project_id in (data.get('preferred_projects') or []))
    return {
        'skill_id': data['skill_id'],
        'name': data['name'],
        'description': data['description'],
        'version': data['version'],
        'published_version': data.get('published_version'),
        'classification': data['classification'],
        'scope': data['scope'],
        'project_id': data.get('project_id'),
        'preferred_for_project': preferred,
        'status': data['status'],
        'domains': data.get('domains', []),
        'tags': data.get('tags', []),
        'activation_criteria': data.get('activation_criteria'),
        'compatibility': data.get('compatibility', {}),
        'dependencies': data.get('dependencies', {}),
        'permissions': data.get('permissions', []),
        'content_sha256': data.get('content_sha256'),
    }


def _op_skill_register(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    skill_id = _require_nonempty_str(args, 'skill_id').lower()
    if not _SLUG_RE.fullmatch(skill_id):
        raise ValueError(f'Invalid skill_id slug: {skill_id!r}')
    name = _require_nonempty_str(args, 'name')
    description = _require_nonempty_str(args, 'description')
    version = _require_nonempty_str(args, 'version')
    classification = str(args.get('classification') or 'public').strip().lower()
    if classification not in SKILL_CLASSIFICATIONS:
        raise ValueError(f'Unsupported skill classification: {classification}')
    scope = str(args.get('scope') or ('project' if classification == 'project' else 'global')).strip().lower()
    if scope not in SKILL_SCOPES:
        raise ValueError(f'Unsupported skill scope: {scope}')
    status = str(args.get('status') or 'development').strip().lower()
    if status not in SKILL_STATUSES:
        raise ValueError(f'Unsupported skill status: {status}')

    if scope == 'project' or classification == 'project':
        target_project = _require_nonempty_str(args, 'project_id')
    else:
        target_project = GLOBAL_PROJECT_ID

    instructions = str(args.get('instructions') or '')
    files = dict(args.get('files') or {})
    dependencies = dict(args.get('dependencies') or {})
    compatibility = dict(args.get('compatibility') or {'harnesses': ['omp', 'agy']})
    permissions = list(args.get('permissions') or [])

    _reject_secrets(description, 'skill description')
    _validate_public_skill_boundary(store, classification, scope, instructions, dependencies)

    existing = _find_skill_record(store, skill_id, project_id=target_project if target_project != GLOBAL_PROJECT_ID else None)
    if existing:
        old_class = existing['data'].get('classification')
        # Promotion across classification boundaries requires explicit owner approval (SM-05.8).
        if old_class != classification and not bool(args.get('owner_approved', False)):
            raise ValueError(
                f'Promoting skill {skill_id!r} from {old_class!r} to {classification!r} requires owner_approved=True.'
            )
        # Developing/modifying an existing skill requires owner direction (SM-11.1, SM-11.10).
        if args.get('owner_directed') is False:
            raise ValueError('Agents cannot modify existing skills without explicit owner direction.')
    else:
        if args.get('owner_directed') is False:
            raise ValueError('Agents cannot develop new skills autonomously without explicit owner direction.')

    now = _now_iso()
    digest = _skill_content_digest(instructions, files)
    data = {
        'skill_id': skill_id,
        'name': name,
        'description': description,
        'version': version,
        'source': str(args.get('source') or 'local-catalog'),
        'classification': classification,
        'scope': scope,
        'project_id': target_project if target_project != GLOBAL_PROJECT_ID else None,
        'preferred_projects': list(args.get('preferred_projects') or (existing['data'].get('preferred_projects', []) if existing else [])),
        'domains': list(args.get('domains') or []),
        'tags': list(args.get('tags') or []),
        'activation_criteria': args.get('activation_criteria'),
        'dependencies': dependencies,
        'compatibility': compatibility,
        'permissions': permissions,
        'instructions': instructions,
        'files': files,
        'content_sha256': digest,
        'status': status,
        'published_version': existing['data'].get('published_version') if existing else None,
        'published_sha256': existing['data'].get('published_sha256') if existing else None,
        'release_history': list(existing['data'].get('release_history', [])) if existing else [],
        'project_configs': dict(args.get('project_configs') or (existing['data'].get('project_configs', {}) if existing else {})),
        'created_at': existing['data']['created_at'] if existing else now,
        'updated_at': now,
    }
    if args.get('source_id'):
        data['source_id'] = str(args['source_id'])
    if args.get('_scope') is not None:
        if not isinstance(args['_scope'], dict):
            raise ValueError('_scope must be a dict')
        data['_scope'] = dict(args['_scope'])

    expected = args.get('expected') if 'expected' in args else (existing['revision'] if existing and existing['project_id'] == target_project else None)
    rec = store.put(
        target_project,
        'skill',
        skill_id,
        data,
        expected=expected,
        request_id=_req_id(args, 'skill-reg'),
    )
    return {'skill': _skill_summary(rec['data'], project_id=rec['data'].get('project_id')), 'revision': rec['revision']}


def _op_skill_publish(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    skill_id = _require_nonempty_str(args, 'skill_id').lower()
    if not bool(args.get('owner_approved', False)):
        raise ValueError('Publishing a skill release requires explicit owner_approved=True (SM-11/SM-12).')
    version = _require_nonempty_str(args, 'version')
    summary = _require_nonempty_str(args, 'summary')
    project_id = args.get('project_id')

    rec = _find_skill_record(store, skill_id, project_id=project_id)
    if not rec:
        raise ValueError(f'Skill not found: {skill_id}')

    data = dict(rec['data'])
    instructions = str(args['instructions']) if 'instructions' in args else data.get('instructions', '')
    files = dict(args['files']) if 'files' in args else dict(data.get('files', {}))
    dependencies = dict(args['dependencies']) if 'dependencies' in args else dict(data.get('dependencies', {}))
    compatibility = dict(args['compatibility']) if 'compatibility' in args else dict(data.get('compatibility', {}))
    permissions = list(args['permissions']) if 'permissions' in args else list(data.get('permissions', []))
    classification = str(args.get('classification') or data['classification']).lower()
    if classification not in SKILL_CLASSIFICATIONS:
        raise ValueError(f'Unsupported classification: {classification}')

    _validate_public_skill_boundary(store, classification, data['scope'], instructions, dependencies)
    digest = _skill_content_digest(instructions, files)
    now = _now_iso()

    release_entry = {
        'version': version,
        'summary': summary,
        'content_sha256': digest,
        'instructions': instructions,
        'files': files,
        'dependencies': dependencies,
        'compatibility': compatibility,
        'permissions': permissions,
        'classification': classification,
        'published_at': now,
        'approved_by': str(args.get('approved_by') or 'owner'),
        'rollback_of': None,
    }
    history = list(data.get('release_history') or [])
    history.append(release_entry)

    data.update({
        'version': version,
        'published_version': version,
        'published_sha256': digest,
        'instructions': instructions,
        'files': files,
        'dependencies': dependencies,
        'compatibility': compatibility,
        'permissions': permissions,
        'classification': classification,
        'content_sha256': digest,
        'status': 'active',
        'release_history': history,
        'updated_at': now,
    })

    expected = args.get('expected') if 'expected' in args else rec['revision']
    saved = store.put(
        rec['project_id'],
        'skill',
        skill_id,
        data,
        expected=expected,
        request_id=_req_id(args, 'skill-pub'),
    )
    return {
        'skill_id': skill_id,
        'published_version': version,
        'content_sha256': digest,
        'classification': classification,
        'installed_on_machines': False,  # Publication and machine installation remain distinct (SM-12.10).
        'revision': saved['revision'],
    }


def _op_skill_rollback(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    skill_id = _require_nonempty_str(args, 'skill_id').lower()
    target_version = _require_nonempty_str(args, 'target_version')
    if not bool(args.get('owner_approved', False)):
        raise ValueError('Rolling back a skill release requires explicit owner_approved=True.')
    rec = _find_skill_record(store, skill_id, project_id=args.get('project_id'))
    if not rec:
        raise ValueError(f'Skill not found: {skill_id}')

    data = dict(rec['data'])
    history = list(data.get('release_history') or [])
    match = None
    for entry in reversed(history):
        if entry.get('version') == target_version:
            match = entry
            break
    if not match:
        raise ValueError(f'Target version {target_version!r} not found in release history for {skill_id!r}')

    previous_version = data.get('published_version')
    now = _now_iso()
    rollback_entry = dict(match)
    rollback_entry['published_at'] = now
    rollback_entry['rollback_of'] = previous_version
    rollback_entry['summary'] = f'Rollback from {previous_version} to {target_version}'
    history.append(rollback_entry)

    dep_changes = {
        'previous_dependencies': data.get('dependencies', {}),
        'restored_dependencies': match.get('dependencies', {}),
        'previous_compatibility': data.get('compatibility', {}),
        'restored_compatibility': match.get('compatibility', {}),
    }

    data.update({
        'version': match['version'],
        'published_version': match['version'],
        'published_sha256': match['content_sha256'],
        'instructions': match.get('instructions', ''),
        'files': dict(match.get('files', {})),
        'dependencies': dict(match.get('dependencies', {})),
        'compatibility': dict(match.get('compatibility', {})),
        'permissions': list(match.get('permissions', [])),
        'content_sha256': match['content_sha256'],
        'release_history': history,
        'updated_at': now,
    })

    expected = args.get('expected') if 'expected' in args else rec['revision']
    saved = store.put(
        rec['project_id'],
        'skill',
        skill_id,
        data,
        expected=expected,
        request_id=_req_id(args, 'skill-rb'),
    )
    return {
        'skill_id': skill_id,
        'rolled_back_from': previous_version,
        'published_version': target_version,
        'content_sha256': match['content_sha256'],
        'implications': dep_changes,
        'revision': saved['revision'],
    }


def _op_skill_list(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    project_id = args.get('project_id')
    scope_filter = args.get('scope')
    class_filter = args.get('classification')
    harness_filter = str(args['harness']).lower() if args.get('harness') else None
    query = str(args.get('query') or '').strip().lower()
    include_retired = bool(args.get('include_retired', False))
    local_machine = str(args.get('machine_id') or store.device_id)
    peer_machines = args.get('peer_machines') or {}  # {machine_id: {capabilities: [...], available: bool}}

    terms = [w for w in re.findall(r'[a-z0-9_-]+', query) if len(w) >= 2] if query else []
    results: list[dict[str, Any]] = []

    for rec in _all_skill_records(store):
        d = rec['data']
        if not include_retired and d.get('status') == 'retired':
            continue
        # Project-specific skills are scoped to their project only (SM-02.8, SM-05.5).
        if d.get('scope') == 'project' or d.get('classification') == 'project':
            if not project_id or d.get('project_id') != project_id:
                continue
        if scope_filter and d.get('scope') != scope_filter:
            continue
        if class_filter and d.get('classification') != class_filter:
            continue
        harnesses = [h.lower() for h in (d.get('compatibility', {}).get('harnesses') or ['omp', 'agy'])]
        harness_compatible = True if not harness_filter else (harness_filter in harnesses)

        if terms:
            hay = ' '.join([
                d.get('skill_id', ''),
                d.get('name', ''),
                d.get('description', ''),
                ' '.join(d.get('domains') or []),
                ' '.join(d.get('tags') or []),
                str(d.get('activation_criteria') or ''),
            ]).lower()
            if not all(term in hay for term in terms):
                continue

        entry = _skill_summary(d, project_id=project_id)
        entry['harness_compatible'] = harness_compatible

        # Machine-aware capability routing hint (SM-09).
        req_machines = d.get('compatibility', {}).get('required_machines') or []
        if req_machines and local_machine not in req_machines:
            route = next((m for m in req_machines if peer_machines.get(m, {}).get('available', True)), None)
            entry['execution_route'] = {
                'local_executable': False,
                'preferred_machine': route or req_machines[0],
                'status': 'remote_route_available' if route else 'required_machine_unavailable',
                'copy_credentials': False,
            }
        else:
            entry['execution_route'] = {
                'local_executable': True,
                'preferred_machine': local_machine,
                'status': 'local',
                'copy_credentials': False,
            }

        results.append(entry)

    # Sort: project-specific & project-preferred first, then alphabetically.
    results.sort(
        key=lambda e: (
            0 if e['scope'] == 'project' else 1,
            0 if e['preferred_for_project'] else 1,
            e['skill_id'],
        )
    )
    return {
        'project_id': project_id,
        'total': len(results),
        'lightweight_catalog': True,
        'skills': results,
    }


def _op_skill_activate(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    _ensure_local_tables(store)
    skill_id = _require_nonempty_str(args, 'skill_id').lower()
    project_id = _require_nonempty_str(args, 'project_id')
    policy_digest = _assert_fresh_policy(store, args.get('expected_policy_digest'))
    if hasattr(store, 'permitted') and not store.permitted(project_id, 'project', project_id, destination='model'):
        raise ValueError('Project is not permitted for model disclosure.')
    harness = _require_nonempty_str(args, 'harness').lower()
    session_id = str(args.get('harness_session_id') or 'session-default').strip()
    local_machine = str(args.get('machine_id') or store.device_id)
    avail_deps = set(args.get('available_dependencies') or []) if 'available_dependencies' in args else None
    avail_auth = set(args.get('available_auth') or []) if 'available_auth' in args else None

    rec = _find_skill_record(store, skill_id, project_id=project_id)
    if not rec:
        raise ValueError(f'Skill not found or unauthorized for project {project_id!r}: {skill_id!r}')
    d = rec['data']
    if not _is_model_permitted(store, rec['project_id'], 'skill', skill_id, d):
        raise ValueError(f'Skill {skill_id!r} is withheld by model disclosure policy.')
    if d.get('status') == 'retired':
        raise ValueError(f'Skill {skill_id!r} is retired')
    if (d.get('scope') == 'project' or d.get('classification') == 'project') and d.get('project_id') != project_id:
        raise ValueError(f'Project-specific skill {skill_id!r} is not authorized for project {project_id!r}')

    supported_harnesses = [h.lower() for h in (d.get('compatibility', {}).get('harnesses') or ['omp', 'agy'])]
    if harness not in supported_harnesses:
        return {
            'activated': False,
            'skill_id': skill_id,
            'status': 'unsupported_harness',
            'supported_harnesses': supported_harnesses,
            'reason': f'Skill {skill_id} is not compatible with harness {harness}.',
        }

    # Distinguish missing dependencies from missing authentication (SM-08.5, SM-08.6, SM-A14).
    req_deps = list(d.get('dependencies', {}).get('required') or [])
    missing_deps = [dep for dep in req_deps if avail_deps is not None and dep not in avail_deps]
    req_auth = list(d.get('dependencies', {}).get('auth_profiles') or [])
    missing_auth = [a for a in req_auth if avail_auth is not None and a not in avail_auth]

    req_machines = list(d.get('compatibility', {}).get('required_machines') or [])
    peer_machines = args.get('peer_machines') or {}
    execution_route = {'local_executable': True, 'preferred_machine': local_machine, 'copy_credentials': False}
    if req_machines and local_machine not in req_machines:
        online_peer = next((m for m in req_machines if peer_machines.get(m, {}).get('available')), None)
        execution_route = {
            'local_executable': False,
            'preferred_machine': online_peer or req_machines[0],
            'status': 'route_via_peer' if online_peer else 'required_machine_unavailable',
            'copy_credentials': False,
        }

    if missing_deps or missing_auth:
        return {
            'activated': False,
            'skill_id': skill_id,
            'status': 'missing_authentication' if (missing_auth and not missing_deps) else 'missing_dependency',
            'installation_ok': True,
            'missing_dependencies': missing_deps,
            'missing_authentication': missing_auth,
            'execution_route': execution_route,
            'reason': 'Authentication required; installation is intact.' if (missing_auth and not missing_deps) else 'Required dependencies missing.',
        }

    # Avoid repeatedly loading unchanged skill instructions in the same session (SM-03.7).
    existing_act = store.db.execute(
        '''
        SELECT version, content_sha256, activated_at
        FROM hm_skill_activations
        WHERE project_id = ? AND harness = ? AND harness_session_id = ? AND skill_id = ?
        ''',
        (project_id, harness, session_id, skill_id),
    ).fetchone()
    already_loaded = bool(existing_act and existing_act['content_sha256'] == d['content_sha256'] and not args.get('force_reload'))

    if not already_loaded:
        with store.transaction():
            store.db.execute(
                '''
                INSERT INTO hm_skill_activations
                    (project_id, harness, harness_session_id, skill_id, version, content_sha256, activated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(project_id, harness, harness_session_id, skill_id) DO UPDATE SET
                    version = excluded.version,
                    content_sha256 = excluded.content_sha256,
                    activated_at = excluded.activated_at
                ''',
                (project_id, harness, session_id, skill_id, d['version'], d['content_sha256'], _now_iso()),
            )

    project_config = (d.get('project_configs') or {}).get(project_id, {})
    return {
        'activated': True,
        'already_loaded': already_loaded,
        'skill_id': skill_id,
        'version': d['version'],
        'published_version': d.get('published_version'),
        'content_sha256': d['content_sha256'],
        'explicit_selection': bool(args.get('explicit', False)),
        'execution_route': execution_route,
        'project_config': project_config,
        'permissions_required': d.get('permissions', []),
        'permissions_granted_by_activation': False,  # Discovery/activation never expands permissions (SM-N04).
        'policy_digest': policy_digest,
        'instructions': '' if already_loaded else d.get('instructions', ''),
    }


def _inspect_installed_skill_dir(skill_dir: Path) -> tuple[bool, str | None, str | None, str | None]:
    """Read actual installed SKILL.md bytes and sealed metadata from disk (SM-07.3)."""
    if not skill_dir.exists() or not skill_dir.is_dir():
        return False, None, None, None
    skill_md = skill_dir / 'SKILL.md'
    if not skill_md.exists() or not skill_md.is_file():
        return False, None, None, None
    actual_text = skill_md.read_text(encoding='utf-8')
    actual_sha = _sha256(actual_text)
    meta_file = skill_dir / '.maven_skill_receipt.json'
    installed_ver = None
    sealed_sha = None
    if meta_file.exists():
        try:
            meta = json.loads(meta_file.read_text(encoding='utf-8'))
            installed_ver = meta.get('version')
            sealed_sha = meta.get('installed_sha256')
        except (OSError, json.JSONDecodeError):
            pass
    return True, installed_ver, actual_sha, sealed_sha


def _op_skill_sync_status(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    """Evaluate drift across installed bytes, versions, harness integration, deps, auth, and operational checks."""
    _ensure_local_tables(store)
    harness = str(args.get('harness') or 'omp').lower()
    skill_id_filter = args.get('skill_id')
    project_id = args.get('project_id')
    installed_root = Path(args['installed_root']) if args.get('installed_root') else None
    profile_root = str(installed_root or args.get('profile_root') or 'virtual')
    active_versions = dict(args.get('active_versions') or {})
    harness_version = args.get('harness_version')
    available_deps = set(args['available_dependencies']) if 'available_dependencies' in args else None
    available_auth = set(args['available_auth']) if 'available_auth' in args else None
    excluded_skills = set(args.get('excluded_skills') or [])
    operational_checks = dict(args.get('operational_checks') or {})
    missing_integrations = set(args.get('missing_integrations') or [])

    records = _all_skill_records(store)
    if skill_id_filter:
        records = [r for r in records if r['id'] == skill_id_filter.lower()]
    elif project_id:
        records = [r for r in records if r['project_id'] in (GLOBAL_PROJECT_ID, project_id)]

    items: list[dict[str, Any]] = []
    now = _now_iso()

    for rec in records:
        d = rec['data']
        sid = d['skill_id']
        approved_version = d.get('published_version') or d['version']
        expected_sha = _sha256(d.get('instructions', ''))
        supported = [h.lower() for h in (d.get('compatibility', {}).get('harnesses') or ['omp', 'agy'])]
        min_versions = d.get('compatibility', {}).get('min_harness_versions') or {}

        installed_ver = None
        actual_sha = None
        sealed_sha = None
        present = False
        locally_modified = False

        if installed_root is not None:
            present, installed_ver, actual_sha, sealed_sha = _inspect_installed_skill_dir(installed_root / sid)
            if present and sealed_sha and actual_sha != sealed_sha:
                locally_modified = True
            elif present and not sealed_sha and actual_sha != expected_sha:
                locally_modified = True
        else:
            installed_ver = (args.get('installed_versions') or {}).get(sid)
            present = installed_ver is not None
            actual_sha = (args.get('installed_digests') or {}).get(sid, expected_sha if present else None)
            if present and actual_sha != expected_sha and installed_ver == approved_version:
                locally_modified = True

        active_ver = active_versions.get(sid)
        restart_required = bool(present and active_ver and installed_ver and active_ver != installed_ver)
        req_deps = list(d.get('dependencies', {}).get('required') or [])
        missing_deps = [dep for dep in req_deps if available_deps is not None and dep not in available_deps]
        req_auth = list(d.get('dependencies', {}).get('auth_profiles') or [])
        missing_auth = [a for a in req_auth if available_auth is not None and a not in available_auth]

        harness_incompatible = harness not in supported or (
            harness_version is not None and harness in min_versions and str(harness_version) < str(min_versions[harness])
        )

        # Categorize strictly per SM-07 drift categories.
        if sid in excluded_skills:
            drift = 'machine_intentionally_excluded'
        elif harness_incompatible:
            drift = 'unsupported_harness_version'
        elif not present:
            drift = 'missing_managed_skill'
        elif sid in missing_integrations:
            drift = 'missing_harness_integration'
        elif locally_modified:
            drift = 'modified_local_implementation'
        elif installed_ver != approved_version or actual_sha != expected_sha:
            drift = 'older_installed_version'
        elif missing_deps:
            drift = 'missing_dependency'
        elif missing_auth:
            drift = 'missing_authentication'
        elif restart_required:
            drift = 'restart_required'
        else:
            drift = 'current'

        op_verified = bool(operational_checks.get(sid, False))
        entry = {
            'skill_id': sid,
            'harness': harness,
            'approved_version': approved_version,
            'installed_version': installed_ver,
            'active_version': active_ver,
            'expected_sha256': expected_sha,
            'installed_sha256': actual_sha,
            'drift_status': drift,
            'locally_modified': locally_modified,
            'restart_required': restart_required,
            'installation_healthy': present and not locally_modified and installed_ver == approved_version and actual_sha == expected_sha,
            'dependencies_ok': not missing_deps,
            'missing_dependencies': missing_deps,
            'auth_status': 'missing' if missing_auth else ('ok' if available_auth is not None else 'unchecked'),
            'missing_authentication': missing_auth,
            'operational_verified': op_verified,
        }
        items.append(entry)

        with store.transaction():
            store.db.execute(
                '''
                INSERT INTO hm_skill_installs (
                    skill_id, harness, profile_root, installed_version, active_version,
                    installed_sha256, expected_sha256, drift_status, restart_required,
                    locally_modified, auth_status, operational_verified, details_json, checked_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(skill_id, harness, profile_root) DO UPDATE SET
                    installed_version = excluded.installed_version,
                    active_version = excluded.active_version,
                    installed_sha256 = excluded.installed_sha256,
                    expected_sha256 = excluded.expected_sha256,
                    drift_status = excluded.drift_status,
                    restart_required = excluded.restart_required,
                    locally_modified = excluded.locally_modified,
                    auth_status = excluded.auth_status,
                    operational_verified = excluded.operational_verified,
                    details_json = excluded.details_json,
                    checked_at = excluded.checked_at
                ''',
                (
                    sid, harness, profile_root, installed_ver, active_ver,
                    actual_sha, expected_sha, drift, int(restart_required),
                    int(locally_modified), entry['auth_status'], int(op_verified),
                    json.dumps(entry), now,
                ),
            )

    return {'harness': harness, 'profile_root': profile_root, 'total': len(items), 'items': items}


def _op_skill_repair(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    """Repair safe installation drift in an explicit synthetic/target installed_root.

    Refuses to silently overwrite unexpected local modifications (SM-07.5, SM-A11).
    Preserves existing working installation if verification fails (SM-12.8, SM-A15).
    """
    skill_id = _require_nonempty_str(args, 'skill_id').lower()
    harness = _require_nonempty_str(args, 'harness').lower()
    installed_root = Path(_require_nonempty_str(args, 'installed_root'))
    allow_overwrite_local = bool(args.get('allow_overwrite_local', False))

    rec = _find_skill_record(store, skill_id, project_id=args.get('project_id'))
    if not rec:
        raise ValueError(f'Skill not found: {skill_id}')
    d = rec['data']
    approved_version = d.get('published_version')
    if not approved_version:
        raise ValueError(f'Skill {skill_id!r} has no published approved release to install/repair.')

    status_before = _op_skill_sync_status(
        store,
        {'skill_id': skill_id, 'harness': harness, 'installed_root': str(installed_root), 'project_id': args.get('project_id')},
    )['items'][0]

    if status_before['locally_modified'] and not allow_overwrite_local:
        raise ValueError(
            f'Skill {skill_id!r} has unexpected local modifications in {installed_root / skill_id}; '
            'preserving local changes. Review drift or pass allow_overwrite_local=True.'
        )

    body = d.get('instructions', '')
    expected_sha = _sha256(body)
    if args.get('simulate_digest_mismatch'):
        # Atomic safety test: never corrupt existing working installation when verification fails (SM-12.8).
        raise ValueError(f'Release integrity verification failed for {skill_id!r}; preserved existing installation.')

    skill_dir = installed_root / skill_id
    skill_dir.mkdir(parents=True, exist_ok=True)
    tmp_md = skill_dir / '.SKILL.md.tmp'
    tmp_md.write_text(body, encoding='utf-8')
    if _sha256(tmp_md.read_text(encoding='utf-8')) != expected_sha:
        tmp_md.unlink(missing_ok=True)
        raise ValueError('Staged skill bytes failed SHA-256 verification')
    tmp_md.replace(skill_dir / 'SKILL.md')

    receipt = {
        'skill_id': skill_id,
        'harness': harness,
        'version': approved_version,
        'installed_sha256': expected_sha,
        'installed_at': _now_iso(),
    }
    tmp_rcpt = skill_dir / '.maven_skill_receipt.json.tmp'
    tmp_rcpt.write_text(json.dumps(receipt, sort_keys=True), encoding='utf-8')
    tmp_rcpt.replace(skill_dir / '.maven_skill_receipt.json')

    status_after = _op_skill_sync_status(
        store,
        {'skill_id': skill_id, 'harness': harness, 'installed_root': str(installed_root), 'project_id': args.get('project_id')},
    )['items'][0]
    return {
        'repaired': True,
        'skill_id': skill_id,
        'version': approved_version,
        'before': status_before,
        'after': status_after,
    }


def _op_skill_recommend(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    action = str(args.get('action') or 'list').strip().lower()
    req = _req_id(args, 'skill-rec')

    if action == 'list':
        status_filter = args.get('status')
        items = [r['data'] for r in store.list(project_id=GLOBAL_PROJECT_ID, kind='skill_recommendation')]
        if status_filter:
            items = [i for i in items if i.get('status') == status_filter]
        items.sort(key=lambda i: (i.get('created_at') or '', i.get('recommendation_id') or ''))
        return {'total': len(items), 'recommendations': items}

    if action == 'propose':
        problem = _require_nonempty_str(args, 'problem')
        benefit = _require_nonempty_str(args, 'benefit')
        kind = str(args.get('kind') or 'new_skill').strip().lower()
        if kind not in SKILL_REC_KINDS:
            raise ValueError(f'Unsupported recommendation kind: {kind}')
        fingerprint = str(args.get('pattern_fingerprint') or _sha256(f'{kind}:{problem.lower()}')[:16])

        # Suppress previously rejected patterns unless materially new circumstances exist (SM-10.9, SM-A07).
        prior_recs = [r['data'] for r in store.list(project_id=GLOBAL_PROJECT_ID, kind='skill_recommendation')]
        for prev in prior_recs:
            if prev.get('pattern_fingerprint') == fingerprint and prev.get('status') == 'rejected':
                if not bool(args.get('materially_new_circumstances', False)):
                    return {
                        'suppressed': True,
                        'reason': 'previously_rejected_without_materially_new_circumstances',
                        'existing_recommendation_id': prev['recommendation_id'],
                    }

        # Evaluate existing skills first; prefer enhancing existing skill over creating duplicate (SM-10.4, SM-A22).
        target_skill_id = args.get('target_skill_id')
        if not target_skill_id and kind == 'new_skill':
            prob_terms = {w for w in re.findall(r'[a-z0-9_-]+', problem.lower()) if len(w) >= 4}
            best_match = None
            best_overlap = 0
            for rec in _all_skill_records(store):
                d = rec['data']
                skill_terms = set(re.findall(r'[a-z0-9_-]+', f"{d['name']} {d['description']} {' '.join(d.get('tags') or [])}".lower()))
                overlap = len(prob_terms & skill_terms)
                if overlap > best_overlap and overlap >= 2:
                    best_overlap = overlap
                    best_match = d['skill_id']
            if best_match:
                kind = 'enhance_skill'
                target_skill_id = best_match

        rec_id = str(args.get('recommendation_id') or f'srec-{uuid.uuid4().hex[:14]}')
        now = _now_iso()
        data = {
            'recommendation_id': rec_id,
            'kind': kind,
            'target_skill_id': target_skill_id,
            'problem': problem,
            'benefit': benefit,
            'proposed_scope': str(args.get('proposed_scope') or 'global'),
            'proposed_classification': str(args.get('proposed_classification') or 'private'),
            'source_project_ids': list(args.get('source_project_ids') or []),
            'pattern_fingerprint': fingerprint,
            'status': 'pending',
            'development_authorized': False,  # Recommendation never authorizes development (SM-10.11).
            'owner_note': None,
            'created_at': now,
            'updated_at': now,
        }
        saved = store.put(GLOBAL_PROJECT_ID, 'skill_recommendation', rec_id, data, expected=None, request_id=req)
        return {'suppressed': False, 'recommendation': saved['data'], 'revision': saved['revision']}

    if action == 'decide':
        rec_id = _require_nonempty_str(args, 'recommendation_id')
        decision = _require_nonempty_str(args, 'decision').lower()
        if decision not in REC_DECISIONS:
            raise ValueError(f'Unsupported decision: {decision}')
        rec = store.get(GLOBAL_PROJECT_ID, 'skill_recommendation', rec_id)
        if not rec:
            raise ValueError(f'Skill recommendation not found: {rec_id}')
        data = dict(rec['data'])
        status_map = {'accept': 'accepted', 'reject': 'rejected', 'defer': 'deferred'}
        data['status'] = status_map[decision]
        data['development_authorized'] = decision == 'accept'
        data['publication_authorized'] = False  # Accepting development never authorizes publication (SM-11.8).
        data['owner_note'] = args.get('owner_note')
        data['updated_at'] = _now_iso()
        saved = store.put(
            GLOBAL_PROJECT_ID,
            'skill_recommendation',
            rec_id,
            data,
            expected=args.get('expected') if 'expected' in args else rec['revision'],
            request_id=req,
        )
        return {'recommendation': saved['data'], 'revision': saved['revision']}

    raise ValueError(f'Unsupported skill.recommend action: {action}')


def _op_skill_export_public(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    """Build a verified public release manifest excluding private/project skills and secrets (SM-A18)."""
    included: list[dict[str, Any]] = []
    excluded: list[dict[str, Any]] = []
    for rec in _all_skill_records(store):
        d = rec['data']
        if d.get('classification') != 'public' or d.get('scope') == 'project':
            excluded.append({'skill_id': d['skill_id'], 'reason': f'classification={d.get("classification")},scope={d.get("scope")}'})
            continue
        if not d.get('published_version'):
            excluded.append({'skill_id': d['skill_id'], 'reason': 'unpublished'})
            continue
        _validate_public_skill_boundary(store, 'public', d['scope'], d.get('instructions', ''), d.get('dependencies', {}))
        included.append({
            'skill_id': d['skill_id'],
            'name': d['name'],
            'published_version': d['published_version'],
            'content_sha256': d['published_sha256'],
            'dependencies': d.get('dependencies', {}),
        })
    included.sort(key=lambda s: s['skill_id'])
    excluded.sort(key=lambda s: s['skill_id'])
    return {'included_count': len(included), 'included': included, 'excluded': excluded}


# ---------------------------------------------------------------------------
# Rule / Shared Context & Instruction operations (CI-01..14)
# ---------------------------------------------------------------------------

def _all_rule_records(store: Any) -> list[dict[str, Any]]:
    return [r for r in store.list(project_id=None, kind='rule') if isinstance(r.get('data'), dict)]


def _find_rule_record(store: Any, rule_id: str, project_id: str | None = None) -> dict[str, Any] | None:
    if project_id:
        rec = store.get(project_id, 'rule', rule_id)
        if rec:
            return rec
    rec = store.get(GLOBAL_PROJECT_ID, 'rule', rule_id)
    if rec:
        return rec
    for candidate in _all_rule_records(store):
        if candidate['id'] == rule_id:
            return candidate
    return None


def _op_rule_put(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    title = _require_nonempty_str(args, 'title')
    content = _require_nonempty_str(args, 'content')
    _reject_secrets(content, 'rule content')
    classification = str(args.get('classification') or 'instruction').strip().lower()
    if classification not in RULE_CLASSIFICATIONS:
        raise ValueError(f'Unsupported rule classification: {classification}')
    scope = str(args.get('scope') or 'global').strip().lower()
    if scope not in RULE_SCOPES:
        raise ValueError(f'Unsupported rule scope: {scope}')
    origin = str(args.get('origin') or 'owner_direction').strip().lower()
    status = str(args.get('status') or ('proposed' if origin in UNTRUSTED_ORIGINS else 'active')).strip().lower()
    if status not in RULE_STATUSES:
        raise ValueError(f'Unsupported rule status: {status}')

    # External communications, documents, historical transcripts, and unapproved inference
    # cannot establish active owner rules (CI-07.5, CI-N04, CI-A11).
    if origin in UNTRUSTED_ORIGINS and status == 'active':
        raise ValueError(
            f'Origin {origin!r} cannot establish an active rule; external or inferred content '
            'is informational/proposed only and requires explicit owner direction.'
        )

    scope_id = args.get('scope_id')
    if scope != 'global':
        if not isinstance(scope_id, str) or not scope_id.strip():
            raise ValueError(f'scope_id is required for scope={scope!r}')
        scope_id = scope_id.strip()
    else:
        scope_id = '*'

    store_project_id = scope_id if scope == 'project' else GLOBAL_PROJECT_ID
    rule_id = str(args.get('rule_id') or f'rule-{uuid.uuid4().hex[:14]}').strip()
    existing = _find_rule_record(store, rule_id, project_id=store_project_id if store_project_id != GLOBAL_PROJECT_ID else None)

    owner_confirmed = bool(args.get('owner_confirmed', False))
    if existing:
        old = existing['data']
        # Protected constraints require explicit owner_confirmed=True to modify or downgrade (CI-05.3, CI-05.4).
        if old.get('classification') == 'protected_constraint':
            if not owner_confirmed:
                raise ValueError(
                    f'Modifying or downgrading protected constraint {rule_id!r} requires explicit owner_confirmed=True.'
                )
        version = int(old.get('version') or 1) + 1
        history = list(old.get('history') or [])
        history.append({
            'version': old.get('version', 1),
            'title': old.get('title'),
            'content': old.get('content'),
            'classification': old.get('classification'),
            'scope': old.get('scope'),
            'scope_id': old.get('scope_id'),
            'topic': old.get('topic'),
            'status': old.get('status'),
            'rationale': old.get('rationale'),
            'updated_at': old.get('updated_at'),
        })
        created_at = old['created_at']
        prior_rationale = old.get('rationale')
    else:
        version = 1
        history = []
        created_at = _now_iso()
        prior_rationale = None

    now = _now_iso()
    rationale = args.get('rationale') if 'rationale' in args else prior_rationale
    temporary = bool(args.get('temporary', scope in ('session', 'task') or bool(args.get('expires_at'))))

    data = {
        'rule_id': rule_id,
        'title': title,
        'content': content,
        'classification': classification,
        'scope': scope,
        'scope_id': scope_id,
        'topic': str(args.get('topic') or '').strip().lower() or None,
        'conditions': dict(args.get('conditions') or {}),
        'origin': origin,
        'status': status,
        'version': version,
        'effective_from': args.get('effective_from'),
        'expires_at': args.get('expires_at'),
        'temporary': temporary,
        'rationale': rationale,
        'history': history,
        'created_at': created_at,
        'updated_at': now,
    }

    if args.get('source_id'):
        data['source_id'] = str(args['source_id'])
    if args.get('_scope') is not None:
        if not isinstance(args['_scope'], dict):
            raise ValueError('_scope must be a dict')
        data['_scope'] = dict(args['_scope'])

    expected = args.get('expected') if 'expected' in args else (existing['revision'] if existing and existing['project_id'] == store_project_id else None)
    saved = store.put(
        store_project_id,
        'rule',
        rule_id,
        data,
        expected=expected,
        request_id=_req_id(args, 'rule-put'),
    )
    return {
        'rule': saved['data'],
        'revision': saved['revision'],
        'confirmation': f'Saved {classification} {rule_id!r} (v{version}) at scope {scope}:{scope_id} (temporary={temporary}).',
    }


def _op_rule_set_status(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    rule_id = _require_nonempty_str(args, 'rule_id')
    new_status = _require_nonempty_str(args, 'status').lower()
    if new_status not in RULE_STATUSES:
        raise ValueError(f'Unsupported rule status: {new_status}')
    rec = _find_rule_record(store, rule_id, project_id=args.get('project_id'))
    if not rec:
        raise ValueError(f'Rule not found: {rule_id}')
    data = dict(rec['data'])
    if data.get('classification') == 'protected_constraint' and not bool(args.get('owner_confirmed', False)):
        raise ValueError(f'Changing status of protected constraint {rule_id!r} requires explicit owner_confirmed=True.')

    history = list(data.get('history') or [])
    history.append({
        'version': data['version'],
        'title': data['title'],
        'content': data['content'],
        'classification': data['classification'],
        'scope': data['scope'],
        'scope_id': data['scope_id'],
        'topic': data.get('topic'),
        'status': data['status'],
        'rationale': data.get('rationale'),
        'updated_at': data['updated_at'],
    })
    data['status'] = new_status
    data['version'] = int(data['version']) + 1
    if args.get('superseded_by'):
        data['superseded_by'] = str(args['superseded_by'])
    if args.get('reason'):
        data['status_reason'] = str(args['reason'])
    data['history'] = history
    data['updated_at'] = _now_iso()

    saved = store.put(
        rec['project_id'],
        'rule',
        rule_id,
        data,
        expected=args.get('expected') if 'expected' in args else rec['revision'],
        request_id=_req_id(args, 'rule-status'),
    )
    return {'rule': saved['data'], 'revision': saved['revision']}


def _op_rule_rollback(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    rule_id = _require_nonempty_str(args, 'rule_id')
    target_version = args.get('target_version')
    if type(target_version) is not int or target_version < 1:
        raise ValueError('target_version must be a positive integer')
    rec = _find_rule_record(store, rule_id, project_id=args.get('project_id'))
    if not rec:
        raise ValueError(f'Rule not found: {rule_id}')
    data = dict(rec['data'])
    if data.get('classification') == 'protected_constraint' and not bool(args.get('owner_confirmed', False)):
        raise ValueError(f'Rolling back protected constraint {rule_id!r} requires explicit owner_confirmed=True.')

    history = list(data.get('history') or [])
    match = next((h for h in reversed(history) if h.get('version') == target_version), None)
    if not match:
        raise ValueError(f'Version {target_version} not found in history for rule {rule_id!r}')

    history.append({
        'version': data['version'],
        'title': data['title'],
        'content': data['content'],
        'classification': data['classification'],
        'scope': data['scope'],
        'scope_id': data['scope_id'],
        'topic': data.get('topic'),
        'status': data['status'],
        'rationale': data.get('rationale'),
        'updated_at': data['updated_at'],
    })

    prev_ver = data['version']
    data.update({
        'title': match['title'],
        'content': match['content'],
        'classification': match['classification'],
        'scope': match['scope'],
        'scope_id': match['scope_id'],
        'topic': match.get('topic'),
        'status': match.get('status', 'active'),
        'rationale': match.get('rationale'),
        'version': int(prev_ver) + 1,
        'rolled_back_to_version': target_version,
        'history': history,
        'updated_at': _now_iso(),
    })

    saved = store.put(
        rec['project_id'],
        'rule',
        rule_id,
        data,
        expected=args.get('expected') if 'expected' in args else rec['revision'],
        request_id=_req_id(args, 'rule-rb'),
    )
    return {'rule': saved['data'], 'rolled_back_from': prev_ver, 'restored_version': target_version, 'revision': saved['revision']}


def _effective_status(rule: dict[str, Any], as_of: datetime) -> str:
    st = rule.get('status', 'active')
    if st != 'active':
        return st
    eff = _parse_iso(rule.get('effective_from'))
    if eff and as_of < eff:
        return 'not_yet_effective'
    exp = _parse_iso(rule.get('expires_at'))
    if exp and as_of >= exp:
        return 'expired'
    return 'active'


def _op_rule_list(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    as_of = _parse_iso(args.get('as_of')) or datetime.now(timezone.utc)
    scope = args.get('scope')
    scope_id = args.get('scope_id')
    classification = args.get('classification')
    status = args.get('status')
    origin = args.get('origin')
    topic = args.get('topic')
    query = str(args.get('query') or '').strip().lower()
    project_id = args.get('project_id')

    items: list[dict[str, Any]] = []
    for rec in _all_rule_records(store):
        d = dict(rec['data'])
        eff_st = _effective_status(d, as_of)
        d['effective_status'] = eff_st
        if project_id and d['scope'] == 'project' and d['scope_id'] != project_id:
            continue
        if scope and d['scope'] != scope:
            continue
        if scope_id and d['scope_id'] != scope_id:
            continue
        if classification and d['classification'] != classification:
            continue
        if status and eff_st != status:
            continue
        if origin and d.get('origin') != origin:
            continue
        if topic and d.get('topic') != topic.lower():
            continue
        if query and query not in f"{d['title']} {d['content']} {d.get('topic') or ''}".lower():
            continue
        items.append(d)

    items.sort(key=lambda r: (r['scope'], r['rule_id']))
    return {'total': len(items), 'rules': items}


def _rule_matches_context(rule: dict[str, Any], ctx: dict[str, Any]) -> tuple[bool, str | None]:
    scope = rule['scope']
    sid = rule['scope_id']
    role = ctx.get('role')

    # Role filtering for assigned workers: exclude unrelated personal/portfolio global preferences (CI-11, CI-A14).
    if role == 'worker' and scope == 'global' and rule['classification'] == 'preference':
        if (rule.get('conditions') or {}).get('personal_only'):
            return False, 'excluded_personal_preference_for_worker_role'

    if scope == 'global':
        return True, None
    if scope == 'organization':
        return (True, None) if ctx.get('organization_id') and sid == ctx['organization_id'] else (False, 'organization_mismatch')
    if scope == 'project':
        return (True, None) if ctx.get('project_id') and sid == ctx['project_id'] else (False, 'project_mismatch')
    if scope == 'domain':
        domains = ctx.get('domains') or ([ctx['domain']] if ctx.get('domain') else [])
        return (True, None) if sid in domains else (False, 'domain_mismatch')
    if scope == 'workstream':
        return (True, None) if ctx.get('workstream_id') and sid == ctx['workstream_id'] else (False, 'workstream_mismatch')
    if scope == 'role':
        return (True, None) if role and sid == role else (False, 'role_mismatch')
    if scope == 'machine':
        return (True, None) if ctx.get('machine_id') and sid == ctx['machine_id'] else (False, 'machine_mismatch')
    if scope == 'session':
        return (True, None) if ctx.get('harness_session_id') and sid == ctx['harness_session_id'] else (False, 'session_mismatch')
    if scope == 'task':
        return (True, None) if ctx.get('task_id') and sid == ctx['task_id'] else (False, 'task_mismatch')
    return False, 'unknown_scope'


def _strictly_outranks(winner: dict[str, Any], loser: dict[str, Any]) -> tuple[bool, str | None]:
    """Return (True, reason) if winner deterministically outranks loser on the same topic."""
    w_cls = winner['classification']
    l_cls = loser['classification']
    # Protected constraints ALWAYS outrank preferences and ordinary instructions (CI-04.2, CI-04.3, CI-A09).
    if w_cls == 'protected_constraint' and l_cls != 'protected_constraint':
        return True, 'protected_constraint_precedence'
    if l_cls == 'protected_constraint' and w_cls != 'protected_constraint':
        return False, None

    # Explicit current owner turn instruction outranks non-protected rules (CI-04.4, CI-A08).
    if winner.get('_explicit_turn') and not loser.get('_explicit_turn'):
        return True, 'explicit_current_owner_instruction'
    if loser.get('_explicit_turn') and not winner.get('_explicit_turn'):
        return False, None

    # Strict scope inheritance chain (narrower wins along ancestry).
    if loser['scope'] in _STRICT_ANCESTORS.get(winner['scope'], set()):
        return True, f'narrower_scope_precedence({winner["scope"]}_over_{loser["scope"]})'

    return False, None


def _context_signature(ctx: dict[str, Any]) -> str:
    sig_obj = {
        'project_id': ctx.get('project_id'),
        'organization_id': ctx.get('organization_id'),
        'domain': ctx.get('domain'),
        'workstream_id': ctx.get('workstream_id'),
        'role': ctx.get('role'),
        'machine_id': ctx.get('machine_id'),
        'harness_session_id': ctx.get('harness_session_id'),
        'task_id': ctx.get('task_id'),
    }
    return _sha256(json.dumps(sig_obj, sort_keys=True, separators=(',', ':')))[:20]


def _op_rule_resolve(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    _ensure_local_tables(store)
    policy_digest = _assert_fresh_policy(store, args.get('expected_policy_digest'))
    if args.get('project_id') and hasattr(store, 'permitted'):
        if not store.permitted(str(args['project_id']), 'project', str(args['project_id']), destination='model'):
            raise ValueError('Project is not permitted for model disclosure.')
    as_of = _parse_iso(args.get('as_of')) or datetime.now(timezone.utc)
    ctx = {
        'project_id': args.get('project_id'),
        'organization_id': args.get('organization_id'),
        'domain': args.get('domain'),
        'domains': args.get('domains'),
        'workstream_id': args.get('workstream_id'),
        'role': args.get('role'),
        'machine_id': args.get('machine_id') or store.device_id,
        'harness': str(args.get('harness') or 'omp').lower(),
        'harness_session_id': args.get('harness_session_id'),
        'task_id': args.get('task_id'),
    }
    ctx_sig = _context_signature(ctx)

    applicable: list[dict[str, Any]] = []
    excluded: list[dict[str, Any]] = []

    for rec in _all_rule_records(store):
        d = dict(rec['data'])
        if not _is_model_permitted(store, rec['project_id'], 'rule', rec['id'], d):
            # Do not leak withheld rule titles or existence in excluded output.
            continue
        eff_st = _effective_status(d, as_of)
        if eff_st != 'active':
            excluded.append({'rule_id': d['rule_id'], 'title': d['title'], 'reason': f'status_{eff_st}'})
            continue
        matched, reason = _rule_matches_context(d, ctx)
        if not matched:
            excluded.append({'rule_id': d['rule_id'], 'title': d['title'], 'reason': reason})
            continue
        applicable.append(d)

    # Explicit one-turn owner instructions (never mutate standing rules; cannot weaken protected constraints, CI-A08/A09).
    for idx, instr in enumerate(args.get('explicit_owner_instructions') or []):
        if isinstance(instr, dict):
            instr_pid = str(instr.get('project_id') or ctx.get('project_id') or GLOBAL_PROJECT_ID)
            if not _is_model_permitted(store, instr_pid, 'rule', f'explicit-turn-{idx}', instr):
                raise ValueError('Explicit instruction input withheld by model disclosure policy.')
            applicable.append({
                'rule_id': f'explicit-turn-{idx}',
                'title': instr.get('title') or 'Explicit current owner instruction',
                'content': str(instr.get('content') or ''),
                'classification': 'instruction',
                'scope': 'task',
                'scope_id': ctx.get('task_id') or 'current-turn',
                'topic': str(instr.get('topic') or '').strip().lower() or None,
                'origin': 'explicit_owner_turn',
                'status': 'active',
                'version': 1,
                'temporary': True,
                '_explicit_turn': True,
            })

    # Load saved conflict resolutions keyed by conflict_id.
    resolutions = {
        r['id']: r['data']
        for r in store.list(project_id=GLOBAL_PROJECT_ID, kind='rule_conflict_resolution')
        if isinstance(r.get('data'), dict)
    }

    # Group by topic: rules without a topic are compatible additive requirements and combine cleanly (CI-04.5, CI-04.6).
    no_topic: list[dict[str, Any]] = []
    by_topic: dict[str, list[dict[str, Any]]] = {}
    for r in applicable:
        if r.get('topic'):
            by_topic.setdefault(r['topic'], []).append(r)
        else:
            no_topic.append(r)

    effective: list[dict[str, Any]] = []
    overridden: list[dict[str, Any]] = []
    conflicts: list[dict[str, Any]] = []

    for r in no_topic:
        effective.append({
            **{k: v for k, v in r.items() if not k.startswith('_') and k != 'history'},
            'why_applied': f'active_{r["classification"]}_at_{r["scope"]}:{r["scope_id"]}',
        })

    for topic, group in sorted(by_topic.items()):
        if len(group) == 1:
            r = group[0]
            effective.append({
                **{k: v for k, v in r.items() if not k.startswith('_') and k != 'history'},
                'why_applied': f'sole_active_rule_for_topic:{topic}',
            })
            continue

        # Eliminate any rule strictly outranked by another rule in the same topic group.
        beaten_by: dict[str, tuple[str, str]] = {}
        for a in group:
            for b in group:
                if a['rule_id'] == b['rule_id']:
                    continue
                wins, reason = _strictly_outranks(a, b)
                if wins:
                    beaten_by[b['rule_id']] = (a['rule_id'], reason or 'precedence')

        survivors = [r for r in group if r['rule_id'] not in beaten_by]
        for r in group:
            if r['rule_id'] in beaten_by:
                win_id, reason = beaten_by[r['rule_id']]
                overridden.append({
                    'rule_id': r['rule_id'],
                    'title': r['title'],
                    'scope': r['scope'],
                    'classification': r['classification'],
                    'topic': topic,
                    'overridden_by': win_id,
                    'reason': reason,
                })

        if len(survivors) == 1:
            r = survivors[0]
            effective.append({
                **{k: v for k, v in r.items() if not k.startswith('_') and k != 'history'},
                'why_applied': f'won_precedence_for_topic:{topic}',
            })
        elif len(survivors) > 1:
            # Peer-scope or same-scope material conflict. Check if owner already resolved this exact rule-version set (CI-04.7).
            ver_map = {r['rule_id']: r.get('version', 1) for r in sorted(survivors, key=lambda x: x['rule_id'])}
            conflict_id = 'conf-' + _sha256(json.dumps({'topic': topic, 'versions': ver_map, 'ctx': ctx_sig}, sort_keys=True))[:16]
            saved_res = resolutions.get(conflict_id)
            if saved_res and saved_res.get('winning_rule_id') in ver_map:
                win_id = saved_res['winning_rule_id']
                for r in survivors:
                    if r['rule_id'] == win_id:
                        effective.append({
                            **{k: v for k, v in r.items() if not k.startswith('_') and k != 'history'},
                            'why_applied': f'owner_conflict_resolution:{conflict_id}',
                        })
                    else:
                        overridden.append({
                            'rule_id': r['rule_id'],
                            'title': r['title'],
                            'scope': r['scope'],
                            'classification': r['classification'],
                            'topic': topic,
                            'overridden_by': win_id,
                            'reason': f'owner_resolved_conflict:{conflict_id}',
                        })
            else:
                conflicts.append({
                    'conflict_id': conflict_id,
                    'topic': topic,
                    'context_signature': ctx_sig,
                    'rule_versions': ver_map,
                    'rule_ids': sorted(ver_map.keys()),
                    'rules': [
                        {'rule_id': r['rule_id'], 'title': r['title'], 'scope': r['scope'], 'scope_id': r['scope_id'], 'content': r['content']}
                        for r in survivors
                    ],
                    'resolution_required': True,
                    'prompt_owner': True,
                })

    # Deterministic ordering: protected constraints first, then highest scope rank, then rule_id.
    effective.sort(
        key=lambda r: (
            0 if r['classification'] == 'protected_constraint' else 1,
            -_SCOPE_RANK.get(r['scope'], 0),
            r['rule_id'],
        )
    )
    protected = [r for r in effective if r['classification'] == 'protected_constraint']

    rendered_lines = [
        f"- [{r['classification'].upper()} | {r['scope']}:{r['scope_id']}] {r['title']}: {r['content']}"
        for r in effective
    ]
    rendered_text = '\n'.join(rendered_lines)
    est_tokens = _estimate_tokens(rendered_text)

    model_window = args.get('model_window')
    tier1_budget = int(model_window * 0.05) if isinstance(model_window, int) and model_window > 0 else None
    capacity_warning = None
    if tier1_budget is not None and est_tokens > tier1_budget:
        # CI-10.10: Never silently drop required protected constraints; surface capacity limitation.
        capacity_warning = (
            f'Effective rules ({est_tokens} est. tokens) exceed Tier 1 5% budget ({tier1_budget} tokens). '
            'Protected constraints retained; surface limitation rather than dropping constraints.'
        )

    rule_versions = {r['rule_id']: r['version'] for r in effective}
    eff_digest = _sha256(rendered_text)
    delivery_id = f'rdel-{uuid.uuid4().hex[:14]}'
    reload_required = False
    if ctx.get('harness_session_id'):
        prev = store.db.execute(
            '''
            SELECT effective_digest FROM hm_rule_deliveries
            WHERE project_id = ? AND harness = ? AND harness_session_id = ?
            ORDER BY prepared_at DESC LIMIT 1
            ''',
            (str(ctx.get('project_id') or GLOBAL_PROJECT_ID), ctx['harness'], ctx['harness_session_id']),
        ).fetchone()
        if prev and prev['effective_digest'] != eff_digest:
            reload_required = True
        with store.transaction():
            store.db.execute(
                '''
                INSERT INTO hm_rule_deliveries (
                    delivery_id, project_id, harness, harness_session_id, status,
                    policy_digest, effective_digest, rule_versions_json, prepared_at
                ) VALUES (?, ?, ?, ?, 'prepared', ?, ?, ?, ?)
                ''',
                (
                    delivery_id,
                    str(ctx.get('project_id') or GLOBAL_PROJECT_ID),
                    ctx['harness'],
                    ctx['harness_session_id'],
                    policy_digest,
                    eff_digest,
                    json.dumps(rule_versions, sort_keys=True),
                    _now_iso(),
                ),
            )

    explanation = [
        f"{r['rule_id']} ({r['classification']}, {r['scope']}:{r['scope_id']}, origin={r['origin']}): {r['why_applied']}"
        for r in effective
    ]

    return {
        'delivery_id': delivery_id,
        'delivery_status': 'prepared',  # Never claim confirmed delivery until confirmed (CI-12.6, CI-12.7).
        'confirmed_loaded': False,
        'policy_digest': policy_digest,
        'reload_required': reload_required,
        'context_signature': ctx_sig,
        'effective_digest': eff_digest,
        'effective': effective,
        'protected_constraints': protected,
        'overridden': overridden,
        'excluded': excluded,
        'conflicts': conflicts,
        'estimated_tokens': est_tokens,
        'tier1_budget_tokens': tier1_budget,
        'capacity_warning': capacity_warning,
        'freshness': {
            'offline': bool(args.get('offline', False)),
            'peer_sync_status': str(args.get('peer_sync_status') or ('offline' if args.get('offline') else 'local_only')),
        },
        'rendered_rules': rendered_text,
        'explanation': explanation,
    }


def _op_rule_resolve_conflict(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    conflict_id = _require_nonempty_str(args, 'conflict_id')
    winning_rule_id = _require_nonempty_str(args, 'winning_rule_id')
    if not bool(args.get('owner_confirmed', False)):
        raise ValueError('Resolving a rule conflict requires explicit owner_confirmed=True.')
    data = {
        'conflict_id': conflict_id,
        'winning_rule_id': winning_rule_id,
        'context_signature': args.get('context_signature'),
        'rule_versions': dict(args.get('rule_versions') or {}),
        'rationale': args.get('rationale'),
        'resolved_at': _now_iso(),
    }
    existing = store.get(GLOBAL_PROJECT_ID, 'rule_conflict_resolution', conflict_id)
    saved = store.put(
        GLOBAL_PROJECT_ID,
        'rule_conflict_resolution',
        conflict_id,
        data,
        expected=existing['revision'] if existing else None,
        request_id=_req_id(args, 'rule-conf-res'),
    )
    return {'resolution': saved['data'], 'revision': saved['revision']}


def _op_rule_recommend(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    action = str(args.get('action') or 'list').strip().lower()
    req = _req_id(args, 'rule-rec')

    if action == 'list':
        status_filter = args.get('status')
        items = [r['data'] for r in store.list(project_id=GLOBAL_PROJECT_ID, kind='rule_recommendation')]
        if status_filter:
            items = [i for i in items if i.get('status') == status_filter]
        return {'total': len(items), 'recommendations': items}

    if action == 'propose':
        pattern = _require_nonempty_str(args, 'pattern')
        proposed_title = _require_nonempty_str(args, 'proposed_title')
        proposed_content = _require_nonempty_str(args, 'proposed_content')
        _reject_secrets(proposed_content, 'proposed rule content')
        proposed_scope = str(args.get('proposed_scope') or 'global').lower()
        if proposed_scope not in RULE_SCOPES:
            raise ValueError(f'Unsupported proposed_scope: {proposed_scope}')
        proposed_class = str(args.get('proposed_classification') or 'preference').lower()
        if proposed_class not in RULE_CLASSIFICATIONS:
            raise ValueError(f'Unsupported proposed_classification: {proposed_class}')
        fingerprint = str(args.get('pattern_fingerprint') or _sha256(f'{proposed_scope}:{proposed_content.lower()}')[:16])

        # Suppress rejected recommendations without materially new circumstances (CI-07.7, CI-A06).
        for rec in store.list(project_id=GLOBAL_PROJECT_ID, kind='rule_recommendation'):
            prev = rec['data']
            if prev.get('pattern_fingerprint') == fingerprint and prev.get('status') == 'rejected':
                if not bool(args.get('materially_new_circumstances', False)):
                    return {
                        'suppressed': True,
                        'reason': 'previously_rejected_without_materially_new_circumstances',
                        'existing_recommendation_id': prev['recommendation_id'],
                    }

        rec_id = str(args.get('recommendation_id') or f'rrec-{uuid.uuid4().hex[:14]}')
        now = _now_iso()
        data = {
            'recommendation_id': rec_id,
            'pattern': pattern,
            'proposed_title': proposed_title,
            'proposed_content': proposed_content,
            'proposed_scope': proposed_scope,
            'proposed_scope_id': args.get('proposed_scope_id') or ('*' if proposed_scope == 'global' else None),
            'proposed_classification': proposed_class,
            'proposed_topic': args.get('proposed_topic'),
            'consolidates_rule_ids': list(args.get('consolidates_rule_ids') or []),
            'pattern_fingerprint': fingerprint,
            'status': 'pending',
            'active_rule_created': False,  # Inferred preferences NEVER silently become active rules (CI-07.5).
            'created_at': now,
            'updated_at': now,
        }
        saved = store.put(GLOBAL_PROJECT_ID, 'rule_recommendation', rec_id, data, expected=None, request_id=req)
        return {'suppressed': False, 'recommendation': saved['data'], 'revision': saved['revision']}

    if action == 'decide':
        rec_id = _require_nonempty_str(args, 'recommendation_id')
        decision = _require_nonempty_str(args, 'decision').lower()
        if decision not in REC_DECISIONS:
            raise ValueError(f'Unsupported decision: {decision}')
        rec = store.get(GLOBAL_PROJECT_ID, 'rule_recommendation', rec_id)
        if not rec:
            raise ValueError(f'Rule recommendation not found: {rec_id}')
        data = dict(rec['data'])
        status_map = {'accept': 'accepted', 'reject': 'rejected', 'defer': 'deferred'}
        data['status'] = status_map[decision]
        data['updated_at'] = _now_iso()

        created_rule = None
        if decision == 'accept':
            # Owner approved: promote recommendation to an active rule (and supersede consolidated rules if any, CI-A23).
            put_res = _op_rule_put(
                store,
                {
                    'title': args.get('title') or data['proposed_title'],
                    'content': args.get('content') or data['proposed_content'],
                    'classification': args.get('classification') or data['proposed_classification'],
                    'scope': args.get('scope') or data['proposed_scope'],
                    'scope_id': args.get('scope_id') or data.get('proposed_scope_id'),
                    'topic': args.get('topic') or data.get('proposed_topic'),
                    'origin': 'approved_recommendation',
                    'status': 'active',
                    'rationale': f'Approved recommendation {rec_id}: {data["pattern"]}',
                    'owner_confirmed': True,
                    'request_id': f'{req}-promote',
                },
            )
            created_rule = put_res['rule']
            data['active_rule_created'] = True
            data['created_rule_id'] = created_rule['rule_id']
            for old_id in data.get('consolidates_rule_ids') or []:
                old_rec = _find_rule_record(store, old_id)
                if old_rec and old_rec['data'].get('status') == 'active':
                    _op_rule_set_status(
                        store,
                        {
                            'rule_id': old_id,
                            'status': 'superseded',
                            'superseded_by': created_rule['rule_id'],
                            'reason': f'Consolidated by recommendation {rec_id}',
                            'owner_confirmed': True,
                            'request_id': f'{req}-sup-{old_id}',
                        },
                    )

        saved = store.put(
            GLOBAL_PROJECT_ID,
            'rule_recommendation',
            rec_id,
            data,
            expected=args.get('expected') if 'expected' in args else rec['revision'],
            request_id=req,
        )
        return {'recommendation': saved['data'], 'created_rule': created_rule, 'revision': saved['revision']}

    raise ValueError(f'Unsupported rule.recommend action: {action}')


def _op_rule_context(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    """Manage reusable shared owner context (CI-03)."""
    action = str(args.get('action') or 'list').strip().lower()
    req = _req_id(args, 'shared-ctx')

    if action == 'put':
        category = _require_nonempty_str(args, 'category').lower()
        if category not in SHARED_CONTEXT_CATEGORIES:
            raise ValueError(f'Unsupported shared context category: {category}')
        content = _require_nonempty_str(args, 'content')
        _reject_secrets(content, 'shared context content')
        confidentiality = str(args.get('confidentiality') or 'internal').strip().lower()
        if confidentiality not in CONFIDENTIALITY_LEVELS:
            raise ValueError(f'Unsupported confidentiality: {confidentiality}')
        scope = str(args.get('scope') or 'global').strip().lower()
        scope_id = str(args.get('scope_id') or ('*' if scope == 'global' else _require_nonempty_str(args, 'project_id')))
        store_pid = scope_id if scope == 'project' else GLOBAL_PROJECT_ID
        context_id = str(args.get('context_id') or f'ctx-{uuid.uuid4().hex[:14]}').strip()
        existing = store.get(store_pid, 'shared_context', context_id)
        now = _now_iso()
        data = {
            'context_id': context_id,
            'category': category,
            'content': content,
            'confidentiality': confidentiality,
            'scope': scope,
            'scope_id': scope_id,
            'status': str(args.get('status') or 'active').lower(),
            'expires_at': args.get('expires_at'),
            'version': (int(existing['data']['version']) + 1) if existing else 1,
            'created_at': existing['data']['created_at'] if existing else now,
            'updated_at': now,
        }
        saved = store.put(
            store_pid,
            'shared_context',
            context_id,
            data,
            expected=args.get('expected') if 'expected' in args else (existing['revision'] if existing else None),
            request_id=req,
        )
        return {'context': saved['data'], 'revision': saved['revision']}

    if action == 'list':
        as_of = _parse_iso(args.get('as_of')) or datetime.now(timezone.utc)
        project_id = args.get('project_id')
        role = args.get('role')
        external_deliverable = bool(args.get('external_deliverable', False))
        category = args.get('category')

        items: list[dict[str, Any]] = []
        for rec in store.list(project_id=None, kind='shared_context'):
            d = rec['data']
            if d.get('status') != 'active':
                continue
            exp = _parse_iso(d.get('expires_at'))
            if exp and as_of >= exp:
                continue
            if d.get('scope') == 'project' and d.get('scope_id') != project_id:
                continue
            if category and d.get('category') != category:
                continue
            # Confidentiality & worker role boundaries (CI-03.6, CI-11).
            if external_deliverable and d.get('confidentiality') != 'external_safe':
                continue
            if role == 'worker' and d.get('confidentiality') == 'private':
                continue
            items.append(d)
        items.sort(key=lambda c: (c['category'], c['context_id']))
        return {'total': len(items), 'contexts': items}

    raise ValueError(f'Unsupported rule.context action: {action}')


def _op_rule_drift(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    """Check or non-destructively repair managed harness instruction files (CI-09, CI-A20)."""
    from tools.maven.hooks import adapters

    harness = _require_nonempty_str(args, 'harness').lower()
    if harness not in adapters.SUPPORTED_HARNESSES:
        raise ValueError(f'Unsupported harness: {harness}')
    profile_root = Path(_require_nonempty_str(args, 'profile_root'))
    action = str(args.get('action') or 'check').strip().lower()
    if action not in ('check', 'repair'):
        raise ValueError(f'Unsupported rule.drift action: {action}')

    resolved = _op_rule_resolve(store, args)
    expected_body = resolved['rendered_rules'] or '(No active managed rules)'

    rel = adapters.HARNESS_ADAPTER_PATHS[harness]['instructions']
    if args.get('target_relpath'):
        rel = str(args['target_relpath'])
    target_path = profile_root / rel

    if action == 'check':
        drift = adapters.check_rules_drift(target_path, expected_body)
        return {
            'harness': harness,
            'target_path': str(target_path),
            'effective_digest': resolved['effective_digest'],
            'drift': drift,
        }

    repaired = adapters.repair_rules_file(
        target_path,
        expected_body,
        allow_overwrite_local=bool(args.get('allow_overwrite_local', False)),
    )
    return {
        'harness': harness,
        'target_path': str(target_path),
        'effective_digest': resolved['effective_digest'],
        **repaired,
    }


def _op_rule_confirm_delivery(store: Any, args: dict[str, Any]) -> dict[str, Any]:
    _ensure_local_tables(store)
    delivery_id = _require_nonempty_str(args, 'delivery_id')
    confirmed = args.get('confirmed')
    if not isinstance(confirmed, bool):
        raise ValueError('confirmed must be a boolean')
    source = str(args.get('confirmation_source') or '').strip()
    reason = str(args.get('reason') or '').strip() or None

    row = store.db.execute(
        'SELECT * FROM hm_rule_deliveries WHERE delivery_id = ?',
        (delivery_id,),
    ).fetchone()
    if not row:
        raise ValueError(f'Rule delivery receipt not found: {delivery_id}')

    current_policy = _assert_fresh_policy(store, args.get('expected_policy_digest'))
    saved_policy = row['policy_digest'] or ''
    if saved_policy and saved_policy != current_policy:
        with store.transaction():
            store.db.execute(
                "UPDATE hm_rule_deliveries SET status = 'stale_policy_rejected', confirmed_at = NULL, reason = ? WHERE delivery_id = ?",
                ('policy_changed_after_preparation', delivery_id),
            )
        raise ValueError('Stale policy: disclosure controls changed after preparation; delivery rejected.')

    if confirmed:
        if source.lower() in INVALID_CONFIRMATION_SOURCES:
            raise ValueError('Cannot confirm rule delivery without verified native delivery evidence.')
        rec_pid = row['project_id']
        if rec_pid != GLOBAL_PROJECT_ID and hasattr(store, 'permitted'):
            if not store.permitted(rec_pid, 'project', rec_pid, destination='model'):
                raise ValueError('Stale policy: project is no longer permitted for model disclosure.')
        for rid in json.loads(row['rule_versions_json'] or '{}'):
            rrec = _find_rule_record(store, rid, project_id=rec_pid if rec_pid != GLOBAL_PROJECT_ID else None)
            if rrec and not _is_model_permitted(store, rrec['project_id'], 'rule', rid, rrec['data']):
                raise ValueError('Stale policy: an included rule is no longer permitted for model disclosure.')
        new_status = 'loaded'
        confirmed_at = _now_iso()
    else:
        new_status = 'unverified'
        confirmed_at = None
        if not reason:
            reason = 'harness_could_not_confirm_instruction_delivery'

    with store.transaction():
        store.db.execute(
            '''
            UPDATE hm_rule_deliveries
            SET status = ?, confirmed_at = ?, confirmation_source = ?, reason = ?
            WHERE delivery_id = ?
            ''',
            (new_status, confirmed_at, source or None, reason, delivery_id),
        )

    return {
        'delivery_id': delivery_id,
        'status': new_status,
        'confirmed': confirmed,
        'policy_digest': current_policy,
        'confirmation_source': source or None,
        'confirmed_at': confirmed_at,
        'reason': reason,
    }


_OPS = {
    'skill.register': _op_skill_register,
    'skill.publish': _op_skill_publish,
    'skill.rollback': _op_skill_rollback,
    'skill.list': _op_skill_list,
    'skill.discover': _op_skill_list,
    'skill.activate': _op_skill_activate,
    'skill.sync_status': _op_skill_sync_status,
    'skill.repair': _op_skill_repair,
    'skill.recommend': _op_skill_recommend,
    'skill.export_public': _op_skill_export_public,
    'rule.put': _op_rule_put,
    'rule.set_status': _op_rule_set_status,
    'rule.rollback': _op_rule_rollback,
    'rule.list': _op_rule_list,
    'rule.resolve': _op_rule_resolve,
    'rule.resolve_conflict': _op_rule_resolve_conflict,
    'rule.recommend': _op_rule_recommend,
    'rule.context': _op_rule_context,
    'rule.drift': _op_rule_drift,
    'rule.confirm_delivery': _op_rule_confirm_delivery,
}


def handle(store: Any, op: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
    """Dispatch `skill.*` and `rule.*` catalog operations."""
    if not isinstance(op, str) or op not in _OPS:
        raise ValueError(f'Unsupported catalog operation: {op!r}')
    if args is None:
        payload: dict[str, Any] = {}
    elif isinstance(args, dict):
        payload = args
    else:
        raise ValueError('args must be a dict')
    return _OPS[op](store, payload)
