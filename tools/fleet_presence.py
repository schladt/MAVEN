"""Verify Herdr incarnations against installation-local seats and native processes."""
from contextlib import closing
import os
from pathlib import Path
import re
import sqlite3
import subprocess
from uuid import UUID, uuid5

from . import address_local, address_registry, fleet_agy_leader, fleet_identity, team_case as case, team_launch as launch
from .address_names import machine_id
from .fleet_agy_runtime import executable as process_executable
from .maven import fleet
from .maven.store import Store
from .maven.peer_revision import digest
from .maven.portfolio import uid

UNAVAILABLE = (ValueError, OSError, KeyError, TypeError, sqlite3.Error, subprocess.SubprocessError)


def require(ok):
    if not ok:
        raise case.TeamInputError('Could not verify the original Fleet endpoint. Inspect the seat, live process and Herdr route.')


def registry():
    return address_registry.registry(fleet.profile())


def _registered(home, machine, project, *, proof=False):
    """Read only this project on this core; never initialize an unclaimed installation."""
    home = Path(home)
    try:
        (home / 'runtime/addressing.sqlite3').lstat()
    except FileNotFoundError:
        return None
    with closing(address_local.connect(home, read_only=True)) as db:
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
    # Interactive leaders may be foreground children of their terminal's original shell.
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
            home = fleet.profile()
            try:
                with closing(Store(home)) as store:
                    project, _ = fleet.workspace(store, where)
            except ValueError:
                return None, None, None
            seat = _registered(home, stable, project, proof=True)
            if seat and seat[2] and seat[2]['terminal'] == terminal:
                raise  # Do not hide missing proof at an enrolled terminal.
            return None, None, None
        require((proof['pid'], proof['created_ms'], proof['executable']) == (pid, row['created_ms'], executable))
        native = proof | dict(harness='agy', profile='default', role='leader', requests=[])
    else:
        if caller:
            require(launch._caller_pid(pid))
        native = fleet_identity.observe(pid)
        if native and native['role'] == 'session':
            native = None  # An ordinary session claims nothing here. A seat still needs its own proof.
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
    with closing(Store(fleet.profile())) as store, store.transaction(write=False):
        project, workspace = fleet.workspace(store, cwd)
        label = store.get(project, 'project', project)['data']['title']
        binding = workspace['revision']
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
    require(core_id(call) == stable and os.environ.get('MAVEN_ROLE') in (None, '', 'leader'))
    terminal = os.environ.get('HC_TERMINAL_ID')
    observed, executable, native = _leader_process(call, stable, terminal, caller=True, registering=True)
    require(observed and observed['project_id'] == project and launch.same_cwd(cwd, observed['cwd']))
    session = uid(session)
    require(not native or native['session_id'] == session)
    _caller(native or {**observed, 'instance': None})
    return _leader_pin(observed, executable, native), observed['label']


def endpoint(call, stable, terminal, *, caller=False):
    observed, executable, native = _leader_process(call, stable, terminal, caller=caller)
    if not observed:
        return None
    seat = _registered(fleet.profile(), stable, observed['project_id'], proof=True)
    if seat is None:
        return None
    session, generation, pin = seat
    require(not native or native['session_id'] == session)
    agy = native is not None and native.get('harness') == 'agy'
    if agy:
        require(native['machine_id'] == stable)
    if not pin or terminal != pin['terminal'] and not (caller and native):
        return None
    observed['profile'] = observed['profile'] or pin['profile']
    require(executable)
    current = _leader_pin(observed, executable, native)
    if pin != current:
        # Rebind only the original conversation after its previous process is gone.
        require(caller and native and all(pin[k] == current[k] for k in ('binding', 'cwd', 'executable', 'profile'))
                and (not agy or pin.get('agy_home') == current['agy_home']) and _leader_gone(pin))
        _caller(native)
        address_local.refresh_leader_proof(fleet.profile(), stable, observed['project_id'], session, generation,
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
        require(role != 'worker')
        result = endpoint(call, stable, terminal, caller=True)
        require(result)
    else:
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
        require(not active_holds(directory) and m['state'] == 'ready' and m.get('start_acknowledged') is True
                and not _attempted(m)
                and m['machine'] == machine and (not leader or m['project_id'] == leader['project_id'] and m['cwd'] == leader['cwd'])
                and m['session_id'] == session)
        require(m.get('native_identity'))
    # No case locks during live process verification.
    from .fleet_dispatch import assignment_leader
    original = assignment_leader(machine, m['project_id'], m['assignment_id'])
    require(original and original == registered_seat(m['home'], machine, m['project_id']))
    if leader:
        require(original == (leader['session_id'], leader['generation']))
    row = launch._observed(call, m)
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
                created_ms=row['created_ms'], binding=m['binding'],
                **{k: observation[k] for k in ('pid', 'start', 'instance')},
                activity={k: observation[k] for k in ('foreground_pid', 'status', 'turn')})
