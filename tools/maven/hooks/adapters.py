"""Native OMP and AGY hook adapters, incremental transcript parsers, and drift helpers.

All helpers operate strictly on explicitly supplied paths (typically isolated synthetic
temp profiles during testing) and never mutate live user harness configurations.
Synthetic adapter tests verify the adapter contract only; they never assert native
harness build proof.
"""
from __future__ import annotations

import hashlib
from io import BytesIO
import json
import os
from pathlib import Path
import re
import shlex
import stat
import sys
from typing import Any
from uuid import UUID


SUPPORTED_HARNESSES = ('omp', 'agy')

RESTORE_BEGIN_MARKER = '<!-- MAVEN_RESTORE_BEGIN'
RESTORE_END_MARKER = '<!-- MAVEN_RESTORE_END -->'
DISCUSSION_BEGIN_MARKER = '<!-- MAVEN_DISCUSSION_BEGIN'
DISCUSSION_END_MARKER = '<!-- MAVEN_DISCUSSION_END -->'
RULES_BEGIN_MARKER = '<!-- MAVEN_MANAGED_RULES_BEGIN'
RULES_END_MARKER = '<!-- MAVEN_MANAGED_RULES_END -->'

_RULES_BLOCK_RE = re.compile(
    r'<!-- MAVEN_MANAGED_RULES_BEGIN(?:\s+sha256=([0-9a-f]{64}))?\s*-->\n(.*?)\n<!-- MAVEN_MANAGED_RULES_END -->',
    re.DOTALL,
)
_DELIVERY_MARKER_RE = re.compile(r'delivery_id=([A-Za-z0-9._:-]+)')

# Default relative locations within a harness profile root (synthetic or explicit).
HARNESS_ADAPTER_PATHS: dict[str, dict[str, str]] = {
    'omp': {
        'mcp': '.omp/agent/mcp.json',
        'extension': '.omp/agent/extensions/maven-continuity.js',
        'fleet_extension': '.omp/agent/extensions/maven-fleet.js',
        'instructions': '.omp/agent/AGENTS.md',
        'skills': '.omp/agent/skills',
    },
    'agy': {
        'mcp': '.gemini/config/mcp_config.json',
        'hooks': '.gemini/config/hooks.json',
        'recall': '.gemini/config/skills/recall/SKILL.md',
        'instructions': '.gemini/AGENTS.md',
        'project_rules': '.agents/rules/maven-managed.md',
        'skills': '.agents/skills',
    },
}

# Per-project workspace relative locations (never globally pin a project UUID in user MCP config).
HARNESS_PROJECT_PATHS: dict[str, dict[str, str]] = {
    'omp': {
        'mcp': '.omp/mcp.json',
    },
    'agy': {
        'mcp': '.agents/mcp_config.json',
        'hooks': '.agents/hooks.json',
        'recall': '.agents/skills/recall/SKILL.md',
        'rules': '.agents/rules/maven-managed.md',
    },
}

AGY_FLEET_LEADER_HOOK_KEY = 'maven-leader'
AGY_LEGACY_FLEET_HOOK_KEY = 'maven-fleet'
AGY_CONTINUITY_HOOK_KEY = 'maven'


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def hooks_dir() -> Path:
    return Path(__file__).resolve().parent


def _canonical_uuid(value: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError('project_id must be a canonical UUID string')
    raw = value.strip()
    try:
        if str(UUID(raw)) != raw:
            raise ValueError('project_id must be a canonical lowercase UUID')
    except ValueError as exc:
        raise ValueError('project_id must be a canonical lowercase UUID') from exc
    return raw


def _absolute_root(root_path: str | Path) -> str:
    if not isinstance(root_path, (str, Path)) or not str(root_path).strip():
        raise ValueError('root_path must be a non-empty absolute path')
    p = Path(root_path)
    if not p.is_absolute() or '..' in p.parts:
        raise ValueError('root_path must be an absolute path without parent traversal')
    return str(p)


def mcp_argv(bin_path: str | Path, root_path: str | Path, project_id: str) -> list[str]:
    """Build exact per-project stdio MCP argv: [bin_path, '--root', ABS_ROOT, 'mcp', '--project', UUID]."""
    exe = str(bin_path).strip() if isinstance(bin_path, (str, Path)) else ''
    if not exe or any(ch.isspace() or ord(ch) < 32 for ch in exe):
        raise ValueError('bin_path must be a single executable path without whitespace or control characters')
    p_exe = Path(exe)
    if not p_exe.is_absolute() or '..' in p_exe.parts:
        raise ValueError('bin_path must be an absolute executable path without parent traversal')
    root_str = _absolute_root(root_path)
    pid = _canonical_uuid(project_id)
    return [str(p_exe), '--root', root_str, 'mcp', '--project', pid]


def render_mcp_server(
    bin_path: str | Path,
    root_path: str | Path,
    project_id: str,
    *,
    harness: str,
) -> dict[str, Any]:
    """Render a native per-project stdio MCP entry for OMP or AGY (never for global user MCP config)."""
    if harness not in SUPPORTED_HARNESSES:
        raise ValueError(f'Unsupported harness: {harness}')
    argv = mcp_argv(bin_path, root_path, project_id)
    entry: dict[str, Any] = {'command': argv[0], 'args': argv[1:]}
    if harness == 'omp':
        entry = {'type': 'stdio', **entry}
    return entry


def resolve_workspace_project(
    cwd: str | Path | None,
    workspaces: list[dict[str, Any]],
    device_id: str,
    *,
    workspace_paths: list[str | Path] | None = None,
    env_project_id: str | None = None,
) -> str | None:
    """Resolve a canonical project UUID from verified local (device_id, st_dev, st_ino) workspace bindings.

    Fail-closed invariants:
    - Never infers a project from directory basenames or picks a default project.
    - Matches only active (`not detached`), locally owned (`device_id == local`) workspaces whose
      canonical path on disk still matches its recorded `(device, inode)`.
    - Returns None on unbound directories (unless a valid `env_project_id` is explicitly supplied for
      a folderless project), on ambiguous multi-project bindings, or when `env_project_id` conflicts
      with the bound workspace's project UUID.
    """
    env_pid: str | None = None
    if env_project_id is not None and str(env_project_id).strip():
        try:
            env_pid = _canonical_uuid(str(env_project_id).strip())
        except ValueError:
            return None

    if not isinstance(device_id, str) or not device_id.strip():
        return None
    local_dev_id = device_id.strip()

    by_ino: dict[tuple[int, int], set[str]] = {}
    for rec in workspaces or []:
        if not isinstance(rec, dict):
            continue
        data = rec.get('data') if isinstance(rec.get('data'), dict) else rec
        if not isinstance(data, dict) or data.get('detached'):
            continue
        if data.get('device_id') != local_dev_id:
            continue
        raw_pid = data.get('project_id') or rec.get('project_id')
        try:
            pid = _canonical_uuid(str(raw_pid))
        except ValueError:
            continue
        raw_path = data.get('path')
        dev = data.get('device')
        ino = data.get('inode')
        if (
            not isinstance(raw_path, str)
            or not raw_path.strip()
            or type(dev) is not int
            or type(ino) is not int
        ):
            continue
        p = Path(raw_path)
        if not p.is_absolute() or '..' in p.parts:
            continue
        try:
            resolved_p = p.resolve(strict=True)
            if str(resolved_p) != raw_path or not resolved_p.is_dir():
                continue
            st = resolved_p.stat()
        except OSError:
            continue
        if (st.st_dev, st.st_ino) != (dev, ino):
            continue
        by_ino.setdefault((dev, ino), set()).add(pid)

    def _match_dir(raw_dir: str | Path | None) -> tuple[str, str | None]:
        if raw_dir is None:
            return 'unbound', None
        raw_s = str(raw_dir).strip()
        if not raw_s or '\x00' in raw_s:
            return 'unbound', None
        cand_path = Path(raw_s)
        if not cand_path.is_absolute() or '..' in cand_path.parts:
            return 'unbound', None
        try:
            real_dir = cand_path.resolve(strict=True)
            if not real_dir.is_dir():
                return 'unbound', None
        except OSError:
            return 'unbound', None
        for ancestor in (real_dir, *real_dir.parents):
            try:
                st = ancestor.stat()
            except OSError:
                break
            pids = by_ino.get((st.st_dev, st.st_ino))
            if pids:
                if len(pids) == 1:
                    return 'bound', next(iter(pids))
                return 'ambiguous', None
        return 'unbound', None

    if cwd is not None and str(cwd).strip():
        state, resolved = _match_dir(cwd)
        if state == 'ambiguous':
            return None
        if state == 'bound':
            if env_pid is not None and env_pid != resolved:
                return None
            return resolved

    if workspace_paths:
        matched_pids: set[str] = set()
        for wp in workspace_paths:
            state, resolved = _match_dir(wp)
            if state == 'ambiguous':
                return None
            if state == 'bound' and resolved is not None:
                matched_pids.add(resolved)
        if len(matched_pids) > 1:
            return None
        if len(matched_pids) == 1:
            resolved = next(iter(matched_pids))
            if env_pid is not None and env_pid != resolved:
                return None
            return resolved

    return env_pid


def prompt_mode(prompt: Any) -> str | None:
    """Recognize only complete control tokens at the edges of this request."""
    if not isinstance(prompt, str):
        return None
    text = prompt.strip().removeprefix('MAVEN request: ').strip()
    if text.startswith('<USER_REQUEST>') and '</USER_REQUEST>' in text:
        text = text.removeprefix('<USER_REQUEST>').rpartition('</USER_REQUEST>')[0].strip()
    mode = None
    while text:
        match = re.search(r'^/(chat-only|plan-only)(?=\s|$)|(?:^|\s)/(chat-only|plan-only)$', text)
        if not match:
            break
        mode = match[1] or match[2]
        if mode == 'chat-only':
            break
        text = (text[:match.start()] or text[match.end():]).strip()
    return mode


def valid_omp_command_dispatch(body: str) -> bool:
    """Only forward freshly typed slash arguments, never restored or recalled content."""
    dispatch = "return pi.sendUserMessage(`MAVEN request: /${command} ${args}`.trimEnd(), {deliverAs: 'followUp'});"
    return body.count('sendUserMessage') == 1 and dispatch in body


def render_omp_extension(
    bin_path: str | Path,
    root_path: str | Path,
    project_id: str | None = None,
    *,
    target_kind: str = 'project',
) -> str:
    """Render the OMP continuity/discussion extension bound to explicit executable, root, and target.

    target_kind:
    - 'project': single explicit project UUID (or MAVEN_PROJECT_ID env override).
    - 'workspace': global per-workspace dynamic resolution via verified local `workspace.list`
      device+inode bindings (never globally pins a project UUID; falls back to MAVEN_PROJECT_ID
      only in unbound directories for folderless projects).
    - 'nexus': dedicated global Nexus leader session (no project_id).

    Invokes `[bin_path, '--root', root_path, 'call', op]` as separate argv elements
    with no whitespace splitting and no environment command override.
    """
    exe = str(bin_path).strip() if isinstance(bin_path, (str, Path)) else ''
    if not exe or any(ch.isspace() for ch in exe):
        raise ValueError('bin_path must be a single executable path without whitespace')
    root_str = _absolute_root(root_path)
    if target_kind not in ('project', 'workspace', 'nexus'):
        raise ValueError("target_kind must be 'project', 'workspace', or 'nexus'")
    if target_kind == 'nexus':
        if project_id is not None:
            raise ValueError('Global Nexus OMP extension must not specify project_id')
        bound_pid = None
    elif target_kind == 'workspace':
        if project_id is not None:
            raise ValueError('Workspace-scoped OMP extension must not globally pin a project_id')
        bound_pid = None
    else:
        bound_pid = _canonical_uuid(project_id) if project_id is not None else None

    template = (hooks_dir() / 'omp_continuity.js').read_text(encoding='utf-8')
    replacements = {
        '__MAVEN_BIN__': json.dumps(exe),
        '__MAVEN_ROOT__': json.dumps(root_str),
        '__MAVEN_PROJECT_ID__': json.dumps(bound_pid),
        '__MAVEN_TARGET_KIND__': json.dumps(target_kind),
    }
    for placeholder, replacement in replacements.items():
        if template.count(placeholder) != 1:
            raise ValueError(f'OMP continuity template missing single placeholder {placeholder}')
        template = template.replace(placeholder, replacement)
    return template


def render_agy_hooks(
    command: list[str] | str,
    *,
    root_path: str | Path | None = None,
    project_id: str | None = None,
    nexus: bool = False,
    workspace_scoped: bool = False,
    hook_key: str = 'maven',
    timeout: int = 15,
) -> dict[str, Any]:
    """Render a valid AGY hooks.json entry bound to explicit runtime root and project/workspace/nexus mode."""
    if not isinstance(hook_key, str) or not hook_key.strip():
        raise ValueError('hook_key must be a non-empty string')
    if type(timeout) is not int or timeout < 1 or timeout > 300:
        raise ValueError('timeout must be an integer between 1 and 300')
    if sum(bool(flag) for flag in (nexus, workspace_scoped, project_id is not None)) > 1:
        raise ValueError('Specify at most one of project_id, workspace_scoped=True, or nexus=True')

    extra_args: list[str] = []
    if nexus:
        if root_path is None:
            raise ValueError('root_path is required when nexus=True')
        extra_args = ['--root', _absolute_root(root_path), '--nexus']
    elif workspace_scoped:
        if root_path is None:
            raise ValueError('root_path is required when workspace_scoped=True')
        extra_args = ['--root', _absolute_root(root_path), '--workspace-scoped']
    elif root_path is not None or project_id is not None:
        if root_path is None or project_id is None:
            raise ValueError('Specify both root_path and project_id together when binding AGY hooks')
        extra_args = ['--root', _absolute_root(root_path), '--project-id', _canonical_uuid(project_id)]

    if isinstance(command, list):
        if not command or not all(isinstance(part, str) and part for part in command):
            raise ValueError('command list must contain non-empty strings')
        cmd_str = 'exec ' + shlex.join([*command, *extra_args])
    elif isinstance(command, str) and command.strip():
        cmd_str = command.strip()
        if extra_args:
            cmd_str = f'{cmd_str} {shlex.join(extra_args)}'
    else:
        raise ValueError('command must be a non-empty string or argv list')

    handler = {'type': 'command', 'command': cmd_str, 'timeout': timeout}
    return {
        hook_key.strip(): {
            'SessionStart': [dict(handler)],
            'PreInvocation': [dict(handler)],
            'PostInvocation': [dict(handler)],
            'PreToolUse': [{'matcher': '*', 'hooks': [dict(handler)]}],
            'PostToolUse': [{'matcher': '*', 'hooks': [dict(handler)]}],
            'Stop': [dict(handler)],
        }
    }


def validate_agy_hooks_doc(doc: Any) -> list[str]:
    """Validate an AGY hooks.json document against AGY flat/grouped event rules."""
    errors: list[str] = []
    if not isinstance(doc, dict):
        return ['hooks.json root must be a JSON object']
    flat_events = {'SessionStart', 'PreInvocation', 'PostInvocation', 'Stop'}
    grouped_events = {'PreToolUse', 'PostToolUse'}
    allowed_keys = flat_events | grouped_events | {'enabled'}
    for name, spec in doc.items():
        if not isinstance(name, str) or not name:
            errors.append('hook name must be a non-empty string')
            continue
        if not isinstance(spec, dict):
            errors.append(f'{name}: hook spec must be an object')
            continue
        unknown = set(spec) - allowed_keys
        if unknown:
            errors.append(f'{name}: unknown keys {sorted(unknown)}')
        if 'enabled' in spec and not isinstance(spec['enabled'], bool):
            errors.append(f'{name}: enabled must be a boolean')
        for event in flat_events:
            if event not in spec:
                continue
            handlers = spec[event]
            if not isinstance(handlers, list):
                errors.append(f'{name}.{event}: must be a list of handler objects')
                continue
            for idx, item in enumerate(handlers):
                if not isinstance(item, dict) or not isinstance(item.get('command'), str) or not item['command'].strip():
                    errors.append(f'{name}.{event}[{idx}]: requires non-empty command string')
                if 'type' in item and item['type'] != 'command':
                    errors.append(f'{name}.{event}[{idx}]: unsupported handler type {item["type"]!r}')
        for event in grouped_events:
            if event not in spec:
                continue
            groups = spec[event]
            if not isinstance(groups, list):
                errors.append(f'{name}.{event}: must be a list of matcher groups')
                continue
            for idx, group in enumerate(groups):
                if not isinstance(group, dict) or not isinstance(group.get('hooks'), list):
                    errors.append(f'{name}.{event}[{idx}]: requires matcher group with hooks list')
                    continue
                if 'matcher' in group and not isinstance(group['matcher'], str):
                    errors.append(f'{name}.{event}[{idx}]: matcher must be a string')
                for h_idx, item in enumerate(group['hooks']):
                    if not isinstance(item, dict) or not isinstance(item.get('command'), str) or not item['command'].strip():
                        errors.append(f'{name}.{event}[{idx}].hooks[{h_idx}]: requires non-empty command string')
    return errors


def _extract_text_blocks(content: Any) -> tuple[str, list[str]]:
    """Extract visible text while stripping thinking/reasoning blocks."""
    excluded: list[str] = []
    if isinstance(content, str):
        return content, excluded
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict):
                btype = str(block.get('type', '')).lower()
                if btype in ('thinking', 'thought', 'reasoning', 'redacted_thinking'):
                    excluded.append('hidden_reasoning')
                    continue
                if btype == 'text' and isinstance(block.get('text'), str):
                    parts.append(block['text'])
                elif 'content' in block and isinstance(block['content'], str):
                    parts.append(block['content'])
        return '\n'.join(p for p in parts if p), excluded
    if isinstance(content, dict):
        if isinstance(content.get('text'), str):
            return content['text'], excluded
        if isinstance(content.get('content'), (str, list)):
            return _extract_text_blocks(content['content'])
    return '', excluded


MAX_TRANSCRIPT_BYTES = 32 * 1024 * 1024
_FORBIDDEN_PATH_PARTS = frozenset({'etc', 'proc', 'sys', 'dev', '.ssh', '.aws', '.gnupg', 'Keychains'})


def _is_macos_system_alias(comp: Path) -> bool:
    if sys.platform != 'darwin':
        return False
    if str(comp) not in ('/var', '/tmp'):
        return False
    try:
        return comp.lstat().st_uid == 0
    except OSError:
        return False


def validate_transcript_path(path: str | Path, harness: str) -> Path:
    """Strictly validate a native transcript path for OMP or AGY capture.

    Denies relative paths, parent traversal, symlinks (file or ancestor directory),
    non-regular files, files not owned by the current user, hardlinked files,
    oversized files, sensitive system directories, and arbitrary non-transcript paths.
    """
    if harness not in SUPPORTED_HARNESSES:
        raise ValueError(f'Unsupported harness for transcript capture: {harness}')
    if not isinstance(path, (str, Path)):
        raise ValueError('transcript_path must be a string or Path')
    raw_str = str(path)
    if not raw_str or not raw_str.strip() or '\x00' in raw_str:
        raise ValueError('transcript_path must be a non-empty path without NUL bytes')

    file_path = Path(raw_str)
    if not file_path.is_absolute() or '..' in file_path.parts:
        raise ValueError('transcript_path must be an absolute path without parent traversal')

    if any(part in _FORBIDDEN_PATH_PARTS for part in file_path.parts):
        raise ValueError('transcript_path points into a forbidden system or credential directory')

    # Check native transcript naming/directory structure BEFORE touching the file.
    if harness == 'omp':
        if file_path.suffix != '.jsonl' or file_path.name.startswith('.') or 'sessions' not in file_path.parent.parts:
            raise ValueError('Unsupported OMP transcript path: expected a .jsonl file under a sessions directory')
    elif harness == 'agy':
        parent_parts = file_path.parent.parts
        # Both native log variants must pass the same checks, including
        # the full sibling used to resolve a truncated compact step.
        if file_path.name not in ('transcript.jsonl', 'transcript_full.jsonl') or parent_parts[-2:] != ('.system_generated', 'logs'):
            raise ValueError('Unsupported AGY transcript path: expected a native transcript under .system_generated/logs')

    # Reject symlinks on the file itself and every ancestor directory (except macOS root /var, /tmp aliases).
    for comp in (file_path, *file_path.parents):
        if comp == Path('/'):
            break
        try:
            st = comp.lstat()
        except FileNotFoundError as exc:
            raise ValueError(f'Transcript path not found: {file_path}') from exc
        except OSError as exc:
            raise ValueError(f'Cannot inspect transcript path component: {comp}') from exc
        if stat.S_ISLNK(st.st_mode):
            if comp != file_path and _is_macos_system_alias(comp):
                continue
            raise ValueError(f'Untrusted symlink rejected in transcript path: {comp}')

    target_st = file_path.lstat()
    if not stat.S_ISREG(target_st.st_mode):
        raise ValueError('transcript_path must be a regular file')
    if target_st.st_uid != os.geteuid():
        raise ValueError('transcript_path must be owned by the current user')
    if target_st.st_nlink != 1:
        raise ValueError('Hardlinked transcript files are not permitted')
    if target_st.st_size > MAX_TRANSCRIPT_BYTES:
        raise ValueError('transcript_path exceeds maximum supported size')
    return file_path


def _read_validated_transcript(path: str | Path, harness: str) -> bytes:
    """Validate and read transcript bytes using O_NOFOLLOW to prevent symlink TOCTOU."""
    file_path = validate_transcript_path(path, harness)
    flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0)
    try:
        fd = os.open(file_path, flags)
    except OSError as exc:
        raise ValueError(f'Cannot safely open transcript file: {file_path}') from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid() or st.st_nlink != 1:
            raise ValueError('Transcript file failed ownership or regular-file verification')
        if st.st_size > MAX_TRANSCRIPT_BYTES:
            raise ValueError('Transcript file exceeds maximum supported size')
        chunks: list[bytes] = []
        total = 0
        while True:
            block = os.read(fd, 65536)
            if not block:
                break
            total += len(block)
            if total > MAX_TRANSCRIPT_BYTES:
                raise ValueError('Transcript file grew beyond maximum supported size')
            chunks.append(block)
        return b''.join(chunks)
    finally:
        os.close(fd)


def _capture_boundary(body: str, start: int) -> int | None:
    # Re-read just the latest restricted request so a later answer stays omitted.
    return start if prompt_mode(body) else None


def parse_omp_transcript(path: str | Path, *, byte_offset: int = 0) -> dict[str, Any]:
    """Incrementally parse an OMP JSONL session transcript from byte_offset."""
    raw = _read_validated_transcript(path, 'omp')
    if byte_offset < 0 or byte_offset > len(raw):
        byte_offset = 0
    chunk = raw[byte_offset:]
    events: list[dict[str, Any]] = []
    compactions: list[dict[str, Any]] = []
    confirmed_deliveries: list[str] = []
    unsupported_entries = 0
    consumed = 0
    omitted = None

    for line in chunk.splitlines(keepends=True):
        if not line.endswith(b'\n'):
            break
        consumed += len(line)
        text = line.decode('utf-8', errors='replace').strip()
        if not text:
            continue
        try:
            obj = json.loads(text)
        except json.JSONDecodeError:
            unsupported_entries += 1
            continue
        if not isinstance(obj, dict):
            unsupported_entries += 1
            continue

        entry_type = str(obj.get('type') or '').lower()
        entry_id = str(obj.get('id') or obj.get('entryId') or obj.get('turn_id') or '')
        parent_id = obj.get('parentId') or obj.get('parent_id') or obj.get('parent_turn_id')
        branch_id = obj.get('branchId') or obj.get('branch_id')
        created_at = obj.get('timestamp') or obj.get('created_at')

        if entry_type in ('compaction', 'session_compaction', 'compact'):
            if omitted is not None:
                continue
            summary, _ = _extract_text_blocks(obj.get('summary') or obj.get('content') or '')
            compactions.append({
                'native_compaction_id': entry_id or sha256_text(text)[:16],
                'before_turn_id': parent_id,
                'summary_text': summary,
                'compacted_turn_ids': obj.get('compactedIds') or obj.get('compacted_turn_ids') or [],
                'occupancy_before': obj.get('occupancyBefore') if 'occupancyBefore' in obj else obj.get('occupancy_before'),
                'occupancy_after': obj.get('occupancyAfter') if 'occupancyAfter' in obj else obj.get('occupancy_after'),
                'created_at': created_at,
            })
            continue

        msg = obj.get('message') if isinstance(obj.get('message'), dict) else obj
        role_raw = str(msg.get('role') or entry_type or '').lower()
        if role_raw in ('session', 'header', 'model_change', 'credential_pin', 'metadata'):
            continue

        body, excluded = _extract_text_blocks(msg.get('content') if 'content' in msg else msg.get('text', ''))
        if role_raw in ('user', 'owner'):
            omitted = _capture_boundary(body, byte_offset + consumed - len(line))
        if omitted is not None:
            continue
        for match in _DELIVERY_MARKER_RE.finditer(body):
            confirmed_deliveries.append(match.group(1))
        if role_raw in ('system', 'injected') or RESTORE_BEGIN_MARKER in body or DISCUSSION_BEGIN_MARKER in body:
            continue

        role_map = {
            'user': 'owner',
            'owner': 'owner',
            'assistant': 'assistant',
            'agent': 'assistant',
            'tool': 'tool',
            'toolresult': 'tool',
            'tool_result': 'tool',
        }
        role = role_map.get(role_raw)
        if not role:
            unsupported_entries += 1
            continue

        events.append({
            'native_turn_id': entry_id or sha256_text(f'{byte_offset + consumed}:{text}')[:24],
            'role': role,
            'content': body,
            'parent_turn_id': parent_id,
            'branch_id': branch_id,
            'fork_from_turn_id': obj.get('forkFrom') or obj.get('fork_from_turn_id'),
            'rewound_from_turn_id': obj.get('rewoundFrom') or obj.get('rewound_from_turn_id'),
            'model': msg.get('model') or obj.get('model'),
            'artifact_refs': obj.get('artifact_refs') or msg.get('artifact_refs') or [],
            'tool_evidence': msg.get('toolName') or obj.get('tool_name'),
            'excluded_blocks': excluded,
            'created_at': created_at,
        })

    return {
        'harness': 'omp',
        'events': events,
        'compactions': compactions,
        'confirmed_deliveries': list(dict.fromkeys(confirmed_deliveries)),
        'next_byte_offset': byte_offset + consumed if omitted is None else omitted,
        'unsupported_entries': unsupported_entries,
    }


_AGY_USERS = ('user', 'owner', 'user_input', 'usermessage')
_AGY_ANSWERS = ('assistant', 'model', 'planner_response', 'agent')


def _agy_kind(row):
    return str(row.get('type') or row.get('stepType') or row.get('role') or '').lower()


def _agy_step_id(row):
    step = row.get('step_index', row.get('stepIdx', row.get('id', row.get('turn_id'))))
    return str(step) if type(step) in (str, int) else ''


def _agy_full_steps(path):
    """Index only unambiguous native steps, never borrow the sibling's byte offsets."""
    path = Path(path)
    if path.name != 'transcript.jsonl':
        return {}
    try:
        raw = _read_validated_transcript(path.with_name('transcript_full.jsonl'), 'agy')
    except (ValueError, OSError):
        return {}
    steps = {}
    for line in BytesIO(raw):
        if not line.endswith(b'\n'):
            break
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict) or not (key := _agy_step_id(row)):
            continue
        kind = _agy_kind(row)
        if key in steps or row.get('truncated_fields') or kind not in _AGY_USERS + _AGY_ANSWERS:
            steps[key] = None
            continue
        visible = _agy_text(row)
        steps[key] = (kind, visible) if visible and visible[0].strip() else None
    return steps


def _agy_text(row):
    body, excluded = _extract_text_blocks(row.get('userMessage', row.get('content', row.get('text', row.get('response', '')))))
    if _agy_kind(row) in _AGY_USERS and body.startswith('<USER_REQUEST>'):
        # Native settings and metadata after the closing tag aren't owner input.
        request, end, _ = body.removeprefix('<USER_REQUEST>').rpartition('</USER_REQUEST>')
        if not end:
            return None
        body = request.strip()
    return body, excluded


def _agy_text_reader(path):
    """Resolve marked rows lazily, once per read. Never use a truncated preview as text."""
    full = None

    def read(row):
        nonlocal full
        if not row.get('truncated_fields'):
            return _agy_text(row)
        if full is None:
            full = _agy_full_steps(path)
        match = full.get(_agy_step_id(row))
        return match[1] if match and match[0] == _agy_kind(row) else None

    return read


def parse_agy_transcript(path: str | Path, *, byte_offset: int = 0) -> dict[str, Any]:
    """Incrementally parse visible AGY turns from the native hook transcript."""
    raw = _read_validated_transcript(path, 'agy')
    read_text = _agy_text_reader(path)
    if byte_offset < 0 or byte_offset > len(raw):
        byte_offset = 0
    chunk = raw[byte_offset:]
    events: list[dict[str, Any]] = []
    compactions: list[dict[str, Any]] = []
    confirmed_deliveries: list[str] = []
    unsupported_entries = 0
    consumed = 0
    omitted = None

    for line in chunk.splitlines(keepends=True):
        if not line.endswith(b'\n'):
            break
        consumed += len(line)
        text = line.decode('utf-8', errors='replace').strip()
        if not text:
            continue
        try:
            obj = json.loads(text)
        except json.JSONDecodeError:
            unsupported_entries += 1
            continue
        if not isinstance(obj, dict):
            unsupported_entries += 1
            continue

        step_type = _agy_kind(obj)
        step_id = _agy_step_id(obj)
        parent_id = obj.get('parentId') or obj.get('parent_turn_id')
        branch_id = obj.get('branchId') or obj.get('branch_id')
        created_at = obj.get('timestamp') or obj.get('created_at')

        if omitted is not None and step_type not in _AGY_USERS:
            continue
        if obj.get('truncated_fields') and step_type not in _AGY_USERS + _AGY_ANSWERS:
            unsupported_entries += 1
            continue
        if step_type in ('systemmessage', 'system_message', 'system'):
            meta = obj.get('metadata') if isinstance(obj.get('metadata'), dict) else {}
            if isinstance(meta.get('maven_delivery_id'), str) and meta['maven_delivery_id']:
                confirmed_deliveries.append(meta['maven_delivery_id'])
            sys_obj = obj.get('systemMessage')
            sys_text = sys_obj.get('systemMessage', '') if isinstance(sys_obj, dict) else str(obj.get('content') or obj.get('text') or '')
            if isinstance(sys_obj, dict):
                smeta = sys_obj.get('metadata') or {}
                if isinstance(smeta, dict) and isinstance(smeta.get('maven_delivery_id'), str):
                    confirmed_deliveries.append(smeta['maven_delivery_id'])
            for match in _DELIVERY_MARKER_RE.finditer(sys_text):
                confirmed_deliveries.append(match.group(1))
            continue

        if step_type in ('compaction', 'compact', 'context_compaction', 'checkpoint_summary'):
            summary, _ = _extract_text_blocks(obj.get('summary') or obj.get('content') or obj.get('text') or '')
            compactions.append({
                'native_compaction_id': step_id or sha256_text(text)[:16],
                'before_turn_id': parent_id,
                'summary_text': summary,
                'compacted_turn_ids': obj.get('compactedStepIds') or obj.get('compacted_turn_ids') or [],
                'occupancy_before': obj.get('occupancyBefore') if 'occupancyBefore' in obj else obj.get('occupancy_before'),
                'occupancy_after': obj.get('occupancyAfter') if 'occupancyAfter' in obj else obj.get('occupancy_after'),
                'created_at': created_at,
            })
            continue

        if step_type in ('thought', 'thinking', 'reasoning'):
            continue

        visible = read_text(obj)
        if visible is None:
            # A missing suffix could hide a restriction. Suppress the whole turn,
            # including future appends, until another complete user request.
            if step_type in _AGY_USERS:
                omitted = byte_offset + consumed - len(line)
            unsupported_entries += 1
            continue
        body, excluded = visible
        if step_type in _AGY_USERS:
            omitted = _capture_boundary(body, byte_offset + consumed - len(line))
            if omitted is not None:
                continue
        # A quoted delivery ID in a user, model or tool turn is not proof.
        if RESTORE_BEGIN_MARKER in body or DISCUSSION_BEGIN_MARKER in body:
            continue

        role_map = {
            'user': 'owner',
            'owner': 'owner',
            'user_input': 'owner',
            'usermessage': 'owner',
            'assistant': 'assistant',
            'model': 'assistant',
            'planner_response': 'assistant',
            'agent': 'assistant',
            'tool': 'tool',
            'tool_result': 'tool',
            'toolresult': 'tool',
        }
        role = role_map.get(step_type)
        if not role:
            unsupported_entries += 1
            continue

        events.append({
            'native_turn_id': step_id or sha256_text(f'{byte_offset + consumed}:{text}')[:24],
            'role': role,
            'content': body,
            'parent_turn_id': parent_id,
            'branch_id': branch_id,
            'fork_from_turn_id': obj.get('forkFrom') or obj.get('fork_from_turn_id'),
            'rewound_from_turn_id': obj.get('rewoundFrom') or obj.get('rewound_from_turn_id'),
            'model': obj.get('modelName') or obj.get('model'),
            'artifact_refs': obj.get('artifactRefs') or obj.get('artifact_refs') or [],
            'tool_evidence': obj.get('toolName') or obj.get('tool_name'),
            'excluded_blocks': excluded,
            'created_at': created_at,
        })

    return {
        'harness': 'agy',
        'events': events,
        'compactions': compactions,
        'confirmed_deliveries': list(dict.fromkeys(confirmed_deliveries)),
        'next_byte_offset': byte_offset + consumed if omitted is None else omitted,
        'unsupported_entries': unsupported_entries,
    }


def probe_harness_capabilities(
    harness: str,
    *,
    profile_root: str | Path | None = None,
    workspace_root: str | Path | None = None,
) -> dict[str, Any]:
    """Report static adapter contract vs inspected profile state.

    Never claims native_build_verified=True from synthetic adapter inspection alone.
    """
    if harness not in SUPPORTED_HARNESSES:
        raise ValueError(f'Unsupported harness: {harness}')

    if harness == 'omp':
        adapter_contract = {
            'session_capture': 'extension_events_and_jsonl',
            'context_injection': 'before_agent_start_staged_context',
            'compaction_hook': 'session_before_compact',
            'recall_command': 'registerCommand(/recall)_staged_non_user',
            'occupancy_reporting': 'conditional_on_context_stats_api',
            'delivery_confirmation': 'omp_transcript_verified_required',
            'workspace_scoped_resolution': 'verified_device_inode_workspace_list',
            'mcp_command_shape': 'maven --root ABS mcp --project UUID',
            'project_mcp_path': HARNESS_PROJECT_PATHS['omp']['mcp'],
            'fleet_retention_path': HARNESS_ADAPTER_PATHS['omp']['fleet_extension'],
        }
        limitations = [
            'Native OMP build verification requires live execution in a disposable OMP build; synthetic tests verify adapter contract only.',
            'Context occupancy is reported as unknown when the OMP build does not expose token usage metrics.',
        ]
    else:
        adapter_contract = {
            'session_capture': 'post_invocation_stop_and_transcript_jsonl',
            'context_injection': 'session_start_and_pre_invocation_injectSteps',
            'compaction_hook': 'transcript_compaction_marker_or_next_boundary',
            'recall_command': 'pre_invocation_lastUserInput_prefix_systemMessage',
            'occupancy_reporting': 'unknown_unless_reported_by_build',
            'delivery_confirmation': 'agy_transcript_verified_required',
            'workspace_scoped_resolution': 'verified_device_inode_workspace_list',
            'mcp_command_shape': 'maven --root ABS mcp --project UUID',
            'project_mcp_path': HARNESS_PROJECT_PATHS['agy']['mcp'],
            'fleet_retention_hook_key': AGY_FLEET_LEADER_HOOK_KEY,
        }
        limitations = [
            'Native AGY build verification requires live execution in a disposable AGY build; synthetic tests verify adapter contract only.',
            'AGY hooks.json does not guarantee a dedicated pre-compaction event; compaction recovery falls back to the next PreInvocation/PostInvocation boundary.',
            'AGY hook stdin does not include model token occupancy; occupancy is labeled unknown unless supplied explicitly.',
        ]

    profile_inspection: dict[str, Any] = {'inspected': False}
    if profile_root is not None:
        root = Path(profile_root)
        paths = HARNESS_ADAPTER_PATHS[harness]
        adapter_rel = paths['extension'] if harness == 'omp' else paths['hooks']
        adapter_file = root / adapter_rel
        instr_file = root / paths['instructions']
        hook_errors: list[str] = []
        adapter_valid = False
        if adapter_file.exists() and adapter_file.is_file():
            if harness == 'agy':
                try:
                    parsed = json.loads(adapter_file.read_text(encoding='utf-8'))
                    hook_errors = validate_agy_hooks_doc(parsed)
                    adapter_valid = not hook_errors
                except (OSError, json.JSONDecodeError) as exc:
                    hook_errors = [str(exc)]
            else:
                body = adapter_file.read_text(encoding='utf-8')
                adapter_valid = (
                    'export default function' in body
                    and 'before_agent_start' in body
                    and "'--root'" in body
                    and valid_omp_command_dispatch(body)
                )
        profile_inspection = {
            'inspected': True,
            'profile_root': str(root),
            'adapter_path': str(adapter_file),
            'adapter_present': adapter_file.exists(),
            'adapter_valid': adapter_valid,
            'adapter_errors': hook_errors,
            'instructions_path': str(instr_file),
            'instructions_present': instr_file.exists(),
        }

    workspace_inspection: dict[str, Any] = {'inspected': False}
    if workspace_root is not None:
        ws_root = Path(workspace_root)
        mcp_rel = HARNESS_PROJECT_PATHS[harness]['mcp']
        mcp_file = ws_root / mcp_rel
        mcp_valid = False
        mcp_project_id = None
        if mcp_file.exists() and mcp_file.is_file():
            try:
                doc = json.loads(mcp_file.read_text(encoding='utf-8'))
                entry = (doc.get('mcpServers') or {}).get('maven') if isinstance(doc, dict) else None
                args_list = entry.get('args') if isinstance(entry, dict) else None
                if (
                    isinstance(entry, dict)
                    and isinstance(entry.get('command'), str)
                    and isinstance(args_list, list)
                    and len(args_list) == 5
                    and args_list[0] == '--root'
                    and args_list[2] == 'mcp'
                    and args_list[3] == '--project'
                ):
                    mcp_project_id = _canonical_uuid(args_list[4])
                    mcp_valid = True
            except (OSError, ValueError, json.JSONDecodeError):
                mcp_valid = False
        workspace_inspection = {
            'inspected': True,
            'workspace_root': str(ws_root),
            'mcp_path': str(mcp_file),
            'mcp_present': mcp_file.exists(),
            'mcp_valid': mcp_valid,
            'mcp_project_id': mcp_project_id,
        }

    return {
        'harness': harness,
        'adapter_contract': adapter_contract,
        'adapter_contract_tested': True,
        'native_build_verified': False,
        'verification_state': 'unverified_native_build',
        'limitations': limitations,
        'profile': profile_inspection,
        'workspace': workspace_inspection,
    }


def managed_rules_block(body: str) -> str:
    """Wrap managed instruction text with a SHA-256 sealed boundary."""
    normalized = body.strip()
    digest = sha256_text(normalized)
    return f'{RULES_BEGIN_MARKER} sha256={digest} -->\n{normalized}\n{RULES_END_MARKER}'


def check_rules_drift(path: str | Path, expected_body: str) -> dict[str, Any]:
    """Detect missing, outdated, or locally modified managed instruction blocks.

    Never mutates the file. Unrelated content outside the managed block is preserved.
    """
    target = Path(path)
    normalized_expected = expected_body.strip()
    expected_digest = sha256_text(normalized_expected)

    if not target.exists():
        return {
            'path': str(target),
            'status': 'missing_managed_file',
            'expected_sha256': expected_digest,
            'actual_sha256': None,
            'sealed_sha256': None,
            'locally_modified': False,
            'has_unrelated_content': False,
        }

    raw = target.read_text(encoding='utf-8')
    match = _RULES_BLOCK_RE.search(raw)
    if not match:
        return {
            'path': str(target),
            'status': 'missing_managed_block',
            'expected_sha256': expected_digest,
            'actual_sha256': None,
            'sealed_sha256': None,
            'locally_modified': False,
            'has_unrelated_content': bool(raw.strip()),
        }

    sealed_sha = match.group(1)
    actual_body = match.group(2).strip()
    actual_sha = sha256_text(actual_body)
    outside = (raw[:match.start()] + raw[match.end():]).strip()

    if sealed_sha and actual_sha != sealed_sha:
        status = 'modified_managed_block'
        locally_modified = True
    elif actual_sha == expected_digest:
        status = 'current'
        locally_modified = False
    else:
        status = 'outdated_managed_block'
        locally_modified = False

    return {
        'path': str(target),
        'status': status,
        'expected_sha256': expected_digest,
        'actual_sha256': actual_sha,
        'sealed_sha256': sealed_sha,
        'locally_modified': locally_modified,
        'has_unrelated_content': bool(outside),
    }


def repair_rules_file(
    path: str | Path,
    expected_body: str,
    *,
    allow_overwrite_local: bool = False,
) -> dict[str, Any]:
    """Safely install or update only the managed instruction block.

    Preserves unrelated owner or third-party text outside the managed markers.
    Refuses to overwrite unexpected local modifications inside the managed block
    unless allow_overwrite_local=True.
    """
    target = Path(path)
    drift = check_rules_drift(target, expected_body)
    if drift['status'] == 'current':
        return {'repaired': False, 'action': 'none', 'drift': drift}
    if drift['locally_modified'] and not allow_overwrite_local:
        raise ValueError(
            f'Refusing to overwrite locally modified managed rules block in {target}; '
            'review local edits or pass allow_overwrite_local=True.'
        )

    block = managed_rules_block(expected_body)
    target.parent.mkdir(parents=True, exist_ok=True)
    if not target.exists():
        target.write_text(block + '\n', encoding='utf-8')
        action = 'created'
    else:
        raw = target.read_text(encoding='utf-8')
        match = _RULES_BLOCK_RE.search(raw)
        if match:
            updated = raw[:match.start()] + block + raw[match.end():]
            action = 'updated_block'
        else:
            sep = '\n\n' if raw.strip() else ''
            updated = raw.rstrip() + sep + block + '\n'
            action = 'appended_block'
        target.write_text(updated, encoding='utf-8')

    after = check_rules_drift(target, expected_body)
    return {'repaired': True, 'action': action, 'before': drift, 'after': after}
