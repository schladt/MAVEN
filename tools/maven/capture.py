"""Incremental capture of native transcripts: one durable cursor per conversation on this device.

A hook only names its transcript and wakes the cursor. The service then reads forward in bounded slices and
commits each slice's turns, gaps, compactions and next position in one transaction, so an interrupted slice is
simply read again. Offsets, fingerprints and gaps stay on this device; turns replicate like any other record.
"""
from __future__ import annotations

from collections import Counter
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import heapq
import json
import os
import sqlite3
import threading
import time
from typing import Any

from . import continuity, nexus_scope, portfolio, recovery, transcripts

MAX_EVENTS = 250
BACKLOG = 32 << 20     # A larger unread history is only recovered on request.
ANCHORS = 12
REJOIN = 7 * 86400     # After a service restart, recheck conversations used this recently.
SETTLE = 30            # A harness may write its last lines just after its hook ran.
CONFIRM = 900          # A prepared restore the transcript never showed.
MAX_PATHS = 20
SHOWN_GAPS = 50
_woken = threading.Event()
_ERRORS = (OSError, ValueError, KeyError, TypeError, sqlite3.Error)

_TABLES = '''
CREATE TABLE IF NOT EXISTS hm_capture_sources(
 id INTEGER PRIMARY KEY, project TEXT NOT NULL, harness TEXT NOT NULL, session TEXT NOT NULL, workstream TEXT NOT NULL,
 path TEXT NOT NULL, inode INTEGER, generation INTEGER NOT NULL DEFAULT 1, position INTEGER NOT NULL DEFAULT 0,
 fingerprint TEXT, scan_at INTEGER, size INTEGER NOT NULL DEFAULT 0, anchors TEXT NOT NULL DEFAULT '[]',
 state TEXT NOT NULL DEFAULT 'catching_up', reason TEXT, woken REAL NOT NULL, served REAL NOT NULL DEFAULT 0,
 last_turn TEXT, broken INTEGER NOT NULL DEFAULT 0, tools TEXT NOT NULL DEFAULT '{}',
 context TEXT NOT NULL DEFAULT '', captured_at TEXT, kin TEXT NOT NULL DEFAULT '[]', captured INTEGER NOT NULL DEFAULT 0,
 duplicates INTEGER NOT NULL DEFAULT 0, excluded INTEGER NOT NULL DEFAULT 0,
 recover_until INTEGER, tail INTEGER, UNIQUE(project,harness,session));
CREATE TABLE IF NOT EXISTS hm_capture_entries(
 source INTEGER NOT NULL, native TEXT NOT NULL, turn TEXT, PRIMARY KEY(source,native)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS hm_capture_gaps(
 id INTEGER PRIMARY KEY, source INTEGER NOT NULL, start INTEGER NOT NULL, stop INTEGER NOT NULL, reason TEXT NOT NULL,
 native TEXT, UNIQUE(source,start,reason));
CREATE INDEX IF NOT EXISTS hm_capture_native ON hm_capture_entries(native);
CREATE INDEX IF NOT EXISTS hm_turn_seq ON hm_revisions(project_id,json_extract(body,'$.data.branch_id'),
 json_extract(body,'$.data.seq')) WHERE kind='turn' AND visible=1;
CREATE INDEX IF NOT EXISTS hm_turn_parent ON hm_revisions(project_id,json_extract(body,'$.data.parent_turn_id'))
 WHERE kind='turn' AND visible=1;
CREATE INDEX IF NOT EXISTS hm_turn_branch ON hm_revisions(project_id,json_extract(body,'$.data.branch_id'),
 json_extract(body,'$.data.role'),json_extract(body,'$.data.created_at')) WHERE kind='turn' AND visible=1;
CREATE INDEX IF NOT EXISTS hm_turn_session ON hm_revisions(project_id,json_extract(body,'$.data.harness_session_id'),
 json_extract(body,'$.data.role'),json_extract(body,'$.data.created_at')) WHERE kind='turn' AND visible=1;
CREATE INDEX IF NOT EXISTS hm_turn_recent ON hm_revisions(project_id,json_extract(body,'$.data.workstream_id'),
 json_extract(body,'$.data.role'),json_extract(body,'$.data.created_at')) WHERE kind='turn' AND visible=1;
'''
# Index expressions must be repeated literally for SQLite to use them.
_FIELD = {name: f"json_extract(body,'$.data.{key}')" for name, key in dict(
    branch='branch_id', seq='seq', parent='parent_turn_id', role='role', at='created_at',
    session='harness_session_id', workstream='workstream_id').items()}
_TURN = "kind='turn' AND visible=1 AND project_id=?"

GAPS = {
    'oversized': 'One record is too large to buffer.',
    'unreadable': 'A record is not valid JSON.',
    'unsupported': 'A record type this version does not know.',
    'preview': 'Only a shortened preview was available.',
    'collision': 'The same native ID now has different content.',
    'refused': 'MAVEN could not store this record: it is too large or holds a credential.',
    'recovery_required': 'Earlier history was not captured. Recover it with maven recover.',
}


def ensure(store):
    """Create the local tables and turn indexes once. SQLite keeps the indexes current and can rebuild them."""
    if store.db.execute("SELECT 1 FROM sqlite_schema WHERE name='hm_turn_recent'").fetchone():
        return
    with store.transaction():
        for sql in _TABLES.split(';'):
            if sql.strip():
                store.db.execute(sql.strip())
        if store.db.execute("SELECT 1 FROM sqlite_schema WHERE name='hm_continuity_checkpoints'").fetchone():
            # An earlier offset was always a complete-line boundary, but it names no file. Keep it as a claim to verify.
            store.db.execute('''INSERT OR IGNORE INTO hm_capture_sources(project,harness,session,workstream,path,position,woken,state)
                SELECT project_id,harness,harness_session_id,'default',source_path,byte_offset,0,'idle'
                FROM hm_continuity_checkpoints WHERE source_path<>'inline' ORDER BY updated_at DESC''')
            store.db.execute('DROP TABLE hm_continuity_checkpoints')


def turns(store, project, where, *, after=None, before=None, order='DESC', limit=-1):
    """Stream turns by time, through a turn index when `where` names one.

    Two machines that both held a conversation before they synced saved each message twice. One version is enough.
    """
    sql, params = f'SELECT body,revision FROM hm_revisions AS r WHERE {_TURN}', []
    for name, value in where.items():
        sql += f' AND {_FIELD[name]}=?'
        params.append(value)
    for test, value in (('>', after), ('<', before)):
        if value is not None:
            sql += f' AND {_FIELD["at"]}{test}?'
            params.append(value)
    sql += ' AND NOT EXISTS (SELECT 1 FROM hm_revisions o WHERE o.doc=r.doc AND o.visible=1 AND o.revision<r.revision)'
    sql += f' ORDER BY {_FIELD["at"]} {order},{_FIELD["seq"]} {order} LIMIT ?'
    for body, revision in store.db.execute(sql, (project, *params, limit)):
        yield dict(json.loads(body)['data'], _revision=revision)


def spoken(store, project, harness, session, *, before=None):
    """What was typed in one conversation, newest first, with the part of its history another conversation holds."""
    source = _source(store, project, harness, session)

    def copied(other):
        for turn in turns(store, project, {'session': other, 'role': 'owner'}, before=before):
            if store.db.execute('SELECT 1 FROM hm_capture_entries WHERE source=? AND native=? AND turn=?',
                                (source['id'], turn['native_turn_id'], turn['turn_id'])).fetchone():
                yield turn
    return heapq.merge(turns(store, project, {'session': session, 'role': 'owner'}, before=before),
                       *map(copied, json.loads(source['kin']) if source else ()),
                       key=lambda t: (t['created_at'], t['seq']), reverse=True)


def versions(store, project, kind, key):
    """Every current version of one record. Two machines may have saved it differently before they synced."""
    return [{'id': key, 'revision': revision, 'data': json.loads(body)['data']} for body, revision in store.db.execute(
        'SELECT body,revision FROM hm_revisions WHERE visible=1 AND project_id=? AND kind=? AND id=?', (project, kind, key))]


def next_seq(store, project, branch):
    row = store.db.execute(f'SELECT max({_FIELD["seq"]}) FROM hm_revisions WHERE {_TURN} AND {_FIELD["branch"]}=?',
                           (project, branch)).fetchone()
    return (row[0] or 0) + 1


def question_for(store, project, workstream, branch, parent):
    """The assistant question a short reply answers: its parent, then this branch, then this workstream."""
    candidates = [v['data'] for v in versions(store, project, 'turn', parent) if v['data']['role'] == 'assistant'] if parent else []
    for where in ({'branch': branch, 'role': 'assistant'}, {'workstream': workstream, 'role': 'assistant'}):
        candidates.extend(turns(store, project, where, limit=3))
    return next((t['turn_id'] for t in candidates if t.get('speaker') != 'worker' and not t.get('is_compaction_summary')
                 and continuity._QUESTION_OPTIONS_RE.search(t.get('content') or '')), None)


# --- Waking a source ---


def wake(store, project, harness, session, path, *, workstream='default'):
    """Name one bound conversation and return at once. Repeated wakes collapse into one pending read."""
    ensure(store)
    with transcripts.opened(path, harness) as (fd, info):
        if transcripts.identity(fd, str(path), harness)['id'] != session:
            raise ValueError('That transcript belongs to a different conversation.')
        size = info.st_size
    now = time.time()
    store.db.execute('''INSERT INTO hm_capture_sources(project,harness,session,workstream,path,size,woken) VALUES(?,?,?,?,?,?,?)
        ON CONFLICT(project,harness,session) DO UPDATE SET path=excluded.path,size=excluded.size,woken=excluded.woken,
        state='catching_up',reason=NULL''', (project, harness, session, workstream, str(path), size, now))
    _woken.set()
    return describe(store, _source(store, project, harness, session))


def request(store, project):
    """Wake every transcript this device already follows for one project."""
    ensure(store)
    store.db.execute("UPDATE hm_capture_sources SET state='catching_up',reason=NULL,woken=? WHERE project=?", (time.time(), project))
    _woken.set()


def _source(store, project, harness, session):
    return store.db.execute('SELECT * FROM hm_capture_sources WHERE project=? AND harness=? AND session=?',
                            (project, harness, session)).fetchone()


# --- Reading one slice ---


def _locate(fd, info, source):
    """The position to read from, and whether the file was replaced. Never trust an offset its bytes don't confirm."""
    position, harness = source['position'], source['harness']

    def confirmed(at, mark):
        return at <= info.st_size and transcripts.fingerprint(fd, at, harness) == mark

    if source['fingerprint'] is None:
        # First use by this reader. An older offset counts only if a record really ends there.
        known = position if 0 < position <= info.st_size and os.pread(fd, 1, position - 1) == b'\n' else 0
        return known, False
    if confirmed(position, source['fingerprint']):
        return position, False
    for at, mark in reversed(json.loads(source['anchors'])):
        if at < position and confirmed(at, mark):
            return at, True
    return 0, True


def _anchored(anchors, position, mark):
    """Keep recent boundaries densely and older ones sparsely, so a rewrite rarely means rereading everything."""
    anchors = [a for a in anchors if a[0] < position] + [[position, mark]]
    if len(anchors) > ANCHORS:
        spans = [anchors[i + 1][0] - anchors[i - 1][0] for i in range(1, len(anchors) - 1)]
        # Drop the anchor whose neighbours are closest relative to their distance from the end.
        scores = [span / (position - anchors[i + 1][0] + 1) for i, span in enumerate(spans)]
        del anchors[1 + scores.index(min(scores))]
    return anchors


def advance(store, source):
    """Read and commit at most one slice."""
    with transcripts.opened(source['path'], source['harness']) as (fd, info):
        session = transcripts.identity(fd, source['path'], source['harness'])
        if session['id'] != source['session']:
            raise ValueError('That transcript belongs to a different conversation.')
        position, replaced = _locate(fd, info, source)
        gap = None
        if source['fingerprint'] is None and info.st_size - position > BACKLOG:
            # Follow the conversation from here. The unread part waits for an explicit recovery.
            end = transcripts.last_boundary(fd, info.st_size)
            gap, position = (position, end, 'recovery_required', None), end
        scan_at = source['scan_at'] if position == source['position'] and not replaced else None
        part = transcripts.read_slice(fd, position, scan_at)
        events, end, count = [], part.next, 0
        for start, stop, raw in part.records:
            event = transcripts.parse(source['harness'], raw, session)
            if event:
                events.append((start, stop, event))
                count += event['kind'] == 'turn'
                if count == MAX_EVENTS:
                    end = stop
                    break
        mark = transcripts.fingerprint(fd, end, source['harness'])
    with store.transaction():
        now = _source(store, source['project'], source['harness'], source['session'])
        if not now or (now['position'], now['generation'], now['scan_at']) != (
                source['position'], source['generation'], source['scan_at']):
            return  # A recovery moved the cursor while this slice was being read.
        _permitted(store, source['project'])
        # Whatever this range could not give before is settled again now.
        store.db.execute("DELETE FROM hm_capture_gaps WHERE source=? AND start>=? AND (start<? OR ?) AND reason<>'recovery_required'",
                         (source['id'], position, end, replaced))
        recovering = None if replaced else now['recover_until']
        if replaced:
            # Reading continues from proven common history to the new end, so an earlier recovery has nothing left to do.
            store.db.execute("DELETE FROM hm_capture_gaps WHERE source=? AND reason='recovery_required' AND (? OR start>=?)",
                             (source['id'], now['recover_until'] is not None, position))
            now = {**dict(now), 'last_turn': None, 'broken': 1, 'tools': '{}', 'captured_at': None, 'recover_until': None}
        writer = _Writer(store, now, session, replaced or bool(recovering))
        if gap:
            writer.gap(*gap)
        if part.oversized:
            writer.gap(*part.oversized, 'oversized', None)
        for start, stop, event in events:
            writer.add(start, stop, event)
        writer.finish()
        fresh = writer.counts
        waiting = end < info.st_size and (end > position or part.scan_at is not None and part.scan_at < info.st_size)
        done = recovering is not None and end >= recovering
        if done:
            store.db.execute("DELETE FROM hm_capture_gaps WHERE source=? AND reason='recovery_required' AND stop<=?",
                             (now['id'], end))
            writer.context = _latest_context(store, now)
        store.db.execute('''UPDATE hm_capture_sources SET position=?,fingerprint=?,scan_at=?,inode=?,size=?,anchors=?,
            generation=generation+?,state=?,reason=NULL,last_turn=?,broken=?,tools=?,context=?,captured_at=?,kin=?,
            captured=captured+?,duplicates=duplicates+?,excluded=excluded+?,recover_until=?,tail=? WHERE id=?''', (
            end, mark, part.scan_at, info.st_ino, info.st_size,
            json.dumps(_anchored(json.loads(now['anchors']), end, mark) if end > 0 else []), int(replaced),
            'catching_up' if waiting or now['woken'] != source['woken'] else 'current',
            writer.last_turn, int(writer.broken), json.dumps(writer.tools), writer.context, writer.at,
            json.dumps(sorted(writer.kin)), fresh['captured'], fresh['duplicates'], fresh['excluded'],
            None if done else recovering, None if done or not recovering else now['tail'], now['id']))


def _compaction_id(session, native):
    return 'cmp-' + hashlib.sha256(f'{session}:{native}'.encode()).hexdigest()[:16]


def _latest_context(store, source):
    """The newest compaction of this conversation, once all of its history has been read."""
    found = [r['data'] for r in store.iter_list(source['project'], 'compaction')
             if r['data']['harness_session_id'] == source['session'] and r['data'].get('native_compaction_id')]
    return max(found, key=lambda c: c['created_at'])['native_compaction_id'] if found else ''


def _permitted(store, project):
    record = store.get(project, 'project', project)
    if not record or record['data'].get('state', 'active') != 'active':
        raise ValueError('The project is not active.')
    if store.revoked(store.device_id) or recovery.held(store):
        raise ValueError('MAVEN is on hold on this device.')
    continuity._require_project_model_permitted(store, project)


class _Writer:
    """Applies one slice inside its transaction: turns, links, gaps and compactions in source order."""

    def __init__(self, store, source, session, corrects):
        self.store, self.source, self.session, self.corrects = store, source, session, corrects
        self.project, self.harness = source['project'], source['harness']
        self.last_turn, self.broken, self.tools = source['last_turn'], bool(source['broken']), json.loads(source['tools'])
        self.context, self.at = source['context'], source['captured_at']  # `at`: how far in time the history was read.
        self.kin = set(json.loads(source['kin']))  # Other conversations that hold turns this one was copied from.
        self.private = source['session'] == nexus_scope.reviewer_session(store)
        self.counts, self.links, self.seqs = Counter(), {}, {}
        self.latest = None        # The newest new turn, and the newest one a person wrote.
        self.latest_human = None

    def gap(self, start, stop, reason, native):
        self.store.db.execute('INSERT OR IGNORE INTO hm_capture_gaps(source,start,stop,reason,native) VALUES(?,?,?,?,?)',
                              (self.source['id'], start, stop, reason, native))
        if reason != 'preview':
            self.broken = True

    def _parent(self, event):
        """The nearest captured ancestor, or None at a root or across a gap. Never a guess."""
        if self.harness == 'agy':  # Its steps form one numbered line.
            parent, self.broken = (None if self.broken else self.last_turn), False
            return parent
        native = event['parent']
        if not isinstance(native, str):
            return None
        if native in self.links:
            return self.links[native]
        row = self.store.db.execute('SELECT turn FROM hm_capture_entries WHERE source=? AND native=?',
                                    (self.source['id'], native)).fetchone()
        if row:
            return row[0]
        key = _turn_id(self.harness, self.source['session'], native)  # Saved by an earlier version, which kept no links.
        return key if versions(self.store, self.project, 'turn', key) else None

    def add(self, start, stop, event):
        """Apply one record. One the store refuses becomes a gap and never holds up the rest."""
        self.at = event.get('at') or self.at
        if event['kind'] not in ('turn', 'compaction'):
            return self._add(start, stop, event)
        try:
            with self.store.transaction():
                self._add(start, stop, event)
        except ValueError:
            self.gap(start, stop, 'refused', event['native'])

    def _add(self, start, stop, event):
        if event['kind'] == 'gap':
            return self.gap(start, stop, event['reason'], event['native'])
        turn = self._parent(event)
        if event['kind'] == 'turn':
            turn = self._turn(start, stop, event, turn)
        elif event['kind'] == 'result' and event['failed']:
            self._used(event['tool'], failed=True)
        elif event['kind'] == 'compaction':
            self._compaction(event, turn)
        self.links[event['native']] = turn
        self.last_turn = turn

    def _used(self, name, path=None, *, failed=False):
        counts = self.tools.setdefault('counts', {})
        if name in counts or len(counts) < MAX_PATHS:
            used = counts.setdefault(name, [0, 0])
            used[failed] += 1
        paths = self.tools.setdefault('paths', [])
        if path and path not in paths and len(paths) < MAX_PATHS:
            paths.append(path)

    def _evidence(self):
        """What the tools before this reply did: names, counts and files written. Never their input or output."""
        parts = [f'{name} ×{max(used, bad)}' + (f' ({bad} failed)' if bad else '')
                 for name, (used, bad) in sorted(self.tools.get('counts', {}).items())]
        paths, self.tools = self.tools.get('paths', []), {}
        clean = continuity.filter_content('\n'.join(paths), role='assistant')['filtered_text'].splitlines()
        return ', '.join(parts) or None, clean

    def _turn(self, start, stop, event, parent):
        """Store one exchange turn. Returns the turn that later entries descend from."""
        speaker, tools = event['speaker'], event['tools']
        if speaker != 'assistant' and speaker != 'worker':
            self.tools = {}  # A new request starts a new exchange.
        text = continuity.filter_content(_whole(event['text']), role='assistant' if speaker in ('assistant', 'worker') else 'owner')
        turn = parent
        if self.private or not text['eligible']:
            self.counts['excluded'] += bool(event['text'].strip())
        else:
            turn = self._save(start, stop, event, parent, text)
        for tool in tools:
            self._used(tool['name'], tool['path'])
        return turn

    def _elsewhere(self, native):
        """Where other conversations of this project would hold this event. OMP copies entries into every fork and rewind."""
        if self.harness != 'omp':
            return []  # Antigravity numbers its steps, so equal IDs say nothing.
        rows = self.store.db.execute('''SELECT s.session,e.turn FROM hm_capture_entries e JOIN hm_capture_sources s ON s.id=e.source
            WHERE e.native=? AND e.source<>? AND s.project=? AND s.harness=?''',
            (native, self.source['id'], self.project, self.harness)).fetchall()
        sessions = {row[0] for row in rows} | {self.session['parent']} - {None}
        return sorted({_turn_id(self.harness, session, native) for session in sessions} | {row[1] for row in rows if row[1]})

    def _copied(self, keys, native, at, content):
        for key in keys:
            for found in versions(self.store, self.project, 'turn', key):
                data = found['data']
                if (data.get('native_turn_id'), data.get('created_at'), data['content']) == (native, at, content):
                    return found
        return None

    def _save(self, start, stop, event, parent, text):
        content, native = text['filtered_text'], event['native']
        key = _turn_id(self.harness, self.source['session'], native)
        found = versions(self.store, self.project, 'turn', key)
        if self.harness == 'agy' and event['at'] and found and all(v['data'].get('created_at') != event['at'] for v in found):
            # A rewound conversation reused this step number for something said at another time.
            native = f'{native}@{event["at"]}'
            key = _turn_id(self.harness, self.source['session'], native)
            found = versions(self.store, self.project, 'turn', key)
        others = [] if found else self._elsewhere(native)
        if not all(self.store.permitted(self.project, 'turn', k) for k in (key, *others)):
            self.counts['excluded'] += 1  # The owner erased this message. Neither a reread nor a copy brings it back.
            return parent
        if len(found) > 1:  # Two machines disagree. Never add a third version.
            self.counts['duplicates'] += 1
            return key
        if event['partial']:
            self.gap(start, stop, 'preview', event['native'])
        known, expected = found[0] if found else self._copied(others, native, event['at'], content), None
        if known and known['id'] != key:
            self.kin.add(known['data']['harness_session_id'])
        if known:
            old = known['data']
            same = old['content'] == content
            # Recovery filled the gap this turn was cut off by.
            joins = self.corrects and same and parent and not old.get('parent_turn_id') and known['id'] == key != parent
            if joins:
                expected = known['revision']
            elif same or event['partial']:
                self.counts['duplicates'] += 1
                self._evidence() if event['speaker'] in ('assistant', 'worker') else None
                return known['id']
            elif old.get('partial') or self.corrects and old.get('created_at') == event['at']:
                expected = known['revision']
            else:
                self.gap(start, stop, 'collision', event['native'])
                self.broken = False
                self.counts['duplicates'] += 1
                return known['id']
        evidence, files = self._evidence() if event['speaker'] in ('assistant', 'worker') else (None, [])
        role = {'human': 'owner', 'assistant': 'assistant', 'worker': 'assistant', 'peer': 'agent_peer',
                'delegated': 'fleet_assignment'}.get(event['speaker'], 'unknown')
        if known:
            parent = parent or known['data'].get('parent_turn_id')  # Not knowing it now does not disprove it.
            branch, fork = known['data']['branch_id'], known['data'].get('fork_from_turn_id')
        else:
            branch, fork = self._branch(native, parent)
        question = None
        if event['speaker'] == 'human' and len(content) <= 80 and continuity._SHORT_REPLY_RE.match(content):
            question = question_for(self.store, self.project, self.source['workstream'], branch, parent)
        data = {
            'turn_id': key, 'project_id': self.project, 'workstream_id': self.source['workstream'], 'branch_id': branch,
            'parent_turn_id': parent, 'fork_from_turn_id': fork, 'question_turn_id': question,
            'harness': self.harness, 'harness_session_id': self.source['session'], 'native_turn_id': native,
            'device_id': self.store.device_id, 'model': event['model'], 'role': role, 'speaker': event['speaker'],
            'content': content, 'artifact_refs': files, 'tool_evidence': evidence, 'is_compaction_summary': False,
            'created_at': event['at'] if isinstance(event['at'], str) else continuity._now_iso(),
            'seq': known['data']['seq'] if known else self._seq(branch), 'redactions': text['redactions'],
            'withheld_count': text['withheld_count'], 'excluded_categories': text['excluded_categories']}
        if event['partial']:
            data['partial'] = True
        if scope := self._scope(parent, question):
            data.update(scope)
        self.store.put(self.project, 'turn', key, data, expected=expected,
                       request_id=f'capture:{key}:{hashlib.sha256(content.encode()).hexdigest()[:16]}:{expected or ""}')
        self.counts['captured'] += 1
        at = data['created_at']
        if self.latest is None or at >= self.latest['created_at']:
            self.latest = data
        if role == 'owner' and (self.latest_human is None or at >= self.latest_human['created_at']):
            self.latest_human = data
        return key

    def _scope(self, *related):
        """Sharing limits carry over from the turns this one answers."""
        linked = [v['data'] for key in related if key for v in versions(self.store, self.project, 'turn', key)]
        scope = continuity._merge_scope(None, [{k: d.get(k) for k in ('source_id', 'classification', '_scope')} for d in linked])
        return {'_scope': scope} if scope else None

    def _branch(self, native, parent):
        """The parent's branch, or a new one when that parent already has a different continuation in this conversation."""
        main = self.source['session']
        found = parent and versions(self.store, self.project, 'turn', parent)
        if not found:
            return main, None
        before = found[0]['data']
        shared = before['harness_session_id'] != main
        # The unary plus keeps SQLite on the parent index. The session index would scan the whole conversation.
        taken = self.store.db.execute(f'''SELECT 1 FROM hm_revisions WHERE {_TURN} AND {_FIELD["parent"]}=?
            AND +{_FIELD["session"]}=? LIMIT 1''', (self.project, parent, main)).fetchone()
        if taken:
            return f'{main}:{native}', parent
        return (main, parent) if shared else (before['branch_id'], None)

    def _seq(self, branch):
        self.seqs[branch] = self.seqs[branch] + 1 if branch in self.seqs else next_seq(self.store, self.project, branch)
        return self.seqs[branch]

    def _compaction(self, event, turn):
        native = event['native']
        key = _compaction_id(self.source['session'], native)
        found = versions(self.store, self.project, 'compaction', key)
        if self.harness == 'agy' and event['at'] and found and all(v['data']['created_at'] != event['at'] for v in found):
            native = f'{native}@{event["at"]}'  # A step number reused after a rewind, as in _save.
            key = _compaction_id(self.source['session'], native)
            found = versions(self.store, self.project, 'compaction', key)
        # Rereading old history never makes an old compaction current. A recovery settles it at its end.
        current = versions(self.store, self.project, 'compaction', _compaction_id(self.source['session'], self.context))
        if not self.source['recover_until'] and all((event['at'] or '') >= v['data']['created_at'] for v in current):
            self.context = native
        if found:
            return
        summary = continuity.filter_content('' if self.private else _whole(event['summary']), role='assistant')
        data = {'compaction_id': key, 'project_id': self.project, 'workstream_id': self.source['workstream'],
                'branch_id': self.source['session'], 'harness': self.harness, 'harness_session_id': self.source['session'],
                'device_id': self.store.device_id, 'native_compaction_id': native, 'before_turn_id': turn,
                'kept_native_id': event['kept'], 'summary_text': summary['filtered_text'], 'generated_summary': True,
                'redactions': summary['redactions'], 'tokens_before': event['tokens_before'],
                'tokens_after': event['tokens_after'], 'created_at': event['at'] or continuity._now_iso()}
        if scope := self._scope(turn):
            data.update(scope)
        self.store.put(self.project, 'compaction', key, data, expected=None, request_id=f'capture:{key}')

    def finish(self):
        self.store.db.executemany('INSERT OR REPLACE INTO hm_capture_entries(source,native,turn) VALUES(?,?,?)',
                                  ((self.source['id'], native, turn) for native, turn in self.links.items()))
        if self.latest:
            continuity.note_activity(self.store, self.project, self.source['workstream'], self.harness, self.source['session'],
                                     self.latest, self.latest_human)


def _whole(text):
    """JavaScript can cut a character in half. The rest of that text is still worth keeping."""
    return text.encode('utf-8', 'replace').decode()


def final_reply(store, project, turn, reply):
    """The newest reply to a request, including one from a retry or rewind that OMP moved to another conversation."""
    waiting = [turn['turn_id']]
    for key in waiting:
        for child in turns(store, project, {'parent': key, 'role': 'assistant'}):
            waiting.append(child['turn_id'])
            if reply is None or child['created_at'] > reply['created_at']:
                reply = child
        if len(waiting) > 200:
            break  # A very long answer in its own conversation. The caller already found its end by time.
    return reply


def _turn_id(harness, session, native):
    return 'turn-' + hashlib.sha256(f'{harness}:{session}:{native}'.encode()).hexdigest()[:20]


# --- The one background reader ---


def step(store):
    """Serve the source that has waited longest. Returns whether any source is still waiting."""
    ensure(store)
    source = store.db.execute("SELECT * FROM hm_capture_sources WHERE state='catching_up' ORDER BY served,id LIMIT 1").fetchone()
    if not source:
        return False
    store.db.execute('UPDATE hm_capture_sources SET served=? WHERE id=?', (time.time(), source['id']))
    try:
        if source['woken'] > source['served']:
            verify_deliveries(store, source)  # Once per wake, however far behind the reading is.
        advance(store, source)
    except sqlite3.OperationalError:
        return False  # A busy database. The source keeps waiting and is tried again shortly.
    except _ERRORS as exc:
        # The position never moved. The next hook or restart tries again from the same boundary.
        state, reason = 'blocked', str(exc)[:200] if isinstance(exc, ValueError) else 'The transcript could not be read.'
        if not os.path.exists(source['path']):
            state, reason = 'missing', 'The transcript file no longer exists.'
        store.db.execute('UPDATE hm_capture_sources SET state=?,reason=? WHERE id=?', (state, reason, source['id']))
    return True


def drain(store, limit=100_000):
    """Read every waiting source to its end in this process."""
    while limit and step(store):
        limit -= 1


def _settle(store):
    """Pick up lines written shortly after the wake that announced them."""
    now = time.time()
    for row in store.db.execute("SELECT id,path,position FROM hm_capture_sources WHERE state='current' AND woken>? AND served<?",
                                (now - SETTLE, now - 1)).fetchall():
        try:
            grown = os.stat(row['path']).st_size != row['position']
        except OSError:
            continue
        if grown:
            store.db.execute("UPDATE hm_capture_sources SET state='catching_up' WHERE id=?", (row['id'],))


def background(runtime):
    """Only the service holding the profile lock reads transcripts, so no two readers share a cursor."""
    while not runtime.stop.is_set():
        try:
            with closing(runtime.open(runtime.root)) as store:
                ensure(store)
                store.db.execute("UPDATE hm_capture_sources SET state='catching_up' WHERE state IN ('current','blocked') AND woken>?",
                                 (time.time() - REJOIN,))
                while not runtime.stop.is_set():
                    began = time.monotonic()
                    if step(store):
                        # A long recovery leaves the database free at least half the time for hooks and people.
                        runtime.stop.wait(time.monotonic() - began)
                    else:
                        _settle(store)
                        _woken.wait(1)
                        _woken.clear()
        except _ERRORS:
            pass  # A held or busy profile is retried; every cursor is already durable.
        runtime.stop.wait(5)


# --- Delivery receipts, independent of how far capture has read ---


def verify_deliveries(store, source):
    """Confirm prepared context against the recent end of the transcript. A miss is pending until it expires."""
    continuity._ensure_local_tables(store)
    pending = store.db.execute('''SELECT delivery_id,content_digest,prepared_at FROM hm_continuity_deliveries
        WHERE harness=? AND harness_session_id=? AND status IN ('prepared','partial') AND delivered_tokens>0''',
        (source['harness'], source['session'])).fetchall()
    if not pending:
        return
    found = transcripts.adapters.delivered_blocks(source['path'], source['harness'])
    now = datetime.now(timezone.utc)
    for row in pending:
        if found.get(row['delivery_id']) == row['content_digest']:
            continuity.settle_delivery(store, row['delivery_id'], loaded=True)
        elif (now - datetime.fromisoformat(row['prepared_at'])).total_seconds() > CONFIRM:
            continuity.settle_delivery(store, row['delivery_id'], loaded=False)


# --- Status ---


def describe(store, source):
    gaps = [dict(id=g['id'], start=g['start'], end=g['stop'], reason=g['reason'], detail=GAPS[g['reason']])
            for g in store.db.execute('SELECT * FROM hm_capture_gaps WHERE source=? ORDER BY start LIMIT ?',
                                      (source['id'], SHOWN_GAPS))]
    behind = max(0, source['size'] - source['position'])
    state = source['state']
    if state not in ('catching_up', 'blocked'):
        # Idle: an earlier version's position that this reader has not checked yet.
        state = 'partial' if gaps or state == 'idle' or state == 'missing' and behind else 'current'
    return {'harness': source['harness'], 'session_id': source['session'], 'state': state, 'reason': source['reason'],
            'bytes_behind': behind, 'last_captured_at': source['captured_at'], 'captured': source['captured'],
            'duplicates_skipped': source['duplicates'], 'excluded': source['excluded'], 'gaps': gaps,
            'recovering_until': source['recover_until'], 'context': source['context']}


def status(store, project, harness=None, session=None):
    ensure(store)
    rows = store.db.execute('''SELECT * FROM hm_capture_sources WHERE project=? AND harness=coalesce(?,harness)
        AND session=coalesce(?,session) ORDER BY captured_at DESC,id''', (project, harness, session))
    return [describe(store, row) for row in rows]


def coverage(store, project_id: str) -> dict[str, Any]:
    """How much of this project's native history on this device is captured. Says nothing about other devices."""
    sessions = status(store, project_id)
    states = {s['state'] for s in sessions}
    state = next((s for s in ('blocked', 'catching_up', 'partial', 'current') if s in states), 'none')
    # Everything said before this moment is captured. A finished conversation never holds it back.
    behind = [s['last_captured_at'] for s in sessions if s['state'] == 'catching_up']
    unknown = 'blocked' in states or None in behind
    through = None if unknown else min(behind, default=datetime.now(timezone.utc).isoformat())
    return {'state': state, 'bytes_behind': sum(s['bytes_behind'] for s in sessions),
            'captured_through': through, 'sessions': sessions}


# --- Recovering history an earlier version missed ---


def recover(store, args):
    """Move one conversation's cursor back to its uncaptured history, or return it to the live end."""
    ensure(store)
    project, session, action = portfolio.uid(args.get('project_id')), args.get('session'), args.get('action')
    with store.transaction():
        _permitted(store, project)
        if action == 'start' and args.get('transcript_path'):
            wake(store, project, args.get('harness', 'omp'), session, args['transcript_path'])
        source = _source(store, project, args.get('harness', 'omp'), session)
        if not source:
            raise ValueError('MAVEN has not followed that conversation on this device. Name its transcript.')
        if action == 'stop':
            if source['recover_until'] is None:
                raise ValueError('No recovery is running for that conversation.')
            # Keep what was recovered. The rest stays recorded as a gap, and the live end resumes.
            store.db.execute("DELETE FROM hm_capture_gaps WHERE source=? AND reason='recovery_required' AND stop<=?",
                             (source['id'], source['position']))
            store.db.execute("UPDATE hm_capture_gaps SET start=max(start,?) WHERE source=? AND reason='recovery_required'",
                             (source['position'], source['id']))
            _move(store, source, source['tail'], None, None)
            newest = max((t['created_at'] for role in ('owner', 'assistant')
                          for t in turns(store, project, {'session': session, 'role': role}, limit=1)), default=None)
            store.db.execute('UPDATE hm_capture_sources SET captured_at=?,context=? WHERE id=?',
                             (newest, _latest_context(store, source), source['id']))
        elif action == 'start':
            if source['fingerprint'] is None:
                # Nothing was read by this version yet. Everything after a proven earlier position is uncaptured.
                with transcripts.opened(source['path'], source['harness']) as (fd, info):
                    start = 0 if args.get('rerun') else _locate(fd, info, source)[0]
                    tail = transcripts.last_boundary(fd, info.st_size)
                store.db.execute('INSERT OR IGNORE INTO hm_capture_gaps(source,start,stop,reason) VALUES(?,?,?,?)',
                                 (source['id'], start, tail, 'recovery_required'))
                _move(store, source, start, tail, tail)
            elif source['recover_until'] is None:
                gap = store.db.execute("SELECT min(start) FROM hm_capture_gaps WHERE source=? AND reason='recovery_required'",
                                       (source['id'],)).fetchone()
                start = 0 if args.get('rerun') else gap[0]
                if start is None:
                    raise ValueError('Nothing to recover: that conversation has no uncaptured history. '
                                     'Use --rerun to check it again from the start.')
                _move(store, source, start, source['position'], source['position'])
        else:
            raise ValueError('Choose start or stop.')
        return describe(store, _source(store, project, source['harness'], session))


def _move(store, source, position, until, tail):
    with transcripts.opened(source['path'], source['harness']) as (fd, info):
        if position > info.st_size:
            raise ValueError('The transcript is shorter than expected. Nothing was changed.')
        mark = transcripts.fingerprint(fd, position, source['harness'])
    # The cursor no longer follows the previous entry, so nothing may be linked across the jump.
    store.db.execute('''UPDATE hm_capture_sources SET position=?,fingerprint=?,scan_at=NULL,generation=generation+1,state='catching_up',
        reason=NULL,recover_until=?,tail=?,last_turn=NULL,broken=1,tools='{}' WHERE id=?''',
        (position, mark, until, tail, source['id']))
    _woken.set()


def audit(store, project, harness, session, path=None, *, sample=5):
    """Read one whole transcript, without writing, and compare every eligible event with what is stored."""
    ensure(store)
    source = _source(store, project, harness, session)
    path = path or source and source['path']
    if not path:
        raise ValueError('MAVEN has not followed that conversation on this device. Name its transcript.')
    private = session == nexus_scope.reviewer_session(store)
    counts, gaps, missing, changed, branches = Counter(), Counter(), [], [], set()
    first = last = None
    with transcripts.opened(path, harness) as (fd, info):
        native = transcripts.identity(fd, str(path), harness)
        if native['id'] != session:
            raise ValueError('That transcript belongs to a different conversation.')
        position, scan_at = 0, None
        while True:
            part = transcripts.read_slice(fd, position, scan_at)
            if part.oversized:
                gaps['oversized'] += 1
            if part.next == position and (part.scan_at is None or part.scan_at >= info.st_size):
                break
            position, scan_at = part.next, part.scan_at
            for start, _, raw in part.records:
                event = transcripts.parse(harness, raw, native)
                if not event:
                    continue
                if event['kind'] == 'gap':
                    gaps[event['reason']] += 1
                elif event['kind'] == 'compaction':
                    counts['compactions'] += 1
                elif event['kind'] == 'turn':
                    text = continuity.filter_content(_whole(event['text']), role='owner')
                    if private or not text['eligible']:
                        counts['excluded'] += bool(event['text'].strip())
                        continue
                    counts['eligible'] += 1
                    counts[event['speaker']] += 1
                    first, last = first or event['at'], event['at'] or last
                    linked = source and store.db.execute('SELECT turn FROM hm_capture_entries WHERE source=? AND native=?',
                                                         (source['id'], event['native'])).fetchone()
                    found = [v['data'] for key in {_turn_id(harness, session, event['native']), linked and linked[0]} - {None}
                             for v in versions(store, project, 'turn', key)
                             if str(v['data'].get('native_turn_id')).partition('@')[0] == event['native']]
                    same = [d for d in found if d['content'] == text['filtered_text']]
                    if same:
                        counts['captured'] += 1
                        branches.add(same[0]['branch_id'])
                        continue
                    listed, name = (changed, 'changed') if found else (missing, 'missing')
                    counts[name] += 1
                    if len(listed) < sample:
                        listed.append({'native_id': event['native'], 'at': event['at'], 'offset': start})
    return {'harness': harness, 'session_id': session, 'size': info.st_size, 'read_through': position,
            'first': first, 'last': last, 'counts': dict(counts), 'branches': len(branches), 'unread': dict(gaps),
            'missing': missing, 'changed': changed, 'checkpoint': source and describe(store, source)}
