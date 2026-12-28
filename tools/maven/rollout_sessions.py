"""Observe this user's local harnesses before/after rollout. Never send terminal input."""
import argparse
import hashlib
from datetime import datetime
import json
import os
from pathlib import Path
import re
import subprocess
from uuid import UUID

from tools import fleet_agy_leader, fleet_agy_runtime, fleet_identity, team_launch
from .daemon import _default_inspect_process


_HARNESSES = ('omp', 'agy')
_OBSERVATION_ERRORS = (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError)


def _harness(name):
    return 'agy' if name == 'antigravity' else name


def _omp_worker(pid):
    """Inspect the subcommand only. A user's prompt may mention another OMP command."""
    info = _default_inspect_process(pid)
    if not info or info['uid'] != os.getuid():
        return 'unknown'
    argv = info.get('argv')
    if argv is not None:
        command = argv[1] if len(argv) > 1 else ''
        subcommand = argv[2] if len(argv) > 2 else None
    else:
        # Darwin ps flattens argv. Consume the first launcher, not a later /omp in a prompt.
        match = re.match(r'(?:/.*?/)?omp(?:\s+(\S+)(?:\s+(\S+))?|$)', info['cmdline'])
        if not match:
            return 'unknown'
        command, subcommand = match[1] or '', match[2]
    if command == 'browser-relay' and subcommand == 'native-host':
        return 'browser-relay'
    return command if command.startswith('__omp_worker_') else None


def _terminal_pid(pid, root, app, processes, workers):
    """A child shell is not the session. Require an unbroken path back to this terminal."""
    if pid not in processes:
        return None
    if pid not in workers and _harness(processes[pid][2]) == app:
        return pid
    seen, matches = set(), []
    while pid in processes and pid not in seen and pid not in workers:
        seen.add(pid)
        parent, birth, name = processes[pid]
        if _harness(name) == app:
            matches.append(pid)
        if pid == root:
            return matches[0] if len(matches) == 1 else None
        if parent not in processes:
            break
        try:
            fmt = '%a %b %d %H:%M:%S %Y'
            if datetime.strptime(processes[parent][1], fmt) > datetime.strptime(birth, fmt):
                break  # Parent PID was reused.
        except ValueError:
            break
        pid = parent
    return None


def _workspace(row):
    fg = row['foreground']
    directory = fg.get('cwd') or (row.get('cwd') if fg['pid'] == row.get('pid') else None)
    actual = Path(fleet_agy_leader._process_cwd(fg['pid'])).resolve(strict=True)
    if not directory or not Path(directory).is_absolute() or Path(directory).resolve(strict=True) != actual:
        raise ValueError('Foreground workspace not verified')
    info = actual.stat()
    return hashlib.sha256(os.fsencode(f'{info.st_ino}:{actual}')).hexdigest()


def _foreground(row, app):
    fg = row.get('foreground') or {}
    pid = fg.get('pid')
    if fg.get('name') != app or Path(fleet_agy_runtime.executable(pid)).name != app:
        return {}
    tty, uid, group, front = fleet_agy_runtime._fields(pid, 'tty=,uid=,pgid=,tpgid=').split()
    if tty in ('?', '??', '-') or int(uid) != os.getuid() or group != front or int(front) <= 0:
        return {}
    return dict(birth=fleet_agy_leader.process_birth(pid), workspace=_workspace(row))


def _terminals(processes, workers, deadline=None):
    # `hc connect` alone can start a stopped core. Check first, then pin the connection.
    hc = Path.home() / '.local/bin/hc'
    status = subprocess.check_output([str(hc) if hc.is_file() else 'hc', 'server', 'status', '--json'], timeout=1 if deadline else 5,
                                     stderr=subprocess.DEVNULL)
    core = json.loads(status)['core']['id']
    if deadline:
        from .peer_hc import channel
        connection = channel(core, deadline)
    else:
        connection = team_launch._core(core)
    with connection as call:
        for row in call('terminal.list')['terminals']:
            address = row['address']
            if row['state'] != 'live' or not re.fullmatch(r't[0-9a-z]+', address):
                continue  # Remote PIDs belong to a different host's inventory.
            fg, status = row.get('foreground') or {}, row.get('status') or {}
            foreground = fg.get('pid') or row.get('pid')
            app = _harness(fg.get('name'))
            if app not in _HARNESSES:
                app = _harness(status.get('app'))
            if app not in _HARNESSES or (foreground in workers and workers[foreground] != 'unknown'):
                continue
            pid = _terminal_pid(foreground, row.get('pid'), app, processes, workers)
            activity = status.get('state')
            if status.get('kind') in ('question', 'permission'):
                activity = 'blocked'
            if pid is None:
                yield dict(terminal=address, created_ms=row['created_ms'], harness=app, pid=None,
                           foreground_pid=foreground, activity=activity or 'unknown', identity='unverified')
                continue
            if deadline:
                # The dashboard doesn't need resume IDs, per-terminal RPCs or refresh proofs.
                yield dict(terminal=address, harness=app, pid=pid, activity=activity or 'unknown')
                continue
            session = instance = None
            witness = {}
            try:
                proof = (fleet_identity.observe(pid) if app == 'omp'
                         else fleet_agy_leader.proof(call, address))
                if proof and proof['terminal'] == address and proof['pid'] == pid:
                    session, instance = proof['session_id'], proof.get('instance')
                    if proof.get('can_receive') is False and activity in ('done', 'idle'):
                        activity = 'not_ready'
            except _OBSERVATION_ERRORS:
                pass  # Proof is optional; retain the terminal, never guess a resume ID.
            if pid == foreground and type(row.get('turn')) is int:
                try:
                    witness = _foreground(row, app)
                except _OBSERVATION_ERRORS:
                    pass
            session_row = dict(terminal=address, created_ms=row['created_ms'], harness=app, pid=pid,
                               activity=activity or 'unknown', session_id=session, core=core, instance=instance,
                               turn=row.get('turn'), **witness)
            if app == 'omp':
                # A snapshot, never a reusable grant. Input always rechecks the live frame.
                session_row['restart_eligible'] = False
                if witness and activity in ('idle', 'done'):
                    from .rollout_refresh import _frame
                    try:
                        _frame(call, session_row, empty=True)
                    except _OBSERVATION_ERRORS:
                        pass
                    else:
                        session_row['restart_eligible'] = True
            yield session_row


def _processes():
    # Don't collect every other application's arguments. Only inspect candidate launchers below.
    columns = [flag for name in ('pid', 'ppid', 'uid', 'state', 'lstart', 'comm') for flag in ('-o', name + '=')]
    output = subprocess.check_output(['ps', '-ww', '-U', str(os.getuid()), *columns], timeout=5,
                                     env={'PATH': os.defpath, 'LC_ALL': 'C'}, stderr=subprocess.DEVNULL)
    processes = {}
    for line in os.fsdecode(output).splitlines():
        pid, parent, uid, state, *rest = line.split(None, 9)
        if int(uid) != os.getuid() or state.startswith('Z'):
            continue
        *birth, command = rest
        processes[int(pid)] = (int(parent), ' '.join(birth), Path(command).name)
    if os.getpid() not in processes:
        raise ValueError('Incomplete process inventory')
    return processes


def _mcp(pid, info, launcher, root):
    """Compare the original launch path, never re-resolve a running process's old `current` link."""
    command = info['cmdline']
    if not re.search(r'\bmcp\b', command):
        return None
    argv = info.get('argv')
    if argv is None:
        # Darwin ps flattens argv. Only accept the installer's exact command shape.
        match = re.fullmatch(r'(?:(?:/[^\n]*?/)?[Pp]ython[0-9.]* )?(/.+?/maven) --root (/.+?) mcp --project (\S+)', command)
        if match and ' -' in match[1]:
            return dict(pid=pid, status='unverified')
        argv = [match[1], '--root', match[2], 'mcp', '--project', match[3]] if match else []
    elif len(argv) > 1 and Path(argv[0]).name.lower().startswith('python'):
        argv = argv[1:]
    if (len(argv) != 6 or argv[1] != '--root' or argv[3:5] != ['mcp', '--project']
            or not argv[0].endswith('/maven') or not argv[0].startswith('/')):
        if re.search(r'(?:^|[ /])(?:maven-mcp|maven|tools\.maven\.cli)(?: |$)', command):
            return dict(pid=pid, status='unverified')
        return None
    try:
        project = str(UUID(argv[5]))
    except ValueError:
        return dict(pid=pid, status='unverified')
    if argv[2] != str(root):
        state = 'different_profile'
    elif argv[0] != str(launcher):
        state = 'path_mismatch'
    else:
        state = 'path_match'
    return dict(pid=pid, launcher=argv[0], project_id=project, status=state)


def _owner(pid, processes, sessions):
    seen = set()
    while pid in processes and pid not in seen:
        if pid in sessions:
            return sessions[pid]
        seen.add(pid)
        pid = processes[pid][0]
    return None


def _instructions(row):
    app, activity = row['harness'], row['activity']
    if app == 'mcp':
        if activity == 'shared_omp_host':
            return ['Shared OMP MCP host, not an interactive session. Identify its clients and wait until all are idle.',
                    'Reconnect stale enabled maven from a confirmed OMP client, then verify each client separately.']
        return ['Identify every client of this shared or detached MCP. Wait until all are idle.',
                'For enabled maven: OMP /mcp reconnect maven; AGY /mcp → maven → Restart. Reverify each client.']
    if row.get('identity') == 'unverified':
        return ['Confirm the harness and saved session in the original terminal before refreshing. Recheck when the foreground tool exits.']
    session = row.get('session_id')
    actions = []
    if activity == 'dead_or_replaced':
        actions.append('Locate the original saved session; do not target its replacement by terminal or PID.')
    else:
        actions.append('Wait for all work and shared clients to be idle. Resolve prompts, save drafts and check the session ID first.')
    if app == 'omp':
        if activity == 'dead_or_replaced':
            actions.append('Resume in the original workspace/profile: omp --resume' + (f' {session}' if session else ' (select the saved session).'))
        actions.extend(['/reload tree for context and MCP discovery; use /restart for changed hooks or tools only on a saved idle tree.',
                        'For stale enabled MAVEN MCP: /mcp reconnect maven'])
    else:
        if not session:
            actions.append('Find and confirm the original conversation ID with agy conversations list.')
        actions.extend([f'For a closed conversation or changed hooks/plugins, reopen in the original workspace/profile: agy --conversation {session or "<id>"}',
                        '/skills reload', '/mcp → enabled maven server → Restart'])
    actions.append('Check loaded skills, hooks and plugins, maven_project_scope() and maven_tasks() in this session; rerun rollout verification.')
    return actions


def _key(row):
    return tuple(row.get(k) for k in ('harness', 'pid', 'started', 'terminal', 'created_ms', 'session_id'))


def inspect_sessions(*, device_id: str, maven_bin: Path, root: Path, previous: dict | None = None,
                     summary: bool = False) -> dict:
    """Compare physical launcher paths. A matching path does not prove in-memory refresh."""
    if not root.is_absolute() or not maven_bin.is_absolute() or maven_bin.resolve() != maven_bin:
        raise ValueError('Select an absolute profile root and physical release launcher.')
    if previous is not None and previous['device_id'] != device_id:
        raise ValueError('Previous inventory belongs to another device.')
    issues, rows = [], []
    deadline = None
    if summary:
        from .focused_workspace import _Deadline
        deadline = _Deadline()
    try:
        processes = _processes()
    except _OBSERVATION_ERRORS:
        processes = {}
        issues.append('Process inventory unavailable; inspect local OMP, AGY and MAVEN MCP processes manually.')
    workers = {}
    sessions = {}
    for pid, (_, birth, name) in processes.items():
        if name != 'omp':
            continue
        worker = 'unknown' if deadline and deadline.is_set() else _omp_worker(pid)
        if worker:
            workers[pid] = worker
            if worker == '__omp_worker_daemon':
                # Stop ownership traversal here even if a TUI launched the shared daemon.
                sessions[pid] = dict(pid=pid, harness='mcp', activity='shared_omp_host', started=birth, mcp=[])
            elif worker == 'unknown':
                issues.append(f'Cannot distinguish OMP session from helper PID {pid}; inspect locally.')
                sessions[pid] = None
    try:
        rows.extend(_terminals(processes, workers, deadline))
    except _OBSERVATION_ERRORS:
        issues.append('Herdr inventory unavailable; check hc server status and inspect local terminals manually.')
    for row in rows:
        pid = row['pid']
        row['mcp'] = []
        if pid is not None:
            # A shared foreground PID does not identify which client owns an MCP.
            sessions[pid] = None if pid in sessions else row
            row['started'] = processes[pid][1]
    for pid, (_, birth, name) in processes.items():
        if _harness(name) in _HARNESSES and pid not in sessions and pid not in workers:
            sessions[pid] = dict(pid=pid, harness=_harness(name), activity='unknown', started=birth, mcp=[])
            rows.append(sessions[pid])
    for pid, (_, birth, name) in processes.items():
        if not re.fullmatch(r'maven(?:-mcp)?|[Pp]ython[0-9.]*', name) or pid == os.getpid():
            continue
        if deadline and deadline.is_set():
            issues.append('MCP process inventory timed out.')
            break
        info = _default_inspect_process(pid)
        if not info or info['uid'] != os.getuid():
            issues.append(f'Cannot inspect possible MCP PID {pid}; recheck process inventory.')
            continue
        server = _mcp(pid, info, maven_bin, root)
        if server is None:
            continue
        owner = _owner(pid, processes, sessions)
        if owner is None:
            rows.append(dict(pid=pid, harness='mcp', started=birth, activity='unattributed', mcp=[server]))
        else:
            owner['mcp'].append(server)
    shared = [sessions[pid] for pid, kind in workers.items()
              if kind == '__omp_worker_daemon' and sessions[pid]['mcp']]
    rows.extend(shared)
    if summary:
        return dict(device_id=device_id, sessions=rows, issues=issues)
    if previous is not None:
        live = {_key(row) for row in rows}
        for old in previous['sessions']:
            # A pre-fix snapshot could list the same still-running worker as a TUI.
            if old['pid'] in workers and old.get('started') == processes[old['pid']][1]:
                continue
            if old['harness'] in _HARNESSES and _key(old) not in live:
                old_id = old.get('session_id')
                rows.append(dict(harness=old['harness'], pid=old['pid'], terminal=old.get('terminal'),
                                 started=old.get('started'), created_ms=old.get('created_ms'),
                                 session_id=str(UUID(old_id)) if old_id else None, activity='dead_or_replaced', mcp=[]))
    for row in rows:
        # This entry point is also used by read-only verify. Only activation
        # may request a guarded refresh, and only against its prior snapshot.
        row.update(status='manual_reload_required', loaded_components='unverified', actions=_instructions(row))
        states = {server['status'] for server in row['mcp']}
        row['mcp_status'] = ('not_observed' if not states else next(iter(states)) if len(states) == 1 else 'mixed')
        if shared and row['harness'] == 'omp' and not states and row['activity'] != 'dead_or_replaced':
            row['mcp_status'] = 'shared_unverified'
            row['shared_mcp_candidates'] = [host['pid'] for host in shared]
    return dict(device_id=device_id, expected_launcher=str(maven_bin), sessions=rows, issues=issues,
                complete=not rows and not issues)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--device-id', required=True)
    parser.add_argument('--root', type=Path, required=True)
    parser.add_argument('--maven-bin', type=Path, required=True)
    parser.add_argument('--previous', type=Path)
    args = parser.parse_args()
    try:
        snapshot = json.loads(args.previous.read_bytes()) if args.previous else None
        report = inspect_sessions(device_id=args.device_id, root=args.root, maven_bin=args.maven_bin, previous=snapshot)
    except (OSError, KeyError, TypeError, ValueError) as exc:
        parser.error(f'Cannot verify device inputs or prior inventory ({type(exc).__name__}).')
    print(json.dumps(report, indent=2))
    return 0 if report['complete'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
