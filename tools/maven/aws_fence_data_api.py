"""Paired Aurora database fence. NOT an object-plane fence or cutover release.

Scope: exactly the two approved aurora_catalog selectors, newly signed as
targets of kind aurora_statement_fence with each catalog_sha256.
Supply existing stack_session, memory_session, companion_stack and
companion_database as in aws_fence_preflight.catalog. Never acquire credentials.
Each database commits independently. An uncertain lane is inspected, never
blindly retried. The operator must preserve the journal and separate object hold
through the entire operation, including any partial freeze or inverse.

Require a verified HTTPS Data API route and its local socket on the pinned
Aurora writer. Other sessions must be idle local connections of the signed
runtime role outside any transaction. Verification counts these separately
from writers. The raw bucket digest only binds the other fence's target.
"""
from datetime import datetime, timezone
import logging
import re
from uuid import uuid4

from . import aws_fence as pg, aws_fence_preflight as meta, fence


_KIND = 'aurora_statement_fence'
_SETUP = ('SET LOCAL search_path = pg_catalog, pg_temp', "SET LOCAL lock_timeout = '2s'",
          "SET LOCAL statement_timeout = '5s'")
_SESSION = 'SELECT pg_backend_pid(), pg_current_xact_id()::text, current_database()::text, current_user::text'
_POOL_COUNT = 'SELECT (SELECT count(*) FROM pg_stat_activity WHERE datname=current_database() AND pid<>pg_backend_pid())'


def _plan(t, observed, freeze_id):
    # Preserve function bodies and DO blocks. Never split text at semicolons.
    catalog = meta._socket_catalog(t)
    drained = meta._drained(t)
    operations = pg._statements(t, observed, freeze_id, catalog_query=catalog, drained=drained)
    # Take a fresh stats snapshot after even the final inverse DDL. Both
    # predicates and the reported idle count then use that same observation.
    final = f'{_POOL_COUNT} WHERE ({drained}) AND ({catalog}) IS NOT NULL'
    result = {}
    for action, statements in operations.items():
        steps = [s.strip().removesuffix(';') for s in statements]
        pg._require(all(0 < len(s.encode()) <= 65536 for s in steps), 'Data API statement size limit exceeded.')
        result[action] = (*_SETUP, _SESSION, *steps,
                          'DO $clear$ BEGIN PERFORM pg_stat_clear_snapshot(); END $clear$', final, _SESSION)
    return result


def _transaction(data, config, target, sql, *, commit):
    base = dict(resourceArn=config['cluster_arn'], secretArn=config['admin_secret_arn'])
    request = dict(base, database=target['database'])
    tx = data.begin_transaction(**request)['transactionId']
    pg._require(isinstance(tx, str) and tx, 'No transaction identity. Hold the cutover.')
    identity = None
    pooled = None
    with meta._rollback_on_error(data, base, tx):
        for statement in sql:
            result = data.execute_statement(**request, transactionId=tx, sql=statement,
                                            includeResultMetadata=False, continueAfterTimeout=False)
            meta._check(result['ResponseMetadata']['HTTPStatusCode'] == 200 and not result.get('numberOfRecordsUpdated'))
            if statement == _SESSION:
                (pid, xid, database, actor), = result['records']
                current = (pid['longValue'], xid['stringValue'])
                meta._check(current[0] > 0 and current[1].isdigit() and database['stringValue'] == target['database']
                            and actor['stringValue'] == target['dba'] and identity in (None, current))
                identity = current
            elif statement.startswith(_POOL_COUNT):
                (count,), = result['records']
                pooled = count['longValue']
                meta._check(type(pooled) is int and pooled >= 0)
            else:
                meta._check(not result.get('records'))
        meta._check(identity is not None and pooled is not None)
    # An ambiguous commit must never be followed by another end request.
    if commit:
        meta._check(data.commit_transaction(**base, transactionId=tx)['ResponseMetadata']['HTTPStatusCode'] == 200)
    else:
        meta._rollback(data, base, tx)
    return pooled


def _run(action, scope, state_dir, *, approval_key, stack_session, memory_session, companion_stack, companion_database):
    approval, targets = meta._approved_pair(scope, approval_key, companion_database, _KIND)
    pg._require(all(re.fullmatch('[0-9a-f]{64}', t['catalog_sha256']) for t in targets),
                'Approve both catalog digests from the read-only probe.')
    sessions = (stack_session, memory_session, companion_stack, companion_database)
    with pg._locked_receipt(approval, state_dir, approval_key) as (state, path, fd):
        if action == 'preflight':
            pg._require(state is None, 'Preserve the original receipt and select a new scope for another freeze.')
        else:
            allowed = {'freeze': ('ready', 'installing', 'frozen'), 'verify': ('frozen',),
                       'thaw': ('installing', 'frozen', 'thawing', 'thawed')}
            pg._require(state and state['status'] in allowed[action], 'No matching receipt at the required fence stage.')
        config, proof = meta._deployment(*sessions)
        meta._check(all(t['deployment_sha256'] == proof['deployment_sha256'] for t in targets))
        pair = {t['target_id']: meta._bound_target(t, proof) for t in targets}
        if state is None:
            state = dict(approval, kind=_KIND, deployment_sha256=proof['deployment_sha256'],
                         physical_sha256=proof['physical_sha256'], raw_bucket_sha256=proof['raw_bucket_sha256'],
                         writer_sha256=proof['writer_sha256'], transport=proof['transport'],
                         freeze_id='hm_' + uuid4().hex, lanes=dict.fromkeys(pair, 'ready'),
                         object_plane='separate_hold_required', status='ready')
        lanes = state['lanes']

        def persist(status):
            state.update(status=status, checked_at=fence._now_iso())
            return pg._save(path, fd, approval_key, state)

        def recheck():
            meta._check(meta._deployment(*sessions) == (config, proof))
            meta._check(fence.verify_owner_approval(scope, approval_key=approval_key) == approval)

        with meta._client(memory_session, config, 'rds-data') as data:
            plans, installed = {}, set()
            tables = 0
            for name, target in pair.items():
                observed, unused = meta._observe(data, config, target)
                pg._require(meta._digest(observed) == target['catalog_sha256'], 'Reviewed database inventory drifted.')
                tables += len(observed['tables'])
                plans[name] = _plan(target, observed, state['freeze_id'])
                if not unused:
                    installed.add(name)
                # A previously installed fence disappearing is drift, not thaw.
                if lanes[name] in ('ready', 'thawed'):
                    pg._require(unused, 'Unexpected database guard. Do not adopt it.')
                elif lanes[name] == 'frozen' or action != 'thaw':
                    pg._require(not unused, 'Missing or uncertain guard. Hold and review the inverse before restarting.')

            pin = meta._digest([plans, [meta._catalog_sql(t) for t in pair.values()]])
            if action == 'preflight':
                recheck()
                state.update(commands_sha256=pin, table_count=tables)
                return persist('ready')
            pg._require(pin == state['commands_sha256'], 'Reviewed commands changed. Hold the cutover.')

            def prove(name):
                return _transaction(data, config, pair[name], plans[name]['verify'], commit=False)

            # Verify every previously committed lane before mutating either.
            pooled = sum(prove(name) for name in pair if name in installed)
            if action == 'verify':
                recheck()
                return fence._seal_receipt(dict(state, status='verified', checked_at=fence._now_iso(),
                                                write_rejected=True, writer_sessions=0, idle_pooled_sessions=pooled))
            freezing = action == 'freeze'
            for name in (pair if freezing else reversed(pair)):
                target = pair[name]
                if freezing == (name in installed):
                    # Recovered an acknowledged live state after an interrupted call.
                    lanes[name] = 'frozen' if freezing else 'thawed'
                    continue
                recheck()
                lanes[name] = 'installing' if freezing else 'thawing'
                persist(lanes[name])
                _transaction(data, config, target, plans[name][action], commit=True)
                if freezing:
                    prove(name)
                else:
                    observed = meta._read_catalog(data, config, target)
                    meta._check(meta._digest(observed) == target['catalog_sha256'])
                lanes[name] = 'frozen' if freezing else 'thawed'
                persist('installing' if freezing else 'thawing')
            recheck()
            if freezing:
                state.setdefault('frozen_at', datetime.now(timezone.utc).isoformat())
            return persist('frozen' if freezing else 'thawed')


def _dispatch(action, scope, state_dir, kwargs):
    previous = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    try:
        return _run(action, scope, state_dir, **kwargs)
    except meta._ERRORS as exc:
        # Provider errors can include SQL text or private resource locators.
        raise fence.FenceError(f'Database {action} not confirmed ({meta._reason(exc)}). Keep both lanes and objects '
                               'on hold. Preserve the original receipt for independent inspection or thaw.') from None
    finally:
        logging.disable(previous)


def preflight(scope, state_dir, **kwargs):
    return _dispatch('preflight', scope, state_dir, kwargs)


def freeze(scope, state_dir, **kwargs):
    return _dispatch('freeze', scope, state_dir, kwargs)


def verify(scope, state_dir, **kwargs):
    return _dispatch('verify', scope, state_dir, kwargs)


def thaw(scope, state_dir, **kwargs):
    return _dispatch('thaw', scope, state_dir, kwargs)
