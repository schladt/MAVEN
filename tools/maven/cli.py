"""Run an isolated MAVEN profile or send a single typed request to it."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import signal
import sqlite3
import sys

from .portfolio import digest
from .runtime import Runtime, adapters
from .service import LIMIT, console_fields, request, serve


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


def _presence(request_hash):
    """Use a fresh OS-authenticated challenge; a typed reply is never OS presence."""
    import threading
    if sys.platform != 'darwin':
        return False
    try:
        from LocalAuthentication import LAContext, LAPolicyDeviceOwnerAuthentication
    except ImportError:
        return False
    settled = threading.Event()
    accepted = False

    def completed(success, error):
        nonlocal accepted
        accepted = bool(success) and error is None
        settled.set()

    context = LAContext.alloc().init()
    try:
        context.evaluatePolicy_localizedReason_reply_(
            LAPolicyDeviceOwnerAuthentication, 'Approve MAVEN operation ' + request_hash, completed)
        return settled.wait(60) and accepted
    finally:
        context.invalidate()


def _reviewer():
    # This is the independent service operator console, never stdin of an agent or a mod.
    import getpass
    import threading
    import select
    import termios
    import secrets
    import time
    if not sys.stdin.isatty() or not sys.stderr.isatty() or os.tcgetpgrp(0) != os.getpgrp():
        raise ValueError('Open the review console in a dedicated foreground terminal.')
    lock = threading.Lock()

    def review(op, args, preview):
        if not lock.acquire(blocking=False):
            return False
        try:
            if not isinstance(op, str) or not isinstance(args, dict) or os.tcgetpgrp(0) != os.getpgrp():
                return False
            details = {'op': op, 'args': args, 'current_preview': preview}
            body = json.dumps(details, ensure_ascii=True, sort_keys=True, indent=2)
            if len(body) > 256 * 1024:
                raise ValueError('This review is too large to display in full. Select a smaller group.')
            challenge = secrets.token_hex(4)
            termios.tcflush(0, termios.TCIFLUSH)
            end = time.monotonic() + 60
            request_hash = digest(details)
            print(f'\nLocal request (untrusted data)\n{body}\nSHA256 {request_hash}\n'
                  f'For this exact request only, type {challenge} in 60s or Enter to decline.',
                  file=sys.stderr, flush=True)
            if (not select.select([sys.stdin], [], [], 60)[0] or sys.stdin.readline().strip() != challenge
                    or time.monotonic() >= end or os.tcgetpgrp(0) != os.getpgrp()):
                return False
            if op == 'effect.approve' and (preview.get('requires_owner_presence')
                                           or preview.get('grant', {}).get('requires_owner_presence')):
                if not _presence(request_hash):
                    return False
                return 'owner_os_presence'
            for field in console_fields(op, args):
                value = getpass.getpass(f'Private {field} for {op} (blank cancels): ')
                if not value or os.tcgetpgrp(0) != os.getpgrp():
                    return False
                args[field] = value
            return True
        finally:
            lock.release()
    return review


def _stage(root, project, destination, executable):
    """Prepare a reviewable new overlay, without changing a running harness or GUI."""
    import shutil
    from tools.harness import skill_bodies
    from .harness_install import _skill_files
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
        shutil.copytree(_templates_dir(), herdr)
        layout = herdr / 'layouts' / 'maven-nexus.json'
        tree = json.loads(layout.read_text(encoding='utf-8'))

        def bind(node):
            if isinstance(node, list):
                for item in node:
                    bind(item)
            if isinstance(node, dict):
                if node.get('mod') in ('maven-nexus', 'maven-companion'):
                    node.setdefault('props', {}).update(runtimeRoot=str(root), helperBin=str(helper))
                    if project is not None and node['mod'] == 'maven-companion':
                        node['props']['projectId'] = project
                for child in node.values():
                    bind(child)
        bind(tree)
        layout.write_text(json.dumps(tree, indent=2) + '\n', encoding='utf-8')
        bodies = skill_bodies()
        for harness, key, contents in (('omp', 'extension', extension), ('agy', 'hooks', json.dumps(events, indent=2))):
            output = target / 'harness' / hooks.HARNESS_ADAPTER_PATHS[harness][key]
            output.parent.mkdir(parents=True)
            output.write_text(contents, encoding='utf-8')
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


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, required=True, help='Private profile outside all workspaces')
    commands = parser.add_subparsers(dest='command', required=True)
    daemon = commands.add_parser('serve', help='Open one service, never enroll peers implicitly')
    daemon.add_argument('--extension', action='append', default=[])
    daemon.add_argument('--ui', action='store_true', help='Enable the local native adapter')
    daemon.add_argument('--review-console', action='store_true', help='Review protected requests in this dedicated operator terminal')
    call = commands.add_parser('call', help='Send a JSON argument object on stdin')
    call.add_argument('op')
    call.add_argument('--instance', help='Fail if the service restarted')
    call.add_argument('--request-review', action='store_true', help='Request separate review, not an approval flag')
    ticket = commands.add_parser('ui-ticket', help='Get a short-lived native attach ticket')
    ticket.add_argument('--scope', choices=('ui.read', 'ui.read_write', 'ui.companion'), default='ui.read_write')
    ticket.add_argument('--project')
    commands.add_parser('status', help='Check local runtime identity and capabilities')
    herdr = commands.add_parser('herdr', help='Manage the native Nexus and project companion overlay')
    herdr.add_argument('action', choices=('status', 'install', 'upgrade', 'restore', 'uninstall'))
    herdr.add_argument('--home', type=Path, help='Herdr app configuration directory')
    herdr.add_argument('--project', help='Pin the companion to a project during installation')
    herdr.add_argument('--backup-id', help='Specific overlay backup to restore')
    herdr.add_argument('--dry-run', action='store_true')
    herdr.add_argument('--verify', action='store_true', help='Verify installed assets with Herdr')
    stage = commands.add_parser('stage', help='Render isolated Herdr and harness files for review. Never install.')
    binding = stage.add_mutually_exclusive_group(required=True)
    binding.add_argument('--project', help='Pin both harnesses and companion to a project UUID')
    binding.add_argument('--nexus', action='store_true', help='Prepare global discussion hooks, not a project MCP')
    stage.add_argument('--destination', type=Path, required=True)
    stage.add_argument('--helper', type=Path, default=Path(sys.executable).with_name('maven'))
    mcp = commands.add_parser('mcp', help='Serve project-scoped tools over stdio')
    mcp.add_argument('--project', required=True)
    options = parser.parse_args(argv)
    try:
        root = options.root.expanduser().absolute()
        if options.command == 'serve':
            os.umask(0o077)
            review = _reviewer() if options.review_console else None
            runtime = Runtime(root, adapters(options.extension))
            for sig in (signal.SIGTERM, signal.SIGINT):
                signal.signal(sig, lambda *_: runtime.stop.set())
            serve(runtime, approve=review, ui=options.ui, ready=emit)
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
            emit(request(root, options.op, _body(), instance=options.instance,
                         timeout=720 if options.request_review else 35, review=options.request_review))
        elif options.command == 'mcp':
            from .agent import server
            server(root, options.project).run(transport='stdio')
        elif options.command == 'ui-ticket':
            emit(request(root, 'ui.ticket', {'scope': options.scope, 'project_id': options.project}))
        else:
            emit(request(root, 'system.status', {}))
    except (OSError, sqlite3.Error, ImportError, ValueError) as exc:
        message = str(exc) if isinstance(exc, ValueError) else (
            'Check the local service, dependencies, permissions and profile path. Inspect the original receipt before retrying.')
        emit({'status': 'unavailable', 'next_action': message})
        return 2
    return 0


if __name__ == '__main__':
    sys.exit(main())
