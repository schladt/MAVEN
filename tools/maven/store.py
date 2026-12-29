"""A private profile. One connection per worker; no remote calls in a transaction."""
from __future__ import annotations

from contextlib import closing, contextmanager
from functools import cache
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
from threading import Lock
from uuid import uuid4

from . import clocks, peer_bytes, peer_policy, peer_revision as rev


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
CREATE TABLE IF NOT EXISTS hm_streams(peer TEXT NOT NULL,stream TEXT NOT NULL,generation INTEGER NOT NULL DEFAULT 1,
 sent INTEGER NOT NULL DEFAULT 0,PRIMARY KEY(peer,stream));
CREATE VIRTUAL TABLE IF NOT EXISTS hm_search USING fts5(contents,tokenize='unicode61 remove_diacritics 2');
'''


@cache
def _schema():
    from . import peer_identity, peer_routes, peer_stream
    ddl = _SCHEMA + peer_policy.SCHEMA + peer_bytes.SCHEMA + peer_identity.SCHEMA + peer_stream.SCHEMA + peer_routes.SCHEMA
    statements = tuple(sql.strip() for sql in ddl.split(';') if sql.strip())
    # SQLite inserts added columns before table constraints. Use its exact
    # representation for both fresh and upgraded databases.
    with closing(sqlite3.connect(':memory:')) as reference:
        for sql in statements:
            reference.execute(sql)
        _columns(reference)
        for table in clocks.tables(reference):
            clocks.install(reference, table)
        return statements, frozenset(r[0] for r in reference.execute(
            "SELECT sql FROM sqlite_schema WHERE name GLOB 'hm_*' AND sql IS NOT NULL AND name NOT GLOB 'hm_search_*'"))


def _columns(db):
    for table, fields in (('hm_revisions', ('author_created_at_us INTEGER', 'author_updated_at_us INTEGER',
                                           'saved_by_us INTEGER', 'created_at_us INTEGER', 'updated_at_us INTEGER',
                                           'imported_at_us INTEGER', 'import_basis TEXT', 'source_written_at_us INTEGER',
                                           'event_at_us INTEGER')),
                          ('hm_log', ('revision TEXT',))):
        names = {r[1] for r in db.execute(f'PRAGMA table_info({table})')}
        for field in fields:
            if field.split()[0] not in names:
                sqlite3.Connection.execute(db, f'ALTER TABLE {table} ADD COLUMN {field}')
    db.execute('CREATE INDEX IF NOT EXISTS hm_observed ON hm_revisions(doc) WHERE saved_by_us IS NOT NULL')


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
        self.db = sqlite3.connect(path, isolation_level=None, timeout=5, factory=clocks.Connection)
        self.db.row_factory = sqlite3.Row
        self._depth = 0
        self._cleanup_due = False
        try:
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
            self.db.defer_clocks = True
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
        if not _schema()[1] <= installed or clocks.missing(self.db):
            return False
        profile = self.db.execute('SELECT device,version FROM hm_profile WHERE singleton=1').fetchone()
        if not profile or profile['version'] != 2:
            raise ValueError('Unsupported profile schema; upgrade this runtime')
        self.device_id = profile['device']
        return self._secure_search()

    def _initialize(self):
        with self.transaction():
            if self.db.execute("SELECT 1 FROM sqlite_schema WHERE name='hm_profile'").fetchone():
                row = self.db.execute('SELECT version FROM hm_profile').fetchone()
                if row and row[0] == 1:
                    raise ValueError('Stop the service and run maven --root ROOT timestamps --apply before opening this profile.')
            rebuild = not self.db.execute("SELECT 1 FROM sqlite_schema WHERE name='hm_search'").fetchone()
            for sql in _schema()[0]:
                sqlite3.Connection.execute(self.db, sql)
            _columns(self.db)
            for table in clocks.missing(self.db):
                clocks.install(self.db, table)
            if not self._secure_search():
                self.db.execute("INSERT INTO hm_search(hm_search,rank) VALUES('secure-delete',1)")
            self.db.execute('INSERT OR IGNORE INTO hm_profile(singleton,device,version) VALUES(1,?,2)', (str(uuid4()),))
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
        if write and nested and self.db.defer_clocks:
            self.db.bind_clocks()
        self.db.execute(f'SAVEPOINT {name}' if nested else begin)
        deferred = self.db.defer_clocks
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
            # A deferred read which acquired its first writer inside this
            # transaction also rolled back its TEMP trigger definitions.
            self.db.defer_clocks = deferred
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
            rows = self.db.execute('''SELECT l.sequence,r.project_id,r.kind,r.id,l.created_at_us,
                    e.author_updated_at_us,e.saved_by_us,
                    CASE WHEN e.kind IN ('task','knowledge') AND json_array_length(e.body,'$.parents')=0 THEN e.body END,
                    e.imported_at_us,e.import_basis,
                    CASE WHEN e.author_updated_at_us IS NULL AND e.author_created_at_us IS NOT NULL
                         AND json_array_length(e.body,'$.parents')=0 THEN e.author_created_at_us END,e.event_at_us
                FROM hm_log l
                LEFT JOIN hm_revisions r ON r.seq=(SELECT max(seq) FROM hm_revisions WHERE doc=l.doc AND ready=1)
                LEFT JOIN hm_revisions e ON e.revision=l.revision AND e.doc=l.doc
                WHERE l.sequence>? ORDER BY l.sequence LIMIT ?''', (sequence, limit)).fetchall()
            if any(r['id'] is None for r in rows):
                return dict(sequence=high, items=[], reset=True, more=False)
            pos = rows[-1]['sequence'] if rows else high
            items = []
            for r in rows:
                change = dict(sequence=r[0], project_id=r[1], kind=r[2], id=r[3], recorded_at=clocks.iso(r[4]),
                              updated_at=clocks.iso(r[5]), saved_by=clocks.iso(r[6]))
                if r[8] is not None:
                    change.update(imported_at=clocks.iso(r[8]), import_basis=r[9])
                if r[10] is not None:
                    change['created_at'] = clocks.iso(r[10])
                if r[11] is not None:
                    change.update(clocks.event_fields(r['kind'], r[11]))
                if r[7]:
                    from .portfolio import _legacy_dates
                    _legacy_dates(change, json.loads(r[7])['data'])
                items.append(change)
            return dict(sequence=pos, items=items, reset=False, more=pos < high)

    def _notify(self, doc, revision=None):
        n = self.db.execute('INSERT INTO hm_log(doc,revision) VALUES(?,?)', (doc, revision)).lastrowid
        if n % 1024 == 0:
            self.db.execute('DELETE FROM hm_log WHERE sequence<=?', (n - 10000,))

    def _purge(self, doc):
        self._retire_bytes(doc)
        self.db.execute('DELETE FROM hm_search WHERE rowid IN (SELECT seq FROM hm_revisions WHERE doc=?)', (doc,))
        self.db.execute('DELETE FROM hm_wait WHERE child IN (SELECT revision FROM hm_revisions WHERE doc=?)', (doc,))
        self.db.execute('DELETE FROM hm_revisions WHERE doc=?', (doc,))
        self.db.execute('UPDATE hm_log SET doc=NULL,revision=NULL WHERE doc=?', (doc,))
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
        doc = rev.key(project_id, kind, record_id)
        with self.transaction():
            old = self.db.execute('''SELECT body FROM hm_requests LEFT JOIN hm_revisions USING(revision)
                WHERE intent=?''', (rev.digest([self.device_id, request_id]),)).fetchone()
            if old and old[0] is None:
                raise ValueError('Request ID withdrawn; replay refused')
            if old:
                authored = json.loads(old[0]).get('authored')
            else:
                heads = self.db.execute('''SELECT revision,author_created_at_us FROM hm_revisions
                    WHERE doc=? AND visible=1 ORDER BY revision''', (doc,)).fetchall()
                if sorted(parents) != [r[0] for r in heads]:
                    raise ValueError('Stale revision; reload all current heads')
                authored = self._author_times(kind, record_id, data, heads)
            item = rev.make(project_id, kind, record_id, data, parents, self.device_id, request_id, authored=authored)
            rev.validate(item)
            if old:
                if old[0] != rev.canonical(item):
                    raise ValueError('Request ID already used for another intent')
                return rev.public(item)
            if item['kind'] == 'effect_grant' and (self._fenced_grant(doc) or
                    (item['data'].get('created_by_device') and self.revoked(item['data']['created_by_device']))):
                raise ValueError('Grant creator revoked; require a fresh owner grant')
            if self.db.execute('SELECT 1 FROM hm_revisions WHERE doc=? AND ready=0', (doc,)).fetchone():
                raise ValueError('Record awaits missing ancestry; reconcile first')
            self._insert(item, doc)
            self._advance([item])
        return rev.public(item)

    def _creation(self, parents):
        row = self.db.execute('''SELECT min(author_created_at_us) FROM hm_revisions
            WHERE revision IN (SELECT value FROM json_each(?))
            HAVING count(author_created_at_us)=? AND min(author_created_at_us)=max(author_created_at_us)''',
            (json.dumps(parents), len(parents))).fetchone()
        return row[0] if row else None

    def _author_times(self, kind, record_id, data, heads):
        if not isinstance(data, dict):
            raise ValueError('Invalid record revision')
        if kind in clocks.EVENT_FIELDS:
            return None
        now = clocks.now_us()
        if heads:
            created = heads[0][1]
            return [created if all(r[1] == created for r in heads) else None, now]
        if kind == 'task' and isinstance(origin := data.get('origin'), dict):
            prior = self.db.execute('''SELECT author_created_at_us FROM hm_revisions
                WHERE revision=? AND project_id=? AND kind='task' AND id=?''',
                (str(origin.get('revision')), str(origin.get('project_id')), record_id)).fetchone()
            return [prior[0] if prior else None, now]
        imported = any(k in data for k in ('_legacy', 'legacy_provenance', 'legacy_history', 'added_on'))
        created = clocks.micros(data.get('created_at')) if kind in ('task', 'project', 'knowledge') else None
        if imported:
            return [created, clocks.chronological(created, clocks.micros(data.get('updated_at')))]
        return [created if created is not None else now, now]

    def _insert(self, item, doc, signature=None):
        self._label(doc, peer_policy.labels(*(item[k] for k in rev.KEYS), item['data']))
        if item['kind'] == 'effect_grant':
            creator = item['data'].get('created_by_device') or item['origin']
            if creator:
                self.db.execute('INSERT OR IGNORE INTO hm_grant_authors(tag,doc) VALUES(?,?)',
                                (rev.digest(['device', rev.identifier(creator)]), doc))
        try:
            if item['origin'] is not None:
                self.db.execute('INSERT INTO hm_requests(intent,revision) VALUES(?,?)',
                                (rev.digest([item['origin'], item['request_id']]), item['revision']))
            field = clocks.EVENT_FIELDS.get(item['kind'])
            created = updated = event = None
            if field:
                event = clocks.micros(item['data'].get(field))
            elif 'authored' in item:
                created, updated = item['authored']
            elif item['origin']:
                created = clocks.micros(item['data'].get('created_at'))
                if not item['parents']:
                    updated = clocks.micros(item['data'].get('updated_at'))
            updated = clocks.chronological(created, updated)
            source = item['data'].get('legacy_provenance')
            written = clocks.micros(source.get('written_at')) if isinstance(source, dict) else None
            self.db.execute('''INSERT INTO hm_revisions(revision,doc,project_id,kind,id,origin,request_id,body,signature,
                                author_created_at_us,author_updated_at_us,source_written_at_us,event_at_us)
                                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                            (item['revision'], doc, *(item[k] for k in rev.KEYS), item['origin'], item['request_id'],
                             rev.canonical(item), signature, created, updated, written, event))
        except sqlite3.IntegrityError as exc:
            raise ValueError('Duplicate revision or author intent has different content') from exc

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
                self.db.execute('INSERT INTO hm_wait(parent,child) VALUES(?,?)', (parent, rid))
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
                self.db.execute('UPDATE hm_revisions SET ready=1,author_created_at_us=coalesce(author_created_at_us,?) WHERE revision=?',
                                (self._creation(item['parents']), rid))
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
                # Untimed history may arrive child-first. Compare its own
                # stored edit clock only once the actual parent is available.
                updated = None
                if ('authored' not in item and len(item['parents']) == 1 and item['kind'] not in clocks.EVENT_FIELDS
                        and node['rule'] == rev.EDIT):
                    changed = clocks.micros(item['data'].get('updated_at'))
                    if changed != clocks.micros(node['data'].get('updated_at')):
                        updated = clocks.chronological(clocks.micros(item['data'].get('created_at')), changed)
                self.db.execute('''UPDATE hm_revisions SET tip=1,ready=1,
                    author_updated_at_us=coalesce(author_updated_at_us,?) WHERE revision=?''', (updated, rid))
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
                self.db.execute('UPDATE hm_revisions SET ready=1,author_created_at_us=coalesce(author_created_at_us,?) WHERE revision=?',
                                (self._creation(tips), rid))
                self.db.execute('DELETE FROM hm_wait WHERE child=?', (rid,))
                self._release(rid, queue)
                tips = [rid]
        self._hide(doc)
        if self._fenced_grant(doc) or self.db.execute('SELECT 1 FROM hm_revisions WHERE doc=? AND ready=0', (doc,)).fetchone():
            return
        self.db.executemany('UPDATE hm_revisions SET visible=1 WHERE revision=?', ((tip,) for tip in tips))
        if len(tips) == 1:
            self._index(tips[0])
        self._notify(doc, tips[0] if len(tips) == 1 else None)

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
