"""A private profile. One connection per worker; no remote calls in a transaction."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
from functools import cache
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
from threading import Lock
from uuid import uuid4

from . import peer_bytes, peer_policy, peer_revision as rev


_SCHEMA = '''
CREATE TABLE IF NOT EXISTS hm_profile(singleton INTEGER PRIMARY KEY CHECK(singleton=1),device TEXT NOT NULL,version INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS hm_revisions(
 seq INTEGER PRIMARY KEY AUTOINCREMENT,revision TEXT UNIQUE NOT NULL,doc TEXT NOT NULL,
 project_id TEXT NOT NULL,kind TEXT NOT NULL,id TEXT NOT NULL,origin TEXT,request_id TEXT,
 body TEXT NOT NULL,signature TEXT,ready INTEGER NOT NULL DEFAULT 0,tip INTEGER NOT NULL DEFAULT 0,
 visible INTEGER NOT NULL DEFAULT 0,UNIQUE(origin,request_id));
CREATE INDEX IF NOT EXISTS hm_history ON hm_revisions(doc,seq);
CREATE INDEX IF NOT EXISTS hm_tips ON hm_revisions(doc) WHERE tip=1;
CREATE INDEX IF NOT EXISTS hm_visible ON hm_revisions(project_id,kind,id) WHERE visible=1;
CREATE INDEX IF NOT EXISTS hm_visible_doc ON hm_revisions(doc) WHERE visible=1;
CREATE INDEX IF NOT EXISTS hm_visible_kind ON hm_revisions(kind,project_id,id) WHERE visible=1;
CREATE TABLE IF NOT EXISTS hm_wait(parent TEXT NOT NULL,child TEXT NOT NULL,PRIMARY KEY(parent,child));
CREATE INDEX IF NOT EXISTS hm_blocked ON hm_wait(child);
CREATE TABLE IF NOT EXISTS hm_requests(intent TEXT PRIMARY KEY,revision TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS hm_log(sequence INTEGER PRIMARY KEY AUTOINCREMENT,doc TEXT);
CREATE INDEX IF NOT EXISTS hm_logged ON hm_log(doc);
CREATE TABLE IF NOT EXISTS hm_change_time(sequence INTEGER PRIMARY KEY REFERENCES hm_log(sequence) ON DELETE CASCADE,
 recorded_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS hm_revision_time(revision TEXT PRIMARY KEY REFERENCES hm_revisions(revision) ON DELETE CASCADE,
 created_at TEXT, updated_at TEXT, recorded_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS hm_streams(peer TEXT NOT NULL,stream TEXT NOT NULL,generation INTEGER NOT NULL DEFAULT 1,
 sent INTEGER NOT NULL DEFAULT 0,PRIMARY KEY(peer,stream));
CREATE VIRTUAL TABLE IF NOT EXISTS hm_search USING fts5(contents,tokenize='unicode61 remove_diacritics 2');
'''


@cache
def _schema():
    from . import peer_identity, peer_routes, peer_stream
    ddl = _SCHEMA + peer_policy.SCHEMA + peer_bytes.SCHEMA + peer_identity.SCHEMA + peer_stream.SCHEMA + peer_routes.SCHEMA
    statements = tuple(sql.strip() for sql in ddl.split(';') if sql.strip())
    # SQLite strips IF NOT EXISTS from stored DDL. Derive the check from the
    # installer, not a second, easily stale list of mandatory extensions.
    return statements, frozenset(sql.replace(' IF NOT EXISTS', '', 1) for sql in statements)


_create_lock = Lock()


def _database(root):
    root = Path(root).expanduser().absolute()
    if root.is_symlink() or '..' in root.parts:
        raise ValueError('Choose a physical local profile')
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    root = root.resolve(strict=True)
    info = root.stat()
    if info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise ValueError('Use an owner-private profile directory (0700)')
    watched = [Path(p).expanduser().resolve() for p in os.environ.get('MAVEN_SYNC_ROOTS', '').split(os.pathsep) if p]
    if any(root.is_relative_to(p) for p in watched) or any(
            p.name.casefold() in {'cloudstorage', 'dropbox', 'onedrive', 'google drive', 'mobile documents'}
            or (p / '.git').exists() or (p / '.maven/project.json').exists() for p in (root, *root.parents)):
        raise ValueError('Choose an unsynchronized profile outside projects')
    path = root / 'maven.sqlite3'
    # Closing even an unrelated fd for this inode releases the process's
    # POSIX SQLite locks. Only the creator may open it outside SQLite, and
    # must close it before another worker can start its first connection.
    with _create_lock:
        if not path.exists():
            try:
                fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_NOFOLLOW, 0o600)
            except FileExistsError:
                pass  # Another process won creation, or a dangling symlink.
            else:
                os.close(fd)
    for suffix in ('', '-shm', '-wal', '-journal'):
        item = path.with_name(path.name + suffix)
        try:
            st = item.lstat()
            # SQLite can unlink a sidecar during lstat on macOS. Validate the
            # current entry, not the now-unlinked inode.
            if suffix and st.st_nlink == 0:
                st = item.lstat()
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid() or st.st_nlink != 1 or st.st_mode & 0o077:
            raise ValueError('Unsafe profile database or sidecar')
    return root, path


class Store(peer_policy.Policy, peer_bytes.Bindings):
    def __init__(self, root: Path, *, key_store=None):
        self.root, path = _database(root)
        self.key_store = key_store
        self.db = sqlite3.connect(path, isolation_level=None, timeout=5)
        self.db.row_factory = sqlite3.Row
        self._depth = 0
        self._cleanup_due = False
        try:
            self.db.execute('PRAGMA trusted_schema=OFF')
            self.db.execute('PRAGMA foreign_keys=ON')
            self.db.execute('PRAGMA secure_delete=ON')
            self.db.execute('PRAGMA synchronous=FULL')
            if (self.db.execute('PRAGMA journal_mode').fetchone()[0] != 'wal'
                    and self.db.execute('PRAGMA journal_mode=WAL').fetchone()[0] != 'wal'):
                raise ValueError('Profile requires a local filesystem with WAL support')
            with self.transaction(write=False):
                ready = self._ready()
            if not ready:
                self._initialize()
            self.retry_cleanup()
        except BaseException:
            self.close()
            raise

    def _secure_search(self):
        return sqlite3.sqlite_version_info < (3, 42, 0) or self.db.execute(
            "SELECT 1 FROM hm_search_config WHERE k='secure-delete' AND v=1").fetchone() is not None

    def _ready(self):
        installed = {row[0] for row in self.db.execute(
            "SELECT sql FROM sqlite_schema WHERE name GLOB 'hm_*' AND sql IS NOT NULL")}
        if not _schema()[1] <= installed:
            return False
        profile = self.db.execute('SELECT device,version FROM hm_profile WHERE singleton=1').fetchone()
        if not profile or profile['version'] != 1:
            raise ValueError('Unsupported profile schema; upgrade this runtime')
        self.device_id = profile['device']
        return self._secure_search()

    def _initialize(self):
        with self.transaction():
            rebuild = not self.db.execute("SELECT 1 FROM sqlite_schema WHERE name='hm_search'").fetchone()
            for sql in _schema()[0]:
                self.db.execute(sql)
            if not self._secure_search():
                self.db.execute("INSERT INTO hm_search(hm_search,rank) VALUES('secure-delete',1)")
            self.db.execute('INSERT OR IGNORE INTO hm_profile VALUES(1,?,1)', (str(uuid4()),))
            if not self._ready():
                raise ValueError('Incompatible profile schema; migration required')
            if rebuild:
                self.rebuild_search()

    def close(self):
        self.db.close()

    @contextmanager
    def transaction(self, *, write=True):
        nested = self.db.in_transaction
        name = f'hm_{self._depth}'
        begin = 'BEGIN IMMEDIATE' if write else 'BEGIN'
        self.db.execute(f'SAVEPOINT {name}' if nested else begin)
        self._depth += 1
        try:
            yield self.db
            self.db.execute(f'RELEASE {name}' if nested else 'COMMIT')
        except BaseException:
            if self.db.in_transaction:
                if nested:
                    self.db.execute(f'ROLLBACK TO {name}')
                    self.db.execute(f'RELEASE {name}')
                else:
                    self.db.rollback()
            raise
        finally:
            self._depth -= 1
        if not nested and self._cleanup_due:
            self._cleanup_due = False
            self.retry_cleanup()

    def sequence(self):
        return self.db.execute('SELECT coalesce(max(sequence),0) FROM hm_log').fetchone()[0]

    def changes_since(self, sequence, limit=100):
        if type(sequence) is not int or not 0 <= sequence < 2**63 or type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError('Invalid subscription position or limit')
        with self.transaction(write=False):
            high = self.sequence()
            low = self.db.execute('SELECT min(sequence) FROM hm_log').fetchone()[0] or 1
            if sequence > high or sequence < low - 1:
                return dict(sequence=high, items=[], reset=True, more=False)
            rows = self.db.execute('''SELECT l.sequence,r.project_id,r.kind,r.id,t.recorded_at FROM hm_log l
                LEFT JOIN hm_change_time t ON t.sequence=l.sequence
                LEFT JOIN hm_revisions r ON r.seq=(SELECT max(seq) FROM hm_revisions WHERE doc=l.doc AND ready=1)
                WHERE l.sequence>? ORDER BY l.sequence LIMIT ?''', (sequence, limit)).fetchall()
            if any(r['id'] is None for r in rows):
                return dict(sequence=high, items=[], reset=True, more=False)
            pos = rows[-1]['sequence'] if rows else high
            return dict(sequence=pos, items=[dict(r) for r in rows], reset=False, more=pos < high)

    def _notify(self, doc):
        n = self.db.execute('INSERT INTO hm_log(doc) VALUES(?)', (doc,)).lastrowid
        if doc:
            self.db.execute('INSERT INTO hm_change_time VALUES(?,?)', (n, datetime.now(timezone.utc).isoformat()))
        if n % 1024 == 0:
            self.db.execute('DELETE FROM hm_log WHERE sequence<=?', (n - 10000,))

    def _purge(self, doc):
        self._retire_bytes(doc)
        self.db.execute('DELETE FROM hm_search WHERE rowid IN (SELECT seq FROM hm_revisions WHERE doc=?)', (doc,))
        self.db.execute('DELETE FROM hm_wait WHERE child IN (SELECT revision FROM hm_revisions WHERE doc=?)', (doc,))
        self.db.execute('DELETE FROM hm_revisions WHERE doc=?', (doc,))
        self.db.execute('DELETE FROM hm_change_time WHERE sequence IN (SELECT sequence FROM hm_log WHERE doc=?)', (doc,))
        self.db.execute('UPDATE hm_log SET doc=NULL WHERE doc=?', (doc,))
        self._notify(None)

    def _heads(self, doc):
        return [json.loads(row[0]) for row in self.db.execute(
            'SELECT body FROM hm_revisions WHERE doc=? AND visible=1 ORDER BY revision', (doc,))]

    def get(self, project_id, kind, record_id):
        heads = self._heads(rev.key(project_id, kind, record_id))
        if len(heads) > 1:
            raise ValueError('Concurrent edits; inspect all current heads before resolving')
        return rev.public(heads[0]) if heads else None

    def list(self, project_id=None, kind=None):
        return list(self.iter_list(project_id, kind))

    def iter_list(self, project_id=None, kind=None):
        clauses, values = ['visible=1'], []
        for column, value in (('project_id', project_id), ('kind', kind)):
            if value is not None:
                clauses.append(column + '=?')
                values.append(rev.identifier(value))
        rows = self.db.execute('SELECT body FROM hm_revisions WHERE ' + ' AND '.join(clauses) +
                               ' GROUP BY doc HAVING count(*)=1 ORDER BY project_id,kind,id', values)
        for row in rows:
            yield rev.public(json.loads(row[0]))

    def history(self, project_id, kind, record_id):
        return [json.loads(row[0]) for row in self.db.execute(
            'SELECT body FROM hm_revisions WHERE doc=? AND ready=1 ORDER BY seq', (rev.key(project_id, kind, record_id),))]

    def conflicts(self, project_id=None):
        # Resolve the small set of disputed keys first. Ordering and aggregating the
        # entire body column here used to materialize the whole Vault on each poll.
        scope = '' if project_id is None else ' AND project_id=?'
        rows = self.db.execute(f'''SELECT doc,project_id,kind,id,body FROM hm_revisions
            WHERE visible=1 AND doc IN (SELECT doc FROM hm_revisions WHERE visible=1{scope}
                GROUP BY doc HAVING count(*)>1)
            ORDER BY project_id,kind,id,revision''', () if project_id is None else (project_id,))
        result = []
        last = None
        for row in rows:
            if last != row['doc']:
                result.append(dict(project_id=row['project_id'], kind=row['kind'], id=row['id'], heads=[]))
                last = row['doc']
            result[-1]['heads'].append(rev.public(json.loads(row['body'])))
        return result

    def put(self, project_id, kind, record_id, data, *, expected, request_id):
        return self._edit(project_id, kind, record_id, data, [] if expected is None else [expected], request_id)

    def resolve(self, project_id, kind, record_id, data, *, heads, request_id):
        if not isinstance(heads, list) or len(heads) < 2:
            raise ValueError('Supply all reviewed conflict heads')
        return self._edit(project_id, kind, record_id, data, heads, request_id)

    def _edit(self, project_id, kind, record_id, data, parents, request_id):
        for parent in parents:
            rev.revision_id(parent)
        item = rev.make(project_id, kind, record_id, data, parents, self.device_id, request_id)
        rev.validate(item)
        doc = rev.key_of(item)
        with self.transaction():
            old = self.db.execute('SELECT revision FROM hm_requests WHERE intent=?',
                                  (rev.digest([self.device_id, request_id]),)).fetchone()
            if old:
                if old[0] != item['revision']:
                    raise ValueError('Request ID already used for another intent')
                if not self.db.execute('SELECT 1 FROM hm_revisions WHERE revision=?', (old[0],)).fetchone():
                    raise ValueError('Original result withdrawn; replay refused')
                return rev.public(item)
            if item['kind'] == 'effect_grant' and (self._fenced_grant(doc) or
                    (item['data'].get('created_by_device') and self.revoked(item['data']['created_by_device']))):
                raise ValueError('Grant creator revoked; require a fresh owner grant')
            heads = [r['revision'] for r in self._heads(doc)]
            if item['parents'] != heads:
                raise ValueError('Stale revision; reload all current heads')
            if self.db.execute('SELECT 1 FROM hm_revisions WHERE doc=? AND ready=0', (doc,)).fetchone():
                raise ValueError('Record awaits missing ancestry; reconcile first')
            self._insert(item, doc, authored=True)
            self._advance([item])
        return rev.public(item)

    def _insert(self, item, doc, signature=None, *, authored=False):
        self._label(doc, peer_policy.labels(*(item[k] for k in rev.KEYS), item['data']))
        if item['kind'] == 'effect_grant':
            creator = item['data'].get('created_by_device') or item['origin']
            if creator:
                self.db.execute('INSERT OR IGNORE INTO hm_grant_authors VALUES(?,?)',
                                (rev.digest(['device', rev.identifier(creator)]), doc))
        try:
            if item['origin'] is not None:
                self.db.execute('INSERT INTO hm_requests VALUES(?,?)',
                                (rev.digest([item['origin'], item['request_id']]), item['revision']))
            self.db.execute('''INSERT INTO hm_revisions(revision,doc,project_id,kind,id,origin,request_id,body,signature)
                             VALUES(?,?,?,?,?,?,?,?,?)''', (item['revision'], doc, *(item[k] for k in rev.KEYS),
                                                           item['origin'], item['request_id'], rev.canonical(item), signature))
        except sqlite3.IntegrityError as exc:
            raise ValueError('Duplicate revision or author intent has different content') from exc
        if item['kind'] in ('task', 'project', 'knowledge', 'workspace', 'focus', 'container'):
            # Arrival is local evidence, not a field of the signed edit. A restore
            # (even of our own edits) and a deterministic merge are not authorship.
            now = datetime.now(timezone.utc).isoformat()
            data = item['data']
            created = data.get('created_at')
            updated = data.get('updated_at')
            parents = item['parents']
            imported = any(k in data for k in ('_legacy', 'legacy_provenance', 'legacy_history'))
            if authored and (parents or not imported):
                updated = now if parents or not updated else updated
            if parents:
                stamps = self.db.execute('''SELECT DISTINCT created_at FROM hm_revision_time
                    WHERE revision IN (SELECT value FROM json_each(?))''', (json.dumps(parents),)).fetchall()
                if len(stamps) == 1 and stamps[0][0]:
                    created = stamps[0][0]
            elif authored and item['kind'] == 'task' and isinstance(data.get('origin'), dict):
                origin = data['origin']
                prior = self.db.execute('''SELECT t.created_at FROM hm_revision_time t
                    JOIN hm_revisions r USING(revision) WHERE r.revision=? AND r.project_id=?
                    AND r.id=? AND r.kind='task' ''',
                    (str(origin.get('revision')), str(origin.get('project_id')), item['id'])).fetchone()
                created = prior[0] if prior else created
            elif authored and not imported and not created:
                created = now
            self.db.execute('INSERT INTO hm_revision_time VALUES(?,?,?,?)', (
                item['revision'], created if isinstance(created, str) else None,
                updated if isinstance(updated, str) else None, now))

    def _accept(self, item, signature=None):
        """Only called after transport or independent recovery authentication, within a transaction."""
        rev.validate(item)
        doc, rid = rev.key_of(item), item['revision']
        if self.db.execute('SELECT 1 FROM hm_revisions WHERE revision=?', (rid,)).fetchone():
            if signature:
                self.db.execute('UPDATE hm_revisions SET signature=? WHERE revision=? AND signature IS NULL',
                                (signature, rid))
            return False
        if not self.permitted(*(item[k] for k in rev.KEYS), data=item['data']):
            return False
        self._insert(item, doc, signature)
        for parent in item['parents']:
            info = self.db.execute('SELECT doc,ready FROM hm_revisions WHERE revision=?', (parent,)).fetchone()
            if info and info['doc'] != doc:
                raise ValueError('Revision crosses record boundaries')
            if not info or not info['ready']:
                self.db.execute('INSERT INTO hm_wait VALUES(?,?)', (parent, rid))
        if not self.db.execute('SELECT 1 FROM hm_wait WHERE child=?', (rid,)).fetchone():
            self._advance([item])
        else:
            # A known incomplete descendant must not leave a stale instruction active.
            self._hide(doc)
            self._notify(doc)
        return True

    def _graph(self, doc):
        return {r[0]: json.loads(r[1]) for r in self.db.execute(
            'SELECT revision,body FROM hm_revisions WHERE doc=? AND ready=1', (doc,))}

    def _advance(self, queue):
        while queue:
            item = queue.pop()
            doc, rid = rev.key_of(item), item['revision']
            if item['rule'] == rev.MERGE:
                graph = self._graph(doc)
                if not all(p in graph and graph[p]['rule'] == rev.EDIT for p in item['parents']) or (
                        rev.merge(graph, item['parents'], proof=rid) != item):
                    raise ValueError('Unverified automatic merge')
                self.db.execute('UPDATE hm_revisions SET ready=1 WHERE revision=?', (rid,))
                if not self._heads(doc):
                    self._project(doc, queue)
            else:
                for parent in item['parents']:
                    row = self.db.execute('SELECT body FROM hm_revisions WHERE revision=? AND doc=? AND ready=1',
                                          (parent, doc)).fetchone()
                    if not row:
                        raise ValueError('Invalid ancestry')
                    node = json.loads(row[0])
                    previous = node['parents'] if node['rule'] == rev.MERGE else [parent]
                    self.db.executemany('UPDATE hm_revisions SET tip=0 WHERE revision=?', ((p,) for p in previous))
                self.db.execute('UPDATE hm_revisions SET tip=1,ready=1 WHERE revision=?', (rid,))
                self._project(doc, queue)
            self._release(rid, queue)

    def _release(self, rid, queue):
        waiting = self.db.execute('DELETE FROM hm_wait WHERE parent=? RETURNING child', (rid,)).fetchall()
        for child, in waiting:
            row = self.db.execute('''SELECT body FROM hm_revisions WHERE revision=? AND NOT ready
                                   AND NOT EXISTS (SELECT 1 FROM hm_wait WHERE child=?)''', (child, child)).fetchone()
            if row:
                queue.append(json.loads(row[0]))

    def _project(self, doc, queue):
        tips = [row[0] for row in self.db.execute('SELECT revision FROM hm_revisions WHERE doc=? AND tip=1 ORDER BY revision', (doc,))]
        if len(tips) > 1:
            merged = rev.merge(self._graph(doc), tips)
            if merged and len(rev.canonical(merged).encode()) <= rev.MAX_REVISION:
                rid = merged['revision']
                if not self.db.execute('SELECT 1 FROM hm_revisions WHERE revision=?', (rid,)).fetchone():
                    self._insert(merged, doc)
                self.db.execute('UPDATE hm_revisions SET ready=1 WHERE revision=?', (rid,))
                self.db.execute('DELETE FROM hm_wait WHERE child=?', (rid,))
                self._release(rid, queue)
                tips = [rid]
        self._hide(doc)
        if self._fenced_grant(doc) or self.db.execute('SELECT 1 FROM hm_revisions WHERE doc=? AND ready=0', (doc,)).fetchone():
            return
        self.db.executemany('UPDATE hm_revisions SET visible=1 WHERE revision=?', ((tip,) for tip in tips))
        if len(tips) == 1:
            self._index(tips[0])
        self._notify(doc)

    def _hide(self, doc):
        self.db.execute('DELETE FROM hm_search WHERE rowid IN (SELECT seq FROM hm_revisions WHERE doc=? AND visible=1)', (doc,))
        self.db.execute('UPDATE hm_revisions SET visible=0 WHERE doc=? AND visible=1', (doc,))

    def _index(self, revision):
        self.db.execute('''INSERT INTO hm_search(rowid,contents)
            SELECT seq,kind||' '||id||' '||json_extract(body,'$.data') FROM hm_revisions WHERE revision=?''', (revision,))

    def rebuild_search(self):
        with self.transaction():
            self.db.execute('DELETE FROM hm_search')
            for row in self.db.execute('SELECT revision FROM hm_revisions WHERE visible=1 GROUP BY doc HAVING count(*)=1'):
                self._index(row[0])

    def search(self, query, project_id=None, limit=50):
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError('Provide a bounded search query and result limit')
        return list(self.iter_search(query, project_id, limit=limit))

    def iter_search(self, query, project_id=None, *, kinds=None, limit=-1):
        """Stream ranked hits so a disclosure filter can precede the caller's page limit."""
        if not isinstance(query, str) or len(query) > 2048:
            raise ValueError('Provide a bounded search query and result limit')
        words = re.findall(r'[^\W_]+', query)
        if not words:
            return
        params = [' AND '.join('"' + word + '"' for word in words)]
        sql = '''SELECT r.body FROM hm_search s JOIN hm_revisions r ON s.rowid=r.seq
                 WHERE hm_search MATCH ? AND r.visible=1'''
        if project_id is not None:
            sql += ' AND r.project_id=?'
            params.append(project_id)
        if kinds is not None:
            sql += ' AND r.kind IN (SELECT value FROM json_each(?))'
            params.append(json.dumps(kinds))
        params.append(limit)
        for row in self.db.execute(sql + ' ORDER BY rank,r.revision LIMIT ?', params):
            yield rev.public(json.loads(row[0]))

    def export_records(self, destination='backup'):
        with self.transaction():
            return [json.loads(r[0]) for r in self.db.execute('''SELECT body FROM hm_revisions r WHERE ready=1
                AND NOT EXISTS(SELECT 1 FROM hm_labels l JOIN hm_denials d USING(tag)
                WHERE l.doc=r.doc AND d.target=?) ORDER BY seq''', ('destination:' + rev.identifier(destination),))]

    def restore_records(self, history):
        """Import independently authenticated history only; no trust, leases or provider credentials."""
        with self.transaction():
            for item in history:
                self._accept(item)
            if self.db.execute('SELECT 1 FROM hm_wait').fetchone():
                raise ValueError('Incomplete recovery ancestry; hold the affected records')
