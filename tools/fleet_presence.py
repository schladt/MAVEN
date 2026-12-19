"""Verify Herdr incarnations against installation-local seats and native processes."""
from contextlib import closing
import os
from pathlib import Path
import re
import sqlite3
import subprocess
from uuid import UUID, uuid5

from . import address_local, fleet_agy_leader, fleet_identity, team_case as case, team_launch as launch, team_work
from .address_names import machine_id, validate_callsign
from .address_registry import MACHINES, SLUG_MAP, _registry
from .fleet_agy_runtime import executable as process_executable
from .mcp.context import _enrollment
from .memory.boundary import BoundaryError
from .project import instance_home
from .reconcile import select_project
from .reconcile_records import digest, record_uuid
from .team_revival import _caller_pid
from .turn_memory import LocalApplication

UNAVAILABLE = (ValueError, OSError, KeyError, TypeError, sqlite3.Error, subprocess.SubprocessError, BoundaryError)


def require(ok):
    if not ok:
        raise case.TeamInputError('Could not verify the original Fleet endpoint. Inspect the seat, live process and Herdr route.')


def registry():
    with closing(LocalApplication()) as app, app.local(app.home, use_nexus=True) as store:
        machines = _registry(store, MACHINES, 'machines', 'Machine directory')[3]
        slugs = _registry(store, SLUG_MAP, 'projects', 'Project slugs')[3]
        return machines, slugs


def _registered(home, machine, project, *, proof=False):
    """Read only this project on this core; never initialize an unclaimed installation."""
    from .fleet_dispatch import _open
    home = Path(home)
    try:
        (home / 'runtime/addressing.sqlite3').lstat()
    except FileNotFoundError:
        return None
    with closing(_open(home, read_only=True)) as db:
        db.execute('BEGIN')
        row = db.execute('SELECT session FROM leaders WHERE machine=? AND project=?', (machine, project)).fetchone()
        if not row:
            return None
        session = row[0]
        generation = address_local.seat_generation(db, machine, project, session)
        return (session, generation, address_local.leader_proof(db, machine, project, generation)) if proof else (session, generation)


def registered_seat(home, machine, project):
    return _registered(home, machine, project)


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


def _native_process(pid):
    """Use the OS executable name, not the terminal title, argv display or Collective."""
    try:
        executable = process_executable(pid)
    except (OSError, ValueError):
        return None
    return executable if Path(executable).name in ('omp', 'agy') else None


def _profile():
    return launch._profile(os.environ.get('OMP_PROFILE') or os.environ.get('PI_PROFILE') or 'default')


def _caller(identity):
    require(identity['terminal'] == os.environ.get('HC_TERMINAL_ID'))
    if identity.get('harness') != 'agy':
        require(identity['profile'] == _profile())
        if 'MAVEN_FLEET_PID' in os.environ or 'MAVEN_FLEET_INSTANCE' in os.environ:
            require(str(identity['pid']) == os.environ.get('MAVEN_FLEET_PID')
                    and identity['instance'] == os.environ.get('MAVEN_FLEET_INSTANCE'))


def native_agy_caller(call, cwd=None):
    """Verify the actual invoking AGY root conversation without requiring a seat."""
    proof = fleet_agy_leader.proof(call, os.environ.get('HC_TERMINAL_ID'), caller=True)
    require(cwd is None or launch.same_cwd(cwd, proof['cwd']))
    return proof


def _leader_process(call, stable, terminal, *, caller=False, registering=False):
    require(isinstance(terminal, str) and re.fullmatch(r't[0-9a-z]+', terminal))
    row = call('terminal.get', terminal=terminal)
    pid, where = process(row, terminal)
    if (row.get('labels') or {}).get('maven_assignment'):
        require(not caller)
        return None, None, None
    executable = _native_process(pid)
    if executable and Path(executable).name == 'agy':
        try:
            proof = fleet_agy_leader.proof(call, terminal, caller=caller)
        except fleet_agy_leader.MissingProof:
            if caller:
                raise
            home = instance_home()
            selected = select_project(where, home) if isinstance(where, str) and Path(where).is_absolute() else None
            seat = selected and _registered(home, stable, selected['project_id'], proof=True)
            if seat and seat[2] and seat[2]['terminal'] == terminal:
                raise  # Do not hide missing proof at an enrolled terminal.
            return None, None, None
        require((proof['pid'], proof['created_ms'], proof['executable']) == (pid, row['created_ms'], executable))
        native = proof | dict(harness='agy', profile='default', role='leader', requests=[])
    else:
        if caller:
            require(_caller_pid(pid))
        try:
            native = fleet_identity.observe(pid)
        except ValueError:
            if not executable or (caller and (os.environ.get('MAVEN_FLEET_PID') or os.environ.get('MAVEN_FLEET_INSTANCE'))):
                raise
            native = None  # A registered native pin can still prove identity, never owner-input authority.
    if registering:
        require(executable and (native is None or native['role'] == 'leader'))
    if (native is not None and native['role'] != 'leader') or (not executable and native is None):
        return None, None, None
    require(isinstance(where, str) and Path(where).is_absolute())
    cwd = str(Path(where).resolve(strict=True))
    start = launch._process_start(pid)
    require(start)
    if native:
        require(native['terminal'] == terminal and launch.same_cwd(native['cwd'], cwd))
        if native.get('harness') == 'agy':
            require(native['start'] == start)
    with closing(LocalApplication()) as app, app.local(cwd) as store:
        require(store.root == Path(cwd))
        project = store.project_id
        label = store.selection['label']
        binding = digest([str(store.root), store.binding['instance_id'], store.binding['recovery_epoch']])
    profile = launch._profile(native['profile']) if native else _profile() if caller else None
    observed = dict(project_id=project, label=label, profile=profile, cwd=cwd, terminal=terminal,
                    created_ms=row['created_ms'], pid=pid, start=start, binding=binding)
    if where != cwd:
        observed['foreground_cwd'] = where
    return observed, executable, native


def _leader_pin(observed, executable, native):
    pin = {k: observed[k] for k in ('cwd', 'terminal', 'created_ms', 'pid', 'start', 'binding', 'profile')} | {
        'executable': executable}
    if native and native.get('harness') == 'agy':
        pin.update(agy_birth=native['birth'], agy_instance=native['instance'], agy_home=native['native_home'])
    return pin


def _leader_gone(pin):
    if 'agy_birth' in pin:
        return fleet_agy_leader.process_birth(pin['pid']) != pin['agy_birth']
    return launch._process_start(pin['pid']) != pin['start']


def registration_proof(call, stable, cwd, project, session):
    """Bind an explicitly named native session to the invoking Herdr process and bound root."""
    require(core_id(call) == stable and os.environ.get('MAVEN_ROLE') in (None, '', 'leader')
            and not os.environ.get('MAVEN_TEAM_DIRECTORY') and not os.environ.get('MAVEN_MCP_TEAM_DIRECTORY'))
    terminal = os.environ.get('HC_TERMINAL_ID')
    observed, executable, native = _leader_process(call, stable, terminal, caller=True, registering=True)
    require(observed and observed['project_id'] == project and launch.same_cwd(cwd, observed['cwd']))
    session = record_uuid(session)
    require(not native or native['session_id'] == session)
    _caller(native or {**observed, 'instance': None})
    return _leader_pin(observed, executable, native), observed['label']


def endpoint(call, stable, terminal, *, caller=False):
    observed, executable, native = _leader_process(call, stable, terminal, caller=caller)
    if not observed:
        return None
    seat = _registered(instance_home(), stable, observed['project_id'], proof=True)
    if seat is None:
        return None
    session, generation, pin = seat
    require(not native or native['session_id'] == session)
    agy = native is not None and native.get('harness') == 'agy'
    if agy:
        require(native['machine_id'] == stable)
    if pin is None:
        if not native or agy:
            return None  # Native AGY seats need an explicit registration with the hook proof.
        instance = native['instance']
    else:
        if terminal != pin['terminal'] and not (caller and native):
            return None
        observed['profile'] = observed['profile'] or pin['profile']
        require(executable)
        current = _leader_pin(observed, executable, native)
        if pin != current:
            # Only the original native conversation can rebind, and only when
            # its pinned process incarnation is gone. A legacy unproven AGY
            # pin cannot authorize a refresh of the same UUID.
            require(caller and native and all(pin[k] == current[k] for k in ('binding', 'cwd', 'executable', 'profile'))
                    and (not agy or pin.get('agy_home') == current['agy_home'])
                    and _leader_gone(pin))
            _caller(native)
            address_local.refresh_leader_proof(instance_home(), stable, observed['project_id'], session, generation,
                                               previous=pin, current=current)
            pin = current
        instance = str(uuid5(UUID(session), digest([stable, generation, pin])))
        observed['registered_native'] = True
    harness = 'agy' if executable and Path(executable).name == 'agy' else 'omp'
    result = observed | dict(session_id=session, machine_id=stable, role='leader', generation=generation,
                             instance=instance, harness=harness)
    if native and not agy and 'can_receive' in native:
        result['can_receive'] = native['can_receive'] is True
    if caller:
        _caller(native or result)
        if native and not agy:
            can_exit = native.get('can_exit') is True
        else:
            from .team_exit import _empty_editor, _quiet
            row = call('terminal.get', terminal=terminal)
            can_exit = ((row.get('address'), row.get('created_ms'), row.get('state'),
                         (row.get('foreground') or {}).get('pid')) ==
                        (terminal, pin['created_ms'], 'live', pin['pid'])
                        and _quiet(row) and 'terminal.read' in getattr(call, 'methods', ()) and
                        _empty_editor(call, {'terminal': terminal, 'route': {'harness': harness}}, row))
        result.update(requests=native['requests'] if native else [], choices=native.get('choices', []) if native else [],
                      can_exit=can_exit)
    return result


def sender(call, stable, machines, *, leader_only=False):
    role = os.environ.get('MAVEN_ROLE')
    require(stable in machines and role in (None, '', 'leader', 'worker'))
    terminal = os.environ.get('HC_TERMINAL_ID')
    if leader_only:
        require(role != 'worker' and not os.environ.get('MAVEN_TEAM_DIRECTORY')
                and not os.environ.get('MAVEN_MCP_TEAM_DIRECTORY'))
        result = endpoint(call, stable, terminal, caller=True)
        require(result)
    elif role == 'worker' and os.environ.get('MAVEN_TEAM_DIRECTORY'):
        directory = Path(os.environ['MAVEN_TEAM_DIRECTORY'])
        result = worker(call, None, directory, stable, directory.name)
        if not result.get('plain_worker') and result.get('harness') != 'agy':
            _caller(result)
    else:
        require(not os.environ.get('MAVEN_TEAM_DIRECTORY') and not os.environ.get('MAVEN_MCP_TEAM_DIRECTORY'))
        require(isinstance(terminal, str) and re.fullmatch(r't[0-9a-z]+', terminal))
        row = call('terminal.get', terminal=terminal)
        labels = row.get('labels') or {}
        if labels.get('maven_launch') and labels.get('maven_assignment'):
            require(role != 'leader')
            directory = case.assignment_path(row['cwd'], labels['maven_assignment'], labels['maven_session'])
            result = worker(call, None, directory, stable, directory.name)
            require(result.get('plain_worker'))
        else:
            require(role != 'worker')
            result = endpoint(call, stable, terminal, caller=True)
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
    from .team_exit import _attempted, active_holds
    with case.case_lock(directory.parent), case.case_lock(directory), case.bound_case(directory, active=True) as m:
        plain = m.get('plain_worker') is True
        require(not active_holds(directory) and m['state'] == 'ready' and m.get('start_acknowledged') is True
                and not _attempted(m)
                and m['machine'] == machine and (not leader or m['project_id'] == leader['project_id'] and m['cwd'] == leader['cwd'])
                and m['session_id'] == session)
        if plain:
            require(m.get('native_identity'))
        else:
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
            require(original == (leader['session_id'], leader['generation']) and (plain or leader['profile'] == m['profile']))
    else:
        require('route' not in m)
        if staged:
            require((staged['session_id'], staged.get('generation', 0)) == registered_seat(m['home'], machine, m['project_id']))
        if leader:
            require(staged and all(staged[k] == leader[k] for k in ('session_id', 'terminal', 'created_ms', 'pid', 'start', 'profile'))
                    and ('instance' not in staged or staged['instance'] == leader['instance']))
    row = launch._observed(call, m)
    if plain:
        require(original is not None)
        observation = launch.plain_observation(m, row, caller=leader is None)
        foreground, where = process(row, m['terminal'])
        require(observation['foreground_pid'] == foreground and launch.same_cwd(where, m['cwd'])
                and address_local.worker_hold(m['home'], machine, m['project_id'], m['assignment_id'],
                                              session, m['number']) == 'active')
        if leader:
            require(foreground == observation['pid'])
        return dict(role='worker', plain_worker=True, harness=m['route']['harness'], session_id=session,
                    project_id=m['project_id'], assignment_id=m['assignment_id'], machine_id=machine,
                    worker_number=m['number'], profile=m['profile'], cwd=m['cwd'], terminal=m['terminal'],
                    created_ms=row['created_ms'], binding=digest(m['binding']),
                    **{k: observation[k] for k in ('pid', 'start', 'instance')},
                    activity={k: observation[k] for k in ('foreground_pid', 'status', 'turn')})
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
