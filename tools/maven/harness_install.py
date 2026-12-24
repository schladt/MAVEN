"""Editable, guarded, offline install & rollback planner + owner operator CLI for native OMP/AGY.

Responsibilities:
- Complete local MCP (`maven --root ABS mcp --project UUID`) and continuity/recall linkage for
  native OMP and AGY without globally pinning a single project UUID.
- Global profile installs workspace-scoped continuity/recall hooks (`target_kind='workspace'` for
  OMP, `--workspace-scoped` for AGY, or explicit `--nexus` for a global Nexus profile) that
  resolve the active project dynamically from verified local `(device_id, st_dev, st_ino)`
  `workspace.list` bindings.
- Per-project workspaces receive project-scoped MCP entries (`.omp/mcp.json` for OMP,
  `.agents/mcp_config.json` for AGY) invoking `maven --root ABS mcp --project UUID`.
- Controlled activation (`--phase activate`) removes recognized legacy double writers (v0.1
  `maven-mcp` / `tools.fleet_agy_leader mcp` MCP entries, legacy `<!-- MAVEN BEGIN -->` blocks,
  legacy `maven-turn.js` / `maven-lifecycle.js` / `maven-fleet` hooks) while strictly retaining
  Fleet access (OMP `maven-fleet.js` and AGY `hooks.json["maven-leader"]`) and all unrelated
  owner configuration.
- Zero AWS dependency. Planning and status inspection are strictly read-only and never touch live
  harness files. Application requires an explicit exact SHA-256 `confirm_digest` and writes an
  exact rollback bundle BEFORE mutating any target file.
"""
from __future__ import annotations

import argparse
import base64
from contextlib import closing
from datetime import datetime, timezone
import errno
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import stat
import sys
import tempfile
from typing import Any
from uuid import UUID

from maven_resources import resource_path
from tools.harness import _same_skill_receipt, agy_skill_roots, skill_bodies
from tools.uninstall import local as installer
from tools.uninstall.common import read_private

from .hooks import adapters


SCHEMA_VERSION = 1
SUPPORTED_HARNESSES = adapters.SUPPORTED_HARNESSES
SUPPORTED_PHASES = ('stage', 'activate')

LEGACY_OMP_RETIRED_EXTENSIONS = (
    '.omp/agent/extensions/maven-turn.js',
    '.omp/agent/extensions/maven-lifecycle.js',
)
LEGACY_GUIDANCE_RE = re.compile(
    r'\n?<!-- MAVEN BEGIN -->\n.*?\n<!-- MAVEN END -->\n?',
    re.DOTALL,
)
_UUID_RE = re.compile(r'^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$')

_DEFAULT_MANAGED_RULES_BODY = resource_path('templates/harness/startup.md').read_text(encoding='utf-8').strip()


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace('+00:00', 'Z')


def _canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False, allow_nan=False)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_text(text: str) -> str:
    return _sha256_bytes(text.encode('utf-8'))


def _canonical_uuid(value: str, label: str = 'project_id') -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f'{label} must be a canonical lowercase UUID')
    raw = value.strip()
    try:
        if str(UUID(raw)) != raw:
            raise ValueError(f'{label} must be a canonical lowercase UUID')
    except ValueError as exc:
        raise ValueError(f'{label} must be a canonical lowercase UUID') from exc
    return raw


def _abs_path(value: str | Path, label: str) -> Path:
    if not isinstance(value, (str, Path)) or not str(value).strip():
        raise ValueError(f'{label} must be a non-empty absolute path')
    raw = str(value).strip()
    if '\x00' in raw or '\n' in raw or '\r' in raw:
        raise ValueError(f'{label} contains invalid control characters')
    p = Path(raw).expanduser()
    if not p.is_absolute() or '..' in p.parts:
        raise ValueError(f'{label} must be an absolute path without parent traversal')
    return p


def _is_macos_system_alias(comp: Path) -> bool:
    if sys.platform != 'darwin':
        return False
    if str(comp) not in ('/var', '/tmp'):
        return False
    try:
        return comp.lstat().st_uid == 0
    except OSError:
        return False


def _validate_safe_path(path: Path, *, expect_file: bool = True) -> None:
    """Reject symlinks (on target or existing ancestors), unsafe modes, hardlinks, or wrong owner."""
    if not path.is_absolute() or '..' in path.parts:
        raise ValueError(f'Path must be absolute without parent traversal: {path}')
    for comp in (path, *path.parents):
        if comp == Path('/'):
            break
        try:
            st = comp.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(st.st_mode):
            if comp != path and _is_macos_system_alias(comp):
                continue
            raise ValueError(f'Symlink path component rejected: {comp}')
        if comp == path:
            if expect_file:
                if not stat.S_ISREG(st.st_mode):
                    raise ValueError(f'Target is not a regular file: {path}')
                if st.st_uid != os.geteuid():
                    raise ValueError(f'Target is not owned by current user: {path}')
                if st.st_nlink != 1:
                    raise ValueError(f'Hardlinked target file rejected: {path}')
                if stat.S_IMODE(st.st_mode) & 0o022:
                    raise ValueError(f'Group- or world-writable target rejected: {path}')
            else:
                if not stat.S_ISDIR(st.st_mode):
                    raise ValueError(f'Directory path is not a directory: {path}')


def _read_safe_bytes(path: Path) -> tuple[bytes | None, int | None]:
    """Read file bytes safely without following symlinks; returns (bytes_or_None, mode_or_None)."""
    _validate_safe_path(path, expect_file=True)
    if not path.exists():
        return None, None
    flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0)
    fd = os.open(path, flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid() or st.st_nlink != 1:
            raise ValueError(f'Target failed regular-file/ownership verification: {path}')
        if stat.S_IMODE(st.st_mode) & 0o022:
            raise ValueError(f'Group- or world-writable target rejected: {path}')
        chunks: list[bytes] = []
        total = 0
        while True:
            block = os.read(fd, 65536)
            if not block:
                break
            total += len(block)
            if total > 4 * 1024 * 1024:
                raise ValueError(f'Target file exceeds 4 MiB safety limit: {path}')
            chunks.append(block)
        return b''.join(chunks), stat.S_IMODE(st.st_mode)
    finally:
        os.close(fd)


def _atomic_write_bytes(path: Path, data: bytes, *, mode: int = 0o600) -> list[str]:
    """Atomically write bytes to `path`, returning any newly created ancestor directories."""
    _validate_safe_path(path, expect_file=True)
    created_dirs: list[str] = []
    missing_parents: list[Path] = []
    cur = path.parent
    while cur != cur.parent and not cur.exists():
        missing_parents.append(cur)
        cur = cur.parent
    for d in reversed(missing_parents):
        d.mkdir(mode=0o700)
        created_dirs.append(str(d))
    _validate_safe_path(path, expect_file=True)
    fd, tmp_name = tempfile.mkstemp(prefix='.maven-hi-', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as stream:
            os.fchmod(stream.fileno(), mode)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
    return created_dirs


def _load_json_doc(raw: bytes | None, path: Path) -> dict[str, Any]:
    if raw is None or not raw.strip():
        return {}
    def _no_dups(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for k, v in pairs:
            if k in out:
                raise ValueError(f'Duplicate JSON key {k!r} in {path}')
            out[k] = v
        return out
    try:
        doc = json.loads(raw.decode('utf-8'), object_pairs_hook=_no_dups)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f'Invalid JSON in {path}: {exc}') from exc
    if not isinstance(doc, dict):
        raise ValueError(f'Expected JSON object in {path}')
    return doc


def _encode_json(doc: dict[str, Any]) -> str:
    return json.dumps(doc, indent=2, ensure_ascii=False) + '\n'


def _is_legacy_omp_mcp(entry: Any) -> bool:
    """Recognize exact v0.1 OMP double-writer MCP server entries (maven-mcp direct or /usr/bin/env)."""
    if not isinstance(entry, dict):
        return False
    cmd = entry.get('command')
    args = entry.get('args')
    if not isinstance(cmd, str) or not isinstance(args, list) or not all(isinstance(a, str) for a in args):
        return False
    if Path(cmd).name == 'maven-mcp':
        return True
    if cmd == '/usr/bin/env' and args and Path(args[-1]).name == 'maven-mcp':
        return True
    return False


def _is_legacy_agy_mcp(entry: Any) -> bool:
    """Recognize exact v0.1 AGY double-writer MCP server entries (fleet_agy_leader / fleet_agy / maven-mcp)."""
    if not isinstance(entry, dict):
        return False
    cmd = entry.get('command')
    args = entry.get('args')
    if not isinstance(cmd, str) or not isinstance(args, list) or not all(isinstance(a, str) for a in args):
        return False
    if Path(cmd).name == 'maven-mcp':
        return True
    if '-m' in args:
        idx = args.index('-m')
        if idx + 1 < len(args) and args[idx + 1] in ('tools.fleet_agy_leader', 'tools.fleet_agy'):
            return idx + 2 < len(args) and args[idx + 2] == 'mcp'
    return False


def _is_v02_mcp(entry: Any) -> tuple[bool, str | None]:
    """Recognize a v0.2 `maven --root ABS mcp --project UUID` entry and return (ok, project_id)."""
    if not isinstance(entry, dict):
        return False, None
    cmd = entry.get('command')
    args = entry.get('args')
    if (
        isinstance(cmd, str)
        and cmd
        and isinstance(args, list)
        and len(args) == 5
        and args[0] == '--root'
        and isinstance(args[1], str)
        and Path(args[1]).is_absolute()
        and args[2] == 'mcp'
        and args[3] == '--project'
        and isinstance(args[4], str)
        and bool(_UUID_RE.fullmatch(args[4]))
    ):
        return True, args[4]
    return False, None


def _is_legacy_agy_fleet_hook(spec: Any) -> bool:
    """Recognize legacy v0.1 `maven-fleet` AGY hook (distinct from retained `maven-leader`)."""
    if not isinstance(spec, dict):
        return False
    text = _canonical_json(spec)
    return 'tools.fleet_agy' in text and 'tools.fleet_agy_leader' not in text


def _is_recognized_legacy_omp_ext(text: str) -> bool:
    """Recognize retired v0.1 OMP turn/lifecycle extensions."""
    markers = ('tools.turn_hook', 'maven-turn', 'maven-lifecycle', 'maven-session-hook', 'MAVEN_HOME')
    return any(m in text for m in markers) and 'MAVEN OMP native continuity' not in text


# Earlier shipped extension templates, before substituting the four binding constants.
_PRIOR_OMP_TEMPLATES = {
    '2d0e8e409106305d7751f9d832ee78b3c2df199d6bf06d9f7dc5e396d7bc601a',
    '3bb5c8bb811d16a44708416807894b6a4fe79b875d407f3e8db67da3b5742ca5',
    '4f1c10c5f7a66b70d135adc95c1ec5e616565809bd1d2ac1f91f411de9c16c7f',
}


def _is_recognized_v02_omp_ext(text: str, *, root: Path | None = None) -> bool:
    # Marker comments alone do not establish ownership of a locally edited extension.
    bindings = re.search(r'^const BIN = (.+);\nconst ROOT = (.+);\nconst BOUND_PROJECT_ID = null;\n'
                         r'const TARGET_KIND = "(?:workspace|nexus)";$', text, re.MULTILINE)
    if not bindings or (root is not None and bindings[2] != json.dumps(str(root))):
        return False
    try:
        for literal in bindings.groups():
            path = json.loads(literal)
            if not isinstance(path, str) or not Path(path).is_absolute() or json.dumps(path) != literal:
                return False
    except ValueError:
        return False
    template = (text[:bindings.start()] + 'const BIN = __MAVEN_BIN__;\nconst ROOT = __MAVEN_ROOT__;\n'
                'const BOUND_PROJECT_ID = __MAVEN_PROJECT_ID__;\nconst TARGET_KIND = __MAVEN_TARGET_KIND__;'
                + text[bindings.end():])
    return (_sha256_text(template) in _PRIOR_OMP_TEMPLATES
            or template == (adapters.hooks_dir() / 'omp_continuity.js').read_text(encoding='utf-8'))


def _replace_agy_continuity(doc, entry):
    """Only migrate the exact generated handler set, including its former pre-tool twin."""
    key = adapters.AGY_CONTINUITY_HOOK_KEY
    if key in doc:
        old = doc[key]
        error = 'Customized or unrecognized AGY maven hook preserved'
        try:
            command = old['SessionStart'][0]['command']
            if not isinstance(command, str):
                raise ValueError(error)
            parts = shlex.split(command)
            expected = shlex.split(entry['SessionStart'][0]['command'])
            if not Path(parts[1]).is_absolute() or parts[2:] != expected[2:]:
                raise ValueError(error)
            previous = adapters.render_agy_hooks(parts[1:], timeout=entry['SessionStart'][0]['timeout'])[key]
        except (AttributeError, IndexError, KeyError, TypeError, ValueError) as exc:
            raise ValueError(error) from exc
        if 'enabled' in old:
            entry['enabled'] = previous['enabled'] = old['enabled']
        if 'PreToolUse' in old:
            previous['PreToolUse'] = previous['PostToolUse']
        if old != previous:
            raise ValueError(error)
    doc[key] = entry


def _is_legacy_guidance_block(block_text: str) -> bool:
    """Recognize v0.1 Every-turn / legacy MAVEN skill guidance block."""
    markers = ('MAVEN project memory', 'Every turn', 'maven` skill', 'maven skill')
    return any(m in block_text for m in markers)


def _extract_agy_hook_project_pin(spec: Any) -> str | None:
    """If an AGY hook spec pins `--project-id UUID`, return that UUID."""
    if not isinstance(spec, dict):
        return None
    for event, entries in spec.items():
        if event == 'enabled' or not isinstance(entries, list):
            continue
        for item in entries:
            if not isinstance(item, dict):
                continue
            handlers = item.get('hooks') if isinstance(item.get('hooks'), list) else [item]
            for h in handlers:
                cmd = h.get('command') if isinstance(h, dict) else None
                if not isinstance(cmd, str):
                    continue
                try:
                    parts = shlex.split(cmd)
                except ValueError:
                    parts = cmd.split()
                for idx, tok in enumerate(parts):
                    if tok == '--project-id' and idx + 1 < len(parts):
                        return parts[idx + 1]
                    if tok.startswith('--project-id='):
                        return tok.split('=', 1)[1]
    return None


def _extract_omp_ext_project_pin(text: str) -> str | None:
    m = re.search(r'const\s+BOUND_PROJECT_ID\s*=\s*"([0-9a-f-]{36})"\s*;', text)
    return m.group(1) if m else None


def _is_global_mcp_path(path: Path) -> bool:
    parts = path.parts
    return (
        parts[-3:] == ('.omp', 'agent', 'mcp.json')
        or parts[-3:] == ('.gemini', 'config', 'mcp_config.json')
    )


def _is_global_omp_ext_path(path: Path) -> bool:
    return path.parts[-4:] == ('.omp', 'agent', 'extensions', 'maven-continuity.js')


def _is_omp_fleet_path(path: Path) -> bool:
    return path.parts[-4:] == ('.omp', 'agent', 'extensions', 'maven-fleet.js')


def _is_global_agy_hooks_path(path: Path) -> bool:
    return path.parts[-3:] == ('.gemini', 'config', 'hooks.json')


def _load_workspaces_from_store(runtime_root: Path) -> list[tuple[str, Path]]:
    """Read verified active local workspaces from `Store(runtime_root)` without mutating anything."""
    from .store import Store

    results: list[tuple[str, Path]] = []
    with closing(Store(runtime_root)) as store:
        local_dev = store.device_id
        for rec in store.list(kind='workspace'):
            data = rec.get('data') or {}
            if data.get('detached') or data.get('device_id') != local_dev:
                continue
            pid = rec.get('project_id')
            raw_path = data.get('path')
            dev = data.get('device')
            ino = data.get('inode')
            if not isinstance(pid, str) or not isinstance(raw_path, str):
                continue
            try:
                pid = _canonical_uuid(pid)
                p = Path(raw_path).resolve(strict=True)
                st = p.stat()
            except (ValueError, OSError):
                continue
            if str(p) != raw_path or not p.is_dir() or (st.st_dev, st.st_ino) != (dev, ino):
                continue
            if not store.get(pid, 'project', pid):
                continue
            results.append((pid, p))
    results.sort(key=lambda item: (item[0], str(item[1])))
    return results


def _normalize_project_workspaces(
    project_workspaces: list[tuple[str, str | Path]] | dict[str, str | Path] | None,
    runtime_root: Path,
) -> list[tuple[str, Path]]:
    if not project_workspaces:
        return []
    pairs = list(project_workspaces.items()) if isinstance(project_workspaces, dict) else list(project_workspaces)
    out: list[tuple[str, Path]] = []
    seen_dirs: dict[Path, str] = {}
    root_resolved = runtime_root.resolve() if runtime_root.exists() else runtime_root
    for raw_pid, raw_dir in pairs:
        pid = _canonical_uuid(str(raw_pid), 'project_id')
        ws = _abs_path(raw_dir, 'workspace')
        _validate_safe_path(ws, expect_file=False)
        if not ws.exists() or not ws.is_dir():
            raise ValueError(f'Project workspace directory does not exist: {ws}')
        ws_resolved = ws.resolve(strict=True)
        if ws_resolved.is_relative_to(root_resolved) or root_resolved.is_relative_to(ws_resolved):
            raise ValueError(f'Project workspace must stay outside the private profile root: {ws}')
        if ws_resolved in seen_dirs and seen_dirs[ws_resolved] != pid:
            raise ValueError(f'Conflicting project UUIDs mapped to the same workspace directory: {ws_resolved}')
        seen_dirs[ws_resolved] = pid
        if (pid, ws_resolved) not in out:
            out.append((pid, ws_resolved))
    out.sort(key=lambda item: (str(item[1]), item[0]))
    return out


def _make_action(
    *,
    action_id: str,
    harness: str,
    scope: str,
    project_id: str | None,
    category: str,
    path: Path,
    before_bytes: bytes | None,
    after_text: str | None,
    summary: str,
    conflict: str | None = None,
) -> dict[str, Any]:
    before_exists = before_bytes is not None
    before_sha = _sha256_bytes(before_bytes) if before_bytes is not None else None
    if conflict is not None:
        return {
            'action_id': action_id,
            'enabled': False,
            'harness': harness,
            'scope': scope,
            'project_id': project_id,
            'category': category,
            'path': str(path),
            'operation': 'conflict',
            'before_exists': before_exists,
            'before_sha256': before_sha,
            'after_sha256': None,
            'after_content': None,
            'conflict': conflict,
            'summary': summary,
        }
    after_bytes = after_text.encode('utf-8') if after_text is not None else None
    after_sha = _sha256_bytes(after_bytes) if after_bytes is not None else None
    if before_bytes == after_bytes:
        op = 'noop'
    elif before_bytes is None and after_bytes is not None:
        op = 'create'
    elif before_bytes is not None and after_bytes is None:
        op = 'delete'
    else:
        op = 'update'
    return {
        'action_id': action_id,
        'enabled': op in ('create', 'update', 'delete'),
        'harness': harness,
        'scope': scope,
        'project_id': project_id,
        'category': category,
        'path': str(path),
        'operation': op,
        'before_exists': before_exists,
        'before_sha256': before_sha,
        'after_sha256': after_sha,
        'after_content': after_text,
        'conflict': None,
        'summary': summary,
    }


def _compute_plan_digest(plan: dict[str, Any]) -> str:
    """Compute canonical SHA-256 over the exact guard-relevant fields of a plan."""
    canonical_actions = []
    for act in plan.get('actions') or []:
        if not act.get('enabled'):
            continue
        canonical_actions.append({
            'action_id': act['action_id'],
            'harness': act['harness'],
            'scope': act['scope'],
            'project_id': act.get('project_id'),
            'category': act['category'],
            'path': act['path'],
            'operation': act['operation'],
            'before_exists': act['before_exists'],
            'before_sha256': act['before_sha256'],
            'after_sha256': act['after_sha256'],
        })
        if act['category'] == 'legacy_skill_removal':
            canonical_actions[-1]['ownership'] = act.get('ownership')
    payload = {
        'schema': plan.get('schema'),
        'phase': plan.get('phase'),
        'runtime_root': plan.get('runtime_root'),
        'maven_bin': plan.get('maven_bin'),
        'python_bin': plan.get('python_bin'),
        'profile_home': plan.get('profile_home'),
        'harnesses': plan.get('harnesses'),
        'nexus': bool(plan.get('nexus', False)),
        'actions': canonical_actions,
    }
    return _sha256_text(_canonical_json(payload))


def _compute_rollback_digest(bundle: dict[str, Any]) -> str:
    canonical_entries = []
    for entry in bundle.get('entries') or []:
        canonical_entries.append({
            'path': entry['path'],
            'before_exists': entry['before_exists'],
            'before_sha256': entry['before_sha256'],
            'before_mode': entry['before_mode'],
            'after_sha256': entry['after_sha256'],
            'created_dirs': entry.get('created_dirs', []),
        })
    payload = {
        'schema': bundle.get('schema'),
        'plan_digest': bundle.get('plan_digest'),
        'phase': bundle.get('phase'),
        'runtime_root': bundle.get('runtime_root'),
        'entries': canonical_entries,
    }
    return _sha256_text(_canonical_json(payload))


def _inspect_retained_fleet(profile_home: Path | None, harnesses: list[str]) -> list[dict[str, Any]]:
    retained: list[dict[str, Any]] = []
    if profile_home is None:
        return retained
    if 'omp' in harnesses:
        fleet_js = profile_home / adapters.HARNESS_ADAPTER_PATHS['omp']['fleet_extension']
        try:
            raw, _ = _read_safe_bytes(fleet_js)
            retained.append({
                'harness': 'omp',
                'component': 'maven-fleet.js',
                'path': str(fleet_js),
                'present': raw is not None,
                'sha256': _sha256_bytes(raw) if raw is not None else None,
                'disposition': 'preserved',
            })
        except ValueError as exc:
            retained.append({
                'harness': 'omp',
                'component': 'maven-fleet.js',
                'path': str(fleet_js),
                'present': fleet_js.exists() or fleet_js.is_symlink(),
                'sha256': None,
                'disposition': 'preserved_unsafe',
                'error': str(exc),
            })
    if 'agy' in harnesses:
        hooks_path = profile_home / adapters.HARNESS_ADAPTER_PATHS['agy']['hooks']
        try:
            raw, _ = _read_safe_bytes(hooks_path)
            doc = _load_json_doc(raw, hooks_path) if raw is not None else {}
            leader = doc.get(adapters.AGY_FLEET_LEADER_HOOK_KEY)
            retained.append({
                'harness': 'agy',
                'component': f'hooks.json[{adapters.AGY_FLEET_LEADER_HOOK_KEY!r}]',
                'path': str(hooks_path),
                'present': leader is not None,
                'sha256': _sha256_text(_canonical_json(leader)) if leader is not None else None,
                'disposition': 'preserved',
            })
        except ValueError as exc:
            retained.append({
                'harness': 'agy',
                'component': f'hooks.json[{adapters.AGY_FLEET_LEADER_HOOK_KEY!r}]',
                'path': str(hooks_path),
                'present': False,
                'sha256': None,
                'disposition': 'preserved_unreadable',
                'error': str(exc),
            })
    return retained


def _build_next_steps(plan: dict[str, Any], plan_path: str = '<PLAN_JSON>', rollback_path: str = '<ROLLBACK_JSON>') -> list[str]:
    digest = plan['plan_digest']
    phase = plan['phase']
    cmd = 'python3 -B -m tools.maven.harness_install'
    steps = [
        f'1. Review {plan_path}. You may disable individual actions (enabled=false) or edit after_content safely.',
        f'2. If edited, validate safety guards (no global UUID pin, Fleet & owner entries preserved) and re-seal: {cmd} seal --plan {plan_path} --in-place',
        (
            f'3. Apply exact reviewed plan (writes 0600 rollback bundle before any mutation): '
            f'{cmd} apply --plan {plan_path} --rollback-out {rollback_path} --confirm-digest {digest}'
        ),
        (
            f'4. Verify offline status, Fleet coexistence, and per-project MCP scope: {cmd} status '
            f'--root {shlex.quote(plan["runtime_root"])}'
            + (f' --profile-home {shlex.quote(plan["profile_home"])}' if plan.get('profile_home') else '')
            + (' --from-store' if plan.get('project_workspaces') else '')
        ),
        (
            f'5. To roll back cleanly later (preview first by omitting --confirm-digest): '
            f'{cmd} rollback --rollback {rollback_path} --confirm-digest <ROLLBACK_DIGEST>'
        ),
    ]
    if phase == 'stage' and plan.get('legacy_double_writers'):
        steps.append(
            '6. Legacy double writers were preserved during stage; re-plan with --phase activate '
            'only at controlled activation after verifying local v0.2 service and backup.'
        )
    steps.append(
        '7. Restart affected OMP/AGY sessions after applying. Existing OMP maven-fleet.js and AGY '
        'hooks.json["maven-leader"] remain intact for Fleet coexistence.'
    )
    return steps


# Digest of concatenated file SHA-256 hex strings in relative-path order.
# Only retire intact public bundles; never infer ownership from front matter.
_LEGACY_MAVEN_DIGESTS = {
    '8cb08c4711c868fc0ab379faee7d70d48505ea8d45136f471fb5a20f07ee8f44',  # v0.2.0
    '0e7c32407ca57b02c3aeaf457d1f74bc1824bce7245706d5915136ac21cf070a',  # 632ba34
    '9a1783922c7c97e92b6d017e024c1757a02d1f2aedee846be5608c1bd6f7fb06',  # a8c5e6a
}
# Bootstrap only paths predating the local receipt. Never fall back over a recorded owner edit.
_PRIOR_SKILL_FILES = {
    'recall/SKILL.md': {'3bc63a51b1a7ce68d83c1f415f65ed91db505c65d40f07a5152ad476ebe263b2'},
    'maven-core/SKILL.md': {
        'cbe551aca9fb13f3573684caf01b0764f8dd443e3e1b6a1558e2d927f285511a',
        '06b56296068086106278d79a9a1bedb9d26188b3c7c920565ed8332fcc9f7dc3',
        'df0f1a380f5b3e9270267f7217fb3bdca840fe0f033ae3c912fc6f5c8052682c',
    },
    'maven-core/references/update.md': {
        '99b0ff31262fe232fd45d55946f31d9e64cc522c04e266499c80cda920b1dc8d',
        'b49590035e6780b7079c387f7cfd754134233cc7019b0216d362efb77fc1e6c0',  # f1e7b4a8
        '89409f504daee60621baa5a26c5c0934650f1bec9e13d99305664ca3899a1f39',
    },
}


def _skill_files(harness: str, bodies: dict[str, bytes], *, workspace: bool = False):
    """Yield the same relative paths and bytes for isolated staging and guarded installation."""
    paths = adapters.HARNESS_ADAPTER_PATHS[harness]
    if not workspace:
        for name, body in bodies.items():
            yield Path(paths['skills']) / name, body
    if harness == 'agy':
        # AGY must recognize a slash command before it will invoke the hook.
        recall = (adapters.HARNESS_PROJECT_PATHS['agy'] if workspace else paths)['recall']
        root = Path(recall).parent.parent
        for alias in ('recall', 'review', 'approver'):
            body = bodies[f'maven-{alias}/SKILL.md']
            header = f'---\nname: maven-{alias}\n'.encode()
            if not body.startswith(header):
                raise ValueError(f'Unexpected skill name for maven-{alias}')
            yield root / alias / 'SKILL.md', body.replace(header, f'---\nname: {alias}\n'.encode(), 1)


def _legacy_homes(profile: Path) -> set[Path]:
    # A custom harness profile can also be referenced by the user's installer.
    # Do not discard missing or inactive registered receipts as if never installed.
    homes = set()
    for base in {profile, Path.home()}:
        default = base / '.maven'
        _validate_safe_path(default / installer.MANIFEST)
        if os.path.lexists(default / installer.MANIFEST):
            homes.add(default)
        registry = base / installer.REGISTRY
        _validate_safe_path(registry)
        if os.path.lexists(registry):
            record = read_private(registry)
            if not isinstance(record, dict) or record.get('schema') != 1 or not isinstance(record.get('homes'), list):
                raise ValueError(f'Untrusted installer registry: {registry}')
            homes.update(_abs_path(p, 'installer home') for p in record['homes'])
    if os.environ.get('MAVEN_HOME'):
        homes.add(_abs_path(os.environ['MAVEN_HOME'], 'MAVEN_HOME'))
    return homes


def _legacy_ownership(profile: Path, directory: Path, files: dict[Path, bytes]) -> str:
    """A matching digest is not permission to override a legacy installer claim."""
    proof = None
    targets = {str(path) for path in files}
    for home in _legacy_homes(profile):
        receipt = home / installer.MANIFEST
        _validate_safe_path(receipt)
        prior = read_private(receipt)
        if (not isinstance(prior, dict) or prior.get('schema') != 1 or prior.get('home') != str(home)
                or not isinstance(prior.get('owned'), dict) or not isinstance(prior.get('skill_references'), list)
                or not all(isinstance(key, str) for key in prior['skill_references'])):
            raise ValueError(f'Untrusted installer ownership: {receipt}')
        owned, refs = prior['owned'], set(prior['skill_references'])
        prefix = str(directory) + '/'
        claims = {key for key in owned.keys() | refs if key.startswith(prefix) or key == str(directory)}
        if not claims:
            continue
        if (proof is not None or prior.get('active', True) is not True or claims != targets
                or not targets <= refs or not targets <= owned.keys()
                or not installer._installation_active(home)):
            raise ValueError(f'Partial, inactive or shared installer ownership; preserved: {directory}')
        pins = {key: owned[key] for key in targets}
        for path, body in files.items():
            actual = installer.inventory(path)
            if (not _same_skill_receipt(actual, pins[str(path)])
                    or actual[''].get('sha256') != _sha256_bytes(body)):
                raise ValueError(f'Legacy skill differs from installer ownership; preserved: {path}')
        proof = 'manifest:' + _sha256_text(_canonical_json([str(home), pins]))
    if proof is not None:
        return proof
    digest = _sha256_text(''.join(map(_sha256_bytes, files.values())))
    if digest not in _LEGACY_MAVEN_DIGESTS:
        raise ValueError(f'Edited or unrecognized legacy skill preserved: {directory}')
    return 'bundle:' + digest


def _legacy_skill_files(profile: Path, directory: Path) -> tuple[dict[Path, bytes], str | None]:
    _validate_safe_path(directory, expect_file=False)
    if not directory.exists():
        return {}, None
    refs = directory / 'references'
    _validate_safe_path(refs, expect_file=False)
    names = ('addressing', 'project', 'reconcile', 'secrets', 'team', 'update')
    files = [directory / 'SKILL.md', *(refs / f'{name}.md' for name in names)]
    entries = set(directory.iterdir())
    if not entries or (entries == {refs} and not any(refs.iterdir())):
        return {}, None  # Empty directories left by a prior activation.
    if (entries != {files[0], refs} or not refs.is_dir()
            or set(refs.iterdir()) != set(files[1:])):
        raise ValueError(f'Incomplete or customized legacy skill preserved: {directory}')
    contents = {}
    for path in files:
        body, _ = _read_safe_bytes(path)
        if body is None:
            raise ValueError(f'Legacy skill changed during planning: {path}')
        contents[path] = body
    return contents, _legacy_ownership(profile, directory, contents)


def _legacy_directories(profile: Path, harness: str) -> list[Path]:
    paths = adapters.HARNESS_ADAPTER_PATHS[harness]
    roots = (agy_skill_roots(profile / paths['mcp'], profile / paths['instructions'])
             if harness == 'agy' else [profile / paths['skills']])
    return [root / 'maven' for root in roots]


_SKILL_RECEIPT = 'harness-skills.json'


def _skill_receipt(root: Path) -> tuple[bytes | None, dict[str, str]]:
    path = root / _SKILL_RECEIPT
    raw, mode = _read_safe_bytes(path)
    if raw is None:
        return None, {}
    owned = _load_json_doc(raw, path)
    if mode != 0o600 or not raw.strip() or any(
        not Path(name).is_absolute() or not isinstance(pin, str) or not re.fullmatch('[0-9a-f]{64}', pin)
        for name, pin in owned.items()
    ):
        raise ValueError(f'Invalid or non-private skill receipt: {path}')
    return raw, owned


def _owned_skill(owned, path, digest):
    if str(path) in owned:
        return owned[str(path)] == digest
    return any(path.match(name) and digest in pins for name, pins in _PRIOR_SKILL_FILES.items())


def _append_skill_receipt(actions, root, raw, owned):
    # Last ordinary action: covered by the plan digest, preflight, atomic writes and rollback.
    changed = False
    for act in actions:
        if act['category'] != 'skill' or not (act['enabled'] or act['operation'] == 'noop'):
            continue
        target, pin = act['path'], act['after_sha256']
        if owned.get(target) != pin:
            owned[target] = pin
            changed = True
    if changed:
        actions.append(_make_action(
            action_id='runtime:skill_receipt', harness='shared', scope='runtime', project_id=None,
            category='skill_receipt', path=root / _SKILL_RECEIPT, before_bytes=raw, after_text=_encode_json(owned),
            summary='Record exact installed skill files for future upgrades.',
        ))


def _plan_skills(actions, base, harness, bodies, phase, owned, project_id=None):
    workspace = project_id is not None
    scope = 'workspace' if workspace else 'profile'
    prefix = f'{harness}:{scope}:' + (f'{project_id[:8]}:' if workspace else '')

    def add(path, before, after, conflict=None, *, retire=False):
        actions.append(_make_action(
            action_id=f'{prefix}skill:{path.relative_to(base)}', harness=harness,
            scope=scope, project_id=project_id, category='legacy_skill_removal' if retire else 'skill',
            path=path, before_bytes=before, after_text=after.decode() if after is not None else None,
            summary=f'{"Retire legacy" if retire else "Install"} {harness.upper()} skill file {path.relative_to(base)}.',
            conflict=conflict,
        ))

    start = len(actions)
    for relative, body in _skill_files(harness, bodies, workspace=workspace):
        path = base / relative
        try:
            before, _ = _read_safe_bytes(path)
        except (OSError, ValueError) as exc:
            add(path, None, None, str(exc))
            continue
        if before is not None and before != body:
            digest = _sha256_bytes(before)
            if not _owned_skill(owned, path, digest):
                add(path, before, None, f'Edited or unrecognized skill file preserved: {path} (sha256={digest})')
                continue
        add(path, before, body)

    # Never fill in a partial replacement around an owner's edited core skill.
    paths = adapters.HARNESS_ADAPTER_PATHS[harness]
    core = base / paths['skills'] / 'maven-core'
    if any(a['conflict'] and Path(a['path']).is_relative_to(core) for a in actions[start:]):
        for action in actions[start:]:
            if Path(action['path']).is_relative_to(core):
                action['enabled'] = False
        return
    if workspace or phase != 'activate':
        return
    for directory in _legacy_directories(base, harness):
        try:
            old, proof = _legacy_skill_files(base, directory)
        except (OSError, ValueError) as exc:
            add(directory / 'SKILL.md', None, None, str(exc), retire=True)
            continue
        for path, before in old.items():
            add(path, before, None, retire=True)
            actions[-1]['ownership'] = proof


def plan_install(
    *,
    runtime_root: str | Path,
    maven_bin: str | Path,
    python_bin: str | Path | None = None,
    harnesses: list[str] | tuple[str, ...] = SUPPORTED_HARNESSES,
    profile_home: str | Path | None = None,
    project_workspaces: list[tuple[str, str | Path]] | dict[str, str | Path] | None = None,
    from_store: bool = False,
    phase: str = 'stage',
    nexus: bool = False,
    per_project_hooks: bool = False,
    include_managed_rules: bool = False,
    hook_timeout: int = 15,
) -> dict[str, Any]:
    """Build an editable, guarded, offline install/activation plan. Strictly read-only."""
    if phase not in SUPPORTED_PHASES:
        raise ValueError(f"phase must be one of {SUPPORTED_PHASES}")
    selected = list(dict.fromkeys(h.strip().lower() for h in harnesses))
    if not selected or any(h not in SUPPORTED_HARNESSES for h in selected):
        raise ValueError(f'harnesses must be a non-empty subset of {SUPPORTED_HARNESSES}')

    root = _abs_path(runtime_root, 'runtime_root')
    mbin = _abs_path(maven_bin, 'maven_bin')
    pbin = _abs_path(python_bin or sys.executable, 'python_bin')
    if any(ch.isspace() for ch in str(mbin)):
        raise ValueError('maven_bin must not contain whitespace')
    if any(ch.isspace() for ch in str(pbin)):
        raise ValueError('python_bin must not contain whitespace')

    prof = _abs_path(profile_home, 'profile_home') if profile_home is not None else None
    if prof is not None and prof.exists():
        _validate_safe_path(prof, expect_file=False)

    ws_pairs = _normalize_project_workspaces(project_workspaces, root)
    if from_store:
        store_pairs = _load_workspaces_from_store(root)
        merged = dict((p, pid) for pid, p in ws_pairs)
        for pid, p in store_pairs:
            if p in merged and merged[p] != pid:
                raise ValueError(f'Explicit workspace mapping conflicts with store binding for {p}')
            merged[p] = pid
        ws_pairs = sorted(((pid, p) for p, pid in merged.items()), key=lambda item: (str(item[1]), item[0]))

    if prof is None and not ws_pairs:
        raise ValueError('Specify at least one target: profile_home and/or project_workspaces (or from_store=True).')
    if nexus and ws_pairs:
        raise ValueError('Use nexus=True for a dedicated global Nexus profile, separate from project workspaces.')

    actions: list[dict[str, Any]] = []
    legacy_writers: list[dict[str, Any]] = []
    retained_fleet = _inspect_retained_fleet(prof, selected)
    bodies = skill_bodies() if prof is not None or (per_project_hooks and 'agy' in selected) else {}
    receipt, owned = _skill_receipt(root) if bodies else (None, {})

    # --- 1. Global Profile Scope (NEVER globally pin a single project UUID!) ---
    if prof is not None:
        if 'omp' in selected:
            # 1a. OMP continuity extension (workspace-scoped or explicit nexus; NEVER globally pinned UUID).
            omp_ext_path = prof / adapters.HARNESS_ADAPTER_PATHS['omp']['extension']
            rendered_omp = adapters.render_omp_extension(
                mbin,
                root,
                None,
                target_kind='nexus' if nexus else 'workspace',
            )
            try:
                before_b, _ = _read_safe_bytes(omp_ext_path)
                conflict = None
                if before_b is not None:
                    before_t = before_b.decode('utf-8', errors='replace')
                    if before_t != rendered_omp and not _is_recognized_v02_omp_ext(before_t, root=root):
                        conflict = f'Unrecognized existing OMP continuity extension preserved: {omp_ext_path}'
                actions.append(_make_action(
                    action_id='omp:profile:continuity_extension',
                    harness='omp',
                    scope='profile',
                    project_id=None,
                    category='continuity_hook',
                    path=omp_ext_path,
                    before_bytes=before_b,
                    after_text=rendered_omp,
                    summary='Install/update workspace-scoped OMP continuity, /recall, and discussion extension (no global project UUID).',
                    conflict=conflict,
                ))
            except ValueError as exc:
                actions.append(_make_action(
                    action_id='omp:profile:continuity_extension',
                    harness='omp',
                    scope='profile',
                    project_id=None,
                    category='continuity_hook',
                    path=omp_ext_path,
                    before_bytes=None,
                    after_text=None,
                    summary='Install/update workspace-scoped OMP continuity extension.',
                    conflict=str(exc),
                ))

            # 1b. OMP global mcp.json: inspect for legacy double writer; NEVER pin a project UUID globally!
            omp_global_mcp = prof / adapters.HARNESS_ADAPTER_PATHS['omp']['mcp']
            try:
                before_b, _ = _read_safe_bytes(omp_global_mcp)
                if before_b is not None:
                    doc = _load_json_doc(before_b, omp_global_mcp)
                    servers = doc.get('mcpServers')
                    if isinstance(servers, dict) and 'maven' in servers:
                        cur = servers['maven']
                        if _is_legacy_omp_mcp(cur):
                            legacy_writers.append({
                                'harness': 'omp',
                                'component': 'global_mcp_maven',
                                'path': str(omp_global_mcp),
                                'disposition': 'scheduled_for_removal' if phase == 'activate' else 'deferred_until_activation',
                            })
                            if phase == 'activate':
                                updated = json.loads(json.dumps(doc))
                                del updated['mcpServers']['maven']
                                if not updated['mcpServers']:
                                    del updated['mcpServers']
                                actions.append(_make_action(
                                    action_id='omp:profile:remove_legacy_mcp',
                                    harness='omp',
                                    scope='profile',
                                    project_id=None,
                                    category='legacy_double_writer_removal',
                                    path=omp_global_mcp,
                                    before_bytes=before_b,
                                    after_text=_encode_json(updated),
                                    summary='Remove legacy v0.1 maven-mcp double writer from global OMP mcp.json (preserving unrelated servers).',
                                ))
                        elif _is_v02_mcp(cur)[0]:
                            actions.append(_make_action(
                                action_id='omp:profile:global_mcp_wrong_pin',
                                harness='omp',
                                scope='profile',
                                project_id=None,
                                category='mcp',
                                path=omp_global_mcp,
                                before_bytes=before_b,
                                after_text=None,
                                summary='Global OMP mcp.json must not pin a single project UUID.',
                                conflict=f'Global OMP mcp.json pins a single project UUID ({_is_v02_mcp(cur)[1]}); move to per-project .omp/mcp.json.',
                            ))
            except ValueError as exc:
                actions.append(_make_action(
                    action_id='omp:profile:remove_legacy_mcp',
                    harness='omp',
                    scope='profile',
                    project_id=None,
                    category='legacy_double_writer_removal',
                    path=omp_global_mcp,
                    before_bytes=None,
                    after_text=None,
                    summary='Inspect global OMP mcp.json for legacy double writer.',
                    conflict=str(exc),
                ))

            # 1c. OMP legacy turn/lifecycle extensions (remove ONLY at controlled activation).
            for rel_ext in LEGACY_OMP_RETIRED_EXTENSIONS:
                ext_path = prof / rel_ext
                if not ext_path.exists() and not ext_path.is_symlink():
                    continue
                act_id = f'omp:profile:remove_legacy_{ext_path.stem}'
                try:
                    before_b, _ = _read_safe_bytes(ext_path)
                    if before_b is not None:
                        text = before_b.decode('utf-8', errors='replace')
                        if _is_recognized_legacy_omp_ext(text):
                            legacy_writers.append({
                                'harness': 'omp',
                                'component': ext_path.name,
                                'path': str(ext_path),
                                'disposition': 'scheduled_for_removal' if phase == 'activate' else 'deferred_until_activation',
                            })
                            if phase == 'activate':
                                actions.append(_make_action(
                                    action_id=act_id,
                                    harness='omp',
                                    scope='profile',
                                    project_id=None,
                                    category='legacy_double_writer_removal',
                                    path=ext_path,
                                    before_bytes=before_b,
                                    after_text=None,
                                    summary=f'Remove retired legacy OMP extension {ext_path.name}.',
                                ))
                        else:
                            actions.append(_make_action(
                                action_id=act_id,
                                harness='omp',
                                scope='profile',
                                project_id=None,
                                category='legacy_double_writer_removal',
                                path=ext_path,
                                before_bytes=before_b,
                                after_text=None,
                                summary=f'Inspect legacy OMP extension {ext_path.name}.',
                                conflict=f'Unrecognized or modified legacy OMP extension preserved: {ext_path}',
                            ))
                except ValueError as exc:
                    actions.append(_make_action(
                        action_id=act_id,
                        harness='omp',
                        scope='profile',
                        project_id=None,
                        category='legacy_double_writer_removal',
                        path=ext_path,
                        before_bytes=None,
                        after_text=None,
                        summary=f'Inspect legacy OMP extension {ext_path.name}.',
                        conflict=str(exc),
                    ))

            # 1d. OMP AGENTS.md: remove legacy Every-turn double-writer block at activate; optional v0.2 managed rules.
            omp_instr = prof / adapters.HARNESS_ADAPTER_PATHS['omp']['instructions']
            _plan_instructions_file(
                actions=actions,
                legacy_writers=legacy_writers,
                harness='omp',
                path=omp_instr,
                phase=phase,
                include_managed_rules=include_managed_rules,
            )

        if 'agy' in selected:
            # 2a. AGY global hooks.json: add/update ONLY "maven" (workspace-scoped or nexus),
            # strictly RETAIN "maven-leader" (Fleet), remove legacy "maven-fleet" ONLY at activate!
            agy_hooks_path = prof / adapters.HARNESS_ADAPTER_PATHS['agy']['hooks']
            rendered_hook_entry = adapters.render_agy_hooks(
                [str(pbin), '-B', '-m', 'tools.maven.hooks.agy_hook_runner'],
                root_path=root,
                nexus=nexus,
                workspace_scoped=not nexus,
                hook_key=adapters.AGY_CONTINUITY_HOOK_KEY,
                timeout=hook_timeout,
            )[adapters.AGY_CONTINUITY_HOOK_KEY]
            try:
                before_b, _ = _read_safe_bytes(agy_hooks_path)
                doc = _load_json_doc(before_b, agy_hooks_path)
                updated = json.loads(json.dumps(doc))
                if adapters.AGY_LEGACY_FLEET_HOOK_KEY in updated:
                    legacy_spec = updated[adapters.AGY_LEGACY_FLEET_HOOK_KEY]
                    if _is_legacy_agy_fleet_hook(legacy_spec):
                        legacy_writers.append({
                            'harness': 'agy',
                            'component': f'hooks.json[{adapters.AGY_LEGACY_FLEET_HOOK_KEY!r}]',
                            'path': str(agy_hooks_path),
                            'disposition': 'scheduled_for_removal' if phase == 'activate' else 'deferred_until_activation',
                        })
                        if phase == 'activate':
                            del updated[adapters.AGY_LEGACY_FLEET_HOOK_KEY]
                _replace_agy_continuity(updated, rendered_hook_entry)
                val_errors = adapters.validate_agy_hooks_doc(updated)
                if val_errors:
                    raise ValueError('Invalid AGY hooks.json after update: ' + '; '.join(val_errors))
                actions.append(_make_action(
                    action_id='agy:profile:continuity_hooks',
                    harness='agy',
                    scope='profile',
                    project_id=None,
                    category='continuity_hook',
                    path=agy_hooks_path,
                    before_bytes=before_b,
                    after_text=_encode_json(updated),
                    summary=(
                        'Install/update AGY workspace-scoped continuity/recall hook ("maven") in hooks.json '
                        'while preserving "maven-leader" Fleet hook and owner hooks.'
                    ),
                ))
            except ValueError as exc:
                actions.append(_make_action(
                    action_id='agy:profile:continuity_hooks',
                    harness='agy',
                    scope='profile',
                    project_id=None,
                    category='continuity_hook',
                    path=agy_hooks_path,
                    before_bytes=None,
                    after_text=None,
                    summary='Install/update AGY continuity/recall hook in hooks.json.',
                    conflict=str(exc),
                ))

            # 2b. AGY global mcp_config.json: inspect for legacy double writer; NEVER pin a project UUID globally!
            agy_global_mcp = prof / adapters.HARNESS_ADAPTER_PATHS['agy']['mcp']
            try:
                before_b, _ = _read_safe_bytes(agy_global_mcp)
                if before_b is not None:
                    doc = _load_json_doc(before_b, agy_global_mcp)
                    servers = doc.get('mcpServers')
                    if isinstance(servers, dict) and 'maven' in servers:
                        cur = servers['maven']
                        if _is_legacy_agy_mcp(cur):
                            legacy_writers.append({
                                'harness': 'agy',
                                'component': 'global_mcp_maven',
                                'path': str(agy_global_mcp),
                                'disposition': 'scheduled_for_removal' if phase == 'activate' else 'deferred_until_activation',
                            })
                            if phase == 'activate':
                                updated = json.loads(json.dumps(doc))
                                del updated['mcpServers']['maven']
                                if not updated['mcpServers']:
                                    del updated['mcpServers']
                                actions.append(_make_action(
                                    action_id='agy:profile:remove_legacy_mcp',
                                    harness='agy',
                                    scope='profile',
                                    project_id=None,
                                    category='legacy_double_writer_removal',
                                    path=agy_global_mcp,
                                    before_bytes=before_b,
                                    after_text=_encode_json(updated),
                                    summary='Remove legacy v0.1 AGY MAVEN MCP double writer from global mcp_config.json (preserving unrelated servers).',
                                ))
                        elif _is_v02_mcp(cur)[0]:
                            actions.append(_make_action(
                                action_id='agy:profile:global_mcp_wrong_pin',
                                harness='agy',
                                scope='profile',
                                project_id=None,
                                category='mcp',
                                path=agy_global_mcp,
                                before_bytes=before_b,
                                after_text=None,
                                summary='Global AGY mcp_config.json must not pin a single project UUID.',
                                conflict=f'Global AGY mcp_config.json pins a single project UUID ({_is_v02_mcp(cur)[1]}); move to per-project .agents/mcp_config.json.',
                            ))
            except ValueError as exc:
                actions.append(_make_action(
                    action_id='agy:profile:remove_legacy_mcp',
                    harness='agy',
                    scope='profile',
                    project_id=None,
                    category='legacy_double_writer_removal',
                    path=agy_global_mcp,
                    before_bytes=None,
                    after_text=None,
                    summary='Inspect global AGY mcp_config.json for legacy double writer.',
                    conflict=str(exc),
                ))

            # 2c. AGY AGENTS.md: remove legacy Every-turn double-writer block at activate; optional v0.2 managed rules.
            agy_instr = prof / adapters.HARNESS_ADAPTER_PATHS['agy']['instructions']
            _plan_instructions_file(
                actions=actions,
                legacy_writers=legacy_writers,
                harness='agy',
                path=agy_instr,
                phase=phase,
                include_managed_rules=include_managed_rules,
            )

        for harness in selected:
            _plan_skills(actions, prof, harness, bodies, phase, owned)

    # --- 2. Per-Project Workspace Scope (exact `maven --root ABS mcp --project UUID`) ---
    for pid, ws_dir in ws_pairs:
        short_id = pid[:8]
        if 'omp' in selected:
            ws_omp_mcp = ws_dir / adapters.HARNESS_PROJECT_PATHS['omp']['mcp']
            _plan_workspace_mcp(
                actions=actions,
                harness='omp',
                project_id=pid,
                action_id=f'omp:workspace:{short_id}:mcp',
                path=ws_omp_mcp,
                server_entry=adapters.render_mcp_server(mbin, root, pid, harness='omp'),
            )
        if 'agy' in selected:
            ws_agy_mcp = ws_dir / adapters.HARNESS_PROJECT_PATHS['agy']['mcp']
            _plan_workspace_mcp(
                actions=actions,
                harness='agy',
                project_id=pid,
                action_id=f'agy:workspace:{short_id}:mcp',
                path=ws_agy_mcp,
                server_entry=adapters.render_mcp_server(mbin, root, pid, harness='agy'),
            )
            if per_project_hooks:
                ws_agy_hooks = ws_dir / adapters.HARNESS_PROJECT_PATHS['agy']['hooks']
                ws_hook_entry = adapters.render_agy_hooks(
                    [str(pbin), '-B', '-m', 'tools.maven.hooks.agy_hook_runner'],
                    root_path=root,
                    project_id=pid,
                    hook_key=adapters.AGY_CONTINUITY_HOOK_KEY,
                    timeout=hook_timeout,
                )[adapters.AGY_CONTINUITY_HOOK_KEY]
                try:
                    before_b, _ = _read_safe_bytes(ws_agy_hooks)
                    doc = _load_json_doc(before_b, ws_agy_hooks)
                    updated = json.loads(json.dumps(doc))
                    _replace_agy_continuity(updated, ws_hook_entry)
                    val_errors = adapters.validate_agy_hooks_doc(updated)
                    if val_errors:
                        raise ValueError('Invalid workspace AGY hooks.json: ' + '; '.join(val_errors))
                    actions.append(_make_action(
                        action_id=f'agy:workspace:{short_id}:hooks',
                        harness='agy',
                        scope='workspace',
                        project_id=pid,
                        category='continuity_hook',
                        path=ws_agy_hooks,
                        before_bytes=before_b,
                        after_text=_encode_json(updated),
                        summary=f'Install/update project-scoped AGY hooks.json for project {pid}.',
                    ))
                except ValueError as exc:
                    actions.append(_make_action(
                        action_id=f'agy:workspace:{short_id}:hooks',
                        harness='agy',
                        scope='workspace',
                        project_id=pid,
                        category='continuity_hook',
                        path=ws_agy_hooks,
                        before_bytes=None,
                        after_text=None,
                        summary=f'Install/update project-scoped AGY hooks.json for project {pid}.',
                        conflict=str(exc),
                    ))
                _plan_skills(actions, ws_dir, 'agy', bodies, phase, owned, project_id=pid)

    _append_skill_receipt(actions, root, receipt, owned)

    plan: dict[str, Any] = {
        'schema': SCHEMA_VERSION,
        'created_at': _now_iso(),
        'phase': phase,
        'runtime_root': str(root),
        'maven_bin': str(mbin),
        'python_bin': str(pbin),
        'profile_home': str(prof) if prof is not None else None,
        'harnesses': selected,
        'nexus': bool(nexus),
        'project_workspaces': [{'project_id': pid, 'workspace': str(ws)} for pid, ws in ws_pairs],
        'retained_fleet': retained_fleet,
        'legacy_double_writers': legacy_writers,
        'actions': actions,
        'conflicts': [a for a in actions if a['operation'] == 'conflict'],
        'guard_checks': {
            'no_global_project_uuid_pinned': True,
            'fleet_access_retained': True,
            'legacy_removal_phase_gated': True,
            'no_aws_dependency': True,
        },
        'plan_digest': '',
        'next_steps': [],
    }
    plan['plan_digest'] = _compute_plan_digest(plan)
    plan['next_steps'] = _build_next_steps(plan)
    return plan


def _plan_instructions_file(
    *,
    actions: list[dict[str, Any]],
    legacy_writers: list[dict[str, Any]],
    harness: str,
    path: Path,
    phase: str,
    include_managed_rules: bool,
) -> None:
    act_id = f'{harness}:profile:instructions'
    try:
        before_b, _ = _read_safe_bytes(path)
        before_t = before_b.decode('utf-8') if before_b is not None else ''
        updated_t = before_t
        removed_legacy = False
        matches = list(LEGACY_GUIDANCE_RE.finditer(before_t))
        if matches:
            if len(matches) != 1 or not _is_legacy_guidance_block(matches[0].group(0)):
                actions.append(_make_action(
                    action_id=act_id,
                    harness=harness,
                    scope='profile',
                    project_id=None,
                    category='legacy_double_writer_removal',
                    path=path,
                    before_bytes=before_b,
                    after_text=None,
                    summary=f'Inspect legacy MAVEN guidance in {path.name}.',
                    conflict=f'Ambiguous or customized MAVEN BEGIN/END block preserved: {path}',
                ))
                return
            legacy_writers.append({
                'harness': harness,
                'component': f'{path.name}[MAVEN BEGIN..END]',
                'path': str(path),
                'disposition': 'scheduled_for_removal' if phase == 'activate' else 'deferred_until_activation',
            })
            if phase == 'activate':
                updated_t = before_t[:matches[0].start()] + before_t[matches[0].end():]
                if updated_t and not updated_t.endswith('\n'):
                    updated_t += '\n'
                removed_legacy = True

        if include_managed_rules:
            block = adapters.managed_rules_block(_DEFAULT_MANAGED_RULES_BODY)
            existing_managed = adapters._RULES_BLOCK_RE.search(updated_t)
            if existing_managed:
                sealed = existing_managed.group(1)
                actual_sha = adapters.sha256_text(existing_managed.group(2).strip())
                if sealed and actual_sha != sealed:
                    actions.append(_make_action(
                        action_id=act_id,
                        harness=harness,
                        scope='profile',
                        project_id=None,
                        category='managed_rules',
                        path=path,
                        before_bytes=before_b,
                        after_text=None,
                        summary=f'Update managed rules block in {path.name}.',
                        conflict=f'Locally modified MAVEN managed rules block preserved: {path}',
                    ))
                    return
                updated_t = updated_t[:existing_managed.start()] + block + updated_t[existing_managed.end():]
            else:
                sep = '\n\n' if updated_t.strip() else ''
                updated_t = updated_t.rstrip() + sep + block + '\n'

        if removed_legacy or include_managed_rules:
            actions.append(_make_action(
                action_id=act_id,
                harness=harness,
                scope='profile',
                project_id=None,
                category='legacy_double_writer_removal' if (removed_legacy and not include_managed_rules) else 'managed_rules',
                path=path,
                before_bytes=before_b,
                after_text=updated_t,
                summary=(
                    f'Remove legacy v0.1 MAVEN double-writer guidance block from {path.name} (preserving unrelated content).'
                    if removed_legacy and not include_managed_rules
                    else f'Update v0.2 managed rules in {path.name} (preserving unrelated content).'
                ),
            ))
    except (UnicodeDecodeError, ValueError) as exc:
        actions.append(_make_action(
            action_id=act_id,
            harness=harness,
            scope='profile',
            project_id=None,
            category='legacy_double_writer_removal',
            path=path,
            before_bytes=None,
            after_text=None,
            summary=f'Inspect {path.name}.',
            conflict=str(exc),
        ))


def _plan_workspace_mcp(
    *,
    actions: list[dict[str, Any]],
    harness: str,
    project_id: str,
    action_id: str,
    path: Path,
    server_entry: dict[str, Any],
) -> None:
    try:
        before_b, _ = _read_safe_bytes(path)
        doc = _load_json_doc(before_b, path)
        if 'mcpServers' in doc and not isinstance(doc['mcpServers'], dict):
            raise ValueError(f'mcpServers must be a JSON object in {path}')
        servers = doc.get('mcpServers') or {}
        if 'maven' in servers:
            cur = servers['maven']
            is_v02, _cur_pid = _is_v02_mcp(cur)
            is_legacy = _is_legacy_omp_mcp(cur) if harness == 'omp' else _is_legacy_agy_mcp(cur)
            if cur != server_entry and not is_v02 and not is_legacy:
                actions.append(_make_action(
                    action_id=action_id,
                    harness=harness,
                    scope='workspace',
                    project_id=project_id,
                    category='mcp',
                    path=path,
                    before_bytes=before_b,
                    after_text=None,
                    summary=f'Configure per-project {harness.upper()} MCP for {project_id}.',
                    conflict=f'Unrecognized existing mcpServers.maven entry preserved: {path}',
                ))
                return
        updated = json.loads(json.dumps(doc))
        if isinstance(servers.get('maven'), dict):
            # Updating a launcher must not opt a disabled workspace back in.
            for flag, disabled in (('enabled', False), ('disabled', True)):
                if servers['maven'].get(flag) is disabled:
                    server_entry = {**server_entry, flag: disabled}
        updated.setdefault('mcpServers', {})['maven'] = server_entry
        actions.append(_make_action(
            action_id=action_id,
            harness=harness,
            scope='workspace',
            project_id=project_id,
            category='mcp',
            path=path,
            before_bytes=before_b,
            after_text=_encode_json(updated),
            summary=f'Configure per-project {harness.upper()} MCP (`maven --root ... mcp --project {project_id}`).',
        ))
    except ValueError as exc:
        actions.append(_make_action(
            action_id=action_id,
            harness=harness,
            scope='workspace',
            project_id=project_id,
            category='mcp',
            path=path,
            before_bytes=None,
            after_text=None,
            summary=f'Configure per-project {harness.upper()} MCP for {project_id}.',
            conflict=str(exc),
        ))


def validate_and_seal_plan(plan: dict[str, Any], *, check_disk: bool = True) -> dict[str, Any]:
    """Validate an (optionally owner-edited) plan against all safety guards and recompute its digest."""
    if not isinstance(plan, dict) or plan.get('schema') != SCHEMA_VERSION:
        raise ValueError('Unsupported or malformed install plan schema.')
    phase = plan.get('phase')
    if phase not in SUPPORTED_PHASES:
        raise ValueError(f'Unsupported plan phase: {phase!r}')
    root = _abs_path(plan.get('runtime_root', ''), 'runtime_root')
    _abs_path(plan.get('maven_bin', ''), 'maven_bin')
    _abs_path(plan.get('python_bin', ''), 'python_bin')

    actions = plan.get('actions')
    if not isinstance(actions, list):
        raise ValueError('Plan actions must be a list.')

    seen_paths: set[str] = set()
    profile = _abs_path(plan['profile_home'], 'profile_home') if plan.get('profile_home') else None
    legacy_dirs = {directory: harness for harness in SUPPORTED_HARNESSES if profile
                   for directory in _legacy_directories(profile, harness)}
    retirements: dict[Path, dict[Path, str]] = {}
    sealed_actions: list[dict[str, Any]] = []
    receipt_path = root / _SKILL_RECEIPT
    has_skills = any(isinstance(a, dict) and a.get('category') == 'skill' for a in actions)
    if has_skills:
        receipt, owned = _skill_receipt(root)
        bodies = skill_bodies()
        packaged = {profile / rel: body for h in plan['harnesses'] if profile
                    for rel, body in _skill_files(h, bodies)}
        if 'agy' in plan['harnesses']:
            for rel, body in _skill_files('agy', bodies, workspace=True):
                for ws in plan['project_workspaces']:
                    packaged[Path(ws['workspace']) / rel] = body
    for raw_act in actions:
        if not isinstance(raw_act, dict):
            raise ValueError('Each plan action must be a JSON object.')
        act = dict(raw_act)
        target = _abs_path(act.get('path', ''), 'action.path')
        act['path'] = str(target)
        op = act.get('operation')
        enabled = bool(act.get('enabled', False))

        # Never take ownership claims from editable JSON. Rebuild them from the selected
        # package files, including identical pre-receipt files that need no write.
        if target == receipt_path or act.get('category') == 'skill_receipt':
            if not has_skills or target != receipt_path or act.get('category') != 'skill_receipt':
                raise ValueError(f'Reserved skill receipt path: {target}')
            continue
        if act.get('category') == 'skill' and (enabled or op == 'noop'):
            body = packaged.get(target)
            if body is None or act.get('after_content') != body.decode():
                raise ValueError(f'Expected a packaged skill at {target}; disable the action to preserve custom content.')
            if op == 'noop':
                act['after_sha256'] = _sha256_bytes(body)
                if owned.get(str(target)) != act['after_sha256'] and _read_safe_bytes(target)[0] != body:
                    raise ValueError(f'Skill changed on disk before ownership could be recorded: {target}')
            elif act.get('before_exists') and not _owned_skill(owned, target, act['before_sha256']):
                raise ValueError(f'Skill ownership changed; re-plan before updating: {target}')

        if not enabled:
            sealed_actions.append(act)
            continue

        if str(target) in seen_paths:
            raise ValueError(f'Duplicate enabled actions targeting the same file: {target}')
        seen_paths.add(str(target))

        if op == 'conflict' or act.get('conflict'):
            raise ValueError(f'Cannot enable a conflicting action: {target}')
        if op not in ('create', 'update', 'delete'):
            raise ValueError(f'Enabled action must be create, update, or delete (got {op!r} for {target})')
        directory = next((d for d in legacy_dirs if target.is_relative_to(d)), None)
        if directory or act.get('category') == 'legacy_skill_removal':
            if (not directory or act.get('category') != 'legacy_skill_removal'
                    or legacy_dirs[directory] != act.get('harness') or act.get('scope') != 'profile'
                    or phase != 'activate' or op != 'delete'):
                raise ValueError(f'Legacy skill removal requires activation and deletion: {target}')
            retirements.setdefault(directory, {})[target] = act.get('ownership')
        if act.get('category') == 'legacy_double_writer_removal' and phase != 'activate':
            raise ValueError(f'Legacy double-writer removal is blocked in phase={phase!r}: {target}')

        # Guard 1: Never modify or remove OMP Fleet extension!
        if _is_omp_fleet_path(target):
            raise ValueError(f'Refusing to modify or remove retained OMP Fleet extension: {target}')

        _validate_safe_path(target, expect_file=True)
        disk_bytes: bytes | None = None
        if check_disk:
            disk_bytes, _ = _read_safe_bytes(target)
            disk_sha = _sha256_bytes(disk_bytes) if disk_bytes is not None else None
            if bool(act.get('before_exists')) != (disk_bytes is not None) or act.get('before_sha256') != disk_sha:
                raise ValueError(f'Target file changed on disk since planning; re-plan before sealing: {target}')

        if op == 'delete':
            if act.get('after_content') is not None:
                raise ValueError(f'Delete action must have after_content=null: {target}')
            act['after_sha256'] = None
        else:
            after_text = act.get('after_content')
            if not isinstance(after_text, str):
                raise ValueError(f'{op} action requires string after_content: {target}')
            act['after_sha256'] = _sha256_text(after_text)

            # Guard 2: Validate JSON/hooks/global-pin/Fleet/unrelated-entry invariants on edited content!
            if target.suffix == '.json':
                doc = _load_json_doc(after_text.encode('utf-8'), target)
                if _is_global_mcp_path(target):
                    servers = doc.get('mcpServers') or {}
                    if isinstance(servers, dict) and 'maven' in servers:
                        is_v02, pinned = _is_v02_mcp(servers['maven'])
                        if is_v02:
                            raise ValueError(
                                f'Refusing to globally pin project UUID {pinned} in {target}; '
                                'use per-project workspace MCP config instead.'
                            )
                if target.name in ('mcp.json', 'mcp_config.json') and check_disk and disk_bytes is not None:
                    before_doc = _load_json_doc(disk_bytes, target)
                    for top_key, top_val in before_doc.items():
                        if top_key == 'mcpServers':
                            continue
                        if doc.get(top_key) != top_val:
                            raise ValueError(
                                f'Refusing to alter or drop unrelated top-level setting {top_key!r} in {target}'
                            )
                    before_servers = before_doc.get('mcpServers')
                    after_servers = doc.get('mcpServers') if isinstance(doc.get('mcpServers'), dict) else {}
                    if isinstance(before_servers, dict):
                        for srv_name, srv_val in before_servers.items():
                            if srv_name == 'maven':
                                continue
                            if after_servers.get(srv_name) != srv_val:
                                raise ValueError(
                                    f'Refusing to alter or drop unrelated MCP server {srv_name!r} in {target}'
                                )
                if _is_global_agy_hooks_path(target) or target.name == 'hooks.json':
                    errs = adapters.validate_agy_hooks_doc(doc)
                    if errs:
                        raise ValueError(f'Invalid AGY hooks.json in {target}: ' + '; '.join(errs))
                if _is_global_agy_hooks_path(target):
                    # Guard 3: Never pin a project UUID globally in global AGY hooks.json!
                    pinned = _extract_agy_hook_project_pin(doc.get(adapters.AGY_CONTINUITY_HOOK_KEY))
                    if pinned is not None:
                        raise ValueError(
                            f'Refusing to globally pin --project-id {pinned} in global AGY hooks.json; '
                            'use --workspace-scoped or --nexus.'
                        )
                    # Guard 4: Retain existing AGY maven-leader Fleet hook AND all unrelated owner hooks untouched!
                    if check_disk and disk_bytes is not None:
                        before_doc = _load_json_doc(disk_bytes, target)
                        if adapters.AGY_FLEET_LEADER_HOOK_KEY in before_doc:
                            if doc.get(adapters.AGY_FLEET_LEADER_HOOK_KEY) != before_doc[adapters.AGY_FLEET_LEADER_HOOK_KEY]:
                                raise ValueError(
                                    f'Refusing to remove or alter retained AGY Fleet hook '
                                    f'{adapters.AGY_FLEET_LEADER_HOOK_KEY!r} in {target}'
                                )
                        if phase != 'activate' and adapters.AGY_LEGACY_FLEET_HOOK_KEY in before_doc:
                            if doc.get(adapters.AGY_LEGACY_FLEET_HOOK_KEY) != before_doc[adapters.AGY_LEGACY_FLEET_HOOK_KEY]:
                                raise ValueError(
                                    f'Legacy AGY hook {adapters.AGY_LEGACY_FLEET_HOOK_KEY!r} removal is blocked in phase={phase!r}: {target}'
                                )
                        for h_key, h_val in before_doc.items():
                            if h_key in (
                                adapters.AGY_CONTINUITY_HOOK_KEY,
                                adapters.AGY_FLEET_LEADER_HOOK_KEY,
                                adapters.AGY_LEGACY_FLEET_HOOK_KEY,
                            ):
                                continue
                            if doc.get(h_key) != h_val:
                                raise ValueError(
                                    f'Refusing to remove or alter unrelated AGY hook {h_key!r} in {target}'
                                )
            elif _is_global_omp_ext_path(target):
                pinned = _extract_omp_ext_project_pin(after_text)
                if pinned is not None:
                    raise ValueError(
                        f'Refusing to globally pin project UUID {pinned} in global OMP continuity extension; '
                        'use target_kind="workspace" or "nexus".'
                    )
                if not adapters.valid_omp_command_dispatch(after_text):
                    raise ValueError(f'Unsafe OMP command dispatch: {target}')
                for fleet_marker in ("registerCommand('fleet'", 'registerCommand("fleet"', "registerCommand('fleet-pending'", 'registerCommand("fleet-pending"', 'maven_fleet_intake'):
                    if fleet_marker in after_text:
                        raise ValueError(
                            f'OMP continuity extension must not register Fleet command/tool ({fleet_marker}): {target}'
                        )

        sealed_actions.append(act)

    # A skipped general disk check must not authorize a partial or downgraded retirement.
    for directory, targets in retirements.items():
        files, proof = _legacy_skill_files(profile, directory)
        if targets.keys() != files.keys():
            raise ValueError(f'Cannot partially retire a legacy MAVEN skill: {directory}')
        if any(pin != proof for pin in targets.values()):
            raise ValueError(f'Legacy skill ownership changed; re-plan before retirement: {directory}')

    if has_skills:
        _append_skill_receipt(sealed_actions, root, receipt, owned)
    sealed = dict(plan)
    sealed['actions'] = sealed_actions
    sealed['conflicts'] = [a for a in sealed_actions if a.get('operation') == 'conflict']
    sealed['guard_checks'] = {
        'no_global_project_uuid_pinned': True,
        'fleet_access_retained': True,
        'legacy_removal_phase_gated': True,
        'no_aws_dependency': True,
    }
    sealed['plan_digest'] = _compute_plan_digest(sealed)
    sealed['next_steps'] = _build_next_steps(sealed)
    return sealed


def apply_plan(
    plan: dict[str, Any],
    *,
    confirm_digest: str,
    rollback_path: str | Path,
) -> dict[str, Any]:
    """Execute a sealed plan after exact confirm_digest + pre-flight TOCTOU verification.

    Writes the rollback bundle FIRST (mode 0600) before mutating any target file.
    """
    if not isinstance(confirm_digest, str) or not confirm_digest.strip():
        raise ValueError('Explicit confirm_digest is required; no artificial approvals permitted.')
    expected_digest = confirm_digest.strip()
    if plan.get('plan_digest') != expected_digest:
        raise ValueError('confirm_digest does not match plan.plan_digest; review or re-seal the plan first.')

    # Re-validate ALL guards and live disk state before touching anything!
    sealed = validate_and_seal_plan(plan, check_disk=True)
    if sealed['plan_digest'] != expected_digest:
        raise ValueError('Plan was edited without re-sealing; run seal and confirm the new plan_digest.')

    rb_path = _abs_path(rollback_path, 'rollback_path')
    _validate_safe_path(rb_path, expect_file=True)
    if rb_path == Path(sealed['runtime_root']) / _SKILL_RECEIPT or rb_path.exists():
        raise ValueError(f'Choose a new rollback bundle path; refusing to overwrite existing file: {rb_path}')

    enabled_actions = [a for a in sealed['actions'] if a.get('enabled')]

    # Capture exact pre-mutation bytes and permissions for every enabled action.
    snapshots: list[tuple[dict[str, Any], bytes | None, int | None]] = []
    for act in enabled_actions:
        target = Path(act['path'])
        raw, mode = _read_safe_bytes(target)
        live_sha = _sha256_bytes(raw) if raw is not None else None
        if bool(act['before_exists']) != (raw is not None) or act['before_sha256'] != live_sha:
            raise ValueError(f'Pre-flight TOCTOU mismatch: {target} changed before apply; zero files modified.')
        snapshots.append((act, raw, mode))

    rollback_entries: list[dict[str, Any]] = []
    for act, raw, mode in snapshots:
        rollback_entries.append({
            'action_id': act['action_id'],
            'path': act['path'],
            'operation': act['operation'],
            'before_exists': raw is not None,
            'before_sha256': _sha256_bytes(raw) if raw is not None else None,
            'before_mode': mode,
            'before_b64': base64.b64encode(raw).decode('ascii') if raw is not None else None,
            'after_sha256': act['after_sha256'],
            'created_dirs': [],
        })

    bundle: dict[str, Any] = {
        'schema': SCHEMA_VERSION,
        'created_at': _now_iso(),
        'plan_digest': expected_digest,
        'phase': sealed['phase'],
        'runtime_root': sealed['runtime_root'],
        'profile_home': sealed.get('profile_home'),
        'entries': rollback_entries,
        'rollback_digest': '',
    }
    bundle['rollback_digest'] = _compute_rollback_digest(bundle)

    # Persist rollback bundle BEFORE mutating ANY target file!
    _atomic_write_bytes(rb_path, _encode_json(bundle).encode('utf-8'), mode=0o600)

    applied: list[str] = []
    retiring = set()
    for idx, (act, before_raw, before_mode) in enumerate(snapshots):
        target = Path(act['path'])
        # Recheck the complete tree once, immediately before its first unlink.
        if act['category'] == 'legacy_skill_removal':
            directory = target.parent if target.name == 'SKILL.md' else target.parent.parent
            if directory not in retiring:
                _, proof = _legacy_skill_files(Path(sealed['profile_home']), directory)
                if proof != act['ownership']:
                    raise ValueError(f'Legacy skill ownership changed during apply: {directory}')
                retiring.add(directory)
        # Final per-file check right before write/delete.
        cur_raw, _ = _read_safe_bytes(target)
        if cur_raw != before_raw:
            raise ValueError(
                f'Target changed during apply: {target}. '
                f'Applied {len(applied)}/{len(snapshots)}; use rollback bundle {rb_path}.'
            )
        if act['operation'] == 'delete':
            target.unlink()
        else:
            after_bytes = act['after_content'].encode('utf-8')
            created_dirs = _atomic_write_bytes(target, after_bytes, mode=before_mode if before_mode is not None else 0o600)
            rollback_entries[idx]['created_dirs'] = created_dirs
        applied.append(act['path'])

    # Refresh rollback bundle with exact created_dirs and recomputed digest.
    bundle['rollback_digest'] = _compute_rollback_digest(bundle)
    _atomic_write_bytes(rb_path, _encode_json(bundle).encode('utf-8'), mode=0o600)

    return {
        'status': 'applied',
        'phase': sealed['phase'],
        'plan_digest': expected_digest,
        'applied_count': len(applied),
        'applied_paths': applied,
        'rollback_path': str(rb_path),
        'rollback_digest': bundle['rollback_digest'],
        'retained_fleet': sealed.get('retained_fleet', []),
        'next_steps': [
            f'Restart affected OMP/AGY sessions to load the updated configuration.',
            (
                f'To undo this exact change set later: python3 -B -m tools.maven.harness_install rollback '
                f'--rollback {shlex.quote(str(rb_path))} --confirm-digest {bundle["rollback_digest"]}'
            ),
        ],
    }


def plan_rollback(bundle: dict[str, Any]) -> dict[str, Any]:
    """Read-only preview of a rollback bundle, checking for post-apply drift."""
    if not isinstance(bundle, dict) or bundle.get('schema') != SCHEMA_VERSION:
        raise ValueError('Unsupported or malformed rollback bundle schema.')
    expected = _compute_rollback_digest(bundle)
    if bundle.get('rollback_digest') != expected:
        raise ValueError('Rollback bundle digest mismatch; file may be corrupted or modified.')

    checks: list[dict[str, Any]] = []
    drifted: list[str] = []
    for entry in bundle.get('entries') or []:
        target = _abs_path(entry['path'], 'entry.path')
        raw, _ = _read_safe_bytes(target)
        cur_sha = _sha256_bytes(raw) if raw is not None else None
        matches_after = cur_sha == entry['after_sha256']
        if not matches_after:
            drifted.append(str(target))
        checks.append({
            'path': str(target),
            'restore_action': 'restore_bytes' if entry['before_exists'] else 'remove_created_file',
            'matches_applied_state': matches_after,
            'expected_after_sha256': entry['after_sha256'],
            'actual_sha256': cur_sha,
        })
    return {
        'status': 'drift_detected' if drifted else 'ready',
        'rollback_digest': expected,
        'plan_digest': bundle.get('plan_digest'),
        'phase': bundle.get('phase'),
        'entry_count': len(checks),
        'drifted_paths': drifted,
        'entries': checks,
    }


def apply_rollback(bundle: dict[str, Any], *, confirm_digest: str) -> dict[str, Any]:
    """Restore exact pre-apply bytes and modes after verifying digest and zero post-apply drift."""
    if not isinstance(confirm_digest, str) or not confirm_digest.strip():
        raise ValueError('Explicit confirm_digest is required for rollback.')
    preview = plan_rollback(bundle)
    if preview['rollback_digest'] != confirm_digest.strip():
        raise ValueError('confirm_digest does not match rollback_digest.')
    if preview['drifted_paths']:
        raise ValueError(
            'Refusing rollback because target files changed after apply (preserving later edits): '
            + ', '.join(preview['drifted_paths'])
        )

    restored: list[str] = []
    for entry in reversed(bundle.get('entries') or []):
        target = Path(entry['path'])
        if entry['before_exists']:
            raw = base64.b64decode(entry['before_b64'])
            if _sha256_bytes(raw) != entry['before_sha256']:
                raise ValueError(f'Corrupted rollback bytes for {target}')
            mode = entry['before_mode'] if isinstance(entry.get('before_mode'), int) else 0o600
            _atomic_write_bytes(target, raw, mode=mode)
        else:
            if target.exists():
                _validate_safe_path(target, expect_file=True)
                target.unlink()
            for d_str in reversed(entry.get('created_dirs') or []):
                d = Path(d_str)
                if d.exists() and not d.is_symlink() and d.is_dir():
                    try:
                        d.rmdir()
                    except OSError as exc:
                        if exc.errno not in (errno.ENOTEMPTY, errno.EEXIST, errno.ENOENT):
                            raise
        restored.append(str(target))

    return {
        'status': 'rolled_back',
        'rollback_digest': preview['rollback_digest'],
        'restored_count': len(restored),
        'restored_paths': restored,
    }


def inspect_status(
    *,
    runtime_root: str | Path,
    profile_home: str | Path | None = None,
    project_workspaces: list[tuple[str, str | Path]] | dict[str, str | Path] | None = None,
    from_store: bool = False,
    harnesses: list[str] | tuple[str, ...] = SUPPORTED_HARNESSES,
) -> dict[str, Any]:
    """Read-only offline inspection of OMP/AGY linkage, Fleet retention, legacy writers, and scope safety."""
    root = _abs_path(runtime_root, 'runtime_root')
    selected = list(dict.fromkeys(h.strip().lower() for h in harnesses))
    if not selected or any(h not in SUPPORTED_HARNESSES for h in selected):
        raise ValueError(f'harnesses must be a non-empty subset of {SUPPORTED_HARNESSES}')
    prof = _abs_path(profile_home, 'profile_home') if profile_home is not None else None
    ws_pairs = _normalize_project_workspaces(project_workspaces, root)
    if from_store:
        store_pairs = _load_workspaces_from_store(root)
        merged = dict((p, pid) for pid, p in ws_pairs)
        for pid, p in store_pairs:
            merged.setdefault(p, pid)
        ws_pairs = sorted(((pid, p) for p, pid in merged.items()), key=lambda item: (str(item[1]), item[0]))

    violations: list[str] = []
    legacy_detected: list[dict[str, Any]] = []
    profile_report: dict[str, Any] = {}

    if prof is not None:
        if 'omp' in selected:
            omp_ext = prof / adapters.HARNESS_ADAPTER_PATHS['omp']['extension']
            omp_mcp = prof / adapters.HARNESS_ADAPTER_PATHS['omp']['mcp']
            omp_instr = prof / adapters.HARNESS_ADAPTER_PATHS['omp']['instructions']
            ext_present = omp_ext.is_file() and not omp_ext.is_symlink()
            ext_text = omp_ext.read_text(encoding='utf-8', errors='replace') if ext_present else ''
            pinned_ext = _extract_omp_ext_project_pin(ext_text) if ext_present else None
            if pinned_ext:
                violations.append(f'Global OMP continuity extension pins project UUID {pinned_ext}: {omp_ext}')
            mcp_state = 'absent'
            if omp_mcp.is_file() and not omp_mcp.is_symlink():
                try:
                    doc = _load_json_doc(omp_mcp.read_bytes(), omp_mcp)
                    cur = (doc.get('mcpServers') or {}).get('maven')
                    if _is_legacy_omp_mcp(cur):
                        mcp_state = 'legacy_double_writer'
                        legacy_detected.append({'harness': 'omp', 'component': 'global_mcp_maven', 'path': str(omp_mcp)})
                    elif _is_v02_mcp(cur)[0]:
                        mcp_state = 'global_project_uuid_pinned'
                        violations.append(f'Global OMP mcp.json pins project UUID {_is_v02_mcp(cur)[1]}: {omp_mcp}')
                    elif cur is not None:
                        mcp_state = 'custom'
                    else:
                        mcp_state = 'clean'
                except ValueError:
                    mcp_state = 'invalid_json'
            if omp_instr.is_file() and not omp_instr.is_symlink():
                if LEGACY_GUIDANCE_RE.search(omp_instr.read_text(encoding='utf-8', errors='replace')):
                    legacy_detected.append({'harness': 'omp', 'component': 'AGENTS.md[MAVEN BEGIN..END]', 'path': str(omp_instr)})
            for rel_ext in LEGACY_OMP_RETIRED_EXTENSIONS:
                p_old = prof / rel_ext
                if p_old.exists():
                    legacy_detected.append({'harness': 'omp', 'component': p_old.name, 'path': str(p_old)})
            profile_report['omp'] = {
                'continuity_extension_present': ext_present,
                'continuity_extension_valid': _is_recognized_v02_omp_ext(ext_text) if ext_present else False,
                'global_mcp_state': mcp_state,
            }

        if 'agy' in selected:
            agy_hooks = prof / adapters.HARNESS_ADAPTER_PATHS['agy']['hooks']
            agy_mcp = prof / adapters.HARNESS_ADAPTER_PATHS['agy']['mcp']
            agy_recall = prof / adapters.HARNESS_ADAPTER_PATHS['agy']['recall']
            agy_instr = prof / adapters.HARNESS_ADAPTER_PATHS['agy']['instructions']
            hooks_valid = False
            has_maven_hook = False
            if agy_hooks.is_file() and not agy_hooks.is_symlink():
                try:
                    doc = _load_json_doc(agy_hooks.read_bytes(), agy_hooks)
                    hooks_valid = not adapters.validate_agy_hooks_doc(doc)
                    has_maven_hook = adapters.AGY_CONTINUITY_HOOK_KEY in doc
                    pinned = _extract_agy_hook_project_pin(doc.get(adapters.AGY_CONTINUITY_HOOK_KEY))
                    if pinned:
                        violations.append(f'Global AGY hooks.json pins --project-id {pinned}: {agy_hooks}')
                    if adapters.AGY_LEGACY_FLEET_HOOK_KEY in doc and _is_legacy_agy_fleet_hook(doc[adapters.AGY_LEGACY_FLEET_HOOK_KEY]):
                        legacy_detected.append({'harness': 'agy', 'component': 'hooks.json[maven-fleet]', 'path': str(agy_hooks)})
                except ValueError:
                    hooks_valid = False
            mcp_state = 'absent'
            if agy_mcp.is_file() and not agy_mcp.is_symlink():
                try:
                    doc = _load_json_doc(agy_mcp.read_bytes(), agy_mcp)
                    cur = (doc.get('mcpServers') or {}).get('maven')
                    if _is_legacy_agy_mcp(cur):
                        mcp_state = 'legacy_double_writer'
                        legacy_detected.append({'harness': 'agy', 'component': 'global_mcp_maven', 'path': str(agy_mcp)})
                    elif _is_v02_mcp(cur)[0]:
                        mcp_state = 'global_project_uuid_pinned'
                        violations.append(f'Global AGY mcp_config.json pins project UUID {_is_v02_mcp(cur)[1]}: {agy_mcp}')
                    elif cur is not None:
                        mcp_state = 'custom'
                    else:
                        mcp_state = 'clean'
                except ValueError:
                    mcp_state = 'invalid_json'
            if agy_instr.is_file() and not agy_instr.is_symlink():
                if LEGACY_GUIDANCE_RE.search(agy_instr.read_text(encoding='utf-8', errors='replace')):
                    legacy_detected.append({'harness': 'agy', 'component': 'AGENTS.md[MAVEN BEGIN..END]', 'path': str(agy_instr)})
            profile_report['agy'] = {
                'hooks_valid': hooks_valid,
                'continuity_hook_present': has_maven_hook,
                'recall_skill_present': agy_recall.is_file() and not agy_recall.is_symlink(),
                'global_mcp_state': mcp_state,
            }

    workspace_reports: list[dict[str, Any]] = []
    for pid, ws_dir in ws_pairs:
        ws_entry: dict[str, Any] = {'project_id': pid, 'workspace': str(ws_dir), 'harnesses': {}}
        for h in selected:
            mcp_path = ws_dir / adapters.HARNESS_PROJECT_PATHS[h]['mcp']
            state = 'missing'
            configured_pid = None
            if mcp_path.is_file() and not mcp_path.is_symlink():
                try:
                    doc = _load_json_doc(mcp_path.read_bytes(), mcp_path)
                    cur = (doc.get('mcpServers') or {}).get('maven')
                    is_v02, configured_pid = _is_v02_mcp(cur)
                    if is_v02 and configured_pid == pid:
                        state = 'linked'
                    elif is_v02:
                        state = 'wrong_project_uuid'
                        violations.append(f'Workspace {h} MCP pins {configured_pid} instead of {pid}: {mcp_path}')
                    elif cur is not None:
                        state = 'other'
                except ValueError:
                    state = 'invalid_json'
            ws_entry['harnesses'][h] = {
                'mcp_path': str(mcp_path),
                'state': state,
                'configured_project_id': configured_pid,
            }
        workspace_reports.append(ws_entry)

    return {
        'runtime_root': str(root),
        'profile_home': str(prof) if prof is not None else None,
        'harnesses': selected,
        'profile': profile_report,
        'workspaces': workspace_reports,
        'retained_fleet': _inspect_retained_fleet(prof, selected),
        'legacy_double_writers': legacy_detected,
        'scope_violations': violations,
        'clean': not violations and not legacy_detected,
    }


def _parse_project_workspace_arg(raw: str) -> tuple[str, Path]:
    pid, sep, path_str = raw.partition('=')
    if not sep or not pid.strip() or not path_str.strip():
        raise ValueError(f'Expected UUID=ABSOLUTE_WORKSPACE_PATH, got: {raw!r}')
    return _canonical_uuid(pid.strip()), _abs_path(path_str.strip(), 'workspace')


def _emit(payload: dict[str, Any]) -> None:
    print(json.dumps(payload, indent=2, ensure_ascii=False, allow_nan=False), flush=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog='python3 -B -m tools.maven.harness_install',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description='Owner operator CLI for guarded offline OMP/AGY MCP, continuity/recall install & rollback.',
        epilog=(
            'Coexistence & safety invariants:\n'
            '  - Per-project MCP uses `maven --root ABS mcp --project UUID` in <workspace>/.omp/mcp.json\n'
            '    and <workspace>/.agents/mcp_config.json (never pinned globally in user MCP configs).\n'
            '  - Global continuity/recall hooks run workspace-scoped (resolving project UUID via verified\n'
            '    local device+inode workspace bindings) and coexist with existing OMP maven-fleet.js and\n'
            '    AGY hooks.json["maven-leader"] Fleet access.\n'
            '  - Legacy double writers are deferred in --phase stage and removed only in --phase activate.\n'
            '  - Every apply requires an exact --confirm-digest and writes a 0600 rollback bundle first.\n\n'
            'Workflow:\n'
            '  1. plan   --root ABS --maven-bin ABS --profile-home ABS --from-store --phase stage --out PLAN.json\n'
            '  2. seal   --plan PLAN.json --in-place   (after any optional owner edits to PLAN.json)\n'
            '  3. apply  --plan PLAN.json --rollback-out RB.json --confirm-digest SHA256\n'
            '  4. status --root ABS --profile-home ABS --from-store\n'
            '  5. rollback --rollback RB.json [--confirm-digest SHA256]\n'
        ),
    )
    sub = parser.add_subparsers(dest='command', required=True)

    p_plan = sub.add_parser('plan', help='Generate an editable offline install/activation plan (read-only).')
    p_plan.add_argument('--root', type=Path, required=True, help='Absolute private MAVEN v0.2 profile root')
    p_plan.add_argument('--maven-bin', type=Path, required=True, help='Absolute installed maven CLI executable')
    p_plan.add_argument('--python-bin', type=Path, default=Path(sys.executable), help='Absolute Python executable for AGY hook')
    p_plan.add_argument('--harness', choices=SUPPORTED_HARNESSES, action='append', default=[], help='Target harness (default: both omp and agy)')
    p_plan.add_argument('--profile-home', type=Path, default=None, help='Explicit harness profile home (e.g. staging dir or explicit user home)')
    p_plan.add_argument('--project-workspace', action='append', default=[], metavar='UUID=ABS_DIR', help='Bound project workspace mapping; repeatable')
    p_plan.add_argument('--from-store', action='store_true', help='Also load verified active local workspaces from --root Store (read-only)')
    p_plan.add_argument('--phase', choices=SUPPORTED_PHASES, default='stage', help='stage preserves legacy writers; activate removes recognized legacy double writers')
    p_plan.add_argument('--nexus', action='store_true', help='Configure dedicated global Nexus profile hooks instead of workspace-scoped project hooks')
    p_plan.add_argument('--per-project-hooks', action='store_true', help='Also stage per-project AGY .agents/hooks.json and /recall, /review, /approver aliases')
    p_plan.add_argument('--include-managed-rules', action='store_true', help='Write v0.2 managed rules block in profile AGENTS.md')
    p_plan.add_argument('--hook-timeout', type=int, default=15, help='AGY hook timeout in seconds (1-300)')
    p_plan.add_argument('--out', type=Path, default=None, help='Write plan JSON to this private file (mode 0600)')

    p_seal = sub.add_parser('seal', help='Validate an owner-edited plan JSON and compute its fresh confirm digest.')
    p_seal.add_argument('--plan', type=Path, required=True, help='Path to plan JSON')
    p_seal.add_argument('--in-place', action='store_true', help='Overwrite the plan file with the sealed plan')
    p_seal.add_argument('--out', type=Path, default=None, help='Write sealed plan JSON to a new file')
    p_seal.add_argument('--skip-disk-check', action='store_true', help='Validate schema/guards without comparing against live disk')

    p_apply = sub.add_parser('apply', help='Apply a sealed plan after exact confirm-digest and TOCTOU checks.')
    p_apply.add_argument('--plan', type=Path, required=True, help='Path to sealed plan JSON')
    p_apply.add_argument('--rollback-out', type=Path, required=True, help='New private path for exact rollback bundle (written before any mutation)')
    p_apply.add_argument('--confirm-digest', required=True, help='Exact SHA-256 plan_digest from plan/seal')

    p_rb = sub.add_parser('rollback', help='Preview or execute an exact rollback bundle.')
    p_rb.add_argument('--rollback', type=Path, required=True, help='Path to rollback bundle JSON')
    p_rb.add_argument('--confirm-digest', default=None, help='Exact SHA-256 rollback_digest to execute (omit for read-only preview)')

    p_st = sub.add_parser('status', help='Read-only offline inspection of OMP/AGY linkage, Fleet retention, and legacy writers.')
    p_st.add_argument('--root', type=Path, required=True, help='Absolute private MAVEN v0.2 profile root')
    p_st.add_argument('--profile-home', type=Path, default=None, help='Explicit harness profile home to inspect')
    p_st.add_argument('--project-workspace', action='append', default=[], metavar='UUID=ABS_DIR', help='Project workspace mapping; repeatable')
    p_st.add_argument('--from-store', action='store_true', help='Also load verified active local workspaces from --root Store (read-only)')
    p_st.add_argument('--harness', choices=SUPPORTED_HARNESSES, action='append', default=[], help='Target harness (default: both omp and agy)')

    args = parser.parse_args(argv)
    try:
        if args.command == 'plan':
            ws_list = [_parse_project_workspace_arg(raw) for raw in args.project_workspace]
            plan = plan_install(
                runtime_root=args.root,
                maven_bin=args.maven_bin,
                python_bin=args.python_bin,
                harnesses=args.harness or list(SUPPORTED_HARNESSES),
                profile_home=args.profile_home,
                project_workspaces=ws_list,
                from_store=bool(args.from_store),
                phase=args.phase,
                nexus=bool(args.nexus),
                per_project_hooks=bool(args.per_project_hooks),
                include_managed_rules=bool(args.include_managed_rules),
                hook_timeout=args.hook_timeout,
            )
            if args.out is not None:
                out_path = _abs_path(args.out, 'out')
                plan['next_steps'] = _build_next_steps(plan, str(out_path))
                _atomic_write_bytes(out_path, _encode_json(plan).encode('utf-8'), mode=0o600)
                _emit({
                    'status': 'planned',
                    'plan_path': str(out_path),
                    'phase': plan['phase'],
                    'plan_digest': plan['plan_digest'],
                    'enabled_action_count': sum(1 for a in plan['actions'] if a['enabled']),
                    'conflict_count': len(plan['conflicts']),
                    'legacy_double_writers': plan['legacy_double_writers'],
                    'retained_fleet': plan['retained_fleet'],
                    'next_steps': plan['next_steps'],
                })
            else:
                _emit(plan)
            return 0

        if args.command == 'seal':
            plan_path = _abs_path(args.plan, 'plan')
            raw, _ = _read_safe_bytes(plan_path)
            if raw is None:
                raise ValueError(f'Plan file not found: {plan_path}')
            plan = _load_json_doc(raw, plan_path)
            sealed = validate_and_seal_plan(plan, check_disk=not args.skip_disk_check)
            target_out = plan_path if args.in_place else (_abs_path(args.out, 'out') if args.out else None)
            if target_out is not None:
                sealed['next_steps'] = _build_next_steps(sealed, str(target_out))
                _atomic_write_bytes(target_out, _encode_json(sealed).encode('utf-8'), mode=0o600)
            _emit({
                'status': 'sealed',
                'plan_path': str(target_out or plan_path),
                'plan_digest': sealed['plan_digest'],
                'enabled_action_count': sum(1 for a in sealed['actions'] if a['enabled']),
                'guard_checks': sealed['guard_checks'],
                'next_steps': sealed['next_steps'],
            })
            return 0

        if args.command == 'apply':
            plan_path = _abs_path(args.plan, 'plan')
            raw, _ = _read_safe_bytes(plan_path)
            if raw is None:
                raise ValueError(f'Plan file not found: {plan_path}')
            plan = _load_json_doc(raw, plan_path)
            result = apply_plan(plan, confirm_digest=args.confirm_digest, rollback_path=args.rollback_out)
            _emit(result)
            return 0

        if args.command == 'rollback':
            rb_path = _abs_path(args.rollback, 'rollback')
            raw, _ = _read_safe_bytes(rb_path)
            if raw is None:
                raise ValueError(f'Rollback bundle not found: {rb_path}')
            bundle = _load_json_doc(raw, rb_path)
            if args.confirm_digest is None:
                _emit(plan_rollback(bundle))
            else:
                _emit(apply_rollback(bundle, confirm_digest=args.confirm_digest))
            return 0

        if args.command == 'status':
            ws_list = [_parse_project_workspace_arg(raw) for raw in args.project_workspace]
            report = inspect_status(
                runtime_root=args.root,
                profile_home=args.profile_home,
                project_workspaces=ws_list,
                from_store=bool(args.from_store),
                harnesses=args.harness or list(SUPPORTED_HARNESSES),
            )
            _emit(report)
            return 0
    except (OSError, ValueError) as exc:
        _emit({'status': 'error', 'error': str(exc)})
        return 2
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
