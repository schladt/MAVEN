"""The local command boundary. Private capabilities are explicitly installed and enabled."""
from __future__ import annotations

from contextlib import closing, contextmanager
from importlib import import_module, metadata
import json
from pathlib import Path
import re
from secrets import token_hex
import sys
from threading import Event
import time

from . import portfolio
from .store import Store

PROTOCOL = 1
MODULES = {'activation': 'activation', 'peer': 'sync', 'secret': 'secrets', 'effect': 'effects', 'job': 'effects', 'ui': 'ui',
           'object': 'objects', 'discussion': 'discussion',
           'turn': 'continuity', 'memory': 'continuity', 'skill': 'catalog', 'rule': 'catalog',
           'recovery': 'recovery', 'migration': 'migration', 'legacy': 'legacy', 'inventory': 'inventory',
           'workforce': 'workforce', 'machine': 'machines', 'fleet_bridge': 'fleet_bridge'}
PORTFOLIO = portfolio.KINDS | {'activity'}
READ = {'system.status', 'changes.read', 'view.snapshot', 'operation.lookup', 'knowledge.search',
        'peer.conflicts', 'machine.status', 'workforce.list', 'peer.status', 'peer.preview',
        'machine.list', 'machine.health', 'machine.diagnose', 'machine.remove.preview',
        'machine.policy', 'machine.rollout.preview', 'machine.rollout.status',
        'effect.get', 'effect.list', 'effect.generation.get', 'effect.grant.list', 'effect.grant.get',
        'job.get', 'job.list', 'job.preview', 'job.dry_run', 'job.exceptions', 'job.run.list', 'job.run.get',
        'secret.os_store.status', 'secret.list', 'secret.config.get', 'secret.recipient.list',
        'recovery.authority.status', 'recovery.authority.check', 'recovery.quarantine.list',
        'recovery.protection.check', 'recovery.drill.list',
        'recovery.backup.list', 'recovery.retention.preview',
        'inventory.asset.list', 'inventory.project.view', 'inventory.health', 'inventory.global.view', 'inventory.conflict.list',
        'peer.herdr.preview', 'local_binding.capabilities', 'local_binding.readiness',
        'calendar_adapter.capabilities', 'calendar_adapter.sources', 'mail_adapter.capabilities', 'mail_adapter.readiness',
        'turn.list', 'turn.lineage', 'turn.workstreams', 'memory.list', 'memory.capabilities',
        'skill.list', 'rule.list', 'vault.source_list', 'vault.gaps', 'vault.search', 'vault.recent', 'collect.status',
        'inbox.list', 'inbox.get', 'inbox.history', 'inbox.preview', 'inbox.reverse_preview', 'inbox.rule_list',
        'planning.today', 'planning.week', 'planning.capacity', 'calendar.list', 'calendar.freshness',
        'calendar.availability', 'calendar.source.list', 'calendar.conflicts', 'calendar.why_busy'} | {
            f'{k}.{v}' for k in portfolio.KINDS for v in ('get', 'history', 'list')}
EDIT = {'project.save', 'task.save', 'knowledge.save', 'container.save', 'focus.save'}
HOOKS = {'memory.restore', 'memory.recall', 'memory.confirm_delivery', 'memory.status', 'turn.capture', 'turn.compact',
         'discussion.pending', 'discussion.received'}
UI = (READ - {'peer.herdr.preview'}) | EDIT | {'activity.undo', 'inbox.open', 'inbox.decide', 'inbox.analyze_request',
                    'ui.state.get', 'ui.state.save', 'ui.context.resolve', 'ui.discuss.preview',
                    'ui.discuss.request', 'ui.approval.preview', 'ui.templates.info'}
AGENT_OPS = {'agent.tasks': 'task.list', 'agent.search': 'knowledge.search',
             'agent.task': 'task.save', 'agent.propose': 'knowledge.save'}


@contextmanager
def _snapshot_read(store):
    store.db.execute('BEGIN')
    try:
        yield
    finally:
        store.db.rollback()


def _task_summaries(rows):
    # Store returns fresh records. Keep full details available via task.get;
    # saves merge changed fields against the exact revision, not this projection.
    for row in rows:
        for field in ('_legacy', 'legacy_history', 'legacy_provenance'):
            row['data'].pop(field, None)
    return rows


def _agent(store, op, args):
    p = portfolio.uid(args.get('project_id'))

    def eligible(row):
        return (row['project_id'] == p and row['kind'] in ('project', 'task', 'knowledge', 'inventory.asset', 'note', 'decision')
                and store.permitted(p, row['kind'], row['id'], destination='model'))

    if not store.get(p, 'project', p) or not store.permitted(p, 'project', p, destination='model'):
        raise ValueError('Project unavailable to this client. Check the project and sharing policy.')
    action = AGENT_OPS[op]
    if action in EDIT:
        data = args.get('data')
        previous = store.get(p, action.partition('.')[0], args['id'])
        if previous and (not eligible(previous) or (action == 'knowledge.save' and previous['data'].get('status') != 'proposed')):
            raise ValueError('This client cannot revise that record.')
        if not isinstance(data, dict) or not store.permitted(p, action.split('.')[0], args['id'], destination='model', data=data):
            raise ValueError('Record not available for model use.')
        if any(k in data for k in ('_scope', 'classification', 'source_id', 'reviewed_open')):
            raise ValueError('Do not modify sharing attributes through project tools.')
        result = _apply(store, action, args, False)
        return {k: result[k] for k in ('id', 'revision', 'replayed') if k in result}
    items = (store.list(p, 'task') if op == 'agent.tasks'
             else portfolio.handle(store, action, args)['items'])
    visible = [r for r in items if eligible(r) and not r['data'].get('moved_to')]
    return {'items': _task_summaries(visible) if op == 'agent.tasks' else visible}


# A wire caller cannot upgrade human presence, supply an alternate service clock,
# mint receipts, or ask the service to send secret values over the client socket.
RESERVED = {'actor_channel', 'presence_proof', 'owner_confirmed', 'owner_directed',
            'approved', 'approved_by', 'owner_approved', 'now', 'owner_proof', 'os_owner_verified'}
INTERNAL = {'secret.resolve', 'secret.os_store.get_local', 'effect.record_outcome',
            'effect.reconcile_local', 'job.run.step_complete', 'ui.discuss.receipt', 'ui.ticket',
            'effect.submit', 'effect.guard', 'effect.resolve_uncertain', 'job.run.step_start', 'migration.benchmark.measure',
            'calendar.mirror.confirm', 'calendar.effect.confirm', 'inbox.verify_effect', 'inbox.reverse_effect'}


def _authorize(op, args, owner):
    if op in INTERNAL or RESERVED.intersection(args):
        raise ValueError('Use the dedicated local workflow. Authority and time are established at the destination.')
    if op == 'recovery.backup.create' and ('object_paths' in args or args.get('destination_name', 'backup') != 'backup'):
        raise ValueError('Use backup-eligible managed objects only.')
    if op in ('inbox.approve', 'inbox.reverse_approve') and args.get('origin', 'owner') != 'owner':
        raise ValueError('The origin of a human review cannot be overridden.')
    if op == 'inbox.execute' and 'outcomes' in args:
        raise ValueError('Only the destination adapter can confirm inbox outcomes.')
    if not owner:
        return args
    if op in ('effect.approve', 'effect.grant.create', 'job.activate', 'inbox.approve', 'inbox.reverse_approve'):
        return dict(args, actor_channel='owner_direct')
    if op in ('peer.admit', 'peer.herdr.configure'):
        return dict(args, approved=True)
    if op == 'activation.advance' and args.get('stage') == 'active':
        return dict(args, owner_confirmed=True)
    if op in ('local_cutover.apply', 'migration.authority.record', 'migration.rollback.apply', 'recovery.authority.release',
              'rule.put', 'rule.set_status', 'rule.rollback', 'rule.resolve_conflict'):
        return dict(args, owner_confirmed=True)
    if op in ('skill.register', 'skill.publish', 'skill.rollback', 'skill.repair', 'skill.activate', 'inbox.rule_upsert'):
        return dict(args, owner_approved=True, owner_directed=True)
    return args


def adapters(enabled):
    if not enabled:
        return {}
    installed = metadata.entry_points(group='maven.extensions')
    result = {}
    for name in enabled:
        matches = [e for e in installed if e.name == name]
        if len(matches) != 1:
            raise ValueError('Install exactly one copy of the requested local integration.')
        for prefix, handler in matches[0].load()().items():
            if prefix in result or prefix in PORTFOLIO or prefix in MODULES or not callable(handler):
                raise ValueError('Duplicate or invalid integration. Check installed packages.')
            result[prefix] = handler
    return result


def _receipt(store, args):
    row = store.db.execute('SELECT signature, revision FROM maven_intents WHERE intent=?',
                           (portfolio.digest(portfolio.required(args.get('request_id'), 'request_id')),)).fetchone()
    if not row:
        return {'status': 'unknown'}
    return {'status': 'saved_here', 'signature': row[0], 'revision': row[1]}


def _apply(store, op, args, owner):
    # Never retain payloads in local replay indexes: the record may have been erased or withdrawn.
    receipt = _receipt(store, args)
    signature = portfolio.digest([op, args])
    if receipt['status'] != 'unknown':
        if signature != receipt['signature']:
            raise ValueError('Request ID already used for different input. Inspect operation.lookup.')
        return {'status': 'saved_here', 'revision': receipt['revision'], 'replayed': True}
    result = portfolio.handle(store, op, args, owner=owner)
    revision = result.get('record', result)['revision']
    store.db.execute('INSERT INTO maven_intents VALUES(?,?,?)',
                     (portfolio.digest(args['request_id']), signature, revision))
    return result


def _running_build():
    """Snapshot the loaded installation, not the moving current link or a later override."""
    venv = Path(sys.prefix).resolve()
    release = venv.parent
    if (venv.name != 'venv' or release.parent.name != 'releases'
            or not Path(__file__).resolve().is_relative_to(venv)):
        return dict(build_id='source', mode='source', dirty=False)
    try:
        marker = json.loads((release / 'fast-dev.json').read_text(encoding='utf-8'))
    except FileNotFoundError:
        return dict(build_id=release.name, mode='release', dirty=False)
    except (OSError, ValueError):
        marker = None
    # A damaged override is neither a clean release nor a known build.
    build = marker.get('build_id') if isinstance(marker, dict) else None
    if not isinstance(build, str) or not re.fullmatch(r'fast-dev-[0-9]+', build):
        build = None
    return dict(build_id=build, mode='fast-dev', dirty=True)


class Runtime:
    def __init__(self, root, extensions=None, *, store_factory=Store):
        self.root = root
        self.extensions = extensions or {}
        self.open = store_factory
        self.instance = token_hex(16)
        self._build = _running_build()
        try:
            self.version = metadata.version('maven-cloud-memory')
        except metadata.PackageNotFoundError:
            self.version = 'source'
        self.stop = Event()
        self.background = {}
        with closing(self.open(root)) as store:
            self.device = store.device_id
            with store.transaction():
                store.db.execute('CREATE TABLE IF NOT EXISTS maven_intents('
                                 'intent TEXT PRIMARY KEY,signature TEXT NOT NULL,revision TEXT NOT NULL)')

    def status(self):
        return {'protocol': PROTOCOL, 'instance': self.instance, 'device_id': self.device,
                'version': self.version, **self._build,
                'extensions': sorted(self.extensions), 'services': dict(self.background),
                'coverage': 'local_only_until_peer_receipt'}

    def _snapshot(self, store, args):
        p = args.get('project_id')
        result = {'projects': store.list(p, 'project'), 'tasks': _task_summaries(portfolio.task_view(store, p)),
                  'health': self.status(), 'workers': store.list(p, 'assignment')}
        result['health']['conflicts'] = len(store.conflicts(p))
        for key, op in [('inbox', 'inbox.list'), ('calendar', 'calendar.list'), ('plan', 'planning.today')]:
            result[key] = []
            handler = self.extensions.get(op.partition('.')[0])
            if not handler or p is not None or key not in args.get('visible', ('inbox', 'calendar', 'plan')):
                continue
            try:
                data = handler(store, op, {})
            except (KeyError, ValueError):
                result['health'][key] = 'Review the source setup or open a workstream first.'
                continue
            result[key] = data.get('items', data.get('rows', data.get('events', [])))
        return result

    def _changes(self, store, args):
        since = args['sequence']
        if type(since) is not int or since < 0:
            raise ValueError('Supply a nonnegative snapshot sequence.')
        wait = min(25, max(0, float(args.get('wait', 0))))
        until = time.monotonic() + wait
        while since == store.sequence() and time.monotonic() < until:
            if self.stop.wait(min(.25, max(0, until - time.monotonic()))):
                break
        return store.changes_since(since)

    def dispatch(self, op, args, *, channel='local', verified_presence=False):
        if not isinstance(op, str) or not isinstance(args, dict) or not op.isascii():
            raise ValueError('Use a named operation and JSON object.')
        owner = channel == 'owner'
        args = _authorize(op, args, owner)
        if op in ('calendar.ingest', 'vault.connector_invoke', 'vault.write'):
            raise ValueError('Use the registered device collector for ingestion.')
        if owner and op == 'effect.approve' and verified_presence:
            args = dict(args, actor_channel='owner_os_presence', presence_proof=token_hex(24))
        allowed = UI if channel == 'ui' else READ | EDIT | HOOKS | {'workspace.preview', 'activity.undo', 'effect.propose',
                                                                    'inbox.open', 'inbox.decide', 'inbox.analyze_request'}
        if not owner and op not in AGENT_OPS and (op not in allowed or (op == 'activity.undo' and 'preview' in args)):
            raise ValueError('This operation needs a reviewed owner request. No change was made.')
        if op == 'system.status':
            return self.status()
        prefix = op.partition('.')[0]
        with closing(self.open(self.root)) as store:
            if self.device != store.device_id:
                raise ValueError('Profile identity changed. Reconnect after verifying the profile.')
            from . import activation
            transition = activation.managed(store)
            if transition:
                if op == 'collect.run' or (prefix == 'activation' and args.get('stage') in ('provider', 'active')):
                    collector = self.extensions.get('collect')
                    if hasattr(collector, 'provider_pin'):
                        store.provider_pin = collector.provider_pin
                    elif op == 'collect.run' or args.get('stage') == 'provider':
                        raise ValueError('An installed collector with local binding review is required.')
                if (prefix in ('activation', 'local_cutover') or op == 'collect.run' or
                        (prefix == 'peer' and op not in ('peer.status', 'peer.conflicts', 'peer.herdr.preview'))) and not owner:
                    raise ValueError('Review activation and peer changes at the owner console.')
                activation.guard(store, op, args)
            if op == 'changes.read':
                return self._changes(store, args)
            # A discussion is scoped by its locally registered recipient, not by
            # the viewer. The global Nexus binding intentionally has no project.
            if op in HOOKS and op not in ('memory.confirm_delivery', 'discussion.received') and not (
                    op == 'discussion.pending' and args.get('target_kind', 'nexus') == 'nexus'
                    and args.get('project_id') is None):
                p = portfolio.uid(args.get('project_id'))
                if not store.get(p, 'project', p) or not store.permitted(p, 'project', p, destination='model'):
                    raise ValueError('Select a configured project with approved model access.')
            if op in AGENT_OPS:
                with store.transaction() if AGENT_OPS[op] in EDIT else _snapshot_read(store):
                    return _agent(store, op, args)
            if prefix in PORTFOLIO or op in ('view.snapshot', 'operation.lookup'):
                mutate = op.endswith('.save') or op == 'task.move' or (op == 'activity.undo' and 'preview' in args)
                if op == 'view.snapshot' and not args.get('project_id') and 'inbox' in args.get('visible', ('inbox',)):
                    prepare = getattr(self.extensions.get('inbox'), 'prepare_snapshot', None)
                    if prepare:
                        prepare(store)
                # Keep the watermark and the projection in the same snapshot, never around network I/O.
                with store.transaction() if mutate else _snapshot_read(store):
                    if op == 'view.snapshot':
                        result = self._snapshot(store, args)
                    elif op == 'operation.lookup':
                        result = _receipt(store, args)
                    elif mutate:
                        result = _apply(store, op, args, owner)
                    else:
                        result = portfolio.handle(store, op, args, owner=owner)
                        if op == 'task.list':
                            _task_summaries(result['items'])
                    return {**result, 'sequence': store.sequence()}
            if op in ('legacy.rehearse', 'legacy_vault.import', 'migration.manifest.create'):
                with store.transaction():
                    if not store.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='maven_rehearsal'").fetchone():
                        if (store.sequence() or store.controls() or store.db.execute('SELECT 1 FROM hm_revisions LIMIT 1').fetchone()
                                or store.db.execute('SELECT 1 FROM hm_identities LIMIT 1').fetchone()):
                            raise ValueError('Begin the rehearsal in a fresh, isolated candidate profile.')
                        store.db.execute('CREATE TABLE maven_rehearsal (created_at TEXT DEFAULT CURRENT_TIMESTAMP)')
            # The transition guard additionally pins enrollment before network
            # release. A general network hold must not deadlock first pairing.
            elif not transition and prefix != 'legacy_vault' and op not in READ and (prefix in self.extensions or prefix in (
                    'job', 'effect', 'peer', 'secret', 'workforce', 'fleet_bridge', 'inventory', 'object', 'skill', 'machine')):
                from .recovery import held
                capability = ('jobs' if prefix == 'job' else 'network' if prefix in (
                    'peer', 'effect', 'workforce', 'fleet_bridge', 'collect', 'calendar_adapter', 'mail_adapter') else None)
                if held(store, capability=capability):
                    raise ValueError('Profile in recovery hold. Review authority before resuming work.')
            if prefix in self.extensions:
                handler = self.extensions[prefix]
            elif prefix in MODULES:
                handler = import_module('.' + MODULES[prefix], __package__).handle
            else:
                raise ValueError('Unknown capability. Check system.status and installed extensions.')
            return handler(store, op, args)

    def ui_call(self, op, args):
        return self.dispatch(op, args, channel='ui')
