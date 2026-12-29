"""Device-only peer routes; never accepted from sync, backup or discovery."""
from __future__ import annotations

from contextlib import closing
import sqlite3
import time
from uuid import uuid4

from . import peer_herdr, peer_identity, peer_integrity, peer_transport, recovery


SCHEMA = '''CREATE TABLE IF NOT EXISTS hm_routes(
        peer TEXT PRIMARY KEY, configuration TEXT NOT NULL, host TEXT NOT NULL, port INTEGER NOT NULL,
        server INTEGER NOT NULL, interval INTEGER NOT NULL, due REAL NOT NULL DEFAULT 0,
        failures INTEGER NOT NULL DEFAULT 0, verified REAL, error TEXT);''' + peer_herdr.SCHEMA


def configure(store, peer_id, host, port, server, interval=30):
    host = str(peer_transport._address(host))
    if (type(port) is not int or not 1 <= port <= 65535 or type(server) is not bool
            or type(interval) is not int or not 1 <= interval <= 3600):
        raise ValueError('Choose a private route, TCP port, server flag and interval of 1 to 3600 seconds')
    with store.transaction():
        peer_identity.trusted(store, peer_id)
        if store.db.execute('SELECT 1 FROM hm_herdr WHERE peer=?', (peer_id,)).fetchone():
            raise ValueError('Disable the reviewed Herdr route before changing carriers')
        if server and store.db.execute('SELECT 1 FROM hm_routes WHERE peer<>? AND server AND host=? AND port=?',
                                       (peer_id, host, port)).fetchone():
            raise ValueError('Assign a distinct listener port to each pinned peer')
        store.db.execute('''INSERT INTO hm_routes(peer,configuration,host,port,server,interval)
                            VALUES(?,?,?,?,?,?)
        ON CONFLICT(peer) DO UPDATE SET configuration=excluded.configuration,
            host=excluded.host,port=excluded.port,server=excluded.server,interval=excluded.interval,
            due=0,failures=0,verified=NULL,error=NULL''', (peer_id, str(uuid4()), host, port, server, interval))
        return status(store, peer_id)


def disable(store, peer_id):
    with store.transaction():
        store.db.execute('DELETE FROM hm_routes WHERE peer=?', (peer_id,))
        store.db.execute('DELETE FROM hm_herdr WHERE peer=?', (peer_id,))
        return {'enabled': False}


def status(store, peer_id):
    row = store.db.execute('SELECT * FROM hm_routes WHERE peer=?', (peer_id,)).fetchone()
    if row is None:
        return peer_herdr.status(store, peer_id)
    return dict(enabled=True, host=row['host'], port=row['port'], server=bool(row['server']), interval=row['interval'],
                next_attempt=row['due'], failures=row['failures'], last_verified=row['verified'], error=row['error'])


def tick(store, *, stop_event=None, watches=None):
    """Claim dials before connecting. A listener's bound socket reserves its port."""
    if store.db.in_transaction:
        raise ValueError('Automatic exchange cannot run inside a transaction')
    if recovery.held(store, capability="network"):
        return {'attempts': [], 'held': True}
    if watches is not None and (store.db.execute('SELECT 1 FROM hm_herdr LIMIT 1').fetchone()
                                or peer_integrity.failed(store)):
        peer_integrity.step(store)
    if peer_integrity.failed(store):
        return {'attempts': [], 'held': True}
    now = time.time()
    results = peer_herdr.tick(store, stop_event, watches)
    for route in store.db.execute('SELECT * FROM hm_routes WHERE due<=? OR due>? ORDER BY due,peer',
                                  (now, now + 3600)).fetchall():
        if stop_event is not None and stop_event.is_set():
            break
        peer, config = route['peer'], route['configuration']
        server = bool(route['server'])
        due = route['due']
        if not server:
            due = time.time() + 15
            if not store.db.execute('UPDATE hm_routes SET due=? WHERE configuration=? AND due=?',
                                    (due, config, route['due'])).rowcount:
                continue
        try:
            with peer_transport.connection(store, peer, route['host'], route['port'],
                                           server=server, timeout=5) as (wire, end):
                # A route may have been disabled/replaced while waiting. Claim
                # the server only after a pinned connection actually arrived.
                if server:
                    due = time.time() + 15
                    if not store.db.execute('UPDATE hm_routes SET due=? WHERE configuration=? AND due=?',
                                            (due, config, route['due'])).rowcount:
                        continue
                result = peer_transport._transfer(wire, end, store, peer, server)
        except peer_transport.IdleListener:
            # No failed handshake and no peer observation. Preserve any real
            # error until success, and leave the WAL untouched while offline.
            results.append(dict(peer_id=peer, state='idle', retry_in=1))
            continue
        except (ValueError, OSError, sqlite3.Error) as exc:
            failures = min(route['failures'] + 1, 10)
            delay = min(300, 2 ** failures)
            reason = str(exc) if isinstance(exc, ValueError) else 'Check local storage and connection'
            store.db.execute('UPDATE hm_routes SET due=?,failures=?,error=? WHERE configuration=? AND due=?',
                             (time.time() + delay, failures, reason[:200], config, due))
            results.append(dict(peer_id=peer, state='unconfirmed', retry_in=delay))
        else:
            delay = 1 if result['more'] or route['server'] else route['interval']
            store.db.execute('UPDATE hm_routes SET due=?,failures=0,error=NULL,verified=? WHERE configuration=? AND due=?',
                             (time.time() + delay, time.time(), config, due))
            results.append(dict(peer_id=peer, state='partial' if result['more'] else 'exchanged', retry_in=delay))
    return {'attempts': results}


def run(root, stop_event):
    from .store import Store
    watches = {}
    with closing(Store(root)) as store:
        try:
            while not stop_event.is_set():
                result = tick(store, stop_event=stop_event, watches=watches)
                if result.get('held'):
                    for watch in watches.values():
                        watch.close()
                    watches.clear()
                    stop_event.wait(2)
                    continue
                due = store.db.execute('''SELECT min(due) FROM (
                    SELECT due FROM hm_routes UNION ALL SELECT due FROM hm_herdr WHERE receiver=0)''').fetchone()[0]
                minimum = 1 if any(a['state'] == 'idle' for a in result['attempts']) else 0.1
                stop_event.wait(2 if due is None else min(2, max(minimum, due - time.time())))
        finally:
            for watch in watches.values():
                watch.close()
