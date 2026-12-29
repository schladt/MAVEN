"""Offline, device-local SQLite upgrade and exact-revision observation import."""
from __future__ import annotations

from contextlib import closing, contextmanager
import fcntl
import json
import os
from pathlib import Path
import re
import sqlite3
from uuid import uuid4

from . import clocks
from .store import _columns, _database, _schema


def _observations(lines):
    # Never print the input, even for malformed JSON. Multiple successes may
    # be replays; the earliest confirmation is still only an upper bound.
    result = {}
    for line in lines:
        try:
            if len(line) > 16384:
                raise ValueError
            row = json.loads(line)
            if (not isinstance(row, dict) or row.keys() !=
                    {'project_id', 'kind', 'record_id', 'revision', 'started_at', 'finished_at'}
                    or row['kind'] not in ('task', 'knowledge')):
                raise ValueError
            key = row['project_id'], row['kind'], row['record_id'], row['revision']
            if not all(isinstance(v, str) and v and '\0' not in v for v in key) or not re.fullmatch('[0-9a-f]{64}', key[3]):
                raise ValueError
            start, end = (clocks.micros(row[k]) for k in ('started_at', 'finished_at'))
            if not (start is not None and end is not None and 0 < start <= end <= clocks.now_us()
                    and all(row[k].endswith(('Z', '+00:00')) for k in ('started_at', 'finished_at'))):
                raise ValueError
        except (ValueError, UnicodeError, RecursionError):
            raise ValueError('Supply only project_id, kind (task or knowledge), record_id, revision and UTC started_at/finished_at.') from None
        result[key] = min(end, result.get(key, end))
    return [[*key, end] for key, end in result.items()]


def _snapshot(db, path):
    backup = path.with_name('before-timestamps-' + uuid4().hex + '.sqlite3')
    os.close(os.open(backup, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    try:
        with closing(sqlite3.connect(backup)) as copy:
            db.backup(copy)
            copy.execute('PRAGMA trusted_schema=OFF')
            if copy.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
                raise ValueError('Snapshot failed its SQLite check; profile not changed.')
    except BaseException:
        backup.unlink(missing_ok=True)
        raise
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)
    return backup.name


@contextmanager
def _offline(root, write):
    if not (root / 'maven.sqlite3').is_file():
        raise ValueError('Select an existing private MAVEN profile.')
    root, path = _database(root)
    lock = root / 'service.lock'
    fd = os.open(lock, os.O_NOFOLLOW | os.O_RDWR | (os.O_CREAT if write else 0), 0o600) if write or lock.exists() else None
    try:
        if fd is not None:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ValueError('Stop the profile service before timestamp maintenance.') from None
        with closing(sqlite3.connect(path.as_uri() + ('?mode=rw' if write else '?mode=ro'), uri=True,
                                     isolation_level=None, timeout=0)) as db:
            db.execute('PRAGMA trusted_schema=OFF')
            db.execute('PRAGMA foreign_keys=ON')
            if write:
                # Retain the exclusive WAL lock across backup and migration.
                db.execute('PRAGMA locking_mode=EXCLUSIVE')
                try:
                    db.execute('BEGIN EXCLUSIVE')
                    db.commit()
                except sqlite3.OperationalError:
                    raise ValueError('Close other profile connections before timestamp maintenance.') from None
            else:
                db.execute('BEGIN')
            yield db, path
    finally:
        if fd is not None:
            os.close(fd)


def _local_dates(db, table):
    name = clocks.quote(table)
    fields = {r[1] for r in db.execute(f'PRAGMA table_info({name})')}
    for col in clocks.CLOCKS:
        if col not in fields:
            db.execute(f'ALTER TABLE {name} ADD COLUMN {col} INTEGER')
    # Only local lifecycle evidence. Provider times, deadlines and the time
    # of migration itself do not establish when a historical row was saved.
    created = next((k for k in ('created_at', 'recorded_at', 'prepared_at', 'bound_at', 'applied_at',
                                'imported_at', 'activated_at', 'revoked_at', 'surrendered_at', 'ran_at')
                    if k in fields), 'observed' if table == 'hm_batches' else None)
    changes = [k for k in ('updated_at', 'confirmed_at', 'resolved_at', 'indexed_at', 'verified_at', 'checked_at',
                           'last_recovery_at', 'owner_released_at', 'last_verified_at', 'last_drill_at') if k in fields]
    if created:
        changes.append(created)
    if not changes:
        return
    times = [f'maven_iso_us({k})' for k in changes]
    latest = times[0] if len(times) == 1 else '(SELECT max(stamp) FROM (' + ' UNION ALL '.join(
        f'SELECT {t} AS stamp' for t in times) + '))'
    assignment = f'updated_at_us=coalesce(updated_at_us,{latest})'
    if created:
        assignment += f',created_at_us=coalesce(created_at_us,maven_iso_us({created}))'
    db.execute(f'UPDATE {name} SET {assignment}')


def _upgrade(db):
    for sql in _schema()[0]:
        db.execute(sql)
    _columns(db)
    names = set(clocks.tables(db))
    for table in sorted(names - {'hm_change_time', 'hm_revision_time'}):
        _local_dates(db, table)
    if 'hm_revision_time' in names:
        db.execute('''WITH events AS (SELECT key FROM json_each(?))
            UPDATE hm_revisions SET
            author_created_at_us=CASE WHEN kind NOT IN events THEN maven_iso_us(t.created_at) END,
            author_updated_at_us=CASE WHEN kind IN events OR maven_iso_us(t.updated_at)<maven_iso_us(t.created_at)
                THEN NULL ELSE maven_iso_us(t.updated_at) END,
            created_at_us=maven_iso_us(t.recorded_at) FROM hm_revision_time t WHERE hm_revisions.revision=t.revision''',
            (json.dumps(clocks.EVENT_FIELDS),))
        for table in ('hm_requests', 'maven_intents'):
            if table in names:
                db.execute(f'''UPDATE {table} SET created_at_us=maven_iso_us(t.recorded_at),
                    updated_at_us=maven_iso_us(t.recorded_at) FROM hm_revision_time t
                    WHERE {table}.revision=t.revision''')
        db.execute('DROP TABLE hm_revision_time')
    if 'hm_change_time' in names:
        db.execute('''UPDATE hm_log SET created_at_us=maven_iso_us(t.recorded_at),updated_at_us=maven_iso_us(t.recorded_at)
            FROM hm_change_time t WHERE hm_log.sequence=t.sequence''')
        db.execute('DROP TABLE hm_change_time')
    db.execute('UPDATE hm_profile SET version=2 WHERE singleton=1')


def _revision_plan(db, version, names):
    """Stage metadata only. The same read-only plan drives preview and apply."""
    db.create_function('maven_iso_us', 1, clocks.micros, deterministic=True)
    db.execute('''CREATE TEMP TABLE dates(revision TEXT PRIMARY KEY, born INTEGER, changed INTEGER,
        written INTEGER, inserted INTEGER, imported INTEGER, basis TEXT, event INTEGER) WITHOUT ROWID''')
    # A copied updated_at is not evidence for a subsequent native edit.
    # Keep source writes separate even when there is only one retained revision.
    db.execute('''WITH source AS MATERIALIZED (
        SELECT revision, json_array_length(body,'$.parents') AS n, json_extract(body,'$.parents[0]') AS parent,
            maven_iso_us(json_extract(body,'$.data.created_at')) AS born,
            maven_iso_us(json_extract(body,'$.data.updated_at')) AS changed,
            maven_iso_us(json_extract(body,'$.data.legacy_provenance.written_at')) AS written
        FROM hm_revisions WHERE ready=1 AND origin IS NOT NULL AND kind NOT IN (SELECT key FROM json_each(?))
            AND json_type(body,'$.authored') IS NULL)
        INSERT INTO dates(revision,born,changed,written)
        SELECT s.revision,s.born,CASE WHEN s.n=0 OR (s.n=1 AND p.revision IS NOT NULL AND s.changed IS NOT p.changed)
            THEN s.changed END,s.written
        FROM source s LEFT JOIN source p ON p.revision=s.parent
        WHERE s.born IS NOT NULL OR s.changed IS NOT NULL OR s.written IS NOT NULL''', (json.dumps(clocks.EVENT_FIELDS),))

    local = 'r.ready=1 AND r.origin=(SELECT device FROM hm_profile WHERE singleton=1)'
    evidence = []
    if 'portfolio_import_records' in names:
        evidence.append(f'''SELECT r.revision,maven_iso_us(i.imported_at) AS stamp,'portfolio' AS basis
            FROM portfolio_import_records i JOIN hm_revisions r
              ON r.project_id=i.dest_project_id AND r.kind=i.dest_kind AND r.id=i.dest_record_id
            WHERE {local} AND json_array_length(r.body,'$.parents')=0
              AND json_extract(r.body,'$.data._legacy.rehearsal_id')=i.rehearsal_id
              AND json_extract(r.body,'$.data._legacy.legacy_digest')=i.record_digest
              AND instr(r.request_id,'pi-'||i.rehearsal_id||'-')=1
            GROUP BY r.doc HAVING count(*)=1''')
    if 'local_cutover_records' in names:
        evidence.append(f'''SELECT r.revision,maven_iso_us(i.applied_at) AS stamp,'cutover' AS basis
            FROM local_cutover_records i JOIN hm_revisions r ON r.revision=i.new_maven_revision
              AND r.project_id=i.project_id AND r.kind=i.dest_kind AND r.id=i.record_id WHERE {local}''')
    for table, prefix in (('vault_import_runs', 'vault_import'), ('ops_import_runs', 'opsimp')):
        if table in names:
            evidence.append(f'''SELECT r.revision,maven_iso_us(i.imported_at) AS stamp,'{prefix}' AS basis
                FROM {table} i JOIN hm_revisions r ON instr(r.request_id,'{prefix}:'||i.rehearsal_id||':')=1
                WHERE {local} AND length(i.rehearsal_id)>0''')
    if evidence:
        db.execute(f'''INSERT INTO dates(revision,inserted,imported,basis)
            SELECT revision,CASE WHEN basis IN ('portfolio','cutover') THEN stamp END,stamp,basis
            FROM ({' UNION ALL '.join(evidence)}) WHERE stamp IS NOT NULL
            GROUP BY revision HAVING count(*)=1
            ON CONFLICT(revision) DO UPDATE SET inserted=excluded.inserted,imported=excluded.imported,basis=excluded.basis''')
    # Derive only the event designated by the record kind. A copied message
    # in a version record still carries the original collection and send times.
    current = {r[1] for r in db.execute('PRAGMA table_info(hm_revisions)')}
    missing = 'AND event_at_us IS NULL' if 'event_at_us' in current else ''
    cases = ' '.join(f"WHEN '{kind}' THEN '$.data.{field}'" for kind, field in clocks.EVENT_FIELDS.items())
    db.execute(f'''INSERT INTO dates(revision,event)
        SELECT revision,maven_iso_us(json_extract(body,CASE kind {cases} END)) FROM hm_revisions
        WHERE ready=1 AND kind IN (SELECT key FROM json_each(?)) {missing}
        ON CONFLICT(revision) DO UPDATE SET event=excluded.event''', (json.dumps(clocks.EVENT_FIELDS),))
    db.execute('UPDATE dates SET changed=NULL WHERE changed<born')
    if version == 2:
        if 'imported_at_us' in current:
            db.execute('''UPDATE dates SET written=CASE WHEN r.source_written_at_us IS NULL THEN written END,
                imported=CASE WHEN r.imported_at_us IS NULL THEN imported END
                FROM hm_revisions r WHERE dates.revision=r.revision''')
        db.execute('''UPDATE dates SET born=CASE WHEN r.author_created_at_us IS NULL THEN born END,
            changed=CASE WHEN r.author_updated_at_us IS NULL AND
                (r.author_created_at_us IS NULL OR changed>=r.author_created_at_us) THEN changed END,
            inserted=CASE WHEN r.created_at_us IS NULL THEN inserted END
            FROM hm_revisions r WHERE dates.revision=r.revision''')
    elif 'hm_revision_time' in names:
        db.execute('''UPDATE dates SET born=CASE WHEN maven_iso_us(t.created_at) IS NULL THEN born END,
            changed=CASE WHEN maven_iso_us(t.updated_at) IS NULL AND
                (maven_iso_us(t.created_at) IS NULL OR changed>=maven_iso_us(t.created_at)) THEN changed END,
            inserted=CASE WHEN maven_iso_us(t.recorded_at) IS NULL THEN inserted END
            FROM hm_revision_time t WHERE dates.revision=t.revision''')
    db.execute('DELETE FROM dates WHERE coalesce(born,changed,written,inserted,imported,event) IS NULL')
    if version == 2:
        # Repair earlier projections, never the immutable revision or signature.
        db.execute('''INSERT OR IGNORE INTO dates(revision) SELECT revision FROM hm_revisions
            WHERE author_updated_at_us<author_created_at_us OR
              (kind IN (SELECT key FROM json_each(?)) AND
               (author_created_at_us IS NOT NULL OR author_updated_at_us IS NOT NULL))''',
            (json.dumps(clocks.EVENT_FIELDS),))
    events = dict(db.execute('''SELECT r.kind,count(*) FROM dates d JOIN hm_revisions r USING(revision)
        WHERE d.event IS NOT NULL GROUP BY r.kind'''))
    counts = db.execute('''SELECT count(*),count(born),count(changed),count(written),count(inserted),
                           count(imported),count(event) FROM dates''').fetchone()
    return dict(zip(('revisions', 'author_created', 'author_updated', 'legacy_write', 'local_insert', 'import', 'event'),
                    counts), event_kinds=events)


def _apply_dates(db, names, matches, version):
    # A maintenance correction is not a lifecycle event. Suspend only our own
    # update triggers inside this exclusive transaction; rollback restores DDL too.
    receipts = {'hm_requests', 'maven_intents'} & names
    affected = {'hm_revisions'} | receipts
    if version == 1:
        _upgrade(db)
        affected = clocks.tables(db)
    else:
        _columns(db)
        for table in affected:
            for event in ('guard', 'update'):
                db.execute('DROP TRIGGER ' + clocks.quote(f'maven_{event}_{table}'))
    db.execute('''WITH events AS (SELECT key FROM json_each(?))
        UPDATE hm_revisions AS r SET
        author_created_at_us=CASE WHEN r.kind NOT IN events THEN coalesce(r.author_created_at_us,d.born) END,
        author_updated_at_us=CASE WHEN r.kind IN events OR
            coalesce(r.author_updated_at_us,d.changed)<coalesce(r.author_created_at_us,d.born)
            THEN NULL ELSE coalesce(r.author_updated_at_us,d.changed) END,
        event_at_us=coalesce(r.event_at_us,d.event),source_written_at_us=coalesce(r.source_written_at_us,d.written),
        created_at_us=coalesce(r.created_at_us,d.inserted),imported_at_us=coalesce(r.imported_at_us,d.imported),
        import_basis=coalesce(r.import_basis,d.basis) FROM dates d WHERE r.revision=d.revision''',
        (json.dumps(clocks.EVENT_FIELDS),))
    for table in receipts:
        db.execute(f'''UPDATE {table} SET created_at_us=d.inserted,updated_at_us=coalesce({table}.updated_at_us,d.inserted)
            FROM dates d WHERE d.inserted IS NOT NULL AND {table}.revision=d.revision AND {table}.created_at_us IS NULL''')
    if matches:
        db.execute('''UPDATE hm_revisions SET saved_by_us=j.value->>1 FROM json_each(?) j
                      WHERE revision=j.value->>0''', (json.dumps(matches),))
    for table in affected:
        clocks.install(db, table)
    installed = {r[0] for r in db.execute("SELECT sql FROM sqlite_schema WHERE name GLOB 'hm_*'")}
    if not _schema()[1] <= installed or clocks.missing(db) or db.execute('PRAGMA foreign_key_check').fetchone():
        raise ValueError('Profile schema or references differ from the supported upgrade; changes rolled back.')


def _matched(db, entries, version):
    if not entries:
        return []
    # Do not attach evidence to an unresolved branch, missing ancestry or a
    # different project, even when the caller knows a valid revision digest.
    if version == 2:
        free = '''AND (r.author_updated_at_us IS NULL OR r.author_updated_at_us<r.author_created_at_us)
            AND (r.saved_by_us IS NULL OR r.saved_by_us>j.value->>4)'''
    elif 'hm_revision_time' in clocks.tables(db):
        free = '''AND NOT EXISTS (SELECT 1 FROM hm_revision_time t WHERE t.revision=r.revision
            AND maven_iso_us(t.updated_at) IS NOT NULL AND
                (maven_iso_us(t.created_at) IS NULL OR maven_iso_us(t.updated_at)>=maven_iso_us(t.created_at)))'''
    else:
        free = ''
    return list(db.execute(f'''SELECT r.revision,j.value->>4 FROM json_each(?) j JOIN hm_revisions r
        ON r.revision=j.value->>3 AND r.project_id=j.value->>0 AND r.kind=j.value->>1 AND r.id=j.value->>2
        WHERE r.ready AND r.origin IS NOT NULL {free}
        AND NOT EXISTS (SELECT 1 FROM dates d WHERE d.revision=r.revision AND d.changed IS NOT NULL)
        AND (SELECT count(*) FROM hm_revisions v WHERE v.visible=1 AND v.doc=r.doc)=1
        AND NOT EXISTS (SELECT 1 FROM hm_revisions h WHERE h.doc=r.doc AND NOT h.ready)''', (json.dumps(entries),)))


def _report(db, version):
    tables = clocks.tables(db)
    missing = clocks.missing(db)
    coverage = {}
    for table in tables:
        if table not in missing:
            rows, created, updated = db.execute(f'''SELECT count(*),count(created_at_us),count(updated_at_us)
                FROM {clocks.quote(table)}''').fetchone()
            coverage[table] = dict(rows=rows, created=created, updated=updated)
    return dict(schema=version, tables=len(tables), missing=missing, coverage=coverage)


def maintain(root, *, apply=False, observations=(), expected_device=None, restore=None, upgrade_only=False):
    entries = _observations(observations)
    if restore and (not apply or entries or not re.fullmatch(r'before-timestamps-[0-9a-f]{32}\.sqlite3', restore)):
        raise ValueError('Use --apply --restore with a snapshot basename and no observations.')
    with _offline(Path(root), apply) as (db, path):
        device, version = db.execute('SELECT device,version FROM hm_profile WHERE singleton=1').fetchone()
        if version not in (1, 2) or expected_device and device != expected_device:
            raise ValueError('Unsupported profile schema or device mismatch; no changes made.')
        if upgrade_only and version == 2:
            return None
        if restore:
            source = path.with_name(restore)
            try:
                info = source.lstat()
            except FileNotFoundError:
                raise ValueError('Timestamp snapshot not found in this profile. Check the snapshot basename and --root. No changes made.') from None
            if source.is_symlink() or not source.is_file() or info.st_nlink != 1 or info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise ValueError('Use an owner-private snapshot inside this profile.')
            with closing(sqlite3.connect(source.as_uri() + '?mode=ro', uri=True)) as prior:
                prior.execute('PRAGMA trusted_schema=OFF')
                if (prior.execute('SELECT device FROM hm_profile WHERE singleton=1').fetchone() != (device,)
                        or prior.execute('PRAGMA quick_check').fetchone()[0] != 'ok'):
                    raise ValueError('Snapshot device or integrity mismatch; no changes made.')
                snapshot = _snapshot(db, path)
                prior.backup(db)
                return dict(status='restored', snapshot=snapshot)
        names = set(clocks.tables(db))
        evidence = _revision_plan(db, version, names)
        matches = _matched(db, entries, version)
        snapshot = None
        if apply and (version == 1 or matches or evidence['revisions']):
            snapshot = _snapshot(db, path)
            with db:
                db.execute('BEGIN EXCLUSIVE')
                _apply_dates(db, names, matches, version)
                version = 2
        if upgrade_only:
            return snapshot
        return dict(status='applied' if apply else 'preview', snapshot=snapshot, matched=len(matches),
                    skipped=len(entries)-len(matches), evidence=evidence, **_report(db, version))
