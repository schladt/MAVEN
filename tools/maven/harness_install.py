"""Preview, install and roll back native OMP/AGY configuration offline.

Global continuity hooks resolve workspaces dynamically (or use an explicit
Nexus profile). Only workspace MCP entries bind a project. The profile owns
native continuity and Fleet extensions; unrelated settings stay in place.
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
import sqlite3
import stat
import sys
import tempfile
from typing import Any
from uuid import UUID

from maven_resources import resource_path

from .hooks import adapters


SCHEMA_VERSION = 1
SUPPORTED_HARNESSES = adapters.SUPPORTED_HARNESSES
SUPPORTED_PHASES = ('stage', 'activate')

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


def _atomic_write_bytes(path: Path, data: bytes, *, mode: int = 0o600, create: bool = False) -> list[str]:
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
        if create:
            os.link(tmp_name, path)
        else:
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


def _is_recognized_v02_omp_ext(text: str, *, root: Path) -> bool:
    """Recognize an exact current rendering, even after a launcher move."""
    match = re.search(r'^const BIN = (.+);$', text, re.MULTILINE)
    if not match:
        return False
    try:
        binary = json.loads(match[1])
        if not isinstance(binary, str) or not Path(binary).is_absolute():
            return False
        kind = 'nexus' if 'const TARGET_KIND = "nexus";' in text else 'workspace'
        return text == adapters.render_omp_extension(binary, root, target_kind=kind)
    except ValueError:
        return False


def _replace_agy_continuity(doc, entry):
    """Refresh only generated handlers, retaining the user's enablement setting."""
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
        if old != previous:
            raise ValueError(error)
    doc[key] = entry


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


def _load_workspaces_from_store(runtime_root: Path) -> list[tuple[str, Path]]:
    """Inspect existing bindings without opening a writable Store or running migrations."""
    path = runtime_root / 'maven.sqlite3'
    _validate_safe_path(runtime_root, expect_file=False)
    info = runtime_root.stat()
    if info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise ValueError('Use an owner-private profile directory (0700)')
    for suffix in ('', '-wal', '-shm', '-journal'):
        item = path.with_name(path.name + suffix)
        _validate_safe_path(item)
        if item.exists() and item.stat().st_mode & 0o077:
            raise ValueError(f'Unsafe profile database or sidecar: {item}')

    results: list[tuple[str, Path]] = []
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
        db.execute('PRAGMA trusted_schema=OFF')
        db.execute('BEGIN')
        profile = db.execute('SELECT device FROM hm_profile WHERE singleton=1 AND version IN (1,2)').fetchone()
        if not profile:
            raise ValueError('Missing or unsupported MAVEN profile.')
        local_dev = profile[0]
        # Only unambiguous visible heads, as in Store.list and Store.get.
        rows = db.execute("""SELECT w.body FROM hm_revisions w
            WHERE w.visible=1 AND w.kind='workspace' AND
              (SELECT count(*) FROM hm_revisions p WHERE p.visible=1 AND p.kind='project'
               AND p.project_id=w.project_id AND p.id=w.project_id)=1
            GROUP BY w.doc HAVING count(*)=1""")
        roots = adapters.workspace_roots((json.loads(body) for (body,) in rows), local_dev)
        for raw_path, active in roots.items():
            if not active:
                continue
            try:
                p = Path(raw_path).resolve(strict=True)
            except (ValueError, OSError):
                continue
            if str(p) == raw_path and (pid := adapters.workspace_at(p, active)):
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
    after_text: str | bytes | None,
    summary: str,
    conflict: str | None = None,
    owned: dict[str, str] | None = None,
    continuity_root: Path | None = None,
) -> dict[str, Any]:
    before_sha = _sha256_bytes(before_bytes) if before_bytes is not None else None
    after_bytes = after_text.encode() if isinstance(after_text, str) else after_text
    if owned is not None and before_bytes is not None and before_bytes != after_bytes:
        pin = owned.get(str(path))
        if pin != before_sha and not (
            pin is None and continuity_root is not None
            and _is_recognized_v02_omp_ext(before_bytes.decode(errors='replace'), root=continuity_root)
        ):
            conflict = f'Edited or unrecognized file preserved: {path}'
    after_sha = None
    if conflict is not None:
        op = 'conflict'
        after_text = None
        if before_sha:
            conflict += f' (sha256={before_sha})'
    elif before_bytes == after_bytes:
        op = 'noop'
        after_sha = before_sha
    elif category == 'retired_entry':
        op = 'retire'
    else:
        op = 'create' if before_bytes is None else 'update'
        after_sha = _sha256_bytes(after_bytes)
    return {
        'action_id': action_id,
        'enabled': op in ('create', 'update', 'retire'),
        'harness': harness,
        'scope': scope,
        'project_id': project_id,
        'category': category,
        'path': str(path),
        'operation': op,
        'before_sha256': before_sha,
        'after_sha256': after_sha,
        'after_content': after_text.decode() if isinstance(after_text, bytes) else after_text,
        'conflict': conflict,
        'summary': summary,
    }


def skill_bodies(directory: Path | None = None) -> dict[str, bytes]:
    directory = directory or resource_path('templates/skills')
    entries = ('maven-core', 'maven-recall', 'maven-review', 'maven-approver', 'maven-reconcile')
    files = [f'{name}/SKILL.md' for name in entries]
    files.extend(f'maven-core/references/{name}.md'
                 for name in ('project', 'reconcile', 'secrets', 'update', 'addressing', 'team'))
    return {name: (directory / name).read_bytes() for name in files}


def agy_skill_roots(profile: Path) -> list[Path]:
    """Report native discovery paths without scanning the user's skills."""
    return [profile / name for name in ('.gemini/antigravity-cli/skills', '.gemini/skills',
                                         '.gemini/config/skills', adapters.HARNESS_ADAPTER_PATHS['agy']['skills'])]


def render_fleet_extension(maven_bin: Path, root: Path) -> str:
    template = resource_path('templates/harness/maven-fleet.js').read_text(encoding='utf-8')
    values = {'__MAVEN_FLEET_BIN__': maven_bin.with_name('maven-fleet'), '__MAVEN_ROOT__': root}
    return re.sub(r'__MAVEN_(?:FLEET_BIN|ROOT)__', lambda match: json.dumps(str(values[match[0]])), template)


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


def _append_skill_receipt(actions, root, raw, owned):
    # Record exact matches too, so the next upgrade can safely replace them.
    changed = False
    for act in actions:
        if act['operation'] == 'retire':
            if owned.pop(act['path'], None) is not None:
                changed = True
            continue
        if act['category'] != 'skill' and not (act['harness'] == 'omp' and act['category'] == 'continuity_hook'):
            continue
        if not (act['enabled'] or act['operation'] == 'noop'):
            continue
        target, pin = act['path'], act['after_sha256']
        if owned.get(target) != pin:
            owned[target] = pin
            changed = True
    if changed:
        actions.append(_make_action(
            action_id='runtime:skill_receipt', harness='shared', scope='runtime', project_id=None,
            category='skill_receipt', path=root / _SKILL_RECEIPT, before_bytes=raw, after_text=_encode_json(owned),
            summary='Record installed skill files and OMP extensions for future upgrades.',
        ))


def _plan_managed_file(actions, path, body, owned, *, action_id, harness, category, project_id=None, root=None):
    before = conflict = None
    try:
        before, _ = _read_safe_bytes(path)
    except (OSError, ValueError) as exc:
        conflict = str(exc)
    actions.append(_make_action(
        action_id=action_id, harness=harness, scope='workspace' if project_id else 'profile',
        project_id=project_id, category=category, path=path, before_bytes=before, owned=owned, continuity_root=root,
        after_text=body, summary=f'Install {harness.upper()} {path.name}.', conflict=conflict,
    ))


def _plan_skills(actions, base, harness, bodies, owned, project_id=None):
    prefix = f'{harness}:workspace:{project_id[:8]}' if project_id else f'{harness}:profile'
    for relative, body in _skill_files(harness, bodies, workspace=project_id is not None):
        _plan_managed_file(actions, base / relative, body, owned, action_id=f'{prefix}:skill:{relative}',
                           harness=harness, category='skill', project_id=project_id)


def _current_launcher(path, maven_bin):
    """A forwarder to this managed prefix follows the switch; it is not an old executable."""
    releases = maven_bin.parent.parent.parent.parent
    current = releases.parent / 'current'
    leaf = Path('venv/bin') / path.name
    if releases.name != 'releases' or not current.is_symlink() or path.readlink() != current / leaf:
        return False
    _validate_safe_path(path.parent, expect_file=False)
    active = current.resolve(strict=True)
    if active.parent != releases:
        return False
    _validate_safe_path(active / leaf)
    return os.access(active / leaf, os.X_OK)


def _retire_cloud(actions, profile, owned, harnesses, maven_bin):
    """Deactivate only unchanged, receipted entry points; never traverse or remove a runtime."""
    from .private_files import read_private

    home = profile / '.maven'
    manifest = home / 'installation.json'
    installed = read_private(manifest) if os.path.lexists(manifest) else {}
    if installed and (installed.get('schema') != 1 or installed.get('home') != str(home)):
        raise ValueError('Invalid previous installation receipt; preserve it for owner review.')
    if not installed.get('active'):
        installed = {}
    records = installed.get('owned', {})
    shared = set()
    registry = profile / '.maven-installations/installations.json'
    if installed and os.path.lexists(registry):
        index = read_private(registry)
        if index.get('schema') != 1 or not isinstance(index.get('homes'), list):
            raise ValueError('Unknown installation owners; inspect the local installation registry.')
        for other in index['homes']:
            if other == str(home):
                continue
            path = Path(other) / 'installation.json'
            if not path.is_absolute() or not os.path.lexists(path):
                raise ValueError('Unverified shared ownership; inspect the local installation registry.')
            receipt = read_private(path)
            if receipt.get('schema') != 1 or receipt.get('home') != other:
                raise ValueError('Invalid shared installation receipt.')
            if receipt.get('active'):
                shared.update(receipt['skill_references'])

    candidates = {}
    roots = {profile / adapters.HARNESS_ADAPTER_PATHS[h]['skills'] for h in harnesses}
    if 'agy' in harnesses:
        roots.update(agy_skill_roots(profile))
    roots.update(profile / name for name in ('.claude/skills', '.copilot/skills', '.maven/skills'))
    old_names = ('maven', 'maven-setup', 'maven-connect', 'maven-skill-use', 'maven-start-work',
                 'maven-checkpoint', 'maven-stop-work', 'maven-maintenance',
                 'maven-secrets', 'maven-update', 'maven-aws-login')
    references = set(installed.get('skill_references', ()))
    active_roots = {profile / adapters.HARNESS_ADAPTER_PATHS[h]['skills'] for h in SUPPORTED_HARNESSES}
    for root in roots:
        names = old_names
        if root not in active_roots:
            names += ('maven-core', 'maven-recall', 'maven-approver', 'maven-review', 'maven-reconcile')
        for slug in names:
            path = root / slug / 'SKILL.md'
            if str(path) in owned or str(path) in references:
                candidates[path] = records.get(str(path), {}).get('')
    runtime = home / 'venv'
    inventory = records.get(str(runtime), {})
    for name in ('maven-login', 'maven-aws-login', 'maven-setup', 'maven-secrets', 'maven-secret-catalog',
                 'maven-mcp', 'maven-project', 'maven-portfolio', 'maven-handoff', 'maven-proposal',
                 'maven-taxonomy', 'maven-statusline', 'maven-uninstall', 'maven-git'):
        leaf = 'bin/' + name
        if leaf not in inventory:
            continue
        path = runtime / leaf
        if name == 'maven-secrets' and path.is_symlink() and _current_launcher(path, maven_bin):
            continue
        candidates[path] = inventory[leaf]
    activation = home / 'activate'
    if str(activation) in records:
        candidates[activation] = records[str(activation)].get('')

    def recorded(path, receipt, raw, mode):
        """The digest an earlier installer recorded for this exact file, or None."""
        if receipt and receipt.get('type') == 'file':
            info = path.lstat()
            if (receipt.get('mode'), receipt.get('uid'), receipt.get('ino'), receipt.get('size')) == (
                    mode, info.st_uid, info.st_ino, len(raw)):
                return receipt.get('sha256')
        return None

    # The new command reuses an obsolete skill's name. Its unedited recorded copy is replaced in place, with rollback.
    for root in roots & active_roots:
        path = root / 'maven-reconcile/SKILL.md'
        if str(path) in owned or str(path) not in references or str(path) in shared:
            continue
        raw, mode = _read_safe_bytes(path)
        if raw is not None and recorded(path, records.get(str(path), {}).get(''), raw, mode) == _sha256_bytes(raw):
            owned[str(path)] = _sha256_bytes(raw)
    for path, receipt in candidates.items():
        raw, mode = _read_safe_bytes(path)
        if raw is None:
            continue
        expected = owned.get(str(path)) or recorded(path, receipt, raw, mode)
        conflict = None
        if str(path) in shared or expected != _sha256_bytes(raw):
            conflict = f'Edited, shared or unverified old MAVEN entry preserved: {path}. Review it outside discovery.'
        actions.append(_make_action(action_id=f'retire:{path.relative_to(profile)}', harness='shared',
                       scope='profile', project_id=None, category='retired_entry', path=path, before_bytes=raw,
                       after_text=None, conflict=conflict, summary='Retire obsolete MAVEN entry with rollback.'))


def _global_mcp(path):
    raw, _ = _read_safe_bytes(path)
    if raw is None:
        return 'absent'
    servers = _load_json_doc(raw, path).get('mcpServers', {})
    if not isinstance(servers, dict):
        raise ValueError(f'mcpServers must be a JSON object in {path}')
    if 'maven' in servers:
        raise ValueError(f'Global mcpServers.maven preserved: {path}. Configure MAVEN per workspace instead.')
    return 'clean'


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
    """Preview current install actions and conflicts without writing any files."""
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
    bodies = skill_bodies() if prof is not None or (per_project_hooks and 'agy' in selected) else {}
    receipt, owned = _skill_receipt(root) if bodies else (None, {})

    # --- 1. Global Profile Scope (NEVER globally pin a single project UUID!) ---
    if prof is not None:
        if phase == 'activate':
            _retire_cloud(actions, prof, owned, selected, mbin)
        if 'omp' in selected:
            # 1a. OMP continuity extension (workspace-scoped or explicit nexus; NEVER globally pinned UUID).
            omp_ext_path = prof / adapters.HARNESS_ADAPTER_PATHS['omp']['extension']
            rendered_omp = adapters.render_omp_extension(
                mbin,
                root,
                None,
                target_kind='nexus' if nexus else 'workspace',
            )
            if not adapters.valid_omp_command_dispatch(rendered_omp):
                raise ValueError(f'Unsafe OMP command dispatch: {omp_ext_path}')
            _plan_managed_file(actions, omp_ext_path, rendered_omp, owned,
                               action_id='omp:profile:continuity_extension', harness='omp', category='continuity_hook', root=root)
            fleet = prof / adapters.HARNESS_ADAPTER_PATHS['omp']['fleet_extension']
            _plan_managed_file(actions, fleet, render_fleet_extension(mbin, root), owned,
                               action_id='omp:profile:fleet_extension', harness='omp', category='continuity_hook')

        if 'agy' in selected:
            agy_hooks_path = prof / adapters.HARNESS_ADAPTER_PATHS['agy']['hooks']
            rendered_hook_entry = adapters.render_agy_hooks(
                [str(pbin), '-B', '-m', 'tools.maven.hooks.agy_hook_runner'],
                root_path=root,
                nexus=nexus,
                workspace_scoped=not nexus,
                hook_key=adapters.AGY_CONTINUITY_HOOK_KEY,
                timeout=hook_timeout,
            )[adapters.AGY_CONTINUITY_HOOK_KEY]
            before_b = None
            try:
                before_b, _ = _read_safe_bytes(agy_hooks_path)
                updated = _load_json_doc(before_b, agy_hooks_path)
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
                    summary='Install the native AGY continuity and Fleet hook, preserving owner hooks.',
                ))
            except ValueError as exc:
                actions.append(_make_action(
                    action_id='agy:profile:continuity_hooks',
                    harness='agy',
                    scope='profile',
                    project_id=None,
                    category='continuity_hook',
                    path=agy_hooks_path,
                    before_bytes=before_b,
                    after_text=None,
                    summary='Install/update AGY continuity/recall hook in hooks.json.',
                    conflict=str(exc),
                ))

        for harness in selected:
            paths = adapters.HARNESS_ADAPTER_PATHS[harness]
            mcp = prof / paths['mcp']
            try:
                _global_mcp(mcp)
            except (OSError, ValueError) as exc:
                actions.append(_make_action(
                    action_id=f'{harness}:profile:global_mcp', harness=harness, scope='profile',
                    project_id=None, category='mcp', path=mcp, before_bytes=None, after_text=None,
                    summary='Check for conflicting global MCP configuration.', conflict=str(exc),
                ))
            if include_managed_rules:
                _plan_instructions_file(actions, harness, prof / paths['instructions'])
            _plan_skills(actions, prof, harness, bodies, owned)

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
                before_b = None
                try:
                    before_b, _ = _read_safe_bytes(ws_agy_hooks)
                    updated = _load_json_doc(before_b, ws_agy_hooks)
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
                        before_bytes=before_b,
                        after_text=None,
                        summary=f'Install/update project-scoped AGY hooks.json for project {pid}.',
                        conflict=str(exc),
                    ))
                _plan_skills(actions, ws_dir, 'agy', bodies, owned, project_id=pid)

    _append_skill_receipt(actions, root, receipt, owned)

    return {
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
        'actions': actions,
        'conflicts': [a for a in actions if a['operation'] == 'conflict'],
    }


def _plan_instructions_file(actions, harness, path):
    before = updated = conflict = None
    try:
        before, _ = _read_safe_bytes(path)
        text = before.decode() if before else ''
        block = adapters.managed_rules_block(_DEFAULT_MANAGED_RULES_BODY)
        existing = adapters._RULES_BLOCK_RE.search(text)
        if existing:
            if adapters.sha256_text(existing[2].strip()) != existing[1]:
                raise ValueError(f'Locally modified MAVEN managed rules block preserved: {path}')
            updated = text[:existing.start()] + block + text[existing.end():]
        else:
            sep = '\n\n' if text and not text.endswith('\n') else '\n' if text else ''
            updated = text + sep + block + '\n'
    except (OSError, ValueError) as exc:
        conflict = str(exc)
    actions.append(_make_action(
        action_id=f'{harness}:profile:instructions', harness=harness, scope='profile', project_id=None,
        category='managed_rules', path=path, before_bytes=before, after_text=updated, conflict=conflict,
        summary=f'Update managed rules in {path.name} (preserving unrelated content).',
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
    before_b = None
    try:
        before_b, _ = _read_safe_bytes(path)
        doc = _load_json_doc(before_b, path)
        if 'mcpServers' in doc and not isinstance(doc['mcpServers'], dict):
            raise ValueError(f'mcpServers must be a JSON object in {path}')
        servers = doc.get('mcpServers') or {}
        if 'maven' in servers:
            cur = servers['maven']
            if not _is_v02_mcp(cur)[0]:
                raise ValueError(f'Unrecognized existing mcpServers.maven entry preserved: {path}')
            # Refresh launcher fields only, preserving owner settings including disabled servers.
            server_entry = {**cur, **server_entry}
        doc.setdefault('mcpServers', {})['maven'] = server_entry
        actions.append(_make_action(
            action_id=action_id,
            harness=harness,
            scope='workspace',
            project_id=project_id,
            category='mcp',
            path=path,
            before_bytes=before_b,
            after_text=_encode_json(doc),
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
            before_bytes=before_b,
            after_text=None,
            summary=f'Configure per-project {harness.upper()} MCP for {project_id}.',
            conflict=str(exc),
        ))


def apply_install(*, rollback_path: str | Path, **options: Any) -> dict[str, Any]:
    """Compute fresh actions from plan_install options and save rollback data before writing."""
    plan = plan_install(**options)
    if plan['conflicts']:
        raise ValueError('Resolve harness conflicts before installing: ' + '; '.join(
            f"{a['path']}: {a['conflict']}" for a in plan['conflicts']
        ))

    rb_path = _abs_path(rollback_path, 'rollback_path')
    _validate_safe_path(rb_path)
    targets = {Path(a['path']) for a in plan['actions']}
    if rb_path.exists() or rb_path in targets or rb_path == Path(plan['runtime_root']) / _SKILL_RECEIPT:
        raise ValueError(f'Choose a new rollback bundle path outside the install targets: {rb_path}')

    actions = [a for a in plan['actions'] if a['enabled']]
    entries = []
    # Snapshot every target before the first mutation, including the receipt itself.
    for action in actions:
        target = Path(action['path'])
        raw, mode = _read_safe_bytes(target)
        if (_sha256_bytes(raw) if raw is not None else None) != action['before_sha256']:
            raise ValueError(f'Target changed before apply: {target}')
        entries.append({
            'path': action['path'],
            'before_mode': mode,
            'before_b64': base64.b64encode(raw).decode('ascii') if raw is not None else None,
            'after_sha256': action['after_sha256'],
            'created_dirs': [],
        })

    bundle = {
        'schema': SCHEMA_VERSION,
        'created_at': _now_iso(),
        'phase': plan['phase'],
        'runtime_root': plan['runtime_root'],
        'entries': entries,
    }
    _save_rollback(rb_path, bundle, create=True)

    completed = 0
    try:
        for action, entry in zip(actions, entries):
            target = Path(action['path'])
            raw, mode = _read_safe_bytes(target)
            current = _sha256_bytes(raw) if raw is not None else None
            if mode != entry['before_mode'] or current != action['before_sha256']:
                raise ValueError(f'Target changed during apply: {target}. Rollback bundle: {rb_path}')
            if action['operation'] == 'retire':
                target.unlink()
            else:
                entry['created_dirs'] = _atomic_write_bytes(
                    target, action['after_content'].encode(), mode=mode if mode is not None else 0o600, create=raw is None,
                )
            completed += 1
    finally:
        # On a partial failure, untouched targets must not prevent recovery of the written prefix.
        if completed != len(entries) or any(e['created_dirs'] for e in entries):
            del entries[completed:]
            _save_rollback(rb_path, bundle, create=False)

    return {
        'status': 'applied',
        'phase': plan['phase'],
        'applied_count': len(actions),
        'applied_paths': [a['path'] for a in actions],
        'changed_hooks': sorted({a['harness'] for a in actions
                                 if a['category'] == 'continuity_hook'}),
        'rollback_path': str(rb_path),
        'next_steps': [
            'Restart affected OMP/AGY sessions to load the updated configuration.',
            f'To undo: maven-harness rollback --rollback-path {shlex.quote(str(rb_path))}',
        ],
    }


def _save_rollback(path: Path, bundle: dict[str, Any], *, create: bool) -> None:
    bundle['entries_sha256'] = _sha256_text(_canonical_json(bundle['entries']))
    _atomic_write_bytes(path, _encode_json(bundle).encode(), create=create)


def plan_rollback(bundle: dict[str, Any]) -> dict[str, Any]:
    """Read-only preview of a rollback bundle, checking for post-apply drift."""
    if not isinstance(bundle, dict) or bundle.get('schema') != SCHEMA_VERSION or not isinstance(bundle.get('entries'), list):
        raise ValueError('Unsupported or malformed rollback bundle schema.')
    if bundle.get('entries_sha256') != _sha256_text(_canonical_json(bundle['entries'])):
        raise ValueError('Rollback bundle is corrupted or modified.')

    checks = []
    drifted = []
    for entry in bundle['entries']:
        target = _abs_path(entry['path'], 'entry.path')
        raw, _ = _read_safe_bytes(target)
        cur_sha = _sha256_bytes(raw) if raw is not None else None
        matches_after = cur_sha == entry['after_sha256']
        if not matches_after:
            drifted.append(str(target))
        checks.append({
            'path': str(target),
            'restore_action': 'restore_bytes' if entry['before_b64'] is not None else 'remove_created_file',
            'matches_applied_state': matches_after,
            'expected_after_sha256': entry['after_sha256'],
            'actual_sha256': cur_sha,
        })
    return {
        'status': 'drift_detected' if drifted else 'ready',
        'phase': bundle['phase'],
        'entry_count': len(checks),
        'drifted_paths': drifted,
        'entries': checks,
    }


def apply_rollback(bundle: dict[str, Any]) -> dict[str, Any]:
    """Restore pre-install bytes and modes unless later edits would be lost."""
    preview = plan_rollback(bundle)
    if preview['drifted_paths']:
        raise ValueError(
            'Refusing rollback because target files changed after apply (preserving later edits): '
            + ', '.join(preview['drifted_paths'])
        )

    restored = []
    for entry in reversed(bundle['entries']):
        target = Path(entry['path'])
        raw, _ = _read_safe_bytes(target)
        if (_sha256_bytes(raw) if raw is not None else None) != entry['after_sha256']:
            raise ValueError(f'Target changed during rollback: {target}')
        if entry['before_b64'] is not None:
            original = base64.b64decode(entry['before_b64'], validate=True)
            _atomic_write_bytes(target, original, mode=entry['before_mode'], create=raw is None)
        else:
            target.unlink()
            for d_str in reversed(entry['created_dirs']):
                try:
                    Path(d_str).rmdir()
                except OSError as exc:
                    if exc.errno not in (errno.ENOTEMPTY, errno.EEXIST, errno.ENOENT):
                        raise
        restored.append(str(target))

    return {
        'status': 'rolled_back',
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
    """Read-only offline inspection of OMP/AGY linkage and scope safety."""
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
    profile_report: dict[str, Any] = {}

    if prof is not None:
        if 'omp' in selected:
            omp_ext = prof / adapters.HARNESS_ADAPTER_PATHS['omp']['extension']
            fleet = prof / adapters.HARNESS_ADAPTER_PATHS['omp']['fleet_extension']
            ext_present = omp_ext.is_file() and not omp_ext.is_symlink()
            ext_text = omp_ext.read_text(encoding='utf-8', errors='replace') if ext_present else ''
            pinned_ext = _extract_omp_ext_project_pin(ext_text) if ext_present else None
            if pinned_ext:
                violations.append(f'Global OMP continuity extension pins project UUID {pinned_ext}: {omp_ext}')
            profile_report['omp'] = {
                'fleet_extension_present': fleet.is_file() and not fleet.is_symlink(),
                'continuity_extension_present': ext_present,
                'continuity_extension_valid': _is_recognized_v02_omp_ext(ext_text, root=root) if ext_present else False,
            }

        if 'agy' in selected:
            agy_hooks = prof / adapters.HARNESS_ADAPTER_PATHS['agy']['hooks']
            agy_recall = prof / adapters.HARNESS_ADAPTER_PATHS['agy']['recall']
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
                except ValueError:
                    hooks_valid = False
            profile_report['agy'] = {
                'skill_roots': list(map(str, agy_skill_roots(prof))),
                'hooks_valid': hooks_valid,
                'continuity_hook_present': has_maven_hook,
                'recall_skill_present': agy_recall.is_file() and not agy_recall.is_symlink(),
            }
        for harness, report in profile_report.items():
            try:
                report['global_mcp_state'] = _global_mcp(prof / adapters.HARNESS_ADAPTER_PATHS[harness]['mcp'])
            except (OSError, ValueError) as exc:
                report['global_mcp_state'] = 'conflict'
                violations.append(str(exc))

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
        'scope_violations': violations,
        'clean': not violations,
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
        prog='maven-harness',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description='Owner operator CLI for guarded offline OMP/AGY MCP, continuity/recall install & rollback.',
        epilog=(
            'Coexistence & safety invariants:\n'
            '  - Per-project MCP uses `maven --root ABS mcp --project UUID` in <workspace>/.omp/mcp.json\n'
            '    and <workspace>/.agents/mcp_config.json (never pinned globally in user MCP configs).\n'
            '  - Global continuity/recall hooks run workspace-scoped (resolving project UUID via verified\n'
            '    local device UUID, path and inode bindings). Fleet uses OMP maven-fleet.js and the AGY maven hook.\n'
            '  - Apply checks for conflicts and writes a private rollback bundle before changing targets.\n\n'
            'Examples (plan is optional, and never writes a file):\n'
            '  plan   --root ABS --maven-bin ABS --profile-home ABS --from-store --phase stage\n'
            '  apply  --root ABS --maven-bin ABS --profile-home ABS --from-store --phase stage --rollback-path ABS\n'
            '  status --root ABS --profile-home ABS --from-store\n'
            '  rollback --rollback-path ABS [--preview]\n'
        ),
    )
    sub = parser.add_subparsers(dest='command', required=True)
    targets = argparse.ArgumentParser(add_help=False)
    targets.add_argument('--root', type=Path, required=True, help='Absolute path to the private MAVEN data directory')
    targets.add_argument('--profile-home', type=Path, help='Absolute harness profile home')
    targets.add_argument('--project-workspace', action='append', default=[], metavar='UUID=ABS_DIR',
                         help='Bound project workspace mapping; repeatable')
    targets.add_argument('--from-store', action='store_true', help='Include verified local workspace bindings')
    targets.add_argument('--harness', choices=SUPPORTED_HARNESSES, action='append', help='Repeatable; default: both')
    sub.add_parser('status', parents=[targets], help='Inspect native hooks, Fleet and workspace linkage.')

    install = argparse.ArgumentParser(add_help=False, parents=[targets])
    install.add_argument('--maven-bin', type=Path, required=True, help='Absolute installed maven CLI executable')
    install.add_argument('--python-bin', type=Path, help='Absolute Python executable for AGY hooks')
    install.add_argument('--phase', choices=SUPPORTED_PHASES, default='stage',
                         help='Rollout phase recorded in the rollback bundle')
    install.add_argument('--nexus', action='store_true', help='Configure a dedicated global Nexus profile')
    install.add_argument('--per-project-hooks', action='store_true',
                         help='Include project AGY hooks and /recall, /review, /approver aliases')
    install.add_argument('--include-managed-rules', action='store_true', help='Include managed rules in profile AGENTS.md')
    install.add_argument('--hook-timeout', type=int, default=15, help='AGY hook timeout in seconds (1-300)')
    sub.add_parser('plan', parents=[install], help='Preview current actions and conflicts without writing files.')
    apply = sub.add_parser('apply', parents=[install], help='Install from current settings and save rollback data.')
    apply.add_argument('--rollback-path', type=Path, required=True, help='New absolute path for private rollback data')
    rollback = sub.add_parser('rollback', help='Restore files unless later edits would be lost.')
    rollback.add_argument('--rollback-path', type=Path, required=True, help='Absolute path to a rollback bundle')
    rollback.add_argument('--preview', action='store_true', help='Check for changes without restoring files')

    args = vars(parser.parse_args(argv))
    command = args.pop('command')
    try:
        if command == 'rollback':
            rb_path = _abs_path(args['rollback_path'], 'rollback_path')
            raw, _ = _read_safe_bytes(rb_path)
            if raw is None:
                raise ValueError(f'Rollback bundle not found: {rb_path}')
            bundle = _load_json_doc(raw, rb_path)
            _emit(plan_rollback(bundle) if args['preview'] else apply_rollback(bundle))
        else:
            args['runtime_root'] = args.pop('root')
            args['harnesses'] = args.pop('harness') or SUPPORTED_HARNESSES
            args['project_workspaces'] = [_parse_project_workspace_arg(raw) for raw in args.pop('project_workspace')]
            if command == 'plan':
                result = plan_install(**args)
                # Target content can contain unrelated private settings.
                for action in result['actions']:
                    del action['after_content']
                _emit(result)
            elif command == 'apply':
                _emit(apply_install(**args))
            else:
                _emit(inspect_status(**args))
    except (OSError, ValueError, sqlite3.Error) as exc:
        _emit({'status': 'error', 'error': str(exc)})
        return 2
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
