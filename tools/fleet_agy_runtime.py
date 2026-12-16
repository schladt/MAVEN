"""Private transport between the Herdr root, its native agy child and observers."""
from contextlib import contextmanager
import ctypes
import json
import os
from pathlib import Path
import secrets
import socket
import stat
import subprocess
import sys
from uuid import UUID

from .fleet_identity import _peer_pid
from .memory.boundary import BoundaryError


LIMIT = 8 * 1024 * 1024


def require(ok, message='Cannot verify the original agy worker; inspect its terminal without replaying the launch.'):
    if not ok:
        raise ValueError(message)


def _fields(pid, names):
    require(type(pid) is int and pid > 1)
    # POSIX permits a comma inside a custom heading. GNU and BSD ps can
    # therefore parse one comma-separated -o differently; give each its own.
    fields = [part for name in names.split(',') for part in ('-o', name)]
    result = subprocess.run(['ps', '-p', str(pid), *fields], capture_output=True, text=True,
                            env={'PATH': os.defpath, 'LC_ALL': 'C'}, timeout=2)
    require(not result.returncode and result.stdout.strip())
    return result.stdout.strip()


def parent(pid):
    return int(_fields(pid, 'ppid='))


def executable(pid):
    if sys.platform == 'darwin':
        path = ctypes.create_string_buffer(4096)  # PROC_PIDPATHINFO_MAXSIZE
        require(ctypes.CDLL('/usr/lib/libproc.dylib').proc_pidpath(pid, path, len(path)) > 0)
        return os.fsdecode(path.value)
    if sys.platform.startswith('linux'):
        link = f'/proc/{pid}/exe'
        path = os.readlink(link)
        # An atomic replacement unlinks the running image. Linux annotates
        # that path; don't strip a lookalike suffix from an actual filename.
        if path.endswith(' (deleted)') and os.stat(link).st_nlink == 0:
            return path.removesuffix(' (deleted)')
        return path
    raise ValueError('agy process proof requires macOS or Linux.')


def native_process(pid, supervisor, expected):
    """Require the launched binary, in the original foreground process group and tty."""
    ppid, tty, group, foreground, start = _fields(pid, 'ppid=,tty=,pgid=,tpgid=,lstart=').split(None, 4)
    require(int(ppid) == supervisor and tty not in ('?', '??', '-') and group == foreground == str(supervisor)
            and _fields(supervisor, 'tty=,pgid=,tpgid=').split() == [tty, group, foreground] and executable(pid) == expected,
            'The original foreground agy process, terminal or executable changed.')
    return start


def _endpoint(launch_id):
    return Path('/tmp') / f'maven-agy-{os.getuid()}-{UUID(launch_id).hex}' / 'proof.sock'


@contextmanager
def listener(launch_id):
    path = _endpoint(launch_id)
    path.parent.mkdir(mode=0o700)  # Never adopt or remove a previous incarnation.
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
            server.bind(str(path))
            server.listen()
            server.settimeout(0.25)
            yield server
    finally:
        path.unlink(missing_ok=True)
        path.parent.rmdir()


def _object(pairs):
    result = dict(pairs)
    require(len(result) == len(pairs))
    return result


def decode(data):
    require(len(data) <= LIMIT)
    result = json.loads(data, object_pairs_hook=_object)
    require(isinstance(result, dict))
    return result


def receive(client):
    with client.makefile('rb') as stream:
        line = stream.readline(LIMIT + 1)
    require(line.endswith(b'\n'))
    return decode(line)


def send(client, message):
    client.sendall(json.dumps(message, ensure_ascii=False, allow_nan=False, separators=(',', ':')).encode() + b'\n')


def request(pid, launch_id, token, operation, data=None):
    path = _endpoint(launch_id)
    directory, entry = path.parent.lstat(), path.lstat()
    require(stat.S_ISDIR(directory.st_mode) and directory.st_uid == os.getuid() and not directory.st_mode & 0o077
            and stat.S_ISSOCK(entry.st_mode) and entry.st_uid == os.getuid())
    nonce = secrets.token_hex(32)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(4 if operation == 'status' else 10)
        client.connect(str(path))
        require(_peer_pid(client) == pid)
        send(client, {'nonce': nonce, 'token': token, 'op': operation, 'data': data})
        reply = receive(client)
    require(reply.get('nonce') == nonce and reply.get('ok') is True,
            'agy launch evidence is missing, stale or conflicting. Inspect the exact Fleet terminal.')
    return reply['result']


def serve_one(server, runtime):
    try:
        client, _ = server.accept()
    except TimeoutError:
        return
    with client:
        client.settimeout(3)
        nonce = None
        callback = False
        try:
            message = receive(client)
            nonce = message['nonce']
            require(secrets.compare_digest(message['token'], runtime.m['agy_token']))
            op = message['op']
            if op == 'observe':
                result = runtime.observe()
            else:
                peer = _peer_pid(client)
                runtime.authorize(op, peer)
                callback = True
                result = runtime.callback(op, peer, message.get('data'))
                runtime.check = 'callback reply delivery'
            send(client, {'nonce': nonce, 'ok': True, 'result': result})
        except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError, BoundaryError, subprocess.SubprocessError):
            if callback:
                runtime.reject(op)
            try:
                send(client, {'nonce': nonce, 'ok': False})
            except OSError:
                pass  # Timed out or disconnected client; no successful observation.
