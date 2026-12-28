"""On-demand, read-only versions across enrolled Herdr routes. Never run commands from a UI request."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from functools import lru_cache
import json
from pathlib import Path
import re
import shutil
import socket
import subprocess
import time

from . import peer_hc, peer_herdr, peer_identity


@lru_cache(maxsize=1)
def _hosts(minute):
    # Machine names are display hints only. Resolve configured hosts even when offline,
    # without polling a peer or starting a stopped Herdr core on every snapshot.
    hc = Path.home() / '.local/bin/hc'
    binary = str(hc) if hc.is_file() else shutil.which('hc')
    if not binary:
        return {}
    try:
        def read(*args):
            return json.loads(subprocess.check_output([binary, *args, '--json'], timeout=1,
                                                      stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
        core = read('server', 'status')['core']['id']
        return {(core, row['id']): row['host'] for row in read('machine', 'ls')['machines']
                if isinstance(row.get('host'), str) and re.fullmatch(r'[\w.-]{1,253}', row['host'])}
    except (OSError, subprocess.SubprocessError, KeyError, TypeError, ValueError):
        return {}


def machine_names(store):
    names = {store.device_id: socket.gethostname()}
    for peer, raw, receiver in store.db.execute('SELECT peer, review, receiver FROM hm_herdr'):
        route = json.loads(raw)
        host = _hosts(int(time.monotonic() // 60)).get((route['local_core'], route['remote_core']))
        if host or not receiver:
            names[peer] = host or route['route']
    return names


class _Deadline:
    def __init__(self):
        self.end = time.monotonic() + 12

    def is_set(self):
        return time.monotonic() >= self.end


def _probe(route, deadline):
    """Request the receiver's local report only; it cannot fan out again."""
    with peer_hc.channel(route['local_core'], deadline) as call:
        peer_hc.connected(call, route['route'], route['remote_core'])
        reply = call('machine.exec', on=route['route'], timeout=10,
                     env={'OP_SERVICE_ACCOUNT_TOKEN': '', 'OP_CONNECT_HOST': '', 'OP_CONNECT_TOKEN': ''},
                     argv=[route['remote_python'], '-IB', '-m', 'tools.maven.cli', '--root',
                           route['remote_root'], 'call', 'ui.versions.local'])
    if (reply.get('code') != 0 or reply.get('signal') or reply.get('timed_out') is not False
            or reply.get('truncated') is not False):
        raise ValueError('No complete version report')
    report = json.loads(reply['stdout'])
    if (not isinstance(report, dict) or report.get('device_id') != route['peer_id']
            or not all(isinstance(report.get(k), list) for k in ('skills', 'projects', 'sessions', 'issues'))):
        raise ValueError('Unexpected machine report')
    return report


def _remote(route, name, deadline):
    try:
        return dict(_probe(route, deadline), state='online', local=False)
    except peer_hc.Disconnected:
        state = 'offline'
    except (KeyError, ValueError, TypeError, OSError, subprocess.SubprocessError):
        state = 'unavailable'
    return dict(device_id=route['peer_id'], name=name, state=state, local=False)


def report(store, status, *, local_only=False):
    from .version_inventory import local_report
    if local_only:
        return local_report(store, status)
    names = machine_names(store)
    hosts = []
    routes = []
    for peer in peer_identity.peers(store):
        device = peer['device_id']
        if peer['revoked']:
            continue
        name = names.get(device) or 'Device ' + device[:8]
        try:
            route, _ = peer_herdr._launch_route(store, device, False)
        except (ValueError, KeyError, TypeError):
            hosts.append(dict(device_id=device, name=name, state='no_route', local=False))
        else:
            routes.append((route, name))
    # Keep all SQLite reads on the dispatch thread and all transport outside transactions.
    deadline = _Deadline()
    with ThreadPoolExecutor(max_workers=4) as executor:
        jobs = [executor.submit(_remote, route, name, deadline) for route, name in routes]
        hosts.insert(0, dict(local_report(store, status), local=True, state='online'))
        hosts.extend(job.result() for job in jobs)
    return dict(machines=hosts, checked_at=datetime.now(timezone.utc).isoformat(timespec='seconds'))
