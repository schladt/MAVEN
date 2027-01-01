"""Local row times. Persistent triggers work with plain SQLite and trusted_schema=OFF."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import re
import sqlite3
import time

EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
CLOCKS = ('created_at_us', 'updated_at_us')
EVENT_FIELDS = {
    'vault_message': 'collected_at',
    'vault_message_version': 'archived_at',
    'vault_receipt': 'recorded_at',
    'vault_checkpoint': 'updated_at',
    'vault_gap': 'updated_at',
    'vault_attachment_segment': 'updated_at',
    'vault_original_meta': 'updated_at',
    'vault_source': 'updated_at',
    'cal_activity': 'timestamp',
    'cal_event': 'observed_at',
    'cal_source': 'last_attempt_at',
    'cal_mirror': 'last_synced_at',
}
_SQL_NOW = "(CAST(strftime('%s','now') AS INTEGER)*1000000 + CAST(substr(strftime('%f','now'),4) AS INTEGER)*1000)"
_DDL = re.compile(r'\s*(?:create\s+table(?:\s+if\s+not\s+exists)?|alter\s+table)\s+(?:main\.)?["`\[]?(\w+)', re.I)
_WRITE = re.compile(r'\s*(?:begin\s+(?:immediate|exclusive)|insert|replace|update|delete)\b', re.I)


def now_us():
    return time.time_ns() // 1000


def iso(us):
    return (EPOCH + timedelta(microseconds=us)).isoformat() if us is not None else None


def micros(value):
    if not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value)
        if dt.tzinfo is not None:
            return (dt - EPOCH) // timedelta(microseconds=1)
    except (ValueError, OverflowError):
        pass
    return None


def event_fields(kind, us):
    if us is None:
        return {}
    return {'event_at': iso(us), 'event_basis': EVENT_FIELDS[kind]}


def chronological(created, changed):
    return None if created is not None and changed is not None and changed < created else changed


def quote(name):
    return '"' + name.replace('"', '""') + '"'


def tables(db):
    return [r[0] for r in db.execute("""SELECT name FROM pragma_table_list
        WHERE schema='main' AND type='table' AND name NOT GLOB 'sqlite_*' ORDER BY name""")]


def _locator(db, table, without_rowid):
    # Name the table. Debian and Ubuntu build SQLite with ALLOW_ROWID_IN_VIEW, where
    # the FROM subquery has a _rowid_ too and a bare one does not compile.
    name = quote(table)
    if not without_rowid:
        return f'{name}._rowid_=NEW._rowid_'
    # WITHOUT ROWID indexes (including connector checkpoints) have a composite key.
    keys = [quote(r[1]) for r in db.execute(f'PRAGMA main.table_info({name})') if r[5]]
    return ' AND '.join(f'{name}.{k}=NEW.{k}' for k in keys)


def _triggers(db, table, without_rowid, *, managed):
    """Yield each trigger's quoted name and the rest of its definition."""
    name = quote(table)
    key = _locator(db, table, without_rowid)
    # TEMP triggers are private to the managed connection. Never call Python
    # from persisted DDL. The second writer sees the stamp and does nothing.
    clock = 'maven_now_us()' if managed else _SQL_NOW
    for event, assignment, condition in (
        ('insert', f'created_at_us=c.stamp,updated_at_us=c.stamp FROM (SELECT {clock} AS stamp) c', 'created_at_us IS NULL'),
        ('update', f'updated_at_us=max({clock},coalesce(OLD.updated_at_us+1,0))', 'updated_at_us IS OLD.updated_at_us')):
        when = 'WHEN NEW.updated_at_us IS OLD.updated_at_us' if event == 'update' else ''
        yield quote(f'maven_{event}_{table}'), f'''AFTER {event} ON main.{name}
            {when} BEGIN UPDATE {name} SET {assignment} WHERE {key} AND {condition}; END'''
    if not managed:
        yield quote(f'maven_create_{table}'), f'''BEFORE INSERT ON {name}
            WHEN NEW.created_at_us IS NOT NULL OR NEW.updated_at_us IS NOT NULL
            BEGIN SELECT raise(ABORT,'Local timestamps are automatic'); END'''
        yield quote(f'maven_guard_{table}'), f'''BEFORE UPDATE OF created_at_us,updated_at_us ON {name}
            WHEN (NEW.created_at_us IS NOT OLD.created_at_us AND
                 (OLD.created_at_us IS NOT NULL OR OLD.updated_at_us IS NOT NULL OR NEW.created_at_us IS NOT NEW.updated_at_us))
              OR (NEW.updated_at_us IS NOT OLD.updated_at_us AND
                 (typeof(NEW.updated_at_us)!='integer' OR NEW.updated_at_us<=OLD.updated_at_us))
            BEGIN SELECT raise(ABORT,'Local timestamps are automatic'); END'''


def _bind(db, table, without_rowid):
    for trigger, body in _triggers(db, table, without_rowid, managed=True):
        sqlite3.Connection.execute(db, f'CREATE TEMP TRIGGER IF NOT EXISTS {trigger} {body}')


def install(db, table):
    """Add the local time columns and put this release's triggers on one table. Stored times stay as they are."""
    name = quote(table)
    columns = {r[1]: r[2] for r in db.execute(f'PRAGMA main.table_info({name})')}
    for field in CLOCKS:
        if field not in columns:
            sqlite3.Connection.execute(db, f'ALTER TABLE {name} ADD COLUMN {field} INTEGER')
        elif columns[field].upper() != 'INTEGER':
            raise ValueError('Incompatible local timestamp column; restore the matching schema.')
    wr = db.execute("SELECT wr FROM pragma_table_list WHERE schema='main' AND name=?", (table,)).fetchone()[0]
    for trigger, body in _triggers(db, table, wr, managed=False):
        db.execute(f'DROP TRIGGER IF EXISTS main.{trigger}')
        db.execute(f'CREATE TRIGGER {trigger} {body}')
    if isinstance(db, Connection):
        _bind(db, table, wr)


def missing(db):
    """Tables whose timestamp triggers are absent or from another release. SQLite keeps each definition as written."""
    stored = {r[0] for r in db.execute("SELECT sql FROM main.sqlite_schema WHERE type='trigger'")}
    found = db.execute("""SELECT name,wr FROM pragma_table_list
        WHERE schema='main' AND type='table' AND name NOT GLOB 'sqlite_*'""").fetchall()
    return [table for table, wr in found if any(f'CREATE TRIGGER {trigger} {body}' not in stored
                                                for trigger, body in _triggers(db, table, wr, managed=False))]


class Connection(sqlite3.Connection):
    """Bind all precise clocks together before the first write transaction."""
    defer_clocks = False
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.create_function('maven_now_us', 0, now_us)
        super().execute('PRAGMA trusted_schema=OFF')

    def bind_clocks(self):
        tables = self.execute("""SELECT name,wr FROM pragma_table_list
            WHERE schema='main' AND type='table' AND name NOT GLOB 'sqlite_*'""").fetchall()
        for name, wr in tables:
            _bind(self, name, wr)
        self.defer_clocks = False

    def executemany(self, sql, parameters):
        if self.defer_clocks:
            self.bind_clocks()
        return super().executemany(sql, parameters)

    def execute(self, sql, parameters=()):
        # Before BEGIN IMMEDIATE, not per table mid-stream: TEMP schema
        # changes during a live peer cursor can invalidate that cursor.
        if self.defer_clocks and _WRITE.match(sql):
            self.bind_clocks()
        if match := _DDL.match(sql):
            table = match[1]
            if not super().execute('SELECT 1 FROM sqlite_schema WHERE name=?', ('maven_insert_' + table,)).fetchone():
                super().execute('SAVEPOINT maven_table')
                try:
                    result = super().execute(sql, parameters)
                    install(self, table)
                    super().execute('RELEASE maven_table')
                except BaseException:
                    super().execute('ROLLBACK TO maven_table')
                    super().execute('RELEASE maven_table')
                    raise
                return result
        return super().execute(sql, parameters)


def connect(*args, **kwargs):
    """Open an auxiliary writable database, including tables retired by older builds."""
    db = sqlite3.connect(*args, factory=Connection, **kwargs)
    try:
        if missing(db):
            with db:
                db.execute('BEGIN IMMEDIATE')
                for table in missing(db):
                    install(db, table)
        db.bind_clocks()
        return db
    except BaseException:
        db.close()
        raise
