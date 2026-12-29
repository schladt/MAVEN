"""Per-recipient, per-carrier positions; authenticated receipts are never inferred from send()."""
from __future__ import annotations

from datetime import datetime, timezone
import json

from . import peer_identity as identity, peer_integrity, peer_revision as rev, peer_policy as policy


_MAX = 4 * 1024 * 1024
_CAP = 256
SCHEMA = '''
CREATE TABLE IF NOT EXISTS hm_delivery(peer TEXT,stream TEXT,generation INTEGER,origin TEXT,pos INTEGER,
 revision TEXT,confirmed INTEGER DEFAULT 0,published INTEGER DEFAULT 0,
 PRIMARY KEY(peer,stream,generation,origin,pos),UNIQUE(peer,stream,generation,revision));
CREATE INDEX IF NOT EXISTS hm_confirmed ON hm_delivery(peer,revision,confirmed);
CREATE INDEX IF NOT EXISTS hm_unconfirmed ON hm_delivery(peer,stream,generation,origin,pos) WHERE NOT confirmed;
CREATE TABLE IF NOT EXISTS hm_received(peer TEXT,stream TEXT,generation INTEGER,origin TEXT,pos INTEGER,
 revision TEXT,PRIMARY KEY(peer,stream,generation,origin,pos),UNIQUE(peer,stream,generation,revision));
CREATE INDEX IF NOT EXISTS hm_seen ON hm_received(peer,revision);
CREATE TABLE IF NOT EXISTS hm_batches(peer TEXT,stream TEXT,generation INTEGER,sequence INTEGER,
 digest TEXT NOT NULL,observed TEXT NOT NULL,frontier TEXT NOT NULL,PRIMARY KEY(peer,stream,generation,sequence));
CREATE TABLE IF NOT EXISTS hm_pending(peer TEXT PRIMARY KEY,batch TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS hm_notices(peer TEXT,rule TEXT,PRIMARY KEY(peer,rule));
CREATE INDEX IF NOT EXISTS hm_by_author ON hm_revisions(origin,doc);
CREATE INDEX IF NOT EXISTS hm_peer_ready ON hm_revisions(seq,revision,doc) WHERE ready=1;
CREATE INDEX IF NOT EXISTS hm_peer_visible ON hm_revisions(revision,doc) WHERE visible=1;
CREATE INDEX IF NOT EXISTS hm_peer_unsigned ON hm_revisions(origin,doc) WHERE signature IS NULL AND origin IS NOT NULL;
CREATE INDEX IF NOT EXISTS hm_peer_incomplete ON hm_revisions(doc) WHERE ready=0;
''' + peer_integrity.SCHEMA


def require_exchange(store):
    from .recovery import held
    if peer_integrity.failed(store):
        raise ValueError('Local revision integrity failure; review the independent backup before exchange')
    if held(store, capability="network"):
        raise ValueError('Profile in recovery hold; review authority before exchanging data')


def _raw(kind, value):
    return rev.canonical(['maven-1', kind, value]).encode()


def _positive(n):
    if type(n) is not int or not 1 <= n < 2**63:
        raise ValueError('Invalid stream position')
    return n


def _ranges(positions):
    result = []
    for pos in positions:
        if result and pos == result[-1][1] + 1:
            result[-1][1] = pos
        else:
            result.append([pos, pos])
    return result


def _receipts(db, peer):
    # A generation fences disclosures, not durable proof of earlier deliveries.
    # Most origins have a single contiguous span; enumerate only sparse ones.
    receipts = []
    for stream, gen, origin, lo, hi, count in db.execute('''
            SELECT stream,generation,origin,min(pos),max(pos),count(*) FROM hm_received
            WHERE peer=? GROUP BY stream,generation,origin ORDER BY stream,generation,origin''', (peer,)):
        spans = [[lo, hi]] if hi - lo + 1 == count else _ranges(row[0] for row in db.execute(
            'SELECT pos FROM hm_received WHERE peer=? AND stream=? AND generation=? AND origin=? ORDER BY pos',
            (peer, stream, gen, origin)))
        receipts.append(dict(stream=stream, generation=gen, origin=origin, ranges=spans))
    return receipts


def _candidates(db, peer, delayed, generation, *, count=False):
    # Received revisions prove possession too. Do not echo changes to their sender.
    # Publication suppresses only another copy in the same readable generation.
    # Across a disclosure fence, only an actual receipt can suppress a revision.
    projection = 'count(*)' if count else 'r.seq,r.doc,r.revision,r.origin,r.body,r.signature'
    # Test indexed receipt/possession first; don't repeatedly walk every label
    # of every confirmed revision on a large, caught-up profile.
    return db.execute(f'''SELECT {projection} FROM hm_revisions r INDEXED BY hm_peer_ready
        WHERE r.ready=1
        AND NOT EXISTS (SELECT 1 FROM hm_received x WHERE x.peer=? AND x.revision=r.revision)
        AND NOT EXISTS (SELECT 1 FROM hm_delivery x WHERE x.peer=? AND x.revision=r.revision AND
          (x.confirmed OR (? AND x.stream='delayed' AND x.published AND x.generation=?)))
        AND r.doc NOT IN (
          SELECT h.doc FROM hm_identities i CROSS JOIN hm_revisions h ON i.device_id=h.origin WHERE i.revoked
          AND NOT EXISTS (SELECT 1 FROM hm_received q WHERE q.peer=? AND q.revision=h.revision)
          AND NOT EXISTS (SELECT 1 FROM hm_delivery q WHERE q.peer=? AND q.revision=h.revision AND q.confirmed)
          UNION SELECT doc FROM hm_revisions WHERE signature IS NULL AND origin<>(SELECT device FROM hm_profile))
        AND NOT EXISTS (SELECT 1 FROM hm_grant_authors g JOIN hm_denials d USING(tag)
          WHERE g.doc=r.doc AND d.target='*')
        AND NOT EXISTS (SELECT 1 FROM hm_labels l JOIN hm_denials d USING(tag)
          WHERE l.doc=r.doc AND d.target IN ('*',?,?))
        ORDER BY r.seq LIMIT ?''', (peer, peer, delayed, generation, peer, peer, policy.target(peer),
                                   'destination:delayed' if delayed else 'destination:direct', _CAP + 1))


def _event(store, peer, stream, generation, row, sign):
    db = store.db
    item = json.loads(row['body'])
    origin = row['origin'] or 'merge'
    signature = row['signature']
    if origin == store.device_id and signature is None:
        signature = sign(_raw('edit', item['revision']))
        db.execute('UPDATE hm_revisions SET signature=? WHERE seq=?', (signature, row['seq']))
    elif origin != 'merge' and origin != store.device_id:
        identity.verify(store, origin, _raw('edit', item['revision']), signature)
    args = (peer, stream, generation, origin)
    existing = db.execute('SELECT pos FROM hm_delivery WHERE peer=? AND stream=? AND generation=? AND origin=? AND revision=?',
                          (*args, row['revision'])).fetchone()
    if existing:
        pos = existing[0]
    else:
        pos = db.execute('SELECT coalesce(max(pos),0)+1 FROM hm_delivery WHERE peer=? AND stream=? AND generation=? AND origin=?',
                         args).fetchone()[0]
        db.execute('INSERT INTO hm_delivery(peer,stream,generation,origin,pos,revision) VALUES(?,?,?,?,?,?)',
                   (*args, pos, row['revision']))
    db.execute('INSERT OR IGNORE INTO hm_exposure(peer,tag) SELECT ?,tag FROM hm_labels WHERE doc=?', (peer, row['doc']))
    return dict(position=pos, item=item, signature=signature)


def _controls(store, peer, sign, doc=None):
    if doc is None:
        rows = store.db.execute('''SELECT r.* FROM hm_rules r JOIN hm_exposure e USING(tag)
                                   WHERE e.peer=? ORDER BY r.rule''', (peer,))
    else:
        # A newly included revision can itself make a policy relevant to this
        # recipient. Budget those controls before recording its exposure.
        rows = store.db.execute('''SELECT r.* FROM hm_rules r JOIN hm_labels l USING(tag)
                                   WHERE l.doc=? AND NOT EXISTS (
                                     SELECT 1 FROM hm_exposure e WHERE e.peer=? AND e.tag=l.tag)
                                   ORDER BY r.rule''', (doc, peer))
    for row in rows:
        control, signature = json.loads(row['body']), row['signature']
        if not signature:
            if control['origin'] != store.device_id:
                raise ValueError('Unverified withdrawal origin')
            signature = sign(_raw('control', control))
            store.db.execute('UPDATE hm_rules SET signature=? WHERE rule=?', (signature, row['rule']))
        yield dict(control=control, signature=signature)


# Base64-encoded Ed25519 signature. Reserve the full JSON member and the
# largest valid position before allocating any stream positions.
_SIGNATURE = 'x' * 88
_EVENT_OVERHEAD = len(rev.canonical(dict(position=2**63 - 1, item=None, signature=_SIGNATURE))) - len('null') + 1


def outbound(store, peer_id, *, delayed=False):
    db = store.db
    stream = 'delayed' if delayed else 'direct'
    identity.trusted(store, peer_id)
    require_exchange(store)
    sign = identity.signer(store)
    with store.transaction():
        require_exchange(store)
        identity.trusted(store, peer_id)
        if delayed:
            pending = db.execute('SELECT batch FROM hm_pending WHERE peer=?', (peer_id,)).fetchone()
            if pending:
                return json.loads(pending[0])
        db.execute('INSERT OR IGNORE INTO hm_streams(peer,stream) VALUES(?,?)', (peer_id, stream))
        gen, seq = db.execute('UPDATE hm_streams SET sent=sent+1 WHERE peer=? AND stream=? RETURNING generation,sent',
                              (peer_id, stream)).fetchone()
        # Send a proof only for this recipient's permitted frontier, never global counts or checkpoints.
        frontier = _frontier(store, peer_id, stream)
        batch = dict(version=1, sender=store.device_id, recipient=peer_id, stream=stream, generation=gen,
                     sequence=seq, events=[], controls=[], receipts=_receipts(db, peer_id),
                     notices=[] if store.cleanup_pending() else [
                         r[0] for r in db.execute('SELECT rule FROM hm_notices WHERE peer=? ORDER BY rule', (peer_id,))],
                     more=False, frontier=frontier)
        batch['controls'] = list(_controls(store, peer_id, sign))
        size = len(rev.canonical(dict(batch, signature=_SIGNATURE)).encode())
        if size > _MAX:
            raise ValueError('Cumulative control and receipt metadata exceeds the peer batch limit; rebootstrap required')
        rules = db.execute('SELECT 1 FROM hm_rules LIMIT 1').fetchone()
        for row in _candidates(db, peer_id, delayed, gen):
            if len(batch['events']) >= _CAP:
                batch['more'] = True
                break
            extra = list(_controls(store, peer_id, sign, row['doc'])) if rules else []
            cost = len(row['body'].encode()) + _EVENT_OVERHEAD
            cost += sum(len(rev.canonical(entry).encode()) + 1 for entry in extra)
            if size + cost > _MAX:
                if not batch['events']:
                    raise ValueError('Stream metadata and one revision exceed the peer batch limit; rebootstrap required')
                batch['more'] = True
                break
            batch['controls'].extend(extra)
            batch['events'].append(_event(store, peer_id, stream, gen, row, sign))
            size += cost
        if not delayed and db.execute('SELECT 1 FROM hm_withdrawals WHERE peer=? AND NOT confirmed', (peer_id,)).fetchone():
            batch['more'] = True
        batch['signature'] = sign(_raw('batch', batch))
        if len(rev.canonical(batch).encode()) > _MAX:
            raise ValueError('Peer batch exceeds limit; reduce control or receipt backlog')
        if delayed:
            db.execute('INSERT INTO hm_pending(peer,batch) VALUES(?,?)', (peer_id, rev.canonical(batch)))
        return batch


def authorize(store, peer_id, batch):
    """Check the live route after encoding and immediately before disclosure."""
    with store.transaction():
        require_exchange(store)
        identity.trusted(store, peer_id)
        state = store.db.execute('SELECT generation FROM hm_streams WHERE peer=? AND stream=?',
                                 (peer_id, batch['stream'])).fetchone()
        if not state or state[0] != batch['generation']:
            raise ValueError('Scope changed before transfer; discard this batch and reconcile')
        for event in batch['events']:
            item = event['item']
            if not store.permitted(*(item[k] for k in rev.KEYS), peer_id=peer_id,
                                   destination=batch['stream'], data=item['data']):
                raise ValueError('Transfer no longer authorized; reconcile policy')


def published(store, peer_id, batch):
    with store.transaction():
        identity.trusted(store, peer_id)
        if not store.db.execute('DELETE FROM hm_pending WHERE peer=? AND batch=?',
                                (peer_id, rev.canonical(batch))).rowcount:
            raise ValueError('Publication changed during transfer; inspect destination and reconcile')
        store.db.executemany("UPDATE hm_delivery SET published=1 WHERE peer=? AND stream='delayed' AND generation=? AND revision=?",
                             ((peer_id, batch['generation'], e['item']['revision']) for e in batch['events']))


def _frontier(store, peer, stream):
    return rev.digest([r[0] for r in store.db.execute('''SELECT revision FROM hm_revisions r INDEXED BY hm_peer_visible
         WHERE visible=1 AND r.doc NOT IN (SELECT l.doc FROM hm_denials d CROSS JOIN hm_labels l USING(tag)
             WHERE d.target IN ('*',?,?)) ORDER BY revision''', (policy.target(peer), 'destination:' + stream))])


def _verify(store, peer, batch, stream):
    fields = {'version', 'sender', 'recipient', 'stream', 'generation', 'sequence', 'events', 'controls',
              'receipts', 'notices', 'more', 'signature', 'frontier'}
    if (not isinstance(batch, dict) or batch.keys() != fields or type(batch['version']) is not int or batch['version'] != 1
            or batch['sender'] != peer or batch['recipient'] != store.device_id or batch['stream'] != stream
            or type(batch['more']) is not bool or not all(isinstance(batch[k], list) for k in ('events','controls','receipts','notices'))
            or len(batch['events']) > _CAP):
        raise ValueError('Incompatible batch version, route or schema; check peer versions')
    rev.revision_id(batch['frontier'])
    _positive(batch['generation'])
    _positive(batch['sequence'])
    unsigned = {k: v for k, v in batch.items() if k != 'signature'}
    identity.verify(store, peer, _raw('batch', unsigned), batch['signature'])
    for entry in batch['controls']:
        if not isinstance(entry, dict) or entry.keys() != {'control', 'signature'}:
            raise ValueError('Invalid control entry')
        control = entry['control']
        policy.validate_control(control)
        identity.verify(store, control['origin'], _raw('control', control), entry['signature'])
    for entry in batch['events']:
        if not isinstance(entry, dict) or entry.keys() != {'position', 'item', 'signature'}:
            raise ValueError('Invalid event entry')
        _positive(entry['position'])
        item = entry['item']
        rev.validate(item)
        if item['origin'] is not None:
            if not _revoked(store.db, item['origin']):
                identity.verify(store, item['origin'], _raw('edit', item['revision']), entry['signature'])
        elif entry['signature'] is not None:
            raise ValueError('Unexpected automatic merge signature')


def _revoked(db, origin):
    return origin is not None and db.execute('SELECT 1 FROM hm_identities WHERE device_id=? AND revoked',
                                             (origin,)).fetchone() is not None


def _acknowledge(db, peer, batch):
    for rule in batch['notices']:
        db.execute('UPDATE hm_withdrawals SET confirmed=1 WHERE peer=? AND rule=? AND NOT confirmed',
                   (peer, rev.revision_id(rule)))
    for ack in batch['receipts']:
        if (not isinstance(ack, dict) or ack.keys() != {'stream', 'generation', 'origin', 'ranges'}
                or ack['stream'] not in ('direct', 'delayed') or not isinstance(ack['ranges'], list)):
            raise ValueError('Invalid receipt schema')
        args = (peer, ack['stream'], _positive(ack['generation']), rev.identifier(ack['origin']))
        for interval in ack['ranges']:
            if not isinstance(interval, list) or len(interval) != 2:
                raise ValueError('Invalid receipt interval')
            lo, hi = map(_positive, interval)
            if hi < lo:
                raise ValueError('Invalid receipt order')
            # Delivery positions are allocated contiguously and never deleted.
            if not db.execute('''SELECT 1 FROM hm_delivery WHERE peer=? AND stream=? AND generation=?
                                 AND origin=? AND pos=?''', (*args, hi)).fetchone():
                raise ValueError('Peer acknowledged an unsent position')
            changed = db.execute('''UPDATE hm_delivery SET confirmed=1 WHERE peer=? AND stream=? AND generation=?
                                    AND origin=? AND pos BETWEEN ? AND ? AND NOT confirmed''', (*args, lo, hi))
            if changed.rowcount and ack['stream'] == 'delayed' and lo > 1:
                # A later acknowledged position exposes a possible missing file.
                # Reoffer holes, never an acknowledged or merely newer position.
                db.execute('''UPDATE hm_delivery SET published=0 WHERE peer=? AND stream=? AND generation=?
                              AND origin=? AND pos<? AND NOT confirmed AND published''', (*args, lo))


def ingest(store, peer_id, batch, *, delayed=False):
    stream = 'delayed' if delayed else 'direct'
    db = store.db
    with store.transaction():
        identity.trusted(store, peer_id)
        require_exchange(store)
        _verify(store, peer_id, batch, stream)
        position = (peer_id, stream, batch['generation'], batch['sequence'])
        prior = db.execute('SELECT digest FROM hm_batches WHERE peer=? AND stream=? AND generation=? AND sequence=?',
                           position).fetchone()
        fingerprint = rev.digest(batch)
        if prior:
            if prior[0] != fingerprint:
                raise ValueError('A stream position was reused with different content')
            return dict(accepted=0, held=0, replayed=True)
        current = db.execute('SELECT max(generation) FROM hm_batches WHERE peer=? AND stream=?', (peer_id, stream)).fetchone()[0]
        if current and batch['generation'] < current:
            return dict(accepted=0, held=0, stale=True)
        for entry in batch['controls']:
            store._install_control(entry['control'], entry['signature'], received_from=peer_id)
            db.execute('INSERT OR IGNORE INTO hm_notices(peer,rule) VALUES(?,?)', (peer_id, rev.digest(entry['control'])))
        identity.trusted(store, peer_id)
        _acknowledge(db, peer_id, batch)
        accepted = refused = 0
        for event in batch['events']:
            item = event['item']
            # The transport signer is not the author. Offboarding invalidates unseen
            # events even if the relay signed this packet before receiving the notice.
            if _revoked(db, item['origin']):
                refused += 1
                continue
            if not store.permitted(*(item[k] for k in rev.KEYS), data=item['data'], destination=stream):
                continue
            args = (*position[:3], item['origin'] or 'merge', event['position'], item['revision'])
            db.execute('INSERT OR IGNORE INTO hm_received(peer,stream,generation,origin,pos,revision) VALUES(?,?,?,?,?,?)', args)
            if not db.execute('''SELECT 1 FROM hm_received WHERE peer=? AND stream=? AND generation=? AND origin=?
                              AND pos=? AND revision=?''', args).fetchone():
                raise ValueError('Conflicting revision position')
            accepted += store._accept(item, event['signature'])
            db.execute('INSERT OR IGNORE INTO hm_exposure(peer,tag) SELECT ?,tag FROM hm_labels WHERE doc=?',
                       (peer_id, rev.key_of(item)))
        db.execute('INSERT INTO hm_batches(peer,stream,generation,sequence,digest,observed,frontier) VALUES(?,?,?,?,?,?,?)',
                   (*position, fingerprint, datetime.now(timezone.utc).isoformat(), batch['frontier']))
        return dict(accepted=accepted, held=_held(db), replayed=False, refused=refused)


def _held(db):
    return db.execute('''SELECT count(*) FROM (SELECT doc FROM hm_revisions WHERE ready=0
        UNION SELECT doc FROM hm_revisions WHERE signature IS NULL AND origin<>(SELECT device FROM hm_profile))''').fetchone()[0]


def status(store, peer_id):
    db = store.db
    with store.transaction(write=False):
        latest = db.execute('SELECT max(observed) FROM hm_batches WHERE peer=?', (peer_id,)).fetchone()[0]
        pending = db.execute('SELECT count(*) FROM hm_withdrawals WHERE peer=? AND NOT confirmed', (peer_id,)).fetchone()[0]
        published_count, received = db.execute('''SELECT count(*) FILTER (WHERE published AND NOT confirmed),
             count(*) FILTER (WHERE confirmed) FROM (
             SELECT max(published) AS published,max(confirmed) AS confirmed FROM hm_delivery
             WHERE peer=? GROUP BY revision)''', (peer_id,)).fetchone()
        gaps = []
        positions = _ranges(r[0] for r in db.execute('''SELECT sequence FROM hm_batches WHERE peer=? AND stream='delayed'
              AND generation=(SELECT max(generation) FROM hm_batches WHERE peer=? AND stream='delayed') ORDER BY sequence''',
                                                  (peer_id, peer_id)))
        last = 0
        for low, high in positions:
            if low > last + 1:
                gaps.append([last + 1, low - 1])
            last = high
        remaining = _candidates(db, peer_id, False, 0, count=True).fetchone()[0]
        unsent = bool(remaining)
        held = _held(db)
        proof = db.execute("""SELECT observed,frontier FROM hm_batches WHERE peer=? AND stream='direct'
                              ORDER BY generation DESC,sequence DESC LIMIT 1""", (peer_id,)).fetchone()
        cleanup = store.cleanup_pending()
        agreed = bool(proof and not (held or pending or unsent or cleanup or peer_integrity.failed(store))
                      and proof['frontier'] == _frontier(store, peer_id, 'direct'))
        return dict(peer_id=peer_id, saved_sequence=store.sequence(), last_received=latest, published_unconfirmed=published_count,
                    matched_at=proof['observed'] if agreed else None, capability='records-v1' if latest else 'unobserved',
                    received_by_peer=received, remaining=remaining, pending_changes=unsent, withdrawals_unconfirmed=pending, held=held,
                    delayed_gaps=gaps, received_ranges=_receipts(db, peer_id),
                    cleanup_pending=cleanup,
                    next_action='Inspect changed profile copies before acknowledging cleanup' if cleanup else
                                'Reconnect and reconcile' if not latest or pending or unsent or held or gaps else
                                'Last observation only; reconnect to verify current agreement')
