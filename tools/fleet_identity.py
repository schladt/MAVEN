"""Local, per-process proof from the running omp extension, independent of messaging."""
from __future__ import annotations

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


def observe(pid, *, home=None):
    """Read the running extension's session snapshot through its OS-bound socket."""
    path = endpoint(pid, home)
    try:
        parent = path.parent.lstat()
        if not stat.S_ISDIR(parent.st_mode) or parent.st_uid != os.getuid() or parent.st_mode & 0o077:
            raise ValueError('Invalid Fleet socket directory')
        entry = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISSOCK(entry.st_mode) or entry.st_uid != os.getuid():
        raise ValueError('Invalid Fleet endpoint')
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(2)
            client.connect(str(path))
            if _peer_pid(client) != pid:
                raise ValueError('Fleet process changed')
            with client.makefile('rb') as stream:
                line = stream.readline(16385)
        if len(line) > 16384 or not line.endswith(b'\n'):
            raise ValueError('Incomplete Fleet response')
        doc = json.loads(line)
        if (not isinstance(doc, dict) or doc['pid'] != pid
                or doc['role'] != 'leader'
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
    except (OSError, KeyError, ValueError, TypeError) as exc:
        raise ValueError('Could not verify live omp session; inspect the original terminal') from exc


def _identify(args):
    from contextlib import closing
    from . import fleet_presence
    from .maven import fleet
    from .maven.store import Store

    home = fleet.profile()
    if os.environ.get('MAVEN_ROLE') != 'worker' and (home / 'runtime/addressing.sqlite3').is_file():
        with closing(Store(home)) as store:
            project, _ = fleet.workspace(store, args.cwd)
        from . import team_launch
        with team_launch._core() as call:
            seat = fleet_presence.registered_seat(home, fleet_presence.core_id(call), project)
        if seat and seat[0] == args.session:
            return {'status': 'enrolled', 'root': args.cwd, 'role': 'leader', 'project_id': project}
    return {'status': 'unmanaged'}


def register(commands):
    cmd = commands.add_parser('identify', help='Read local Fleet enrollment; never claim a seat')
    cmd.add_argument('--cwd', required=True)
    cmd.add_argument('--session', required=True)
    cmd.set_defaults(run=_identify)
