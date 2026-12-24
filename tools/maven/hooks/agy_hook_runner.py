"""Native AGY hooks.json stdin/stdout runner for MAVEN continuity & G7 discussion.

Uses `tools.maven.service.request(root, op, args)` exclusively (never constructs
`Store` directly). Requires explicit canonical `MAVEN_PROJECT_ID` UUID (or explicit
`--nexus` for a verified global Nexus binding) and runtime root; never infers project
identity from `cwd` or `workspacePaths` basenames or chooses a default.

Security & proof invariants:
- Persists only proof markers (`delivery_id`, `handoff_id`, `projection_epoch`,
  `policy_digest`, `loaded_ids`, `row_numbers`) in hook state — never caches rendered bodies.
- Validates `transcriptPath` via `adapters.validate_transcript_path(..., 'agy')` to
  deny untrusted symlinks and arbitrary non-transcript paths.
- Denies tools on restricted turns. Only the initial Stop may request a plan failure notice.
- Marks memory `loaded` and issues `discussion.received` receipt ONLY once native
  transcript evidence proves the injected delivery marker appeared in the trajectory
  at the same projection epoch/policy; never issues a receipt on preparation.
- Emits `/recall` and UI discussion handoffs only as non-authoritative `systemMessage`s.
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
    'turn.compact',
    'memory.restore',
    'memory.recall',
    'memory.confirm_delivery',
    'memory.status',
    'discussion.pending',
    'discussion.received',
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


def _inject_step(
    text: str,
    delivery_id: str,
    summary_note: str = '',
    *,
    handoff_id: str | None = None,
) -> dict[str, Any]:
    metadata: dict[str, Any] = {'maven_delivery_id': delivery_id}
    if handoff_id:
        metadata['maven_handoff_id'] = handoff_id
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


def _save_plan(payload: dict[str, Any]) -> None:
    """Publish only the visible final answer to this request, once per native user step."""
    from tools.maven.hooks import adapters

    base = Path(payload.get('cwd') or payload.get('artifactDirectoryPath') or '')
    if not base.is_absolute() or '..' in base.parts:
        raise ValueError('No project or artifact directory')
    source = payload.get('transcriptPath')
    raw = adapters._read_validated_transcript(source, 'agy')
    read_text = adapters._agy_text_reader(source)
    answer = None
    end = len(raw)
    while end:
        start = raw.rfind(b'\n', 0, end - 1) + 1
        line = raw[start:end]
        end = start
        if not line.strip():
            continue
        row = json.loads(line)
        if not isinstance(row, dict):
            break
        kind = adapters._agy_kind(row)
        if kind in adapters._AGY_ANSWERS and answer is None:
            # Never substitute an earlier draft for an incomplete final response.
            visible = read_text(row)
            if not visible or not visible[0].strip():
                break
            answer = visible[0]
        if kind not in adapters._AGY_USERS:
            continue
        visible = read_text(row)
        if not answer or not visible or visible[0].strip() != payload['lastUserInput'].strip():
            break
        request = visible[0]
        step = adapters._agy_step_id(row) or start
        key = adapters.sha256_text(json.dumps([payload['conversationId'], step, request]))[:12]
        path = base / f'plan-{key}.md'
        with open(path, 'x', encoding='utf-8', opener=lambda name, flags: os.open(name, flags, 0o600)) as out:
            out.write(answer.strip() + '\n')
        return
    raise ValueError('No completed answer for this request')


def _restricted_event(payload: dict[str, Any], mode: str) -> dict[str, Any]:
    event = payload.get('hookEventName')
    if event == 'PreToolUse':
        return {'decision': 'deny', 'reason': f'/{mode}: answer in chat without tools.'}
    if event == 'PreInvocation' and not payload.get('invocationNum'):
        text = f'/{mode} for this request only. Conversation only. No tools, actions, delegation or memory operations.'
        if mode == 'plan-only':
            text += (' Reply with the Markdown plan itself. On completion the hook saves that reply as a new '
                     'plan-<turn-id>.md in the current directory (or conversation artifacts if no workspace). '
                     'Do not write a file yourself or claim it was saved.')
        return {'injectSteps': [{'systemMessage': {'systemMessage': text}}]}
    if event == 'Stop':
        # A continuation's visible answer may be the failure notice, not a plan.
        execution = payload.get('executionNum')
        if (mode == 'plan-only' and payload.get('terminationReason') == 'NO_TOOL_CALL'
                and type(execution) is int and execution == 0
                and not payload.get('continuationActive') and not payload.get('error')):
            try:
                _save_plan(payload)
            except FileExistsError:
                pass  # Duplicate Stop or overlapping global and project hooks; never overwrite.
            except (OSError, ValueError, TypeError, KeyError):
                return {'decision': 'continue', 'reason': 'Tell the user the plan could not be saved. Do not use tools.'}
        return {'decision': 'allow'}
    return {}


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
    from tools.maven.hooks import adapters

    mode = adapters.prompt_mode(payload.get('lastUserInput'))
    if mode:
        return _restricted_event(payload, mode)
    if event in ('PreToolUse', 'PostToolUse'):
        return {}
    if target_kind == 'project':
        pid = _canonical_uuid(project_id)
        if not pid:
            raise ValueError('Explicit canonical UUID project_id is required.')
    elif target_kind == 'workspace':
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

    safe_transcript = _validated_agy_transcript(payload.get('transcriptPath'))
    model_window = _model_window(payload)
    state_file = _state_path(payload, Path(runtime_root))
    state = _load_state(state_file)
    conv_state = state.setdefault(conversation_id, {})

    def _queue_pending(delivery_id: str | None, projection_epoch: int | None, policy_digest: str | None) -> None:
        if not delivery_id:
            return
        pending = conv_state.setdefault('pending_deliveries', [])
        pending.append({
            'delivery_id': delivery_id,
            'projection_epoch': projection_epoch,
            'policy_digest': policy_digest,
        })

    def _queue_pending_discussion(handoff: dict[str, Any]) -> None:
        did = handoff.get('delivery_id')
        hid = handoff.get('handoff_id')
        if not did or not hid:
            return
        pending = conv_state.setdefault('pending_discussions', [])
        pending.append({
            'delivery_id': did,
            'handoff_id': hid,
            'projection_epoch': handoff.get('projection_epoch'),
            'policy_digest': handoff.get('policy_digest'),
            'loaded_ids': list(handoff.get('loaded_ids') or []),
            'row_numbers': list(handoff.get('row_numbers') or []),
        })

    def _pull_pending_discussions(inject_steps: list[dict[str, Any]]) -> None:
        disc_args: dict[str, Any] = {
            'target_kind': target_kind,
            'harness': 'agy',
            'harness_session_id': conversation_id,
        }
        if pid is not None:
            disc_args['project_id'] = pid
        try:
            disc = _call_service(requester, 'discussion.pending', disc_args)
        except ValueError:
            return
        if not disc.get('bound') or not disc.get('handoffs'):
            return
        for handoff in disc['handoffs']:
            rendered = handoff.get('rendered_context') or ''
            if not rendered:
                continue
            _queue_pending_discussion(handoff)
            inject_steps.append(
                _inject_step(
                    rendered,
                    handoff['delivery_id'],
                    (
                        f'MAVEN UI discussion prepared (`{handoff["handoff_id"]}`, '
                        f'{handoff["loaded_count"]} item(s), rows {handoff["row_numbers"]}; '
                        'unconfirmed until verified in transcript).'
                    ),
                    handoff_id=handoff['handoff_id'],
                )
            )

    def _verify_pending_from_transcript(confirmed_deliveries: list[str]) -> list[str]:
        confirmed_set = set(confirmed_deliveries)
        pending = conv_state.pop('pending_deliveries', [])
        for item in pending:
            did = item['delivery_id']
            verified = did in confirmed_set
            _call_service(requester, 'memory.confirm_delivery', {
                'delivery_id': did,
                'confirmed': verified,
                'confirmation_source': 'agy_transcript_verified' if verified else 'agy_hook',
                'expected_projection_epoch': item.get('projection_epoch'),
                'expected_policy_digest': item.get('policy_digest'),
                'reason': None if verified else 'injected_marker_not_verified_in_transcript',
            })

        confirmed_summaries: list[str] = []
        pending_disc = conv_state.pop('pending_discussions', [])
        for item in pending_disc:
            did = item['delivery_id']
            verified = did in confirmed_set
            rcpt_args: dict[str, Any] = {
                'delivery_id': did,
                'handoff_id': item['handoff_id'],
                'harness': 'agy',
                'harness_session_id': conversation_id,
                'confirmed': verified,
                'confirmation_source': 'agy_transcript_verified' if verified else 'agy_hook',
                'expected_projection_epoch': item.get('projection_epoch'),
                'expected_policy_digest': item.get('policy_digest'),
                'loaded_ids': item.get('loaded_ids', []),
                'row_numbers': item.get('row_numbers', []),
                'reason': None if verified else 'discussion_marker_not_verified_in_transcript',
            }
            if pid is not None:
                rcpt_args['project_id'] = pid
            rcpt = _call_service(requester, 'discussion.received', rcpt_args)
            if rcpt.get('confirmed') and rcpt.get('display_summary'):
                confirmed_summaries.append(str(rcpt['display_summary']))
        return confirmed_summaries

    def _capture_confirmed_deliveries() -> tuple[list[str], list[dict[str, Any]]]:
        if not safe_transcript:
            return [], []
        if pid is not None:
            cap = _call_service(requester, 'turn.capture', {
                'project_id': pid,
                'harness': 'agy',
                'harness_session_id': conversation_id,
                'transcript_path': safe_transcript,
                'model_window': model_window,
            })
            return list(cap.get('confirmed_deliveries') or []), list(cap.get('compaction_recoveries') or [])
        # Global Nexus mode (no project_id): parse validated transcript locally for proof markers only.
        from tools.maven.hooks import adapters

        parsed = adapters.parse_agy_transcript(safe_transcript)
        return list(parsed.get('confirmed_deliveries') or []), []

    if event == 'SessionStart':
        inject_steps: list[dict[str, Any]] = []
        if pid is not None:
            restored = _call_service(requester, 'memory.restore', {
                'project_id': pid,
                'harness': 'agy',
                'harness_session_id': conversation_id,
                'model_window': model_window,
                'current_tokens': payload.get('currentTokens'),
                'current_utilization_pct': payload.get('currentUtilizationPct'),
            })
            conv_state['session_restored'] = True
            rendered = restored.get('rendered_context') or ''
            if not rendered:
                _call_service(requester, 'memory.confirm_delivery', {
                    'delivery_id': restored['delivery_id'],
                    'confirmed': False,
                    'confirmation_source': 'agy_hook',
                    'expected_projection_epoch': restored.get('projection_epoch'),
                    'expected_policy_digest': restored.get('policy_digest'),
                    'reason': 'no_context_emitted_at_session_start',
                })
            else:
                _queue_pending(restored.get('delivery_id'), restored.get('projection_epoch'), restored.get('policy_digest'))
                inject_steps.append(
                    _inject_step(
                        rendered,
                        restored['delivery_id'],
                        f'MAVEN memory prepared (`{restored["delivery_status"]}`, occupancy `{restored["occupancy_status"]}`; unconfirmed until verified).',
                    )
                )
        else:
            conv_state['session_restored'] = True

        _pull_pending_discussions(inject_steps)
        _save_state(state_file, state)
        return {'injectSteps': inject_steps} if inject_steps else {}

    if event == 'PreInvocation':
        invocation_num = payload.get('invocationNum', 0)
        if invocation_num != 0:
            return {}
        inject_steps = []
        last_input = str(payload.get('lastUserInput') or '').strip()

        if safe_transcript:
            confirmed_ids, comp_recoveries = _capture_confirmed_deliveries()
            if conv_state.get('pending_deliveries') or conv_state.get('pending_discussions'):
                summaries = _verify_pending_from_transcript(confirmed_ids)
                for summary in summaries:
                    # Display actual verified source/count/stable row numbers to user (model receives empty text).
                    inject_steps.append({
                        'systemMessage': {
                            'systemMessage': '',
                            'metadata': {'user_markdown': summary},
                        }
                    })
            for comp in comp_recoveries:
                if comp.get('should_reinject') and comp.get('essential_context'):
                    rec_did = comp.get('recovery_delivery_id')
                    _queue_pending(rec_did, comp.get('projection_epoch'), comp.get('policy_digest'))
                    inject_steps.append(
                        _inject_step(
                            comp['essential_context'],
                            rec_did or f'compact-{conversation_id}',
                            'MAVEN post-compaction essential context prepared.',
                        )
                    )

        if pid is not None and not conv_state.get('session_restored'):
            restored = _call_service(requester, 'memory.restore', {
                'project_id': pid,
                'harness': 'agy',
                'harness_session_id': conversation_id,
                'model_window': model_window,
                'current_tokens': payload.get('currentTokens'),
                'current_utilization_pct': payload.get('currentUtilizationPct'),
            })
            conv_state['session_restored'] = True
            if restored.get('rendered_context'):
                _queue_pending(restored.get('delivery_id'), restored.get('projection_epoch'), restored.get('policy_digest'))
                inject_steps.append(_inject_step(restored['rendered_context'], restored['delivery_id']))

        # Pull any newly requested pending UI discussions for this bound session.
        _pull_pending_discussions(inject_steps)

        # Explicit /recall handling on turn boundary (debounced per step index).
        if last_input and last_input.split(maxsplit=1)[0].lower() == '/maven-recall':
            last_input = '/recall' + last_input[len('/maven-recall'):]
        if pid is not None and last_input and last_input.split(maxsplit=1)[0].lower() == '/recall':
            step_key = f'recall:{payload.get("initialNumSteps", 0)}:{last_input}'
            if conv_state.get('last_recall_key') != step_key:
                conv_state['last_recall_key'] = step_key
                recalled = _call_service(requester, 'memory.recall', {
                    'project_id': pid,
                    'harness': 'agy',
                    'harness_session_id': conversation_id,
                    'model_window': model_window,
                    'command': last_input,
                    'current_tokens': payload.get('currentTokens'),
                    'current_utilization_pct': payload.get('currentUtilizationPct'),
                })
                if recalled.get('rendered_context'):
                    _queue_pending(recalled.get('delivery_id'), recalled.get('projection_epoch'), recalled.get('policy_digest'))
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

    if event in ('PostInvocation', 'Stop'):
        if safe_transcript:
            confirmed_ids, _ = _capture_confirmed_deliveries()
            if conv_state.get('pending_deliveries') or conv_state.get('pending_discussions'):
                summaries = _verify_pending_from_transcript(confirmed_ids)
                if summaries:
                    conv_state['last_confirmed_discussion_summaries'] = summaries
                _save_state(state_file, state)
        elif conv_state.get('pending_deliveries') or conv_state.get('pending_discussions'):
            reason = (
                'unsupported_or_untrusted_transcript_path'
                if payload.get('transcriptPath')
                else 'transcript_unavailable_cannot_confirm_delivery'
            )
            for item in conv_state.pop('pending_deliveries', []):
                _call_service(requester, 'memory.confirm_delivery', {
                    'delivery_id': item['delivery_id'],
                    'confirmed': False,
                    'confirmation_source': 'agy_hook',
                    'expected_projection_epoch': item.get('projection_epoch'),
                    'expected_policy_digest': item.get('policy_digest'),
                    'reason': reason,
                })
            for item in conv_state.pop('pending_discussions', []):
                rcpt_args = {
                    'delivery_id': item['delivery_id'],
                    'handoff_id': item['handoff_id'],
                    'harness': 'agy',
                    'harness_session_id': conversation_id,
                    'confirmed': False,
                    'confirmation_source': 'agy_hook',
                    'expected_projection_epoch': item.get('projection_epoch'),
                    'expected_policy_digest': item.get('policy_digest'),
                    'reason': reason,
                }
                if pid is not None:
                    rcpt_args['project_id'] = pid
                _call_service(requester, 'discussion.received', rcpt_args)
            _save_state(state_file, state)
        return {'decision': 'allow'} if event == 'Stop' else {}

    return {}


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
    # Prompt controls are independent of project binding and service availability.
    from tools.maven.hooks import adapters
    mode = adapters.prompt_mode(payload.get('lastUserInput'))
    if mode or payload.get('hookEventName') in ('PreToolUse', 'PostToolUse'):
        result = _restricted_event(payload, mode) if mode else {}
        sys.stdout.write(json.dumps(result) + '\n')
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
        from tools.maven.service import request as service_request

        result = process_hook_event(
            lambda op, args: service_request(root, op, args),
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
