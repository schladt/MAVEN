"""Verify local Herdr incarnations against live omp and installation-local seats."""
from contextlib import closing
import os
from pathlib import Path
import re
import sqlite3
import subprocess

from . import address_local, fleet_identity, team_case as case, team_launch as launch, team_work
from .address_names import machine_id, validate_callsign
from .address_registry import MACHINES, SLUG_MAP, _registry
from .mcp.context import _enrollment
from .memory.boundary import BoundaryError
from .project import instance_home
from .reconcile_records import digest
from .team_revival import _caller_pid
from .turn_memory import LocalApplication

UNAVAILABLE = (ValueError, OSError, KeyError, TypeError, sqlite3.Error, subprocess.SubprocessError, BoundaryError)


def require(ok):
    if not ok:
        raise case.TeamInputError('Could not verify the original Fleet endpoint. Inspect the seat, live omp session and Herdr route.')


def registry():
    with closing(LocalApplication()) as app, app.local(app.home, use_home=True) as store:
        machines = _registry(store, MACHINES, 'machines', 'Machine directory')[3]
        slugs = _registry(store, SLUG_MAP, 'projects', 'Project slugs')[3]
        return machines, slugs


def registered_seat(home, machine, project):
    """Read only this project on this core; never initialize an unclaimed manual installation."""
    from .fleet_dispatch import _open
    home = Path(home)
    try:
        (home / 'runtime/addressing.sqlite3').lstat()
    except FileNotFoundError:
        return None
    with closing(_open(home, read_only=True)) as db:
        db.execute('BEGIN')
        row = db.execute('SELECT session FROM leaders WHERE machine=? AND project=?', (machine, project)).fetchone()
        return (row[0], address_local.seat_generation(db, machine, project, row[0])) if row else None


def core_id(call):
    return machine_id(call('server.status')['core']['id'])


def process(row, address):
    require(row.get('state') == 'live' and row['address'] == address and type(row['created_ms']) is int)
    # An interactive leader can run under the original shell; the foreground
    # process, not the shell that owns the terminal, has to answer the challenge.
    foreground = row.get('foreground') or row
    pid = foreground['pid']
    require(type(pid) is int and pid > 1)
    # Some cores omit the duplicate cwd for a foreground terminal root.
    return pid, foreground.get('cwd') or (row.get('cwd') if pid == row.get('pid') else None)


def _caller(identity):
    require(identity['terminal'] == os.environ.get('HC_TERMINAL_ID')
            and identity['profile'] == (os.environ.get('OMP_PROFILE') or os.environ.get('PI_PROFILE') or 'default'))
    if 'MAVEN_FLEET_PID' in os.environ or 'MAVEN_FLEET_INSTANCE' in os.environ:
        require(str(identity['pid']) == os.environ.get('MAVEN_FLEET_PID')
                and identity['instance'] == os.environ.get('MAVEN_FLEET_INSTANCE'))


def endpoint(call, stable, terminal, *, caller=False):
    require(isinstance(terminal, str) and re.fullmatch(r't[0-9a-z]+', terminal))
    row = call('terminal.get', terminal=terminal)
    pid, where = process(row, terminal)
    native = fleet_identity.observe(pid)
    if native is None or native['role'] != 'leader':
        return None
    cwd = str(Path(native['cwd']).resolve(strict=True))
    require(native['terminal'] == terminal and launch.same_cwd(where, cwd))
    profile = launch._profile(native['profile'])
    if caller:
        require(_caller_pid(pid))
        _caller(native)
    start = launch._process_start(pid)
    require(start)
    session = native['session_id']
    with closing(LocalApplication()) as app, app.local(cwd) as store:
        project = store.project_id
        label = store.selection['label']
        binding = digest([str(store.root), store.binding['instance_id'], store.binding['recovery_epoch']])
    seat = registered_seat(instance_home(), stable, project)
    require(seat and seat[0] == session)
    result = {'project_id': project, 'session_id': session, 'machine_id': stable, 'role': 'leader', 'generation': seat[1],
              'profile': profile, 'cwd': cwd, 'terminal': terminal, 'created_ms': row['created_ms'],
              'pid': pid, 'start': start, 'instance': native['instance'], 'binding': binding, 'label': label}
    if where != cwd:
        result['foreground_cwd'] = where  # Alias verified here, never resolved on the observing host.
    if caller:
        result['requests'] = native['requests']
        result['choices'] = native.get('choices', [])
    return result


def sender(call, stable, machines, *, leader_only=False):
    require(stable in machines and os.environ.get('MAVEN_ROLE') in (None, '', 'leader', 'worker'))
    if os.environ.get('MAVEN_ROLE') == 'worker':
        require(not leader_only)
        directory = Path(os.environ['MAVEN_TEAM_DIRECTORY'])
        result = worker(call, None, directory, stable, directory.name)
        # Native agy already proved the calling child and launch environment.
        # Its shell does not inherit an OMP profile.
        if result.get('harness') != 'agy':
            _caller(result)
    else:
        require(not os.environ.get('MAVEN_TEAM_DIRECTORY') and not os.environ.get('MAVEN_MCP_TEAM_DIRECTORY'))
        result = endpoint(call, stable, os.environ.get('HC_TERMINAL_ID'), caller=True)
        require(result)
    return {**result, 'nickname': machines[stable]['nickname']}


def leaders(call, stable, terminal=None):
    addresses = [terminal] if terminal else [row['address'] for row in call('terminal.list')['terminals']
                                            if '/' not in row['address'] and row['state'] == 'live']
    verified, unverified = [], []
    for address in addresses:
        try:
            entry = endpoint(call, stable, address)
            if entry:
                verified.append(entry)
        except UNAVAILABLE:
            unverified.append(address)  # Never turn failed probes into evidence of absence.
    return {'status': 'observed', 'machine_id': stable, 'leaders': verified, 'unverified': unverified}


def worker(call, leader, directory, machine, session):
    require(leader is None or leader['role'] == 'leader' and machine == leader['machine_id'])
    from .team_exit import active_holds
    with case.case_lock(directory.parent), case.case_lock(directory), case.bound_case(directory, active=True) as m:
        require(not active_holds(directory) and m['state'] == 'ready' and m.get('start_acknowledged') is True
                and m['machine'] == machine and (not leader or m['project_id'] == leader['project_id'] and m['cwd'] == leader['cwd'])
                and m['session_id'] == session and not os.path.lexists(directory / 'report.json')
                and not os.path.lexists(directory / 'close-evidence.json'))
        hello = team_work._current_hello(case.private_read(directory, 'hello.json'), m)
        require(hello and hello['session_file'] == m['session_file'])
        if 'revival_scope' in m:
            require(not case.private_read(directory, 'revival.json')['paused'])
    # Never wait on a socket or a child process holding task/case locks.
    from .fleet_dispatch import assignment_leader
    original = assignment_leader(machine, m['project_id'], m['assignment_id'])
    staged = m.get('revival_scope', {}).get('leader')
    if original is not None:
        require(original == registered_seat(m['home'], machine, m['project_id']))
        if leader:
            require(original == (leader['session_id'], leader['generation']) and leader['profile'] == m['profile'])
    else:
        require('route' not in m)
        if staged:
            require((staged['session_id'], staged.get('generation', 0)) == registered_seat(m['home'], machine, m['project_id']))
        if leader:
            require(staged and all(staged[k] == leader[k] for k in ('session_id', 'terminal', 'created_ms', 'pid', 'start', 'profile'))
                    and ('instance' not in staged or staged['instance'] == leader['instance']))
    row = launch._observed(call, m)
    observation = launch._live_identity(m, row, caller=leader is None)
    foreground, where = process(row, m['terminal'])
    require(launch.same_cwd(where, m['cwd']) and observation.get('instance') and observation['session_file'] == m['session_file']
            and row['pid'] == observation['pid'] and foreground == observation.get('foreground_pid', observation['pid']))
    seat = _enrollment(instance_home(), m['project_id'], session, 'worker')
    require(seat and seat['machine_id'] == machine and seat['assignment_id'] == m['assignment_id']
            and seat['worker_number'] == m['number'] and address_local.worker_hold(
                m['home'], machine, m['project_id'], m['assignment_id'], session, m['number']) == 'active')
    return {**seat, 'profile': m['profile'], 'cwd': m['cwd'], 'terminal': m['terminal'],
            **({'harness': 'agy', 'conversation_id': m['conversation_id'],
                'activity': {key: observation[key] for key in ('foreground_pid', 'status', 'turn')}}
               if launch.is_agy(m) else {}),
            'created_ms': row['created_ms'], 'binding': digest(m['binding']), **m['native_identity']}


def peer(entry):
    """Collective is a delivery option only, never the source of the session proof."""
    if entry.get('harness') == 'agy':
        return None
    try:
        name = launch._peer({**entry, 'omp_environment': {'HOME': str(Path.home().resolve())}}, entry['pid'])
        return validate_callsign(name) if len(name) <= 24 else None
    except launch.CollectiveError as exc:
        if exc.code == 'collective_identity_conflict':
            raise
        return None
    except FileNotFoundError:
        return None
