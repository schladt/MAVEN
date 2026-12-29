"""Monotone exclusions. Opaque scope labels survive erasure; no content in a withdrawal."""
from __future__ import annotations

import json

from .peer_revision import KEYS, canonical, digest, identifier, key, key_of, revision_id


SCHEMA = '''
CREATE TABLE IF NOT EXISTS hm_labels(doc TEXT NOT NULL, tag TEXT NOT NULL, PRIMARY KEY(doc,tag));
CREATE INDEX IF NOT EXISTS hm_by_tag ON hm_labels(tag,doc);
CREATE TABLE IF NOT EXISTS hm_late_labels(tag TEXT,doc TEXT,PRIMARY KEY(tag,doc));
CREATE TABLE IF NOT EXISTS hm_grant_authors(tag TEXT,doc TEXT,PRIMARY KEY(tag,doc));
CREATE INDEX IF NOT EXISTS hm_grant_doc ON hm_grant_authors(doc);
CREATE TABLE IF NOT EXISTS hm_rules(rule TEXT PRIMARY KEY, tag TEXT NOT NULL, body TEXT NOT NULL, signature TEXT);
CREATE INDEX IF NOT EXISTS hm_rules_by_tag ON hm_rules(tag);
CREATE TABLE IF NOT EXISTS hm_denials(tag TEXT NOT NULL, target TEXT NOT NULL, PRIMARY KEY(tag,target));
CREATE TABLE IF NOT EXISTS hm_exposure(peer TEXT NOT NULL, tag TEXT NOT NULL, PRIMARY KEY(peer,tag));
CREATE TABLE IF NOT EXISTS hm_withdrawals(peer TEXT NOT NULL, rule TEXT NOT NULL, confirmed INTEGER NOT NULL DEFAULT 0,
 PRIMARY KEY(peer,rule));
'''


def target(device):
    return 'device:' + identifier(device)


def scope_tag(scope, value):
    if scope == 'record' and isinstance(value, dict) and value.keys() == set(KEYS):
        return key_of(value)
    if scope in ('project', 'source', 'class'):
        return digest([scope, identifier(value)])
    raise ValueError('Choose a project, source, class or exact record scope')


def labels(project_id, kind, record_id, data):
    result = {key(project_id, kind, record_id), scope_tag('project', project_id), scope_tag('class', kind)}
    for field, scope in (('source_id', 'source'), ('classification', 'class')):
        if data.get(field):
            result.add(scope_tag(scope, data[field]))
    extra = data.get('_scope', {})
    names = {'projects': 'project', 'sources': 'source', 'classes': 'class', 'records': 'record'}
    if not isinstance(extra, dict) or extra.keys() - names.keys():
        raise ValueError('Invalid contributor scope')
    for name, values in extra.items():
        if not isinstance(values, list) or len(values) > 1024:
            raise ValueError('Invalid contributor list')
        for value in values:
            result.add(scope_tag(names[name], value))
            if name == 'records':
                result.add(scope_tag('project', value['project_id']))
                result.add(scope_tag('class', value['kind']))
    return result


def validate_control(control):
    if not isinstance(control, dict) or control.keys() not in ({'origin', 'tag', 'deny'}, {'origin', 'tag', 'deny', 'revocation'}):
        raise ValueError('Invalid terminal control')
    identifier(control['origin'])
    revision_id(control['tag'])
    deny = control['deny']
    if 'revocation' in control and (control['revocation'] is not True or deny != ['*']):
        raise ValueError('Invalid device withdrawal')
    if not isinstance(deny, list) or not deny or len(deny) > 256 or not all(
            isinstance(d, str) and (d == '*' or d.startswith(('device:', 'destination:')) and identifier(d.split(':', 1)[1]))
            for d in deny) or sorted(set(deny)) != deny:
        raise ValueError('Invalid terminal restriction')


class Policy:
    def projection_epoch(self):
        """Device-local invalidation fence; include in every derived cache key."""
        return self.db.execute('SELECT coalesce(max(rowid),0) FROM hm_rules').fetchone()[0]

    def revoked(self, device_id):
        return self._denied([digest(['device', identifier(device_id)])])

    def _fenced_grant(self, doc):
        return self.db.execute("""SELECT 1 FROM hm_grant_authors g JOIN hm_denials d USING(tag)
            WHERE g.doc=? AND d.target='*' LIMIT 1""", (doc,)).fetchone() is not None

    def _denied(self, tags, peer_id=None, destination=None):
        targets = ['*', target(self.device_id)]
        if peer_id is not None:
            targets.append(target(peer_id))
        if destination is not None:
            targets.append('destination:' + identifier(destination))
        return self.db.execute('''SELECT 1 FROM json_each(?) t JOIN hm_denials d ON d.tag=t.value
                                  WHERE d.target IN (SELECT value FROM json_each(?)) LIMIT 1''',
                               (canonical(sorted(tags)), canonical(targets))).fetchone() is not None

    def _expand(self, tags):
        return {r[0] for r in self.db.execute('''WITH RECURSIVE deps(tag) AS (
                   SELECT value FROM json_each(?) UNION SELECT l.tag FROM hm_labels l JOIN deps ON l.doc=deps.tag)
                   SELECT tag FROM deps''', (canonical(sorted(tags)),))}

    def permitted(self, project_id, kind, record_id, *, peer_id=None, destination=None, data=None):
        tags = labels(project_id, kind, record_id, {} if data is None else data)
        return not self._denied(self._expand(tags), peer_id, destination)

    def _label(self, doc, tags):
        # Union across history. A later edit cannot launder a protected contribution.
        tags = self._expand(tags)
        if self._denied(tags):
            raise ValueError('Record withheld by local policy')
        missing = tags - {r[0] for r in self.db.execute('SELECT tag FROM hm_labels WHERE doc=?', (doc,))}
        if not missing:
            return
        dependents = {doc} | {r[0] for r in self.db.execute('SELECT doc FROM hm_labels WHERE tag=?', (doc,))}
        self.db.executemany('INSERT OR IGNORE INTO hm_labels(doc,tag) VALUES(?,?)',
                            ((dep, tag) for dep in dependents for tag in missing))
        # Earlier copies may lack the new label entirely. Send a record-level restriction
        # to their holders, never the sensitive new contributor name or a replacement body.
        for dep in dependents:
            if not self.db.execute('SELECT 1 FROM hm_exposure WHERE tag=?', (dep,)).fetchone():
                continue
            self.db.executemany('INSERT OR IGNORE INTO hm_late_labels(tag,doc) VALUES(?,?)', ((tag, dep) for tag in missing))
            denied = [r[0] for r in self.db.execute('''SELECT DISTINCT target FROM hm_denials
                WHERE tag IN (SELECT value FROM json_each(?)) ORDER BY target''', (canonical(sorted(missing)),))]
            if denied:
                self._install_control(dict(origin=self.device_id, tag=dep, deny=denied))

    def controls(self):
        return [json.loads(r[0]) for r in self.db.execute('SELECT body FROM hm_rules ORDER BY rule')]

    def _install_control(self, control, signature=None, *, received_from=None):
        validate_control(control)
        rule = digest(control)
        tag = control['tag']
        if not self.db.execute('INSERT OR IGNORE INTO hm_rules(rule,tag,body,signature) VALUES(?,?,?,?)',
                               (rule, tag, canonical(control), signature)).rowcount:
            return 0
        self.db.executemany('INSERT OR IGNORE INTO hm_denials(tag,target) VALUES(?,?)', ((tag, d) for d in control['deny']))
        self._notify(None)
        if control.get('revocation'):
            for doc, in self.db.execute('SELECT doc FROM hm_grant_authors WHERE tag=?', (tag,)):
                self._hide(doc)
            # Only a previously pinned public identity can match this opaque notice.
            for device, in self.db.execute('SELECT device_id FROM hm_identities WHERE device_id<>?', (self.device_id,)):
                if digest(['device', device]) == tag:
                    self.db.execute('UPDATE hm_identities SET revoked=1 WHERE device_id=?', (device,))
                    self.db.execute('DELETE FROM hm_pending WHERE peer=?', (device,))
                    self.db.execute('DELETE FROM hm_routes WHERE peer=?', (device,))
                    self.db.execute('DELETE FROM hm_herdr WHERE peer=?', (device,))
                    self._retire_parts(device)
                else:
                    self.db.execute('INSERT OR IGNORE INTO hm_exposure(peer,tag) VALUES(?,?)', (device, tag))
        else:
            # A holder may have seen a record before a new source was linked to it.
            # Its old label map cannot enforce that source rule, so withdraw by document too.
            old = self.db.execute('SELECT doc FROM hm_late_labels WHERE tag=? AND doc<>?', (tag, tag)).fetchall()
            for doc, in old:
                self._install_control(dict(origin=self.device_id, tag=doc, deny=control['deny']))
        self.db.execute('''INSERT OR IGNORE INTO hm_withdrawals(peer,rule)
                           SELECT peer,? FROM hm_exposure WHERE tag=?''', (rule, tag))
        # The authenticated sender already enforces this exact control. Its
        # immutable delayed inbox can still consume older same-generation pages.
        # Always fence direct sends, staged batches, and every other recipient.
        self.db.execute('''UPDATE hm_streams SET generation=generation+1, sent=0
                           WHERE peer IN (SELECT peer FROM hm_exposure WHERE tag=?)
                           AND (peer IS NOT ? OR stream<>'delayed' OR peer IN (SELECT peer FROM hm_pending))''',
                        (tag, received_from))
        self.db.execute('DELETE FROM hm_pending WHERE peer IN (SELECT peer FROM hm_exposure WHERE tag=?)', (tag,))
        if not self._denied([tag]):
            if set(control['deny']) & {'destination:direct', 'destination:export'}:
                for doc, in self.db.execute('SELECT doc FROM hm_labels WHERE tag=?', (tag,)):
                    self._retire_bytes(doc, partial_only=True)
            return 0
        docs = [r[0] for r in self.db.execute('''SELECT doc FROM hm_labels WHERE tag=?
                AND EXISTS (SELECT 1 FROM hm_revisions r WHERE r.doc=hm_labels.doc)''', (tag,))]
        for doc in docs:
            self._purge(doc)
        return len(docs)

    def apply_controls(self, controls):
        """Independent restore only: caller verified the control boundary, new identity attests it."""
        if not isinstance(controls, list):
            raise ValueError('Expected verified control list')
        with self.transaction():
            for rule in controls:
                validate_control(rule)
                self._install_control(dict(rule, origin=self.device_id))

    def _restrict(self, scope, value, deny):
        control = dict(origin=self.device_id, tag=scope_tag(scope, value), deny=sorted(set(deny)))
        with self.transaction():
            count = self._install_control(control)
            outstanding = [r[0] for r in self.db.execute(
                'SELECT peer FROM hm_withdrawals WHERE rule=? AND NOT confirmed ORDER BY peer', (digest(control),))]
        return {'rule': digest(control), 'removed': count, 'unconfirmed': outstanding,
                'independently_protected': False}

    def restrict(self, scope, value, *, devices=(), destinations=()):
        if not isinstance(devices, (list, tuple)) or not isinstance(destinations, (list, tuple)):
            raise ValueError('Expected explicit denied devices and destinations')
        return self._restrict(scope, value, [target(d) for d in devices] +
                              ['destination:' + identifier(d) for d in destinations])

    def erase(self, project_id, kind, record_id):
        return self._restrict('record', dict(project_id=project_id, kind=kind, id=record_id), ['*'])
