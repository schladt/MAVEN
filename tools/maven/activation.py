"""Local transition gates. Only the independent operator can write hm_authority.

The authority decision is the operator's receipt for the freeze, fence, verified
backup and candidate frontier. A command cannot supply or replace that receipt.
Neither the activation latch nor its review chain travels with replicated records.
"""
from datetime import datetime, timezone
import json
import sqlite3

from . import peer_identity, peer_stream, portfolio
from .peer_revision import canonical, digest, identifier, revision_id


_OPERATIONS = {'activation.status', 'activation.preview', 'activation.advance', 'activation.stop'}
_NETWORK = {'network', 'converged', 'provider', 'active'}
_PAIR = {'peer.identity', 'peer.preview', 'peer.admit'}
_DIRECT = {'peer.configure', 'peer.sync', 'peer.listen', 'peer.disable', 'peer.object.pull', 'peer.object.serve',
           'peer.herdr.preview', 'peer.herdr.configure'}
_BACKUP = {'recovery.backup.create', 'recovery.backup.verify', 'recovery.backup.list'}
_LOCAL = {f'{kind}.{action}' for kind in portfolio.KINDS for action in ('get', 'list', 'history', 'save')} | {
    'workspace.preview', 'task.move', 'activity.undo', 'knowledge.search', 'operation.lookup',
    'local_cutover.status', 'local_cutover.review', 'local_cutover.apply', 'local_cutover.holds',
    'changes.read', 'view.snapshot', 'agent.tasks', 'agent.search', 'agent.task', 'agent.propose',
    'memory.restore', 'memory.recall', 'memory.status', 'memory.list',
    'memory.capabilities', 'turn.capture', 'turn.recover', 'turn.list', 'turn.lineage', 'turn.workstreams',
    'ui.state.get', 'ui.state.save', 'ui.context.resolve', 'ui.workspace.resolve', 'ui.templates.info',
    'inventory.asset.list', 'inventory.project.view', 'inventory.health', 'inventory.global.view', 'inventory.conflict.list',
    'machine.status', 'machine.list', 'machine.health', 'machine.diagnose', 'machine.policy', 'machine.rollout.status',
    'workforce.list', 'skill.list', 'rule.list', 'recovery.authority.status', 'recovery.protection.check',
    'inbox.preview', 'discussion.sessions', 'discussion.status', 'discussion.read', 'discussion.release',
    'reconcile.overview', 'reconcile.begin', 'reconcile.step',
    'local_binding.capabilities', 'local_binding.plan', 'local_binding.readiness', 'local_binding.backups',
    'local_binding.prepare', 'local_binding.revert', 'calendar_adapter.capabilities', 'calendar_adapter.sources',
    'mail_adapter.capabilities', 'mail_adapter.binding_list', 'mail_adapter.binding_get', 'mail_adapter.readiness',
    'inbox.list', 'inbox.get', 'inbox.history', 'inbox.rule_list', 'collect.status', 'collect.sources', 'collect.progress',
    'vault.source_list', 'vault.gaps', 'vault.search', 'vault.recent',
    'planning.today', 'planning.week', 'planning.capacity', 'calendar.list', 'calendar.freshness',
    'calendar.availability', 'calendar.source.list', 'calendar.conflicts', 'calendar.why_busy',
}
_SCHEMA = '''CREATE TABLE IF NOT EXISTS hm_activation(
    singleton INTEGER PRIMARY KEY CHECK(singleton=1), state TEXT NOT NULL, receipt TEXT NOT NULL)'''


def _require(ok, message='Invalid activation evidence. Stop and verify the candidate with the operator.'):
    if not ok:
        raise ValueError(message)


def managed(store):
    # A stand-alone or interrupted import has no authority, even without a coordinator.
    return store.db.execute(
        "SELECT 1 FROM sqlite_schema WHERE type='table' AND name IN "
        "('hm_transition','hm_authority','hm_activation','portfolio_import_runs','vault_import_runs','ops_import_runs')"
    ).fetchone() is not None


def _table(store, name):
    return store.db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name=?", (name,)).fetchone() is not None


def _one(store, name):
    rows = store.db.execute(f'SELECT * FROM {name} LIMIT 2').fetchall()
    _require(len(rows) == 1 and rows[0]['singleton'] == 1)
    return {k: rows[0][k] for k in rows[0].keys() if k not in ('created_at_us', 'updated_at_us')}


def _candidate(store):
    _require(_table(store, 'hm_transition'), 'Only an operator-created production candidate can be activated.')
    _require(not _table(store, 'maven_rehearsal') and not any(
        _table(store, name) and store.db.execute(f'SELECT 1 FROM {name} LIMIT 1').fetchone()
        for name in ('migration_manifests', 'recovery_authority_generations')),
        'Rehearsals and restored profiles cannot be activated.')
    t = _one(store, 'hm_transition')
    _require(t['role'] in ('primary', 'replica') and t['stage'] == 'verified',
             'Complete independent candidate verification before activation.')
    identifier(t['run_id'])
    revision_id(t['manifest'])
    _require(_table(store, 'hm_authority'), 'Await the operator receipt for the freeze, fence and verified backup.')
    a = _one(store, 'hm_authority')
    _require(a['manifest'] == t['manifest'] and a['device_id'] == store.device_id == _one(store, 'hm_profile')['device']
             and portfolio.uid(a['peer_id']) != store.device_id and not store.revoked(store.device_id)
             and not store.revoked(a['peer_id']))
    revision_id(a['decision'])
    return dict(run_id=t['run_id'], role=t['role'], manifest=t['manifest'], device_id=store.device_id,
                peer_id=a['peer_id'], binding=digest([t, a]))


def _selectors(args):
    _require(isinstance(args, dict) and args and args.keys() <= {'sources', 'calendars'},
             'Select explicit sources or calendars, never a default collection.')
    for kind, ids in args.items():
        _require(isinstance(ids, list) and ids, 'Supply a nonempty list of exact registered IDs.')
        seen = set()
        for value in ids:
            _require(identifier(value).strip() == value and value != '*' and value.isprintable() and value not in seen,
                     'Select each exact registered ID once.')
            seen.add(value)
            yield kind, value


def _single(args):
    selectors = list(_selectors(args))
    _require(len(selectors) == 1, 'Review one communications source or one calendar at a time.')
    return selectors[0]


def _binding(store, kind, value):
    if hasattr(store, 'provider_pin'):
        return revision_id(store.provider_pin(store, {kind: [value]}))
    return None


def _providers(state):
    if state['stage'] not in ('provider', 'active'):
        return {'sources': {}, 'calendars': {}}
    providers = state['providers']
    _require(isinstance(providers, dict) and providers.keys() == {'sources', 'calendars'})
    for kind, pins in providers.items():
        _require(isinstance(pins, dict))
        for value, pin in pins.items():
            _single({kind: [value]})
            if pin is not None:
                revision_id(pin)
    return providers


def _check_selection(store, providers, selection, *, manual=False, disabled=None):
    for kind, value in _selectors(selection):
        if disabled and value in disabled[kind]:
            raise ValueError('Collection is disabled here. Enable this source before collecting.')
        if value not in providers[kind]:
            _require(manual, 'Review this exact source before scheduled collection.')
            _require(_binding(store, kind, value) is not None, 'Verify this source on the execution device.')
        else:
            _require(providers[kind][value] == _binding(store, kind, value),
                     'The local source binding has changed since review.')


def _pins(store, peer):
    rows = peer_identity.peers(store)
    _require(len(rows) == 1 and rows[0]['device_id'] == peer and not rows[0]['revoked'],
             'Enroll only the reviewed counterpart and verify both identity fingerprints.')
    local = store.db.execute('SELECT certificate FROM hm_identities WHERE device_id=? AND NOT revoked',
                             (store.device_id,)).fetchone()
    _require(local, 'Initialize the local identity first.')
    return {'local': peer_identity._public(store.device_id, local[0])['fingerprint'], 'remote': rows[0]['fingerprint']}


def _load(store):
    candidate = _candidate(store)
    if not _table(store, 'hm_activation'):
        return candidate, {'stage': 'verified'}, None
    row = _one(store, 'hm_activation')
    state = json.loads(row['state'])
    _require(isinstance(state, dict) and digest(state) == row['receipt'])
    stage = state['stage']
    _require(stage != 'stopped', 'Activation stopped. Do not restart this candidate.')
    _require(state['binding'] == candidate['binding'], 'Authority changed. Stop and review the original candidate.')
    allowed = ('local', 'network', 'provider', 'active') if candidate['role'] == 'primary' else (
        'pairing', 'network', 'converged', 'provider', 'active')
    _require(stage in allowed)
    if stage in _NETWORK:
        _require(state['pins'] == _pins(store, candidate['peer_id']), 'Peer identity changed. Stop and review the pair.')
    if stage == 'provider':
        kind, value = _single(state['source'])
        _require(value in _providers(state)[kind])
    if stage == 'active':
        _require('providers' in state)
        _providers(state)
    return candidate, state, row['receipt']


def _local(candidate, stage):
    return stage in ('converged', 'provider', 'active') or candidate['role'] == 'primary' and stage in ('local', 'network')


def held(store, capability=None):
    """Background callers cannot use a general release to start jobs or providers."""
    if capability not in (None, 'network', 'jobs'):
        return True
    try:
        with store.transaction(write=False):
            candidate, state, _ = _load(store)
            if capability == 'jobs':
                return state['stage'] != 'active'
            return not (state['stage'] in _NETWORK if capability == 'network' else _local(candidate, state['stage']))
    except (ValueError, KeyError, TypeError, sqlite3.Error):
        return True


def guard(store, op, args, *, manual=False):
    """Manual collection is a dispatch decision, never a field supplied in a request."""
    if op in ('activation.status', 'activation.stop', 'system.status'):
        return
    try:
        with store.transaction(write=False):
            candidate, state, _ = _load(store)
            if op == 'collect.run' and state['stage'] in ('provider', 'active'):
                # Read the selection and its current local bindings in one snapshot.
                if state['stage'] == 'active':
                    _require(hasattr(store, 'provider_pin'), 'Restore the source binding verifier before collection.')
                _check_selection(store, state['providers'], args, manual=manual and state['stage'] == 'active',
                                 disabled=state.get('disabled'))
                return
    except (KeyError, TypeError, sqlite3.Error):
        raise ValueError('Unreadable activation state. Keep the candidate stopped.') from None
    if op in ('activation.preview', 'activation.advance'):
        return  # handle rechecks the evidence inside the stage transaction.
    stage, peer = state['stage'], candidate['peer_id']
    _require(isinstance(args, dict) and stage != 'verified', 'Review the first activation stage on this device.')
    if op in _PAIR and stage in ('local', 'pairing'):
        if op != 'peer.identity':
            public = args.get('identity')
            _require(isinstance(public, dict) and public.get('device_id') == peer and
                     public.get('fingerprint') == revision_id(args.get('fingerprint')),
                     'Review the exact authorized peer fingerprint.')
            if op == 'peer.admit':
                revision_id(args.get('preview'))
        return
    if op in ('peer.status', 'peer.conflicts') or op in _LOCAL and _local(candidate, stage):
        return
    if op in _BACKUP and _local(candidate, stage):
        _require('object_paths' not in args and args.get('destination_name', 'backup') == 'backup',
                 'Use only the managed backup policy and objects.')
        return
    if op in _DIRECT and stage in _NETWORK:
        _require(args.get('peer_id') == peer, 'Select the authorized counterpart.')
        return
    if op == 'peer.resolve' and stage in _NETWORK:
        # This is a local CAS on the exact conflict heads, not a route.
        _require('peer_id' not in args and isinstance(args.get('heads'), list) and len(args['heads']) >= 2,
                 'Supply the reviewed conflict heads.')
        return
    if stage == 'active' and op not in ('peer.admit', 'calendar_adapter.collect', 'vault.connector_invoke'):
        # Runtime still applies channel restrictions, grants and effect approvals.
        return
    raise ValueError('Operation not enabled at this activation stage. Check activation.status.')


def _convergence(store, peer, since):
    status = peer_stream.status(store, peer)
    observed = status['matched_at']
    _require(observed and not status['delayed_gaps'] and not status['published_unconfirmed'] and not store.conflicts(),
             'Complete direct reconciliation and resolve pending changes, gaps, withdrawals and conflicts first.')
    instant = datetime.fromisoformat(observed)
    _require(instant > datetime.fromisoformat(since) and 0 <= (datetime.now(timezone.utc) - instant).total_seconds() <= 300,
             'Obtain fresh direct agreement after the last activation stage (within five minutes).')
    return observed


def _review(store, args):
    candidate, state, previous = _load(store)
    role, current, target = candidate['role'], state['stage'], args.get('stage')
    first = 'local' if role == 'primary' else 'pairing'
    _require((current == 'verified' and target == first) or (current == first and target == 'network')
             or (role == 'replica' and current == 'network' and target == 'converged')
             or (target in ('provider', 'active') and current in ('provider', 'network' if role == 'primary' else 'converged')),
             'Invalid or repeated activation step. Review the current stage before proceeding.')
    review = dict(**candidate, previous=previous, stage=target, sequence=store.sequence(), epoch=store.projection_epoch())
    if target != 'provider':
        _require(args.keys() == {'stage'}, 'Supply only the next activation stage.')
    if target in ('provider', 'active'):
        providers = review['providers'] = _providers(state)
        if target == 'provider':
            review['source'] = {k: v for k, v in args.items() if k != 'stage'}
            kind, value = _single(review['source'])
            pin = _binding(store, kind, value)
            _require(value not in providers[kind] or providers[kind][value] != pin, 'This exact source is already enabled.')
            if pin is not None:
                review['binding_pin'] = pin
            else:
                _require(value not in providers[kind], 'Restore the source binding verifier before review.')
            providers[kind][value] = pin
        else:
            for kind, pins in providers.items():
                if pins:
                    _check_selection(store, providers, {kind: list(pins)})
    if target in _NETWORK:
        review['pins'] = _pins(store, candidate['peer_id'])
    if target in ('provider', 'converged', 'active'):
        review['matched_at'] = _convergence(store, candidate['peer_id'], state['advanced_at'])
    return review


def _save(store, state):
    store.db.execute(_SCHEMA)
    store.db.execute('INSERT INTO hm_activation(singleton,state,receipt) VALUES(1,?,?) ON CONFLICT(singleton) DO UPDATE SET state=excluded.state,receipt=excluded.receipt', (canonical(state), digest(state)))


def set_provider(store, kind, source, *, enabled):
    """Change one active collector in the local operator's provider setup transaction."""
    _require(store.db.in_transaction, 'Change collectors inside the provider setup transaction.')
    _require(type(enabled) is bool, 'Choose whether to enable or disable collection.')
    _single({kind: [source]})
    _, state, _ = _load(store)
    _require(state['stage'] == 'active', 'Complete initial activation before changing collectors.')
    pins = state['providers'][kind]
    disabled = state.setdefault('disabled', {'sources': [], 'calendars': []})[kind]
    if enabled:
        pin = _binding(store, kind, source)
        _require(pin is not None, 'Restore the source binding verifier before enabling collection.')
        if pins.get(source) == pin:
            return pin
        if source in disabled:
            disabled.remove(source)
        pins[source] = pin
    else:
        if source in disabled:
            return None
        pins.pop(source, None)
        disabled.append(source)
        pin = None
    _save(store, state)
    return pin


def handle(store, op, args):
    """Evaluate the requested stage against current evidence in one transaction."""
    _require(op in _OPERATIONS and isinstance(args, dict), 'Choose a supported activation command.')
    write = op in ('activation.advance', 'activation.stop')
    try:
        with store.transaction(write=write):
            if op in ('activation.status', 'activation.stop'):
                _require(not args, 'No arguments accepted.')
                if op == 'activation.stop':
                    _require(_table(store, 'hm_transition'), 'Not a production candidate.')
                    if _table(store, 'hm_activation'):
                        previous = _one(store, 'hm_activation')
                        if previous['state'] == canonical({'stage': 'stopped'}):
                            return {'stage': 'stopped'}
                    _save(store, {'stage': 'stopped'})
                    return {'stage': 'stopped'}
                if _table(store, 'hm_activation') and _one(store, 'hm_activation')['state'] == canonical({'stage': 'stopped'}):
                    return {'stage': 'stopped'}
                try:
                    candidate, state, receipt = _load(store)
                except ValueError as exc:
                    return {'stage': 'held', 'reason': str(exc)}
                return dict(candidate, stage=state['stage'], source=state.get('source'), providers=_providers(state),
                            disabled=state.get('disabled', {'sources': [], 'calendars': []}), receipt=receipt)
            review = _review(store, args)
            if op == 'activation.preview':
                return review
            state = dict(review, advanced_at=datetime.now(timezone.utc).isoformat())
            _save(store, state)
            return {'stage': state['stage'], 'receipt': digest(state), 'source': state.get('source')}
    except (KeyError, TypeError, sqlite3.Error):
        raise ValueError('Unreadable activation evidence. Keep the candidate stopped.') from None
