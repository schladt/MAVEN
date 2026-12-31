"""Bounded per-user transport; no shell commands, remote target selection or input replay."""
from __future__ import annotations

import concurrent.futures
from contextlib import contextmanager
import errno
import fcntl
import json
import os
from pathlib import Path
import socket
import sqlite3
import stat
import struct
import sys
import threading

from .runtime import PROTOCOL

LIMIT = 8 * 1024 * 1024
_RPC_TIMEOUT = 35
_DEFAULT = object()


# Provider work that can outlast the client deadline. Losing the reply does not stop it.
_LONG = {
    'collect.run': 'Collection may still be running. '
                   'Check collect.status with the same selection on this machine before retrying.',
    'mail_adapter.apply': 'Mail actions may still be running. Check each effect with inbox.history on this machine '
                          'before retrying, and verify held effects with mail_adapter.verify.',
}


class OutcomeUnknown(ConnectionError):
    """The service may still be working after the client lost its reply."""

    def __init__(self, op):
        super().__init__(f'{op} outcome unknown. {_LONG[op]}')


def private_fields(op, args):
    """Only the local operator process handles these inputs."""
    if op in ('secret.native.set', 'secret.native.rotate', 'secret.os_store.put_local'):
        return ('value',)
    if op in ('secret.native.export_recovery', 'secret.native.verify_recovery'):
        return ('recovery_passphrase',)
    if op in ('recovery.control.record', 'recovery.control.verify', 'recovery.quarantine.release'):
        return ('control_key',)
    if op in ('recovery.restore', 'recovery.drill.run') and args.get('control_log_path') is not None:
        return ('key', 'control_key')
    if op in ('recovery.restore', 'recovery.drill.run', 'recovery.backup.create', 'recovery.backup.verify'):
        return ('key',)
    return ()


def encode(obj):
    raw = json.dumps(obj, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode()
    if len(raw) > LIMIT:
        raise ValueError('Request or result too large. Select fewer records or use a smaller batch.')
    return struct.pack('!I', len(raw)) + raw


def receive(sock):
    def take(size):
        out = bytearray()
        while len(out) < size:
            block = sock.recv(min(size - len(out), 65536))
            if not block:
                raise ConnectionError('Incomplete local response. Inspect the operation before retrying.')
            out.extend(block)
        return out
    size, = struct.unpack('!I', take(4))
    if not 0 < size <= LIMIT:
        raise ValueError('Invalid request size. Use a smaller batch.')
    obj = json.loads(take(size))
    if not isinstance(obj, dict):
        raise ValueError('Provide a JSON object.')
    return obj


def _path(root):
    info = root.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_mode & 0o077 or info.st_uid != os.geteuid():
        raise ValueError('Select a private profile owned by this user (0700).')
    address = str(root / 'h.sock')
    if len(os.fsencode(address)) >= (104 if sys.platform == 'darwin' else 108):
        raise ValueError('Choose a shorter absolute path for the private profile.')
    return address


@contextmanager
def listener(root):
    address = _path(root)
    lock = os.open(root / 'service.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError('This profile is already served. Use the existing socket.') from None
        if os.path.lexists(address):
            if not stat.S_ISSOCK(os.lstat(address).st_mode):
                raise ValueError('A non-socket occupies the service address. Inspect the profile.')
            os.unlink(address)
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.bind(address)
            try:
                os.chmod(address, 0o600)
                sock.listen(32)
                sock.settimeout(.4)
                yield sock
            finally:
                Path(address).unlink(missing_ok=True)
    finally:
        os.close(lock)


def _same_user(sock):
    if hasattr(socket, 'SO_PEERCRED'):
        return struct.unpack('3i', sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))[1] == os.geteuid()
    if sys.platform == 'darwin':
        # LOCAL_PEERCRED returns xucred: version, effective uid, group count, groups.
        return struct.unpack_from('II', sock.getsockopt(0, 1, 128))[1] == os.geteuid()
    raise ValueError('Peer credential checks are unavailable on this OS. Do not enable the socket.')


def _wire_args(op, args):
    if not isinstance(op, str) or not isinstance(args, dict):
        raise ValueError('Supply a named operation and argument object.')
    if (private_fields(op, args)
            or (op.startswith('secret.') and args.keys() & {'value', 'value_b64', 'recovery_passphrase',
                                                            'plaintext', 'service_account_token'})
            or (op.startswith('recovery.') and args.keys() & {'key', 'control_key'})):
        raise ValueError('Omit secret values and keys. Use the local CLI for private input.')


def request(root, op, args, *, instance=None, timeout=_DEFAULT):
    _wire_args(op, args)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(_RPC_TIMEOUT if timeout is _DEFAULT else timeout)
        address = _path(root)
        if not stat.S_ISSOCK(os.lstat(address).st_mode):
            raise ValueError('Start the local MAVEN service for this profile.')
        sock.connect(address)
        if not _same_user(sock):
            raise ValueError('Unexpected runtime account. Check the profile.')
        packet = encode(dict(protocol=PROTOCOL, instance=instance, op=op, args=args))
        try:
            sock.sendall(packet)
            del packet
            # Collector waves, sleep recovery and mail batches share one response. A
            # client deadline cannot cancel the submitted work or make replay safe.
            if op in _LONG and timeout is _DEFAULT:
                sock.settimeout(None)
            reply = receive(sock)
            if reply.get('protocol') != PROTOCOL or (instance and instance != reply.get('instance')):
                raise ValueError('Runtime changed. Inspect the original operation before reconnecting.')
            if 'error' not in reply and 'result' not in reply:
                raise ValueError('Incomplete local response. Inspect the operation before retrying.')
        except (OSError, ValueError, KeyboardInterrupt):
            if op in _LONG:
                raise OutcomeUnknown(op) from None
            raise
        if 'error' in reply:
            raise ValueError(reply['error'])
        return reply['result']


def _dispatch(runtime, message):
    if message.get('protocol') != PROTOCOL or message.get('instance') not in (None, runtime.instance):
        raise ValueError('Unsupported protocol or changed instance. Reconnect before submitting work.')
    op, args = message['op'], message['args']
    _wire_args(op, args)
    if op == 'ui.ticket':
        if runtime.background.get('ui') != 'started':
            raise ValueError('Start with --ui and verify the native connection first.')
        from .ui import ticket
        if not isinstance(args, dict) or args.keys() - {'scope', 'project_id'}:
            raise ValueError('Choose a native view scope.')
        return ticket(runtime.root, **args)
    # _serve_one authenticated this local account. Agent operations keep
    # their own fixed surface and never acquire owner write permissions.
    return runtime.dispatch(op, args, channel='local' if op.startswith('agent.') else 'owner')


def _serve_one(runtime, client):
    header = {'protocol': PROTOCOL, 'instance': runtime.instance}
    with client:
        client.settimeout(30)
        if not _same_user(client):
            return
        try:
            result = _dispatch(runtime, receive(client))
            packet = encode(dict(header, result=result))
        except (UnicodeError, json.JSONDecodeError, TypeError, KeyError, OverflowError, RecursionError):
            packet = encode(dict(header, error='Invalid request. Check operation, inputs and required fields.'))
        except ValueError as exc:
            packet = encode(dict(header, error=str(exc)[:400] or 'Invalid input. Review the request.'))
        except (OSError, sqlite3.Error, ImportError, RuntimeError):
            packet = encode(dict(header, error='Capability unavailable. Check dependencies and inspect the original receipt before retrying.'))
        except Exception:
            # A connector failure must not print provider responses or kill the service.
            runtime.background['last_failure'] = 'unexpected_handler_failure'
            packet = encode(dict(header, error='Handler stopped. Inspect the original receipt; do not replay.'))
        try:
            client.sendall(packet)
        except OSError:
            pass  # Disconnected callers must inspect the original receipt, not replay.


def _schedule(runtime):
    from contextlib import closing
    from . import effects, recovery
    with closing(runtime.open(runtime.root)) as store:
        while not runtime.stop.is_set():
            try:
                if store.list(kind=effects.KIND_WORKFLOW) and not recovery.held(store, capability='jobs'):
                    effects.tick(store)
            except (ValueError, KeyError, TypeError, OSError, sqlite3.Error, RuntimeError):
                runtime.background['scheduler'] = 'held: inspect workflow exceptions and pending receipts'
            else:
                runtime.background['scheduler'] = 'started'
            runtime.stop.wait(15)


def serve(runtime, *, ui=False, ready=None, services=None):
    threads = []
    slots = threading.BoundedSemaphore(24)

    def start(name, target):
        def run():
            runtime.background[name] = 'started'
            try:
                target()
            except Exception:
                runtime.background[name] = 'failed: check capabilities and restart this service'
            else:
                runtime.background[name] = 'stopped'
        thread = threading.Thread(target=run, name=name, daemon=True)
        threads.append(thread)
        thread.start()

    def process(client):
        try:
            _serve_one(runtime, client)
        finally:
            slots.release()

    with listener(runtime.root) as sock, concurrent.futures.ThreadPoolExecutor(max_workers=12) as pool:
        try:
            from . import capture, daemon, discussion, effects, sync
            from contextlib import closing
            # Only the process which actually holds the profile lock may recover interrupted work.
            with closing(runtime.open(runtime.root)) as store:
                from .recovery import held
                if not held(store, capability='jobs'):
                    effects.handle(store, 'effect.reconcile_local', {})
            start('exchange', lambda: sync.run(runtime.root, runtime.stop))
            start('scheduler', lambda: _schedule(runtime))
            start('capture', lambda: capture.background(runtime))
            # The installed collector revalidates local opt-in and provider pins on every run.
            # The Inbox Reviewer outlives the click that queued a conversation.
            for name, prefix in (('collection', 'collect'), ('reviewer', 'reviewer')):
                work = getattr(runtime.extensions.get(prefix), 'background', None)
                if work is not None:
                    start(name, lambda work=work: work(runtime.root, runtime.stop))
            # A slow or offline machine must not delay a session on this one.
            start('discussions', lambda: discussion.background(runtime))
            start('remote_discussions', lambda: discussion.background(runtime, remote=True))
            if os.environ.get('MAVEN_DAEMON_LOG_DIR'):
                start('daemon_logs', lambda: daemon.run_log_maintenance(runtime.root, runtime.stop))
            if ui:
                from .ui import serve as ui_serve
                start('ui', lambda: ui_serve(runtime.root, runtime.ui_call, runtime.stop))
            for name, fn in (services or {}).items():
                start(name, fn)
            if ready:
                ready(runtime.status())
            while not runtime.stop.is_set():
                try:
                    client, _ = sock.accept()
                except TimeoutError:
                    continue
                except OSError as exc:
                    if exc.errno != errno.EINTR:
                        raise
                    continue
                if slots.acquire(blocking=False):
                    pool.submit(process, client)
                else:
                    client.close()
        finally:
            runtime.stop.set()
            for thread in threads:
                thread.join(timeout=3)
