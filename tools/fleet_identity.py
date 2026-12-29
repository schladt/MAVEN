"""Local, per-process proof from the running omp extension, independent of messaging."""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import socket
import stat
import struct
import sys
from uuid import UUID


def endpoint(pid, home=None):
    if type(pid) is not int or pid < 1:
        raise ValueError('Invalid omp process')
    # A short absolute path also fits Darwin's 104-byte sun_path in deep homes.
    key = hashlib.sha256(os.fsencode(Path(home or Path.home()).resolve())).hexdigest()[:24]
    return Path('/tmp') / f'maven-fleet-{os.getuid()}-{key}' / f'{pid}.sock'


def _peer_pid(client):
    if sys.platform == 'darwin':
        return client.getsockopt(0, 2)  # SOL_LOCAL, LOCAL_PEERPID
    if sys.platform.startswith('linux'):
        pid, uid, _ = struct.unpack('3i', client.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
        if uid == os.getuid():
            return pid
    raise ValueError('Cannot prove the native omp process on this host')


@contextmanager
def _session(pid, home):
    """One verified connection: its snapshot, and the socket for one optional wake."""
    path = endpoint(pid, home)
    try:
        parent = path.parent.lstat()
        if not stat.S_ISDIR(parent.st_mode) or parent.st_uid != os.getuid() or parent.st_mode & 0o077:
            raise ValueError('Invalid Fleet socket directory')
        entry = path.lstat()
    except FileNotFoundError:
        yield None, None, None
        return
    if not stat.S_ISSOCK(entry.st_mode) or entry.st_uid != os.getuid():
        raise ValueError('Invalid Fleet endpoint')
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(2)
            client.connect(str(path))
            if _peer_pid(client) != pid:
                raise ValueError('Fleet process changed')
            with client.makefile('rb') as stream:
                yield _snapshot(stream, pid), client, stream
    except (OSError, KeyError, ValueError, TypeError) as exc:
        raise ValueError('Could not verify live omp session; inspect the original terminal') from exc


def observe(pid, *, home=None):
    """Read the running extension's session snapshot through its OS-bound socket."""
    with _session(pid, home) as (doc, _, _):
        return doc


def sessions(*, home=None):
    """Every running OMP session that serves its identity, whatever its role."""
    found = []
    for path in endpoint(1, home).parent.glob('[0-9]*.sock'):
        try:
            doc = observe(int(path.stem), home=home)
        except ValueError:
            continue  # An exited process leaves its socket behind.
        if doc:
            found.append(doc)
    return found


def calling(*roles):
    """The session whose extension started this process, or None."""
    from . import team_launch
    pid = os.environ.get('MAVEN_FLEET_PID', '')
    proof = observe(int(pid)) if pid.isdigit() else None
    if (proof and proof['role'] in roles and proof['instance'] == os.environ.get('MAVEN_FLEET_INSTANCE')
            and team_launch._caller_pid(proof['pid'])):
        return proof
    return None


def find_reviewer(session, *, home=None):
    """The one running process that holds this Inbox Reviewer session, or None."""
    found = [doc for doc in sessions(home=home) if doc['role'] == 'reviewer' and doc['session_id'] == session]
    if len(found) > 1:
        raise ValueError('The Inbox Reviewer session is open in more than one terminal. Close the extra one.')
    return found[0] if found else None


def wake(proof, request='wake', *, home=None):
    """Ask the exact observed session to start one turn. It refuses while busy or drafting."""
    with _session(proof['pid'], home) as (doc, client, stream):
        if not doc or any(doc[k] != proof[k] for k in ('role', 'session_id', 'instance')):
            raise ValueError('The session changed')
        client.sendall(request.encode() + b'\n')
        line = stream.readline(256)
        return line.endswith(b'\n') and json.loads(line) == {'woke': True}


def _snapshot(stream, pid):
    line = stream.readline(16385)
    if len(line) > 16384 or not line.endswith(b'\n'):
        raise ValueError('Incomplete Fleet response')
    doc = json.loads(line)
    if (not isinstance(doc, dict) or doc['pid'] != pid
            or doc['role'] not in ('leader', 'reviewer', 'session')
            or not re.fullmatch(r't[0-9a-z]+', doc['terminal'])
            or not isinstance(doc['profile'], str) or not doc['profile']
            or not Path(doc['cwd']).is_absolute() or not Path(doc['session_file']).is_absolute()
            or not isinstance(doc['requests'], list) or len(doc['requests']) > 64
            or any(not isinstance(s, str) or str(UUID(s)) != s
                   for s in (doc['session_id'], doc['instance'], *doc['requests']))):
        raise ValueError('Invalid Fleet response')
    choices = doc.get('choices', [])
    if not isinstance(choices, list) or len(choices) > 1:
        raise ValueError('Invalid Fleet selection proof')
    for pick in choices:
        if (not isinstance(pick, dict) or pick.keys() != {'request', 'revision', 'preset'}
                or not isinstance(pick['request'], str) or str(UUID(pick['request'])) != pick['request']
                or type(pick['revision']) is not int or not 1 <= pick['revision'] <= 2**52
                or pick['preset'] is not None and not isinstance(pick['preset'], str)):
            raise ValueError('Invalid Fleet selection proof')
    return doc


def _identify(args):
    from contextlib import closing
    from . import fleet_presence
    from .maven import discussion, fleet
    from .maven.nexus_scope import reviewer_session
    from .maven.store import Store

    home = fleet.profile()
    if os.environ.get('MAVEN_ROLE') == 'worker' or not (home / 'maven.sqlite3').is_file():
        return {'status': 'unmanaged'}
    if (home / 'nexus-project').is_file():
        with closing(Store(home)) as store:
            if reviewer_session(store) == args.session:
                project, _ = fleet.workspace(store, args.cwd)
                return {'status': 'enrolled', 'root': args.cwd, 'role': 'reviewer', 'project_id': project}
    if (home / 'runtime/addressing.sqlite3').is_file():
        try:
            with closing(Store(home)) as store:
                project, _ = fleet.workspace(store, args.cwd)
        except ValueError:
            project = None  # A nested folder cannot hold a leader seat.
        if project:
            from . import team_launch
            with team_launch._core() as call:
                seat = fleet_presence.registered_seat(home, fleet_presence.core_id(call), project)
            if seat and seat[0] == args.session:
                return {'status': 'enrolled', 'root': args.cwd, 'role': 'leader', 'project_id': project}
    with closing(Store(home)) as store:
        project = discussion._project(store, args.cwd)
    if project:
        # An ordinary session can be chosen for a discussion. It holds no seat and gains no Fleet authority.
        return {'status': 'enrolled', 'root': args.cwd, 'role': 'session', 'project_id': project}
    return {'status': 'unmanaged'}


def register(commands):
    cmd = commands.add_parser('identify', help='Read local Fleet enrollment; never claim a seat')
    cmd.add_argument('--cwd', required=True)
    cmd.add_argument('--session', required=True)
    cmd.set_defaults(run=_identify)
