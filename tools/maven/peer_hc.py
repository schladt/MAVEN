"""Bounded Herdr JSON-RPC carrier. No shell, terminal, fallback address or remote source code."""
from contextlib import contextmanager
import base64
import json
import os
from pathlib import Path
import select
import shutil
import subprocess
import time

from .peer_transport import MAX_BATCH


LIMIT = MAX_BATCH + 512
MAX_EXEC_TIMEOUT = 600  # Herdr machine.exec limit in seconds.
_FRAME = 8 * 1024 * 1024


def _check(ok):
    if not ok:
        raise ValueError('Unverified Herdr response; check the pinned machine and installed receiver')


def _rpc(process, stop):
    # One connection for the entire bounded burst. Bound writes as well as reads:
    # a disconnected core can stop draining stdin halfway through a large event.
    src, dst = process.stdout.fileno(), process.stdin.fileno()
    os.set_blocking(src, False)
    os.set_blocking(dst, False)
    serial = 0

    def call(method, **params):
        nonlocal serial
        serial += 1
        request = dict(jsonrpc='2.0', id=serial, method=method, params=params)
        raw = memoryview((json.dumps(request, separators=(',', ':')) + '\n').encode())
        _check(len(raw) <= _FRAME)
        budget = 10
        if method == 'machine.exec':
            timeout = params.get('timeout', 60)
            _check(type(timeout) is int and 0 < timeout <= MAX_EXEC_TIMEOUT)
            budget = timeout + 15  # Allow the remote result to arrive after its command deadline.
        deadline = time.monotonic() + budget
        buf = bytearray()
        while True:
            if stop is not None and stop.is_set():
                raise ValueError('Herdr exchange interrupted')
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError('Herdr exchange timed out')
            ready, writable, _ = select.select([] if raw else [src], [dst] if raw else [], [], min(0.5, left))
            if writable:
                n = os.write(dst, raw)
                _check(n > 0)
                raw = raw[n:]
            if ready:
                chunk = os.read(src, 65536)
                _check(chunk and len(buf) + len(chunk) <= _FRAME)
                buf.extend(chunk)
                if b'\n' in chunk:
                    _check(buf.endswith(b'\n'))
                    break
        reply = json.loads(buf)
        _check(isinstance(reply, dict) and type(reply.get('id')) is int and reply['id'] == serial
               and 'error' not in reply and isinstance(reply.get('result'), dict))
        return reply['result']

    return call


class Disconnected(ValueError):
    """The local core answered, but the named peer is not currently verified."""


def connected(call, route, remote_core):
    machines = call('machine.list').get('machines')
    _check(isinstance(machines, list) and all(isinstance(m, dict) for m in machines))
    rows = [m for m in machines if m.get('name') == route]
    if len(rows) != 1 or rows[0].get('id') != remote_core or rows[0].get('state') != 'connected':
        raise Disconnected('Pinned Herdr machine unavailable')


@contextmanager
def channel(local_core, stop=None):
    binary = Path.home() / '.local/bin/hc'
    if not binary.is_file():
        binary = shutil.which('hc')
    _check(binary and os.path.isabs(binary))
    env = {k: v for k, v in os.environ.items() if not k.startswith(('OP_', 'AWS_'))}
    with subprocess.Popen([binary, 'connect'], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, bufsize=0, env=env) as child:
        try:
            call = _rpc(child, stop)
            hello = call('hello', generation=1)
            _check(hello.get('generation') == 1 and isinstance(hello.get('core'), dict)
                   and hello['core'].get('id') == local_core)
            yield call
        finally:
            child.kill()


def _run(call, route, module, *args, payload, timeout):
    """Run the peer's own installed module. Its argv and output are never a shell."""
    _check(0 < len(payload) <= LIMIT)
    result = call('machine.exec', on=route['route'], timeout=timeout,
                  argv=[route['remote_python'], '-IB', '-m', module, *args],
                  env={'OP_SERVICE_ACCOUNT_TOKEN': '', 'OP_CONNECT_HOST': '', 'OP_CONNECT_TOKEN': ''},
                  input=base64.b64encode(payload).decode('ascii'))
    raw = result.get('stdout')
    _check(type(result.get('code')) is int and result['code'] == 0 and result.get('signal') is None
           and result.get('timed_out') is False and result.get('truncated') is False
           and isinstance(raw, str) and 0 < len(raw) <= 4 * ((LIMIT + 2) // 3))
    data = base64.b64decode(raw, validate=True)
    _check(0 < len(data) <= LIMIT)
    return data


def exchange(call, route, payload):
    return _run(call, route, 'tools.maven.peer_herdr', 'receive', route['remote_root'], payload=payload, timeout=90)


def request(call, route, op, args):
    """One operation on the peer's own running service."""
    result = json.loads(_run(call, route, 'tools.maven.cli', '--root', route['remote_root'], 'call', op,
                             payload=json.dumps(args).encode(), timeout=10))
    _check(isinstance(result, dict))
    return result
