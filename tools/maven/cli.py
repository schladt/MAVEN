"""Run an isolated MAVEN profile or send a single typed request to it."""
from __future__ import annotations

import argparse
from contextlib import closing
import getpass
import json
import os
from pathlib import Path
import signal
import sqlite3
import sys
import warnings

from .runtime import Runtime, adapters
from .service import LIMIT, OutcomeUnknown, private_fields, request, serve
from .store import Store


def emit(value):
    print(json.dumps(value, ensure_ascii=False, separators=(',', ':'), allow_nan=False), flush=True)


def _body():
    raw = sys.stdin.buffer.read(LIMIT + 1)
    if len(raw) > LIMIT:
        raise ValueError('Use a smaller request.')
    body = json.loads(raw or '{}')
    if not isinstance(body, dict):
        raise ValueError('Supply one JSON object on stdin.')
    return body


def _call(root, op, args, instance):
    fields = private_fields(op, args)
    if not fields:
        return request(root, op, args, instance=instance)
    if args.keys() & {'value', 'value_b64', 'plaintext', 'service_account_token',
                      'recovery_passphrase', 'control_key', 'supplement_key', *fields}:
        raise ValueError('Omit secret material from JSON. Enter it at the hidden prompt.')
    # Keep private input in this process; never serialize it onto the service socket.
    live = request(root, 'system.status', {}, instance=instance)
    runtime = Runtime(root)
    if runtime.device != live['device_id']:
        raise ValueError('Device changed. Check the selected profile.')
    try:
        with warnings.catch_warnings():
            warnings.simplefilter('error', getpass.GetPassWarning)
            for field in fields:
                value = getpass.getpass(f'Private {field} (blank cancels): ')
                if not value:
                    raise EOFError
                args[field] = value
    except (getpass.GetPassWarning, EOFError, KeyboardInterrupt):
        raise ValueError('Private entry cancelled or unavailable. No input saved.') from None
    try:
        return runtime.dispatch(op, args, channel='owner')
    except (ValueError, OSError, sqlite3.Error, RuntimeError, KeyError, TypeError):
        raise ValueError('Private operation failed. Check the profile, input and local receipt before retrying.') from None


def _stage(root, project, destination, executable):
    """Prepare a reviewable new overlay, without changing a running harness or GUI."""
    import shutil
    from .harness_install import _skill_files, render_fleet_extension, skill_bodies
    from .herdr_install import OVERLAY_FILES
    from .hooks import adapters as hooks
    from .portfolio import uid
    from .ui import _templates_dir

    if project is not None:
        uid(project)
    root = root.resolve(strict=True)
    path = destination.expanduser().absolute()
    target = path.parent.resolve(strict=True) / path.name
    if target.resolve().is_relative_to(root):
        raise ValueError('Choose a new staging directory outside the profile.')
    helper = executable.absolute()
    if not helper.is_file() or not os.access(helper, os.X_OK):
        raise ValueError('Select the installed maven executable.')
    kind = 'nexus' if project is None else 'project'
    extension = hooks.render_omp_extension(helper, root, project, target_kind=kind)
    events = hooks.render_agy_hooks([sys.executable, '-B', '-m', 'tools.maven.hooks.agy_hook_runner'],
                                    root_path=root, project_id=project, nexus=project is None)
    if target.exists() or target.is_symlink():
        raise ValueError('Choose a new directory. Existing integrations are never overwritten.')
    target.mkdir(mode=0o700)
    try:
        herdr = target / 'herdr'
        templates = _templates_dir()
        # Fast updates can leave empty directories and generated editor files behind.
        for relative in OVERLAY_FILES:
            output = herdr / relative
            output.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(templates / relative, output)
        layout = herdr / 'layouts' / 'maven-nexus.json'
        tree = json.loads(layout.read_text(encoding='utf-8'))

        workspace = None

        def bind(node):
            nonlocal workspace
            if isinstance(node, list):
                for item in node:
                    bind(item)
            if isinstance(node, dict):
                if node.get('mod') == 'maven-nexus':
                    props = node.setdefault('props', {})
                    props.update(runtimeRoot=str(root), helperBin=str(helper))
                    if project is not None:
                        props['projectId'] = project
                    if props.get('part') == 'workspace':
                        workspace = props
                for child in node.values():
                    bind(child)
        bind(tree)
        if workspace is None:
            raise ValueError('Missing Nexus workspace in the packaged Herdr layout.')
        layout.write_text(json.dumps(tree, indent=2) + '\n', encoding='utf-8')
        bodies = skill_bodies()
        for harness, key, contents in (('omp', 'extension', extension), ('agy', 'hooks', json.dumps(events, indent=2))):
            output = target / 'harness' / hooks.HARNESS_ADAPTER_PATHS[harness][key]
            output.parent.mkdir(parents=True)
            output.write_text(contents, encoding='utf-8')
            if harness == 'omp':
                fleet = target / 'harness' / hooks.HARNESS_ADAPTER_PATHS['omp']['fleet_extension']
                fleet.write_text(render_fleet_extension(helper, root), encoding='utf-8')
            for relative, body in _skill_files(harness, bodies):
                skill = target / 'harness' / relative
                skill.parent.mkdir(parents=True, exist_ok=True)
                skill.write_bytes(body)
    except (OSError, ValueError):
        shutil.rmtree(target)
        raise
    return {'status': 'staged_only', 'directory': str(target), 'layout': str(layout), 'target_kind': kind,
            'project_id': project, 'mcp_argv': [str(helper), '--root', str(root), 'mcp', '--project', project]
            if project else None}


def _recover(root, options):
    """Measure in this process, reading a snapshot. Only the service moves a capture position."""
    from . import capture
    if options.action in ('start', 'stop'):
        if not options.session:
            raise ValueError('Name one conversation with --session.')
        return request(root, 'turn.recover', {
            'project_id': options.project, 'harness': options.harness, 'session': options.session, 'action': options.action,
            'rerun': options.rerun, 'transcript_path': options.transcript and str(options.transcript.expanduser().absolute())})
    if options.transcript and not options.session:
        raise ValueError('Name the conversation that transcript belongs to with --session.')
    with closing(Store(root)) as store:
        targets = [(options.harness, options.session)] if options.session else [
            (s['harness'], s['session_id']) for s in capture.status(store, options.project)]
        results = []
        for harness, session in targets:
            try:
                results.append(capture.audit(store, options.project, harness, session, options.transcript,
                                             sample=5 if options.action == 'verify' else 0))
            except (OSError, ValueError) as exc:
                results.append({'harness': harness, 'session_id': session, 'unavailable':
                                str(exc) if isinstance(exc, ValueError) else 'The transcript could not be read.'})
    complete = bool(results) and all(
        'unavailable' not in r and not r['unread'] and not r['counts'].keys() & {'missing', 'changed'} for r in results)
    return {'project_id': options.project, 'complete': complete, 'sessions': results}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, required=True, help='Private MAVEN data directory outside all workspaces')
    commands = parser.add_subparsers(dest='command', required=True)
    daemon = commands.add_parser('serve', help='Open one service, never enroll peers implicitly')
    daemon.add_argument('--extension', action='append', default=[])
    daemon.add_argument('--ui', action='store_true', help='Enable the local native adapter')
    nexus = commands.add_parser('nexus', help='Select this device’s Nexus from its bound workspace')
    nexus.add_argument('project', metavar='UUID')
    call = commands.add_parser('call', help='Send a JSON argument object on stdin')
    call.add_argument('op')
    call.add_argument('--instance', help='Fail if the service restarted')
    ticket = commands.add_parser('ui-ticket', help='Get a short-lived native attach ticket')
    ticket.add_argument('--scope', choices=('ui.read', 'ui.read_write', 'ui.project'), default='ui.read_write')
    ticket.add_argument('--project', help='Project UUID for ui.project')
    commands.add_parser('status', help='Check local runtime identity and capabilities')
    times = commands.add_parser('timestamps', help='Offline timestamp coverage, upgrade and exact-revision evidence')
    times.add_argument('--apply', action='store_true', help='Snapshot first and apply; default is read-only')
    source = times.add_mutually_exclusive_group()
    source.add_argument('--observations', action='store_true', help='Read metadata-only save observations as JSONL on stdin')
    source.add_argument('--restore', metavar='SNAPSHOT', help='Restore this profile’s local SQLite snapshot with --apply')
    herdr = commands.add_parser('herdr', help='Manage the native Nexus overlay')
    herdr.add_argument('action', choices=('status', 'install', 'upgrade', 'restore', 'uninstall'))
    herdr.add_argument('--home', type=Path, help='Herdr app configuration directory')
    herdr.add_argument('--project', help='Restrict Nexus to a project UUID. Upgrade keeps an existing pin.')
    herdr.add_argument('--backup-id', help='Specific overlay backup to restore')
    herdr.add_argument('--dry-run', action='store_true')
    herdr.add_argument('--verify', action='store_true', help='Verify installed assets with Herdr')
    stage = commands.add_parser('stage', help='Render isolated Herdr and harness files for review. Never install.')
    binding = stage.add_mutually_exclusive_group(required=True)
    binding.add_argument('--project', help='Pin both harnesses and Nexus to a project UUID')
    binding.add_argument('--nexus', action='store_true', help='Prepare a dedicated global Nexus profile, not a project MCP')
    stage.add_argument('--destination', type=Path, required=True)
    stage.add_argument('--helper', type=Path, default=Path(sys.executable).with_name('maven'))
    recover = commands.add_parser('recover', help='Find and capture conversation history an earlier version missed')
    recover.add_argument('action', choices=('inventory', 'start', 'stop', 'verify'),
                         help='inventory and verify only read; start and stop move one capture position')
    recover.add_argument('--project', required=True, metavar='UUID')
    recover.add_argument('--harness', choices=('omp', 'agy'), default='omp')
    recover.add_argument('--session', help='One native conversation ID')
    recover.add_argument('--transcript', type=Path, help='Its transcript, if MAVEN has not followed it yet')
    recover.add_argument('--rerun', action='store_true', help='Start from the beginning, not from the recorded gap')
    mcp = commands.add_parser('mcp', help='Serve project-scoped tools over stdio')
    mcp.add_argument('--project', required=True)
    options = parser.parse_args(argv)
    try:
        root = options.root.expanduser().absolute()
        if options.command == 'serve':
            os.umask(0o077)
            runtime = Runtime(root, adapters(options.extension))
            for sig in (signal.SIGTERM, signal.SIGINT):
                signal.signal(sig, lambda *_: runtime.stop.set())
            serve(runtime, ui=options.ui, ready=emit)
        elif options.command == 'timestamps':
            from .timestamps import maintain
            emit(maintain(root, apply=options.apply, restore=options.restore,
                          observations=sys.stdin.buffer if options.observations else ()))
        elif options.command == 'recover':
            emit(_recover(root, options))
        elif options.command == 'nexus':
            from .nexus_scope import configure
            with closing(Store(root)) as store:
                emit(configure(store, options.project))
        elif options.command == 'herdr':
            from . import herdr_install as overlay
            action = options.action
            installing = action in ('install', 'upgrade')
            if (options.project or options.verify) and not installing:
                raise ValueError('Use --project and --verify only for install or upgrade.')
            if options.backup_id and action != 'restore':
                raise ValueError('Use --backup-id only with restore.')
            if installing:
                run = overlay.install_overlay if action == 'install' else overlay.upgrade_overlay
                result = run(root, Path(sys.executable).with_name('maven'), options.home,
                             project=options.project, dry_run=options.dry_run, verify=options.verify)
            elif action == 'restore':
                result = overlay.restore_overlay(options.home, backup_id=options.backup_id, dry_run=options.dry_run)
            elif action == 'uninstall':
                result = overlay.uninstall_overlay(options.home, dry_run=options.dry_run)
            else:
                result = overlay.status(options.home)
            emit(result)
        elif options.command == 'stage':
            emit(_stage(root, options.project, options.destination, options.helper))
        elif options.command == 'call':
            emit(_call(root, options.op, _body(), options.instance))
        elif options.command == 'mcp':
            if os.environ.get('MAVEN_ROLE') == 'worker':
                return 0
            from .agent import server
            server(root, options.project).run(transport='stdio')
        elif options.command == 'ui-ticket':
            emit(request(root, 'ui.ticket', {'scope': options.scope, 'project_id': options.project}))
        else:
            emit(request(root, 'system.status', {}))
    except OutcomeUnknown as exc:
        emit({'status': 'outcome_unknown', 'next_action': str(exc)})
        return 2
    except (OSError, sqlite3.Error, ImportError, ValueError) as exc:
        message = str(exc) if isinstance(exc, ValueError) else (
            'Check the local service, dependencies, permissions and profile path. Inspect the original receipt before retrying.')
        emit({'status': 'unavailable', 'next_action': message})
        return 2
    return 0


if __name__ == '__main__':
    sys.exit(main())
