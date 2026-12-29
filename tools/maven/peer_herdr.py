"""Signed record-only routes between two already enrolled devices."""
from __future__ import annotations

from contextlib import closing, nullcontext
from hashlib import sha256
import json
from pathlib import Path
import re
import sqlite3
import sys
import time
from uuid import UUID, uuid4

from . import peer_hc, peer_identity as identity, peer_stream, peer_transport, peer_wake
from .peer_revision import canonical, digest


SCHEMA = '''CREATE TABLE IF NOT EXISTS hm_herdr(
    peer TEXT PRIMARY KEY, configuration TEXT NOT NULL UNIQUE, review TEXT NOT NULL, signature TEXT NOT NULL,
    receiver INTEGER NOT NULL, due REAL NOT NULL DEFAULT 0, watermark INTEGER NOT NULL DEFAULT -1,
    failures INTEGER NOT NULL DEFAULT 0, verified REAL, error TEXT);'''
_FIELDS = {'peer_id', 'local_core', 'remote_core', 'route', 'receiver', 'remote_python', 'remote_root', 'interval'}


def _require(ok, message='Herdr route evidence changed; review this device and its enrolled peer'):
    if not ok:
        raise ValueError(message)


def receiver_python(remote_python: str) -> str:
    """Only an installed release pin implies the current slot of that same prefix."""
    path = Path(remote_python)
    if (path.parts[-3:] == ('venv', 'bin', 'python') and path.parts[-5:-4] == ('releases',)
            and path.is_absolute() and '..' not in path.parts and str(path) == remote_python):
        return str(path.parents[4] / 'current/venv/bin/python')
    return remote_python


def _receiver_venv(path, *, installed=False):
    # Resolve directories, never the python leaf: distinct virtualenvs commonly
    # symlink that leaf to the very same system interpreter.
    venv = path.parent.parent
    if path.parts[-4:] == ('current', 'venv', 'bin', 'python'):
        current = venv.parent
        release = current.resolve(strict=True)
        _require(current.is_symlink() and release.parent == current.parent / 'releases',
                 'Receiver current must point to an installed release under this prefix')
        venv = release / 'venv'
        installed = True
    _require(sys.executable in (str(path), str(venv / 'bin' / path.name)),
             'Receiver interpreter differs from this installation')
    if installed:
        _require(path.parent.resolve(strict=True) == venv / 'bin'
                 and Path(sys.prefix).resolve(strict=True) == venv
                 and (venv / 'pyvenv.cfg').is_file()
                 and Path(__file__).resolve(strict=True).is_relative_to(venv),
                 'Receiver virtualenv or module is outside the active release')
    return venv


def _proof(store, args, *, wake=True):
    from . import activation
    peer_stream.require_exchange(store)
    peer = args['peer_id']
    remote = identity.trusted(store, peer)
    local = identity._public(store.device_id, identity._local_pin(store))
    for public in (local, remote):
        identity._validate(public, public['fingerprint'])
        _require(not store.revoked(public['device_id']))
    binding = None
    if activation.managed(store):
        activation.guard(store, 'peer.listen' if args['receiver'] else 'peer.sync', {'peer_id': peer})
        candidate, state, _ = activation._load(store)
        _require(candidate['peer_id'] == peer and state['pins'] == {
            'local': local['fingerprint'], 'remote': remote['fingerprint']})
        binding = candidate['binding']
    proof = dict(**args, device_id=store.device_id, local_root=str(store.root), local_pin=local['fingerprint'],
                 remote_pin=remote['fingerprint'], authority=binding, purpose='herdr-direct-records-v1')
    if wake:
        proof['wake'] = 'herdr-signed-opaque-v1'
    return proof


def _installed(store, peer):
    # Exclude mutable liveness and receipt fields from the compare-and-swap.
    return store.db.execute('SELECT configuration,review,signature,receiver FROM hm_herdr WHERE peer=?',
                            (peer,)).fetchone()


def _review(store, args):
    _require(isinstance(args, dict))
    _require(not store.db.in_transaction, 'End the transaction before verifying Herdr')
    args = {'interval': 60, **args}
    _require(args.keys() == _FIELDS and type(args['receiver']) is bool
             and type(args['interval']) is int and 10 <= args['interval'] <= 300,
             'Specify the exact enrolled pair, receiver, route and 10–300 second idle interval')
    for name in ('local_core', 'remote_core'):
        _require(isinstance(args[name], str) and re.fullmatch('[a-f0-9]{32}', args[name]), 'Expected a Herdr core ID')
    route = args['route']
    _require(args['local_core'] != args['remote_core'] and isinstance(route, str)
             and re.fullmatch('[A-Za-z0-9][A-Za-z0-9_.-]{0,63}', route) and route != 'self',
             'Select a distinct named Herdr machine')
    for name in ('remote_python', 'remote_root'):
        text = args[name]
        _require(isinstance(text, str) and text.isprintable() and len(text) <= 2048 and text.startswith('/')
                 and not text.startswith('//') and '..' not in Path(text).parts and str(Path(text)) == text,
                 'Use exact absolute receiver paths')
    _require(re.fullmatch(r'python(?:3(?:\.\d+)?)?', Path(args['remote_python']).name)
             and Path(args['remote_python']).parent.name == 'bin' and args['remote_root'] != '/',
             'Select the installed receiver interpreter and profile')
    args['remote_python'] = receiver_python(args['remote_python'])
    if args['receiver']:
        _require(args['remote_root'] == str(store.root), 'Receiver profile differs from this installation')
        _receiver_venv(Path(args['remote_python']))
    with store.transaction(write=False):
        review = _proof(store, args)
        prior = _installed(store, args['peer_id'])
    with peer_hc.channel(args['local_core']) as call:
        if not args['receiver']:
            peer_hc.connected(call, route, args['remote_core'])
    return review, prior


def _approval(review, config):
    return canonical(['herdr-route-v1', config, review]).encode()


def setup(store, op, args):
    review, prior = _review(store, args)
    if op == 'peer.herdr.preview':
        return dict(review=review)
    _require(op == 'peer.herdr.configure')
    return _configure(store, review, prior)


def _configure(store, review, prior, *, sole_peer=False):
    config = str(uuid4())
    signature = identity.sign(store, _approval(review, config))
    peer = review['peer_id']
    with store.transaction():
        _require(_installed(store, peer) == prior, 'Route changed during configuration')
        if sole_peer:
            _require(store.db.execute('SELECT device FROM hm_profile WHERE singleton=1').fetchone()[0]
                     == review['device_id'] and
                     store.db.execute('SELECT count(*) FROM hm_identities WHERE NOT revoked').fetchone()[0] == 2,
                     'Enrolled pair changed during configuration')
        _require(_proof(store, {k: review[k] for k in _FIELDS}) == review)
        _require(not store.db.execute('SELECT 1 FROM hm_routes WHERE peer=?', (peer,)).fetchone(),
                 'Disable the existing TCP route before changing carriers')
        store.db.execute('''INSERT INTO hm_herdr(peer,configuration,review,signature,receiver)
                            VALUES(?,?,?,?,?)
        ON CONFLICT(peer) DO UPDATE SET configuration=excluded.configuration,
            review=excluded.review,signature=excluded.signature,receiver=excluded.receiver,
            due=0,failures=0,verified=NULL,error=NULL,watermark=-1''', (peer, config, canonical(review), signature, review['receiver']))
    return dict(enabled=True, peer_id=peer, transport='herdr', configuration=config)


def _authorized(store, peer, receiver, config=None):
    with store.transaction(write=False):
        row = store.db.execute('SELECT * FROM hm_herdr WHERE peer=?', (peer,)).fetchone()
        _require(row and row['receiver'] == int(receiver) and (config is None or row['configuration'] == config))
        review = json.loads(row['review'])
        identity.verify(store, store.device_id, _approval(review, row['configuration']), row['signature'])
        _require(review['peer_id'] == peer and review['receiver'] is receiver
                 and review == _proof(store, {k: review[k] for k in _FIELDS}, wake='wake' in review))
        return review, row['configuration']


def _launch_route(store, peer, receiver, config=None):
    # Derive the command and shared frame/wake binding only after verification.
    # The original signed evidence, configuration and receipts stay intact.
    route, config = _authorized(store, peer, receiver, config)
    route['remote_python'] = receiver_python(route['remote_python'])
    return route, config


def _link(route):
    # Both independently signed local reviews must describe the very same link.
    endpoints = [(route['local_core'], route['device_id'], route['local_pin']),
                 (route['remote_core'], route['peer_id'], route['remote_pin'])]
    if route['receiver']:
        endpoints.reverse()
    return digest([route['purpose'], endpoints, route['route'], route['remote_python'], route['remote_root']])


def _frame(route, request, sealed):
    return canonical(['herdr-frame-v1', _link(route), request, sha256(sealed).hexdigest()]).encode()


def _outgoing(store, route, config, request=None):
    peer = route['peer_id']
    batch = peer_stream.outbound(store, peer)
    sealed = identity.seal(store, peer, peer_transport.encode_batch(batch))
    signature = identity.sign(store, _frame(route, request, sealed))
    packet = UUID(store.device_id).bytes + signature.encode('ascii') + sealed
    with store.transaction():
        _authorized(store, peer, route['receiver'], config)
        peer_stream.authorize(store, peer, batch)
    return packet, bool(batch['events'] or batch['more'])


def _incoming(store, route, config, packet, request=None):
    peer = route['peer_id']
    _require(104 < len(packet) <= peer_hc.LIMIT and packet[:16] == UUID(peer).bytes)
    sealed = packet[104:]
    identity.verify(store, peer, _frame(route, request, sealed), packet[16:104].decode('ascii'))
    batch = peer_transport.decode_batch(identity.unseal(store, peer, sealed))
    with store.transaction():
        _authorized(store, peer, route['receiver'], config)
        result = peer_stream.ingest(store, peer, batch)
        _require(not (result.get('stale') or result.get('replayed') or result.get('refused')),
                 'Unexpected peer receipt; reconnect to resume from verified positions')
    return bool(batch['events'] or batch['more'])


def receive(store, packet):
    """Accept just one authenticated direct exchange. No command dispatch."""
    _require(104 < len(packet) <= peer_hc.LIMIT)
    peer = str(UUID(bytes=packet[:16]))
    route, config = _launch_route(store, peer, True)
    _receiver_venv(Path(route['remote_python']))
    with peer_hc.channel(route['local_core']):
        _incoming(store, route, config, packet)
        watermark = store.sequence()
        reply, _ = _outgoing(store, route, config, sha256(packet).hexdigest())
        changed = store.db.execute('''UPDATE hm_herdr SET verified=?,error=NULL,failures=0,watermark=?
                                      WHERE peer=? AND configuration=?''', (time.time(), watermark, peer, config))
        _require(changed.rowcount == 1)
        return reply


def _burst(store, row, stop, channel):
    peer, config = row['peer'], row['configuration']
    route, _ = _launch_route(store, peer, False, config)
    with nullcontext(channel) if channel else peer_hc.channel(route['local_core'], stop) as call:
        deadline = time.monotonic() + 15
        for _ in range(16):
            if stop is not None and stop.is_set():
                raise ValueError('Exchange interrupted')
            peer_hc.connected(call, route['route'], route['remote_core'])
            # Sample before building the last packet. A concurrent change after
            # this point must wake the dialer even if both packets were empty.
            watermark = store.sequence()
            packet, sent = _outgoing(store, route, config)
            reply = peer_hc.exchange(call, route, packet)
            peer_hc.connected(call, route['route'], route['remote_core'])
            received = _incoming(store, route, config, reply, sha256(packet).hexdigest())
            if not (sent or received):
                return False, route['interval'], watermark
            if time.monotonic() >= deadline:
                break
        return True, 1, watermark


def _probe(store, row, watches, stop):
    peer, config = row['peer'], row['configuration']
    passive = bool(row['receiver'])
    watermark = store.sequence()
    if passive and row['watermark'] == watermark:
        return False
    if config not in watches:
        watches[config] = peer_wake.Watch()
    watch = watches[config]
    if time.monotonic() < watch.next_poll:
        return False
    try:
        route, _ = _launch_route(store, peer, passive, config)
        if 'wake' not in route:
            return False
        if not passive:
            return watch.poll(store, route, _link(route), stop)
        peer_wake.publish(store, route, _link(route), lambda: _authorized(store, peer, True, config), stop)
        store.db.execute('UPDATE hm_herdr SET watermark=? WHERE configuration=? AND watermark=?',
                         (watermark, config, row['watermark']))
    except (ValueError, OSError, sqlite3.Error, KeyError, RecursionError, TypeError):
        watch.close()
        watch.next_poll = time.monotonic() + 10
    return False


def tick(store, stop, watches=None):
    now = time.time()
    results = []
    rows = store.db.execute('SELECT * FROM hm_herdr ORDER BY due,peer').fetchall()
    if watches is not None:
        for config in watches.keys() - {r['configuration'] for r in rows}:
            watches.pop(config).close()
    for row in rows:
        if stop is not None and stop.is_set():
            break
        peer, config = row['peer'], row['configuration']
        wake = watches is not None and _probe(store, row, watches, stop)
        if row['receiver']:
            continue
        if now < row['due'] <= now + 300:
            if row['watermark'] < 0 and not row['failures']:  # an unexpired in-flight claim
                continue
            if not wake and (row['failures'] or row['watermark'] == store.sequence()):
                continue
        lease = time.time() + 180
        if not store.db.execute('''UPDATE hm_herdr SET due=?,watermark=-1
                WHERE configuration=? AND due=? AND watermark=?''',
                (lease, config, row['due'], row['watermark'])).rowcount:
            continue
        try:
            watch = watches.get(config) if watches else None
            more, delay, watermark = _burst(store, row, stop, watch.call if watch else None)
        except (ValueError, TypeError, OSError, sqlite3.Error, KeyError, RecursionError):
            failures = min(row['failures'] + 1, 10)
            delay = min(300, 2 ** failures)
            state = 'unconfirmed'
            store.db.execute('''UPDATE hm_herdr SET due=?,failures=?,error=?
                WHERE configuration=? AND due=?''',
                (time.time() + delay, failures, 'Check Herdr connection, reviewed pair and network authority', config, lease))
        else:
            state = 'partial' if more else 'exchanged'
            store.db.execute('''UPDATE hm_herdr SET due=?,watermark=?,failures=0,error=NULL,verified=?
                WHERE configuration=? AND due=?''',
                (time.time() + delay, watermark, time.time(), config, lease))
        results.append(dict(peer_id=peer, state=state, retry_in=delay))
    return results


def status(store, peer):
    row = store.db.execute('SELECT * FROM hm_herdr WHERE peer=?', (peer,)).fetchone()
    if not row:
        return {'enabled': False}
    try:
        route, _ = _authorized(store, peer, bool(row['receiver']), row['configuration'])
    except (ValueError, KeyError, TypeError):
        return dict(enabled=False, transport='herdr', verified=False, last_verified=row['verified'],
                    error='Review device trust, route pins and network authority')
    last = row['verified']
    return dict(enabled=True, transport='herdr', route=route['route'], receiver=route['receiver'],
                interval=route['interval'], next_attempt=None if route['receiver'] else row['due'],
                failures=row['failures'], error=row['error'], last_verified=last,
                verified=last is not None and not row['error'] and 0 <= time.time() - last <= 2 * route['interval'],
                wake=route.get('wake'))


def _main():
    from .store import Store
    _require(len(sys.argv) == 3 and sys.argv[1] == 'receive')
    root = Path(sys.argv[2])
    _require(root.is_absolute() and root.resolve(strict=True) == root and (root / 'maven.sqlite3').is_file())
    packet = sys.stdin.buffer.read(peer_hc.LIMIT + 1)
    _require(104 < len(packet) <= peer_hc.LIMIT)
    # Before Store can migrate a schema or retry cleanup, require an existing
    # target and receiver route. The signed review is rechecked on the live DB.
    path = root / 'maven.sqlite3'
    _require(path.resolve(strict=True) == path)
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
        db.execute('PRAGMA trusted_schema=OFF')
        _require(db.execute('SELECT 1 FROM hm_herdr WHERE receiver=1 AND peer=?',
                            (str(UUID(bytes=packet[:16])),)).fetchone())
    with closing(Store(root)) as store:
        sys.stdout.buffer.write(receive(store, packet))


if __name__ == '__main__':
    try:
        _main()
    except (ValueError, OSError, sqlite3.Error, KeyError, TypeError, RecursionError):
        sys.exit('Herdr exchange held; verify local enrollment and authority')
