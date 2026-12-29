"""Daily, restartable local revision sweep, independent of peer availability."""
from __future__ import annotations

import json
import time

from . import peer_revision as rev


SCHEMA = '''CREATE TABLE IF NOT EXISTS hm_peer_integrity(
    singleton INTEGER PRIMARY KEY CHECK(singleton=1), through_seq INTEGER NOT NULL,
    cursor INTEGER NOT NULL, checked INTEGER NOT NULL, started REAL NOT NULL,
    verified REAL, due REAL NOT NULL, failed INTEGER NOT NULL);'''
_ROWS = 128
_BYTES = 2 * 1024 * 1024
_DAY = 86400


def _state(store):
    return store.db.execute('SELECT * FROM hm_peer_integrity WHERE singleton=1').fetchone()


def failed(store):
    row = _state(store)
    return bool(row and row['failed'])


def status(store):
    row = _state(store)
    if row is None:
        return dict(state='pending', last_verified=None, checked=0)
    state = 'failed' if row['failed'] else 'checking' if row['cursor'] < row['through_seq'] else 'verified'
    return dict(state=state, last_verified=row['verified'], checked=row['checked'],
                through_sequence=row['through_seq'], next_check=row['due'],
                error='Local revision integrity failure; verify against independent backup before resuming'
                      if row['failed'] else None)


def _check(row):
    if row['body'] is None:
        raise ValueError('Invalid revision size')
    body = json.loads(row['body'])
    rev.check_digest(body)
    if (row['doc'] != rev.key_of(body)
            or any(row[k] != body[k] for k in (*rev.KEYS, 'origin', 'request_id', 'revision'))):
        raise ValueError('Inconsistent revision')


def step(store):
    # Only immutable revision content and its key bindings, not SQLite page
    # layout, object bytes or a new claim of agreement with the remote store.
    now = time.time()
    with store.transaction(write=False):
        prior = _state(store)
        if prior and now < prior['due'] <= now + _DAY:
            return
        if prior and prior['cursor'] < prior['through_seq']:
            cursor, end, checked, started = (prior[k] for k in ('cursor', 'through_seq', 'checked', 'started'))
        else:
            cursor, checked, started = 0, 0, now
            end = store.db.execute('SELECT coalesce(max(seq),0) FROM hm_revisions').fetchone()[0]
        verified = prior['verified'] if prior else None
        bad = bool(prior and prior['failed'])
        used = 0
        try:
            for row in store.db.execute('''SELECT seq,doc,project_id,kind,id,origin,request_id,revision,
                    CASE WHEN length(CAST(body AS BLOB))<=? THEN body END AS body
                    FROM hm_revisions WHERE seq>? AND seq<=? ORDER BY seq LIMIT ?''',
                    (rev.MAX_REVISION, cursor, end, _ROWS)):
                _check(row)
                checked += 1
                cursor = row['seq']
                used += len(row['body'].encode())
                if used >= _BYTES:
                    break
            else:
                # An erasure can leave a hole at the end of the frozen window.
                if cursor < end and not store.db.execute('SELECT 1 FROM hm_revisions WHERE seq>? AND seq<=?',
                                                          (cursor, end)).fetchone():
                    cursor = end
        except (ValueError, TypeError, RecursionError):
            # Sticky until a complete fresh pass succeeds, including after restart.
            bad, cursor, due = True, end, now + _DAY
        else:
            due = 0
            if cursor == end:
                bad, verified, due = False, now, started + _DAY
    # Don't hold the record writer during hashing. Concurrent service startup
    # must not overwrite a failure or rewind another process's cursor.
    with store.transaction():
        if _state(store) == prior:
            store.db.execute('''INSERT INTO hm_peer_integrity(singleton,through_seq,cursor,checked,started,verified,due,failed)
                VALUES(1,?,?,?,?,?,?,?) ON CONFLICT(singleton) DO UPDATE SET through_seq=excluded.through_seq,
                cursor=excluded.cursor,checked=excluded.checked,started=excluded.started,verified=excluded.verified,
                due=excluded.due,failed=excluded.failed''',
                             (end, cursor, checked, started, verified, due, bad))
