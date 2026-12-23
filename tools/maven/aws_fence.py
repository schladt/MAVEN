"""Read-preserving PostgreSQL cutover fence, one reviewed application schema per scope.

Use an operator-controlled libpq service on the writer, as the database/schema
owner. The owner must be able to SET ROLE to the restricted application login.
No session is terminated. Drain pools before freezing and before final proof.
The stop covers ordinary table DML, including definer routines, not DBA DDL,
other schemas, external objects, queues or provider writes.
"""
from contextlib import contextmanager
import fcntl
import hmac
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
from uuid import uuid4

from . import fence


_KIND = 'postgres_statement_fence'
_NAME = 'hm_cutover_block'
_NAMES = {'database', 'schema', 'dba', 'role', 'probe_table', 'probe_column'}
_FIELDS = _NAMES | {'kind', 'target_id', 'host', 'port', 'service'}
_IDENTIFIER = r'[a-z_][a-z0-9_]{0,62}'


def _require(condition, message):
    if not condition:
        raise fence.FenceError(message)


def _target(scope, key):
    _require(isinstance(key, bytes) and key, 'Supply the independent owner approval key.')
    approval = fence.verify_owner_approval(scope, approval_key=key)
    body = fence._scope_body(scope)
    _require(len(body['targets']) == 1, 'Use a separate exact approval for each database schema.')
    t, = body['targets']
    _require(t.keys() == _FIELDS and t['kind'] == _KIND, 'Select only an explicit PostgreSQL statement fence.')
    _require(all(isinstance(t[k], str) and re.fullmatch(_IDENTIFIER, t[k]) for k in _NAMES)
             and t['role'] != t['dba'] and t['schema'] not in ('public', 'information_schema')
             and not t['schema'].startswith('pg_') and t['database'] not in ('postgres', 'template0', 'template1'),
             'Select a dedicated application schema, database, owner and restricted role.')
    _require(isinstance(t['service'], str) and re.fullmatch(r'[A-Za-z0-9_.-]{1,128}', t['service'])
             and isinstance(t['host'], str) and len(t['host']) <= 253
             and all(re.fullmatch(r'[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?', label)
                     for label in t['host'].split('.')) and type(t['port']) is int and 0 < t['port'] <= 65535,
             'Pin one libpq service, TLS hostname and port, not a connection string.')
    return t, approval


def _client():
    binary = shutil.which('psql')
    _require(binary, 'Install the approved PostgreSQL client first.')
    path = Path(binary).resolve(strict=True)
    _require(path.stat().st_uid in (0, os.geteuid()) and not path.stat().st_mode & 0o022,
             'Use an owner-controlled PostgreSQL client.')
    return {'path': str(path), 'sha256': fence._sha256_file(path)}


def _run(t, client, sql):
    conn = (f"service={t['service']} dbname={t['database']} host={t['host']} hostaddr='' port={t['port']} "
            f"user={t['dba']} sslmode=verify-full gssencmode=disable target_session_attrs=read-write "
            "connect_timeout=5 options='-c search_path=pg_catalog -c statement_timeout=12000 -c lock_timeout=2000'")
    env = {k: os.environ[k] for k in ('HOME', 'PGSERVICEFILE', 'PGSYSCONFDIR', 'PGPASSFILE', 'PGSSLROOTCERT') if k in os.environ}
    try:
        result = subprocess.run([client['path'], '-XAtqw', '-v', 'ON_ERROR_STOP=1', '-d', conn],
                                input=sql, env=dict(env, LC_ALL='C'), capture_output=True, text=True, timeout=25)
    except (OSError, subprocess.SubprocessError, UnicodeError):
        raise fence.FenceError('Database inspection interrupted. Preserve receipts and check live state before retrying.') from None
    # Never return driver diagnostics: they can contain service or connection material.
    if result.returncode:
        for code, message in (('hm_busy', 'Drain database client sessions and prepared transactions; no sessions were killed.'),
                              ('hm_drift', 'Server, schema, role or table inventory changed. Hold the transition.'),
                              ('hm_guard', 'The exact database fence or restricted-role rejection could not be verified.')):
            if code in result.stderr:
                raise fence.FenceError(message)
        raise fence.FenceError('PostgreSQL command not confirmed. Check the pinned TLS service, owner permissions, SET ROLE and locks.')
    return result.stdout.strip()


def _catalog(t, *, server='inet_server_addr()::text', port='inet_server_port()',
             transport='EXISTS (SELECT FROM pg_stat_ssl WHERE pid=pg_backend_pid() AND ssl)'):
    s, r = t['schema'], t['role']
    # All table names reaching dynamic commands are constrained at inspection.
    return f"""SELECT jsonb_build_object('server',{server},'port',{port},
        'database',d.oid,'owner',d.datdba,'schema',n.oid,'role',r.oid,
        'tables',(SELECT jsonb_agg(jsonb_build_array(c.relname,c.oid::bigint) ORDER BY c.oid)
                  FROM pg_class c WHERE c.relnamespace=n.oid AND c.relkind='r'))
      FROM pg_database d, pg_namespace n, pg_roles r
      WHERE d.datname=current_database() AND d.datname='{t['database']}' AND n.nspname='{s}'
        AND session_user=current_user AND current_user='{t['dba']}' AND d.datdba=current_user::regrole
        AND n.nspowner=d.datdba AND {port}={t['port']} AND NOT pg_is_in_recovery()
        AND {transport}
        AND r.rolname='{r}' AND r.rolcanlogin AND NOT (r.rolsuper OR r.rolbypassrls OR r.rolcreatedb
            OR r.rolcreaterole OR r.rolreplication OR r.rolinherit)
        AND NOT EXISTS (SELECT FROM pg_auth_members WHERE member=r.oid)
        AND has_schema_privilege(r.oid,n.oid,'USAGE') AND NOT has_schema_privilege(r.oid,n.oid,'CREATE')
        AND NOT EXISTS (SELECT FROM pg_class c WHERE c.relnamespace=n.oid AND
            (c.relkind NOT IN ('r','i','v','c') OR c.relowner<>n.nspowner OR c.relispartition OR
             (c.relkind='r' AND (c.relhasrules OR c.relrowsecurity OR c.relpersistence<>'p'
                    OR c.relname !~ '^{_IDENTIFIER}$' OR has_table_privilege(r.oid,c.oid,'TRIGGER')))))
        AND EXISTS (SELECT FROM pg_class c WHERE c.relnamespace=n.oid AND c.relkind='r'
                    AND c.relname='{t['probe_table']}')"""


def _assert(test, code='hm_guard'):
    return f"DO $check$ BEGIN IF ({test}) IS NOT TRUE THEN RAISE EXCEPTION '{code}'; END IF; END $check$;\n"


_DRAINED = """NOT EXISTS (SELECT FROM pg_stat_activity WHERE datname=current_database()
                 AND pid<>pg_backend_pid() AND (backend_type IS NULL OR backend_type='client backend'))
                 AND NOT EXISTS (SELECT FROM pg_prepared_xacts WHERE database=current_database())"""


def _drained():
    return _assert(_DRAINED, 'hm_busy')


def _read_steps(t):
    return (f'''SET LOCAL ROLE "{t['role']}";\n''',
            f'''        SELECT "{t['probe_column']}" FROM "{t['schema']}"."{t['probe_table']}" LIMIT 0;\n        ''',
            _assert(f"current_user='{t['role']}' AND current_user<>session_user"), 'RESET ROLE;\n')


def _unused(t):
    return f"""NOT EXISTS (SELECT FROM pg_proc WHERE pronamespace='{t['schema']}'::regnamespace
                     AND proname='{_NAME}') AND NOT EXISTS (SELECT FROM pg_trigger g JOIN pg_class c ON c.oid=g.tgrelid
                     WHERE c.relnamespace='{t['schema']}'::regnamespace AND g.tgname='{_NAME}')"""


def _absent(t):
    return _assert(_unused(t))


def _inspect(t, client):
    raw = _run(t, client, 'BEGIN READ ONLY;\n' + _drained() + _absent(t) + ''.join(_read_steps(t)) + _catalog(t) + ';\nROLLBACK;')
    _require(raw, 'Expected a dedicated schema with ordinary tables and an unprivileged runtime role.')
    catalog = json.loads(raw)
    _require(catalog['tables'] and all(re.fullmatch(_IDENTIFIER, name) for name, _ in catalog['tables']),
             'No supported inventory of ordinary tables.')
    return catalog


def _statements(t, catalog, freeze_id, *, catalog_query=None, drained=_DRAINED):
    """One complete SQL command per element, including dollar-quoted bodies."""
    s = t['schema']
    tables = [f'"{s}"."{name}"' for name, _ in catalog['tables']]
    fn = f'"{s}".{_NAME}()'
    body = f"BEGIN RAISE EXCEPTION USING ERRCODE='MV001', MESSAGE='{freeze_id}'; END"
    expected = json.dumps(catalog, sort_keys=True).replace("'", "''")
    check = _assert(f"({catalog_query or _catalog(t)}) = '{expected}'::jsonb", 'hm_drift')
    drain_check = _assert(drained, 'hm_busy')
    begin = [check, 'LOCK TABLE ' + ','.join(tables) + ' IN SHARE ROW EXCLUSIVE MODE NOWAIT;\n', check, drain_check]
    create = [f'CREATE FUNCTION {fn} RETURNS trigger LANGUAGE plpgsql SECURITY INVOKER SET search_path=pg_catalog '
              f'AS $body${body}$body$;\n', f'REVOKE ALL ON FUNCTION {fn} FROM PUBLIC;\n']
    drop = []
    for table in tables:
        create.extend((f'CREATE TRIGGER {_NAME} BEFORE INSERT OR UPDATE OR DELETE OR TRUNCATE ON {table} '
                       f'FOR EACH STATEMENT EXECUTE FUNCTION {fn};\n',
                       f'ALTER TABLE {table} ENABLE ALWAYS TRIGGER {_NAME};\n'))
        drop.append(f'DROP TRIGGER {_NAME} ON {table};\n')
    drop.append(f'DROP FUNCTION {fn};\n')
    # BEFORE + INSERT + DELETE + UPDATE + TRUNCATE = 62; no row flag,
    # predicate, column filter or alternate trigger function is accepted.
    installed = _assert(f"""(SELECT count(*) FROM pg_class c JOIN pg_trigger g ON g.tgrelid=c.oid
            JOIN pg_proc p ON p.oid=g.tgfoid WHERE c.relnamespace='{s}'::regnamespace AND c.relkind='r'
            AND g.tgname='{_NAME}' AND g.tgenabled='A' AND g.tgtype=62 AND g.tgqual IS NULL
            AND g.tgattr=''::int2vector AND g.tgnargs=0 AND NOT g.tgisinternal
            AND p.oid='{s}.{_NAME}()'::regprocedure AND p.proowner=current_user::regrole AND NOT p.prosecdef
            AND p.prolang=(SELECT oid FROM pg_language WHERE lanname='plpgsql')
            AND p.proconfig=ARRAY['search_path=pg_catalog'] AND p.prosrc=$body${body}$body$)={len(tables)}""")
    # Some legacy logins write only through SECURITY DEFINER. Exercise that
    # path under the real restricted role, not a direct ACL denial. The helper
    # exists only inside a savepoint in this backend. No row can match.
    probe = [*_read_steps(t), '\n        SAVEPOINT hm_probe;\n',
        f'''        CREATE FUNCTION "{s}".hm_cutover_probe() RETURNS void LANGUAGE plpgsql SECURITY DEFINER
            SET search_path=pg_catalog AS $probe$ BEGIN DELETE FROM "{s}"."{t['probe_table']}" WHERE false; END $probe$;\n''',
        f'''        REVOKE ALL ON FUNCTION "{s}".hm_cutover_probe() FROM PUBLIC;\n''',
        f'''        GRANT EXECUTE ON FUNCTION "{s}".hm_cutover_probe() TO "{t['role']}";\n''',
        f'''        SET LOCAL ROLE "{t['role']}";\n''',
        f'''        DO $test$ BEGIN
            IF current_user<>'{t['role']}' THEN RAISE EXCEPTION 'hm_guard'; END IF;
            BEGIN
                PERFORM "{s}".hm_cutover_probe();
                RAISE EXCEPTION 'hm_guard';
            EXCEPTION WHEN SQLSTATE 'MV001' THEN
                IF SQLERRM <> '{freeze_id}' THEN RAISE EXCEPTION 'hm_guard'; END IF;
            END;
        END $test$;\n''',
        '        ROLLBACK TO hm_probe;\n',
        '        DO $clear$ BEGIN PERFORM pg_stat_clear_snapshot(); END $clear$;\n    ', drain_check]
    return {'freeze': [*begin, _absent(t), *create, installed, *probe],
            'verify': [*begin, installed, *probe],
            'thaw': [*begin, installed, *probe, *drop, _absent(t)]}


def _commands(t, catalog, freeze_id):
    return {action: 'BEGIN;\n' + ''.join(sql) + ('ROLLBACK;' if action == 'verify' else 'COMMIT;')
            for action, sql in _statements(t, catalog, freeze_id).items()}


@contextmanager
def _state(scope, state_dir, key):
    t, approval = _target(scope, key)
    with _locked_receipt(approval, state_dir, key) as (receipt, path, fd):
        yield t, approval, receipt, path, fd


@contextmanager
def _locked_receipt(approval, state_dir, key):
    root = fence._ensure_private_state_dir(state_dir)
    path = root / ('postgres-' + fence._sha256_bytes(approval['scope_id'].encode()) + '.json')
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        receipt = None
        if os.path.lexists(path):
            receipt = fence._verify_receipt_digest(fence._read_json_nofollow(path))
            mac = receipt.pop('mac', None)
            receipt.pop('receipt_digest')
            _require(isinstance(mac, str) and hmac.compare_digest(mac, _mac(key, receipt))
                     and receipt['scope_digest'] == approval['scope_digest'], 'Invalid or stale database fence receipt.')
        yield receipt, path, fd
    finally:
        os.close(fd)


def _mac(key, body):
    return hmac.digest(key, b'postgres-fence-v1\0' + fence._canonical_bytes(body), 'sha256').hex()


def _save(path, fd, key, body):
    receipt = fence._seal_receipt(dict(body, mac=_mac(key, body)))
    fence._atomic_write_json(path, receipt)
    os.fsync(fd)
    return receipt


def _checks(t, receipt):
    commands = _commands(t, receipt['catalog'], receipt['freeze_id'])
    _require(receipt['commands_sha256'] == fence._sha256_bytes(fence._canonical_bytes(commands))
             and _client() == receipt['client'], 'The reviewed client or database commands changed. Hold for operator review.')
    return commands


def preflight(scope, state_dir, *, approval_key):
    """Read-only catalog, session, TLS and role preflight. Never adopt another fence."""
    with _state(scope, state_dir, approval_key) as (t, approval, prior, path, fd):
        _require(not prior or prior['status'] in ('ready', 'installing'),
                 'Inspect the original fence; use a new scope ID after thaw.')
        client = _client()
        catalog = _inspect(t, client)
        freeze_id = 'hm_' + uuid4().hex
        commands = _commands(t, catalog, freeze_id)
        return _save(path, fd, approval_key, dict(approval, target_id=t['target_id'], kind=_KIND, client=client,
                     catalog=catalog, freeze_id=freeze_id, commands_sha256=fence._sha256_bytes(fence._canonical_bytes(commands)),
                     status='ready', checked_at=fence._now_iso()))


def freeze(scope, state_dir, *, approval_key):
    """Persist intent before one transactional install. An uncertain retry only verifies."""
    with _state(scope, state_dir, approval_key) as (t, _, prior, path, fd):
        _require(prior and prior['status'] in ('ready', 'installing', 'frozen'), 'Run an approved, clean preflight first.')
        commands = _checks(t, prior)
        if prior['status'] == 'ready':
            _save(path, fd, approval_key, dict(prior, status='installing'))
            _run(t, prior['client'], commands['freeze'])
        _run(t, prior['client'], commands['verify'])
        return _save(path, fd, approval_key, dict(prior, status='frozen', checked_at=fence._now_iso()))


def verify(scope, state_dir, *, approval_key):
    """Fresh proof only; a receipt, service outage or failed SET ROLE never suffices."""
    with _state(scope, state_dir, approval_key) as (t, _, prior, path, fd):
        _require(prior and prior['status'] == 'frozen', 'A completed matching database freeze is required.')
        commands = _checks(t, prior)
        _run(t, prior['client'], commands['verify'])
        return fence._seal_receipt(dict(prior, status='verified', frozen_at=prior['checked_at'], checked_at=fence._now_iso(),
                                   write_rejected=True, writer_sessions=0, table_count=len(prior['catalog']['tables'])))


def thaw(scope, state_dir, *, approval_key):
    """Drop only this intact guard. Do not replace altered or unrelated objects."""
    with _state(scope, state_dir, approval_key) as (t, _, prior, path, fd):
        _require(prior and prior['status'] in ('installing', 'frozen', 'thawing', 'thawed'), 'No matching installed fence.')
        commands = _checks(t, prior)
        if prior['status'] != 'thawed':
            # A lost reply may mean the drop already committed. Only replay
            # the inverse if the original fence can still be proved intact.
            if prior['status'] == 'thawing':
                try:
                    _run(t, prior['client'], commands['verify'])
                except fence.FenceError:
                    _require(_inspect(t, prior['client']) == prior['catalog'], 'Uncertain thaw. Inspect the live target.')
                    return _save(path, fd, approval_key, dict(prior, status='thawed', checked_at=fence._now_iso()))
            else:
                _run(t, prior['client'], commands['verify'])
                _save(path, fd, approval_key, dict(prior, status='thawing'))
            _run(t, prior['client'], commands['thaw'])
        _require(_inspect(t, prior['client']) == prior['catalog'], 'Database changed during thaw. Inspect the live target.')
        return _save(path, fd, approval_key, dict(prior, status='thawed', checked_at=fence._now_iso()))
