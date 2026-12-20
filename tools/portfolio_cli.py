"""Manage Nexus projects. Read a single JSON operation from stdin."""
import argparse
import json
import subprocess
import sys
import threading

from tools.memory.boundary import BoundaryError
from tools.memory.client import MemoryClientError
from tools.portfolio import run
from tools.portfolio_workspace import device, LIMIT


def _send(value):
    print(json.dumps(value, separators=(',', ':'), ensure_ascii=False), flush=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('mode', choices=('request', 'device', 'stream'), nargs='?', default='request')
    mode = parser.parse_args(argv).mode
    try:
        raw = sys.stdin.buffer.read(LIMIT)
        if len(raw) >= LIMIT:
            raise ValueError('Input exceeds the project request limit')
        body = json.loads(raw)
        if mode == 'device':
            result = {'machine_id': body['machine_id'], 'method': body['method'], 'result': device(body)}
        elif mode == 'stream':
            lock = threading.Lock()

            def progress(update):
                with lock:
                    _send({'progress': update})

            result = {'result': run(body, progress=progress)}
        else:
            result = run(body)
        _send(result)
        return 0
    except (BoundaryError, MemoryClientError, ValueError, OSError, KeyError, TypeError, subprocess.TimeoutExpired) as error:
        reason = getattr(error, 'code', None) or (str(error) if isinstance(error, ValueError) else 'Check operation, workspace and installation')
        failure = {'error': reason, 'status': 'failed'}
        if mode == 'device' and isinstance(error, MemoryClientError):
            failure.update(code=error.code, detail=error.detail)
        _send(failure)
        return 2


if __name__ == '__main__':
    sys.exit(main())
