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


def console_fields(op, args):
    """These inputs come only from the dedicated foreground console, never over IPC."""
    if op in ('secret.native.set', 'secret.native.rotate', 'secret.1password.set_service_token',
              'secret.os_store.put_local'):
        return ('value',)
    if op in ('migration.rollback.export', 'migration.rollback.verify_supplement'):
        return ('supplement_key',)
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


def request(root, op, args, *, instance=None, timeout=35, review=False):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout)
        address = _path(root)
        if not stat.S_ISSOCK(os.lstat(address).st_mode):
            raise ValueError('Start the local MAVEN service for this profile.')
        sock.connect(address)
        if not _same_user(sock):
            raise ValueError('Unexpected runtime account. Check the profile.')
        sock.sendall(encode(dict(protocol=PROTOCOL, instance=instance, op=op, args=args, review=review)))
        reply = receive(sock)
        if reply.get('protocol') != PROTOCOL or (instance and instance != reply.get('instance')):
            raise ValueError('Runtime changed. Inspect the original operation before reconnecting.')
        if 'error' in reply:
            raise ValueError(reply['error'])
        return reply['result']


def _dispatch(runtime, message, approve):
    if message.get('protocol') != PROTOCOL or message.get('instance') not in (None, runtime.instance):
        raise ValueError('Unsupported protocol or changed instance. Reconnect before submitting work.')
    op, args = message['op'], message['args']
    if not isinstance(op, str) or not isinstance(args, dict):
        raise ValueError('Supply a named operation and argument object.')
    if ((op.startswith('secret.') and args.keys() & {'value', 'value_b64', 'recovery_passphrase'})
            or (op.startswith('recovery.') and args.keys() & {'key', 'control_key'})
            or (op.startswith('migration.') and 'supplement_key' in args)):
        raise ValueError('Omit secret values and keys. Enter them privately at the review console.')
    if op == 'ui.ticket':
        if runtime.background.get('ui') != 'started':
            raise ValueError('Start with --ui and verify the native connection first.')
        from .ui import ticket
        if not isinstance(args, dict) or args.keys() - {'scope', 'project_id'}:
            raise ValueError('Choose a native view scope.')
        return ticket(runtime.root, **args)
    if message.get('review') is True:
        if not approve:
            raise ValueError('Independent approval unavailable. Review on this device.')
        previews = {'effect.approve': ('effect.get', 'preview_digest'), 'inbox.approve': ('inbox.preview', 'preview_digest'),
                    'inbox.reverse_approve': ('inbox.reverse_preview', 'reversal_preview_digest'),
                    'job.activate': ('job.get', 'definition_digest')}
        preview = None
        if op == 'peer.herdr.configure':
            review = {k: v for k, v in args.items() if k != 'preview'}
            preview = runtime.dispatch('peer.herdr.preview', review)
            if not args.get('preview') or args['preview'] != preview['preview']:
                raise ValueError('The Herdr route changed. Review the exact identities and paths again.')
        elif op == 'local_cutover.apply':
            review = {k: v for k, v in args.items() if k != 'review_token'}
            preview = runtime.dispatch('local_cutover.review', review, channel='owner')
            if not args.get('review_token') or args['review_token'] != preview['review_token']:
                raise ValueError('Workspace state changed. Review the local differences again.')
        elif op in previews:
            read, field = previews[op]
            preview = runtime.dispatch(read, args)
            if not args.get(field) or args[field] != preview.get(field):
                raise ValueError('Stale approval. Reload the exact preview.')
            if op == 'effect.approve':
                grant = args.get('grant_id') or preview.get('grant_id')
                if grant:
                    preview['grant'] = runtime.dispatch('effect.grant.get', {
                        'project_id': preview['project_id'], 'grant_id': grant})
        decision = approve(op, args, preview)
        if decision not in (True, 'owner_os_presence'):
            raise ValueError('Independent approval declined. Review on this device.')
        return runtime.dispatch(op, args, channel='owner', verified_presence=decision == 'owner_os_presence')
    return runtime.dispatch(op, args)


def _serve_one(runtime, client, approve):
    header = {'protocol': PROTOCOL, 'instance': runtime.instance}
    with client:
        client.settimeout(30)
        if not _same_user(client):
            return
        try:
            result = _dispatch(runtime, receive(client), approve)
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


def serve(runtime, *, approve=None, ui=False, ready=None, services=None):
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
            _serve_one(runtime, client, approve)
        finally:
            slots.release()

    with listener(runtime.root) as sock, concurrent.futures.ThreadPoolExecutor(max_workers=12) as pool:
        try:
            from . import daemon, effects, sync
            from contextlib import closing
            # Only the process which actually holds the profile lock may recover interrupted work.
            with closing(runtime.open(runtime.root)) as store:
                from .recovery import held
                if not held(store, capability='jobs'):
                    effects.handle(store, 'effect.reconcile_local', {})
            start('exchange', lambda: sync.run(runtime.root, runtime.stop))
            start('scheduler', lambda: _schedule(runtime))
            # The installed collector revalidates local opt-in and provider pins on every run.
            collect = getattr(runtime.extensions.get('collect'), 'background', None)
            if collect is not None:
                start('collection', lambda: collect(runtime.root, runtime.stop))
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
