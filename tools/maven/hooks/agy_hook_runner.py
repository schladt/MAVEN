"""Native AGY hooks.json stdin/stdout runner for MAVEN continuity and Discuss with….

Uses `tools.maven.service.request(root, op, args)` exclusively (never constructs
`Store` directly). Requires explicit canonical `MAVEN_PROJECT_ID` UUID (or explicit
`--nexus` for a dedicated global Nexus profile) and runtime root; never infers project
identity from `cwd` or `workspacePaths` basenames or chooses a default.

Security & proof invariants:
- Hook state names only which context was restored and which command was handled — never bodies.
- Validates `transcriptPath` via `adapters.validate_transcript_path(..., 'agy')` to
  deny untrusted symlinks and arbitrary non-transcript paths.
- Loads a discussion only for the turn its own notice started, as a non-authoritative
  `systemMessage`. The service, not this hook, reads the transcript for turns and receipts.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
from typing import Any, Callable
from uuid import UUID


PERMITTED_HOOK_OPS = frozenset({
    'system.status',
    'workspace.list',
    'turn.capture',
    'memory.restore',
    'memory.recall',
    'memory.status',
    'discussion.read',
    'reconcile.begin',
})


def _canonical_uuid(value: str | None) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    raw = value.strip()
    try:
        return raw if str(UUID(raw)) == raw else None
    except ValueError:
        return None


def _resolve_binding(
    cli_root: str | None,
    cli_project_id: str | None,
    *,
    cli_nexus: bool = False,
    cli_workspace_scoped: bool = False,
) -> tuple[Path, str, str | None] | None:
    """Resolve explicit runtime root and target mode; never infer from basenames or pick a default."""
    env_root = os.environ.get('MAVEN_ROOT', '').strip()
    arg_root = (cli_root or '').strip()
    if arg_root and env_root and Path(arg_root).expanduser().resolve() != Path(env_root).expanduser().resolve():
        return None
    raw_root = arg_root or env_root
    if not raw_root:
        return None
    root = Path(raw_root).expanduser().absolute()
    if not root.is_absolute() or '..' in root.parts:
        return None

    env_pid = os.environ.get('MAVEN_PROJECT_ID', '').strip()
    arg_pid = (cli_project_id or '').strip()
    if cli_nexus and cli_workspace_scoped:
        return None
    if cli_nexus:
        if arg_pid or env_pid:
            return None
        return root, 'nexus', None
    if cli_workspace_scoped:
        if arg_pid:
            return None
        return root, 'workspace', None

    if arg_pid and env_pid and arg_pid != env_pid:
        return None
    pid = _canonical_uuid(arg_pid or env_pid)
    if not pid:
        return None
    return root, 'project', pid


def _state_path(payload: dict[str, Any], runtime_root: Path) -> Path:
    artifact_dir = payload.get('artifactDirectoryPath')
    if isinstance(artifact_dir, str) and artifact_dir.strip():
        base = Path(artifact_dir) / 'scratch'
    else:
        base = runtime_root / 'hook_state'
    base.mkdir(parents=True, exist_ok=True)
    return base / '.maven_agy_hook_state.json'


def _load_state(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _save_state(path: Path, data: dict[str, Any]) -> None:
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(data, sort_keys=True), encoding='utf-8')
    tmp.replace(path)


def _model_window(payload: dict[str, Any]) -> int:
    raw = os.environ.get('MAVEN_MODEL_WINDOW')
    if raw and raw.isdigit() and int(raw) >= 1000:
        return int(raw)
    model_name = str(payload.get('modelName') or '').lower()
    if '1m' in model_name:
        return 1_000_000
    if '128k' in model_name:
        return 128_000
    return 200_000


def _inject_step(text: str, delivery_id: str, summary_note: str = '') -> dict[str, Any]:
    metadata: dict[str, Any] = {'maven_delivery_id': delivery_id}
    if summary_note:
        metadata['user_markdown'] = summary_note
    return {
        'systemMessage': {
            'systemMessage': text,
            'metadata': metadata,
        }
    }


def _call_service(requester: Callable[[str, dict[str, Any]], dict[str, Any]], op: str, args: dict[str, Any]) -> dict[str, Any]:
    if op not in PERMITTED_HOOK_OPS:
        raise ValueError(f'Hook runner does not permit operation: {op}')
    return requester(op, args)


def _validated_agy_transcript(transcript_path: Any) -> str | None:
    if not isinstance(transcript_path, str) or not transcript_path.strip():
        return None
    from tools.maven.hooks import adapters

    try:
        return str(adapters.validate_transcript_path(transcript_path, 'agy'))
    except ValueError:
        return None


_CONTINUITY_EVENTS = ('SessionStart', 'PreInvocation', 'PostInvocation', 'Stop')


def process_hook_event(
    requester: Callable[[str, dict[str, Any]], dict[str, Any]],
    payload: dict[str, Any],
    *,
    project_id: str | None,
    runtime_root: Path,
    target_kind: str = 'project',
) -> dict[str, Any]:
    """Handle one AGY hook payload strictly through the local MAVEN service."""
    event = str(payload.get('hookEventName') or '')
    if os.environ.get('MAVEN_ROLE') == 'worker':
        return {'decision': 'allow'} if event == 'Stop' else {}
    if event == 'PostToolUse':
        call = payload.get('toolCall')
        if isinstance(call, dict) and call.get('name') in ('read_file', 'view_file'):
            args = call.get('args')
            path = (args.get('Path') or args.get('AbsolutePath')) if isinstance(args, dict) else None
            if isinstance(path, str) and path.endswith('/SKILL.md'):
                from tools.maven.version_observations import observe_agy
                observe_agy(runtime_root, payload, project_id)
        return {}
    if event not in _CONTINUITY_EVENTS:
        return {}
    if target_kind == 'project':
        pid = _canonical_uuid(project_id)
        if not pid:
            raise ValueError('Explicit canonical UUID project_id is required.')
    elif target_kind == 'workspace':
        from tools.maven.hooks import adapters

        if project_id is not None:
            raise ValueError('Workspace-scoped mode must not pin a global project_id.')
        status = _call_service(requester, 'system.status', {})
        device_id = str(status.get('device_id') or '')
        ws_resp = _call_service(requester, 'workspace.list', {})
        workspaces = list(ws_resp.get('items') or []) if isinstance(ws_resp, dict) else []
        pid = adapters.resolve_workspace_project(
            payload.get('cwd'),
            workspaces,
            device_id,
            workspace_paths=payload.get('workspacePaths') if isinstance(payload.get('workspacePaths'), list) else None,
            env_project_id=os.environ.get('MAVEN_PROJECT_ID'),
        )
        if not pid:
            return {'decision': 'allow'} if event == 'Stop' else {}
        target_kind = 'project'
    elif target_kind == 'nexus':
        if project_id is not None:
            raise ValueError('Global Nexus mode must not specify project_id.')
        pid = None
    else:
        raise ValueError("target_kind must be 'project', 'workspace', or 'nexus'")

    conversation_id = str(payload.get('conversationId') or '').strip()
    if not conversation_id:
        return {'decision': 'allow'} if event == 'Stop' else {}

    if event in ('SessionStart', 'PreInvocation'):
        # Observation cannot authorize a launch. An unavailable leader must not interrupt continuity.
        if event == 'SessionStart' or not payload.get('invocationNum'):
            from tools.maven.version_observations import observe_agy
            observe_agy(runtime_root, payload, pid, reset=event == 'SessionStart')
        try:
            from tools.fleet_agy_leader import observe
            observe(runtime_root, payload)
        except (ImportError, OSError, ValueError):
            pass

    safe_transcript = _validated_agy_transcript(payload.get('transcriptPath'))
    model_window = _model_window(payload)
    state_file = _state_path(payload, Path(runtime_root))
    state = _load_state(state_file)
    conv_state = state.setdefault(conversation_id, {})

    def _load_discussion(last_input: str, inject_steps: list[dict[str, Any]]) -> None:
        from tools.maven.discussion import NOTICE

        notice = NOTICE.match(last_input)
        if not notice:
            return
        try:
            text = _call_service(requester, 'discussion.read', {
                'id': notice[1], 'harness': 'agy', 'session_id': conversation_id,
                'terminal': os.environ.get('HC_TERMINAL_ID'),
            }).get('text')
        except ValueError:
            return  # The notice itself tells the agent to say that nothing arrived.
        if text:
            inject_steps.append(_inject_step(text, notice[1], 'MAVEN loaded the records chosen for discussion.'))

    def _wake() -> str:
        """Tell the service this transcript grew. Returns the compaction its context starts from."""
        if not safe_transcript or pid is None:
            return ''  # A global Nexus profile has no project memory.
        try:
            return _call_service(requester, 'turn.capture', {
                'project_id': pid, 'harness': 'agy', 'harness_session_id': conversation_id, 'transcript_path': safe_transcript,
            }).get('context') or ''
        except ValueError:
            return ''  # A refused transcript must not cost the user their restore or command.

    def _restore(context: str) -> list[dict[str, Any]]:
        """Restore once per context: at the start and after a compaction."""
        if pid is None or conv_state.get('restored') == context:
            return []
        prepared = _call_service(requester, 'memory.restore', {
            'project_id': pid,
            'harness': 'agy',
            'harness_session_id': conversation_id,
            'context_id': context,
            'model_window': model_window,
            'current_tokens': payload.get('currentTokens'),
            'current_utilization_pct': payload.get('currentUtilizationPct'),
        })
        conv_state['restored'] = context
        text = prepared.get('rendered_context')
        return [_inject_step(text, prepared['delivery_id'], 'MAVEN restored saved project context.')] if text else []

    if event == 'SessionStart':
        # A resumed conversation has a transcript already. A new one has nothing to read yet.
        context = _wake() if safe_transcript and Path(safe_transcript).exists() else ''
        inject_steps = _restore(context)
        _save_state(state_file, state)
        return {'injectSteps': inject_steps} if inject_steps else {}

    if event == 'PreInvocation':
        invocation_num = payload.get('invocationNum', 0)
        if invocation_num != 0:
            return {}
        last_input = str(payload.get('lastUserInput') or '').strip()
        context = _wake()
        if conv_state.get('restored', context) != context:
            observe_agy(runtime_root, payload, pid, reset=True)
        inject_steps = _restore(context)
        _load_discussion(last_input, inject_steps)

        from tools.maven.transcripts import typed
        typed_now = typed(safe_transcript) if last_input.startswith('/') and safe_transcript else None
        if last_input.split(maxsplit=1)[:1] == ['/maven-reconcile'] and typed_now is not False:
            step_key = f'{payload.get("initialNumSteps", 0)}:{last_input}'
            if conv_state.get('last_reconcile_key') != step_key:
                conv_state['last_reconcile_key'] = step_key
                try:
                    if typed_now is None:
                        raise ValueError('This conversation’s transcript could not be read, so nobody can confirm who typed it.')
                    begun = _call_service(requester, 'reconcile.begin', {
                        'request': step_key, 'harness': 'agy', 'session_id': conversation_id,
                        'terminal': os.environ.get('HC_TERMINAL_ID'), 'command': last_input,
                    })
                    text = begun['text']
                except ValueError as exc:
                    text = f'MAVEN could not start this project reconciliation: {exc} Tell the user. Change nothing.'
                inject_steps.append(_inject_step(text, step_key, 'MAVEN project reconciliation'))

        # Explicit /recall handling on turn boundary (debounced per step index).
        if last_input and last_input.split(maxsplit=1)[0].lower() == '/maven-recall':
            last_input = '/recall' + last_input[len('/maven-recall'):]
        if pid is not None and typed_now is not False and last_input and last_input.split(maxsplit=1)[0].lower() == '/recall':
            step_key = f'recall:{payload.get("initialNumSteps", 0)}:{last_input}'
            if conv_state.get('last_recall_key') != step_key:
                conv_state['last_recall_key'] = step_key
                recalled = _call_service(requester, 'memory.recall', {
                    'project_id': pid,
                    'harness': 'agy',
                    'harness_session_id': conversation_id,
                    'model_window': model_window,
                    'command': last_input,
                    'context_id': context,
                    'current_tokens': payload.get('currentTokens'),
                    'current_utilization_pct': payload.get('currentUtilizationPct'),
                })
                if recalled.get('rendered_context'):
                    inject_steps.append(
                        _inject_step(
                            recalled['rendered_context'],
                            recalled['delivery_id'],
                            f'MAVEN `/recall` prepared ({recalled.get("consumption", {}).get("total_tokens", 0)} est. tokens; historical reference only).',
                        )
                    )

        _save_state(state_file, state)
        if inject_steps:
            return {'injectSteps': inject_steps, 'terminationBehavior': ''}
        return {}

    _wake()
    return {'decision': 'allow'} if event == 'Stop' else {}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument('--root', default=None)
    parser.add_argument('--project-id', default=None)
    parser.add_argument('--nexus', action='store_true', default=False)
    parser.add_argument('--workspace-scoped', action='store_true', default=False)
    options, _unknown = parser.parse_known_args(argv)

    raw = sys.stdin.read()
    try:
        payload = json.loads(raw) if raw.strip() else {}
        if not isinstance(payload, dict):
            payload = {}
    except json.JSONDecodeError:
        sys.stdout.write('{}\n')
        return 0

    default_out = {'decision': 'allow'} if payload.get('hookEventName') == 'Stop' else {}
    if payload.get('hookEventName') not in (*_CONTINUITY_EVENTS, 'PostToolUse'):
        sys.stdout.write('{}\n')
        return 0
    binding = _resolve_binding(
        options.root,
        options.project_id,
        cli_nexus=bool(options.nexus),
        cli_workspace_scoped=bool(options.workspace_scoped),
    )
    if binding is None:
        sys.stdout.write(json.dumps(default_out) + '\n')
        return 0
    root, target_kind, project_id = binding

    try:
        def request(op, args):
            from tools.maven.service import request as service_request
            return service_request(root, op, args)

        result = process_hook_event(
            request,
            payload,
            project_id=project_id,
            runtime_root=root,
            target_kind=target_kind,
        )
    except Exception:
        result = default_out

    sys.stdout.write(json.dumps(result) + '\n')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
