"""Assignment-bound supervision. Fleet retains launch authority and terminal ownership."""
from __future__ import annotations

from collections import Counter
from importlib import metadata
import os
import platform
import shutil
import sqlite3
import time

from .portfolio import digest, required, uid

ACTIVE = {'reserved', 'running', 'blocked', 'delivered', 'intervention'}
PIN = ('machine', 'terminal', 'terminal_created_at', 'launch_id', 'session_id')


def _pin(values):
    result = {k: values[k] for k in PIN}
    for key in ('machine', 'terminal', 'launch_id', 'session_id'):
        required(result[key], key)
    if type(result['terminal_created_at']) is not int or result['terminal_created_at'] <= 0:
        raise ValueError('Obtain the native terminal birth time before binding work.')
    return result


def _turn(args):
    turn = args['turn']
    if type(turn) is not int or turn < 0:
        raise ValueError('Read the native turn number.')
    return turn


def _cost(args, field):
    value = args.get(field)
    if value is not None and (type(value) is not int or value < 0):
        raise ValueError('Specify nonnegative integer usage or omit unknown usage.')
    return value


def _capacity(store, items, project):
    budgets = store.get(project, 'capacity', store.device_id)
    limits = budgets['data'] if budgets else {'max_workers': 6, 'pause': False}
    local = [r['data'] for r in items if r['data']['device'] == store.device_id]
    active = [row for row in local if row['state'] in ACTIVE]
    lifetime = sum(row.get('cost_micros') or 0 for row in local)
    reason = None
    if limits.get('pause'):
        reason = 'owner_pause'
    elif len(active) >= limits['max_workers']:
        reason = 'worker_limit'
    elif limits.get('max_cost_micros') is not None and lifetime >= limits['max_cost_micros']:
        reason = 'budget'
    elif limits.get('quota_left') == 0:
        reason = 'quota'
    return {'active': len(active), 'available': 0 if reason else limits['max_workers'] - len(active),
            'hold': reason, 'limits': limits, 'known_cost_micros': lifetime,
            'usage_unknown': sum(r.get('cost_micros') is None for r in local)}


def _status(store):
    usage = shutil.disk_usage(store.root)
    installed = {}
    for package in ('maven-cloud-memory', 'cryptography', 'keyring', 'websockets'):
        try:
            installed[package] = metadata.version(package)
        except metadata.PackageNotFoundError:
            installed[package] = None
    return {'device_id': store.device_id, 'os': platform.system(), 'arch': platform.machine(),
            'sqlite': sqlite3.sqlite_version, 'cpu_count': os.cpu_count(), 'free_bytes': usage.free,
            'schema': store.db.execute('SELECT version FROM hm_profile WHERE singleton=1').fetchone()[0],
            'database_bytes': (store.root / 'maven.sqlite3').stat().st_size,
            'installed': installed, 'native': {n: {'discoverable': bool(shutil.which(n)), 'readiness': 'unverified'}
                                               for n in ('hc', 'herdr-app', 'omp', 'agy')},
            'work': dict(Counter(r['data']['state'] for r in store.list(kind='assignment'))),
            'sequence': store.sequence(), 'observed': int(time.time())}


def handle(store, op, args):
    pid = args.get('project_id')
    if op == 'workforce.list':
        items = store.list(pid, 'assignment')
        return {'items': items, 'capacity': _capacity(store, items, pid) if pid else None}
    uid(pid)
    if not store.get(pid, 'project', pid):
        raise ValueError('Select a known project.')
    request = required(args.get('request_id'), 'request_id')
    with store.transaction():
        if op == 'workforce.capacity':
            maximum = args['max_workers']
            if type(maximum) is not int or not 1 <= maximum <= 6 or type(args.get('pause', False)) is not bool:
                raise ValueError('Set a positive limit up to six and a Boolean pause.')
            data = {'max_workers': maximum, 'pause': args.get('pause', False),
                    'max_cost_micros': _cost(args, 'max_cost_micros'), 'quota_left': _cost(args, 'quota_left')}
            return store.put(pid, 'capacity', store.device_id, data, expected=args.get('expected'), request_id=request)
        key = uid(args['assignment_id'])
        pin = _pin(args['pin'])
        turn = _turn(args)
        if op == 'workforce.assign':
            records = store.list(kind='assignment')
            cap = _capacity(store, [r for r in records if r['project_id'] == pid], pid)
            if cap['hold']:
                raise ValueError('Assignment held: ' + cap['hold'] + '. Review capacity before delegating.')
            if args['harness'] not in ('omp', 'agy'):
                raise ValueError('Select a supported native harness.')
            if not store.get(pid, 'task', args['task_id']):
                raise ValueError('Select the project task before binding a worker.')
            for record in records:
                row = record['data']
                same_terminal = all(row['pin'][k] == pin[k] for k in ('machine', 'terminal', 'terminal_created_at'))
                if same_terminal and (row['state'] in ACTIVE or (row['pin'] == pin and row['last_turn'] > turn)):
                    raise ValueError('Worker still occupied or has a newer turn. Inspect the exact assignment.')
                if record['project_id'] == pid and row['state'] in ACTIVE and row['scope'] == args['scope']:
                    raise ValueError('Scope already assigned. Integrate prior work before reassignment.')
            data = {'pin': pin, 'device': store.device_id, 'issued_turn': turn, 'last_turn': turn,
                    '_scope': {'records': [{'project_id': pid, 'kind': 'task', 'id': args['task_id']}]},
                    'harness': args['harness'], 'scope': required(args['scope'], 'scope'),
                    'task_id': args['task_id'], 'state': 'reserved', 'model': required(args['model'], 'model'),
                    'brief_digest': digest(required(args['brief'], 'brief'))}
        else:
            record = store.get(pid, 'assignment', key)
            if not record or record['revision'] != args.get('expected'):
                raise ValueError('Reload the exact assignment and revision.')
            data = dict(record['data'])
            if data['pin'] != pin or data['device'] != store.device_id or turn < data['last_turn']:
                raise ValueError('Stale terminal identity, owner device or turn. Do not redirect input.')
            if data['state'] not in ACTIVE:
                raise ValueError('Assignment closed. Use a new assignment for new work.')
            if op == 'workforce.observe':
                status = args['status']
                if status not in ('running', 'blocked', 'delivered') or data['state'] in ('intervention', 'delivered'):
                    raise ValueError('Inspect the native state and release any takeover first.')
                if turn <= data['issued_turn'] or args.get('brief_digest') != data['brief_digest']:
                    raise ValueError('No post-brief activity proven for this assignment.')
                if status == 'delivered':
                    data['summary'] = required(args.get('summary'), 'handback summary')
                    data['artifacts'] = args.get('artifacts', [])
                data['state'] = status
                for field in ('cost_micros', 'tokens'):
                    if field in args:
                        data[field] = _cost(args, field)
            elif op == 'workforce.takeover':
                data['state'] = 'intervention'
            elif op == 'workforce.release' and data['state'] == 'intervention':
                data['state'] = 'reserved'
                data['issued_turn'] = turn
            elif op == 'workforce.accept' and data['state'] == 'delivered' and turn == data['last_turn']:
                data['verification'] = required(args.get('verification'), 'verified result')
                data['state'] = 'accepted'
            elif op == 'workforce.cancel':
                data['disposition'] = required(args.get('disposition'), 'verified native disposition')
                data['state'] = 'cancelled'
            else:
                raise ValueError('Check delivery and review the exact worker before changing state.')
            data['last_turn'] = turn
        data['observed'] = int(time.time())
        return store.put(pid, 'assignment', key, data, expected=args.get('expected'), request_id=request)
