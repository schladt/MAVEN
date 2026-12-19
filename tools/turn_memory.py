"""Offline workspace context and conditional, destination-bound capture."""
from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path

from tools.coordination import ensure_available, project_binding_lock
from tools.project import ProjectError, instance_home, load_project, require_binding
from tools.reconcile import RecordCapture, local_write, select_project
from tools.reconcile_local import LocalStore, StaleView
from tools.reconcile_records import digest
from tools.reconcile_redaction import Replica


class LocalApplication:
    """Open selected stores under binding and replica protection."""

    def __init__(self, *, home=None, env=None):
        self.home = (Path(home).expanduser().resolve() if home else
                     Path(env).expanduser().resolve().parent if env else instance_home())
        self.env = Path(env).expanduser().resolve() if env else self.home / '.env'
        if self.env.parent != self.home:
            raise ProjectError('environment must belong to selected instance home')
        self._unbound_client = None

    def close(self):
        if self._unbound_client is not None:
            self._unbound_client.close()
            self._unbound_client = None

    def _open_checked(self, cwd, root, selected, binding, replica, *, use_nexus=False, delivering=False):
        ensure_available(self.home, root)
        if selected != select_project(cwd, self.home, use_nexus=use_nexus) or load_project(root) != binding:
            raise ProjectError('workspace selection changed')
        if self.env.exists() or self.env.is_symlink():
            from tools.memory.environment import load_environment
            values = load_environment(self.env)
            context = {k: values.get('MAVEN_MEMORY_' + k.upper()) for k in ('instance_id', 'recovery_epoch')}
            if not delivering or context['instance_id'] != binding['instance_id']:
                require_binding(binding, context)
            elif context['recovery_epoch'] != binding['recovery_epoch']:
                self.close()  # Never deliver markers using a cached client from an earlier epoch.
        store = LocalStore(root, selected['project_id'])
        store.selection = selected
        store.binding = binding
        store.replica = replica
        return store

    @contextmanager
    def local(self, cwd, *, project_id=None, use_nexus=False, delivering=False, exclusive=False):
        selected = select_project(cwd, self.home, use_nexus=use_nexus)
        if not selected or project_id is not None and project_id != selected['project_id']:
            raise ProjectError('workspace does not select the requested project')
        root = Path(selected['root'])
        binding = load_project(root)
        replica = Replica(self.home, binding['instance_id'])
        with replica.locked(shared=not exclusive), project_binding_lock(self.home, root):
            store = self._open_checked(cwd, root, selected, binding, replica, use_nexus=use_nexus, delivering=delivering)
            replica.protect(store, delivering=delivering)
            yield store

    @contextmanager
    def reconcile_store(self, cwd, *, project_id=None, use_nexus=False):
        """Acquire filesystem locks only for brief local steps, never across cloud HTTP calls."""
        with self.local(cwd, project_id=project_id, use_nexus=use_nexus, delivering=True) as live:
            root = live.root
            binding = live.binding
            selection = live.selection
            replica = live.replica
            brief_id = live.brief_id
            path = live.path
            pid = live.project_id
        yield _ReconcileStore(self, cwd, pid, use_nexus, root, binding, selection, replica, brief_id, path), (root, binding)


class _UnlockedReplica:
    """Adapter that runs terminal marker delivery without holding locks over cloud HTTP."""
    def __init__(self, replica, open_store, project_id):
        self._replica = replica
        self._open_store = open_store
        self._project_id = project_id
        self.home = replica.home
        self.instance_id = replica.instance_id
        self.path = replica.path

    def receive(self, store, cloud):
        self._replica.receive_unlocked(self._open_store, cloud, self._project_id)

    def targets(self):
        return self._replica.targets()


class _ReconcileStore:
    """Short-locked LocalStore facade so AWS reconcile calls never starve other local projects."""
    def __init__(self, app, cwd, project_id, use_nexus, root, binding, selection, replica, brief_id, path):
        self._app = app
        self._cwd = cwd
        self.project_id = project_id
        self._use_nexus = use_nexus
        self.root = root
        self.binding = binding
        self.selection = selection
        self.brief_id = brief_id
        self.path = path
        self.replica = _UnlockedReplica(replica, self._open_for_receive, project_id)
        self._replica = replica

    @contextmanager
    def _open_for_receive(self):
        """Caller already holds replica.locked(shared=False); keep strict lock order."""
        with project_binding_lock(self._app.home, self.root):
            live = self._app._open_checked(self._cwd, self.root, self.selection, self.binding, self._replica,
                                           use_nexus=self._use_nexus, delivering=True)
            yield live

    @contextmanager
    def _short(self):
        with self._app.local(self._cwd, project_id=self.project_id, use_nexus=self._use_nexus, delivering=True) as live:
            if (live.root, live.binding, live.selection) != (self.root, self.binding, self.selection):
                raise StaleView('project binding changed during reconcile')
            yield live

    def inventory(self, *args, **kwargs):
        with self._short() as live:
            return live.inventory(*args, **kwargs)

    def read(self, *args, **kwargs):
        with self._short() as live:
            return live.read(*args, **kwargs)

    def lookup(self, *args, **kwargs):
        with self._short() as live:
            return live.lookup(*args, **kwargs)

    def apply(self, *args, **kwargs):
        with self._short() as live:
            return live.apply(*args, **kwargs)

    def handoff_digest(self, *args, **kwargs):
        with self._short() as live:
            return live.handoff_digest(*args, **kwargs)

    def receipt_view(self, *args, **kwargs):
        with self._short() as live:
            return live.receipt_view(*args, **kwargs)

    def proposal_target(self, *args, **kwargs):
        with self._short() as live:
            return live.proposal_target(*args, **kwargs)

    def routing_records(self, *args, **kwargs):
        with self._short() as live:
            return list(live.routing_records(*args, **kwargs))

    def install_redactions(self, *args, **kwargs):
        with self._short() as live:
            return live.install_redactions(*args, **kwargs)


def _cohort(binding):
    return binding['instance_id'], binding['recovery_epoch']


@contextmanager
def _destination(app, cwd, tracked, selected, *, active, cohort=None):
    # Select tracked Nexus through the workspace, not via an independently mutable Nexus pointer.
    via_nexus = selected != tracked
    with app.local(cwd, project_id=selected['project_id'], use_nexus=via_nexus) as store:
        if store.selection != selected or via_nexus and select_project(cwd, app.home) != tracked:
            raise ProjectError('workspace selection changed')
        binding = store.binding
        identity = _cohort(binding)
        if cohort is not None and identity != cohort:
            raise ProjectError('Nexus does not belong to the active instance and recovery epoch')
        # The SQLite token alone is insufficient: restored/copied worktrees can share it,
        # and a preferences-only Nexus view cannot stand in for an active project's brief.
        # Preserve the v1 token preimage for retained reviewed proposals.
        token_mode = 'home' if selected['mode'] == 'nexus' else selected['mode']
        scope = digest(['workspace-context-v1', str(app.home), str(store.root), store.project_id, identity,
                        token_mode, active, tracked['root'] if tracked else str(Path(cwd).resolve()),
                        tracked['project_id'] if tracked else None])
        yield store, scope, identity


def _view(app, cwd, tracked, selected, *, active, cohort=None):
    with _destination(app, cwd, tracked, selected, active=active, cohort=cohort) as (store, scope, identity):
        nexus = selected['mode'] == 'nexus'
        view = store.context_view(active=active, nexus=nexus)
        return {**selected, **view, 'token': scope + '.' + view['token'], 'use_nexus': nexus}, identity


def consult(app, cwd):
    """Load one workspace context; the caller retains it until a refresh is needed."""
    result = {'status': 'unavailable', 'active': None, 'nexus': None, 'cloud_checked': False}
    error = 'project_unavailable'
    try:
        tracked = select_project(cwd, app.home)
        if tracked is None or tracked['mode'] == 'nexus':
            error = 'nexus_unavailable'
        selected = tracked or select_project(cwd, app.home, use_nexus=True)
        active, identity = _view(app, cwd, tracked, selected, active=True)
        result['active'] = active
        if selected['mode'] == 'nexus':
            nexus = 'same_as_active'
        else:
            error = 'nexus_unavailable'
            selected = select_project(cwd, app.home, use_nexus=True)
            nexus, _ = _view(app, cwd, tracked, selected, active=False, cohort=identity)
        return {**result, 'status': 'consulted', 'nexus': nexus}
    except Exception:
        # A damaged binding, guard, or unreadable store never enables a fallback. Do not
        # reflect file names or exception text across the workspace context boundary.
        action = ('Owner background is unavailable. Check the configured Nexus workspace in MAVEN setup, then load context again. '
                  'You can continue with any project context already returned.'
                  if error == 'nexus_unavailable' else
                  'Open the intended project folder and ask MAVEN to inspect its local binding. '
                  'Do not switch projects or recreate the binding to recover missing context.')
        return {**result, 'status': 'partial' if result['active'] is not None else 'unavailable',
                'error': error, 'next_action': action}


@contextmanager
def _capture_store(app, cwd, project_id, use_nexus):
    if type(use_nexus) is not bool:
        raise ValueError('invalid capture selection')
    tracked = select_project(cwd, app.home)  # Never equate a broken binding with an untracked directory.
    selected = select_project(cwd, app.home, use_nexus=True) if use_nexus else tracked
    if not selected or selected['project_id'] != project_id:
        raise ProjectError('workspace does not select the requested project')
    active = tracked is None or tracked == selected
    cohort = None
    if not active:
        # Cross-project Nexus capture cannot escape a retired/inaccessible workspace.
        with _destination(app, cwd, tracked, tracked, active=True) as (_, _, identity):
            cohort = identity
    with _destination(app, cwd, tracked, selected, active=active, cohort=cohort) as (store, binding, _):
        yield store, binding, active


def _capture_token(binding, expected_token):
    prefix = binding + '.'
    if not isinstance(expected_token, str) or not expected_token.startswith(prefix):
        raise StaleView('workspace context is not bound to this destination; reload context')
    return expected_token[len(prefix):]


def _write_pin(expected_token, record_id, versions):
    # Bind the read set to one target and the original destination (including root, projection and epoch).
    return digest(['local-capture-v1', expected_token, record_id, versions])


def read_for_write(app, cwd, *, project_id, use_nexus, expected_token, ids, include_history=False):
    """Return the records and their guard from the same context-pinned SQLite read."""
    with _capture_store(app, cwd, project_id, use_nexus) as (store, binding, _):
        token = _capture_token(binding, expected_token)
        records, versions = store.read_for_write(ids, token, include_history=include_history)
        return {'status': 'local', 'records': records, 'cloud_checked': False,
                'write_guard': {'versions': versions, 'pin': _write_pin(expected_token, ids[0], versions)}}


@contextmanager
def capture_destination(app, cwd, *, project_id, use_nexus, reason, kind, data, record_id, erase=False):
    """Keep binding/replica protection through a conditional capture and any readback."""
    if type(erase) is not bool:
        raise ValueError('invalid capture selection')
    if erase:
        if not record_id or kind is not None or data is not None:
            raise ValueError('erasure requires an existing exact ID and no kind or data')
        if not isinstance(reason, str) or not reason.strip() or len(reason) > 512:
            raise ValueError('erasure requires a reason')
    elif not isinstance(data, dict):
        raise ValueError('invalid capture selection or data')
    with _capture_store(app, cwd, project_id, use_nexus) as (store, binding, active):
        if kind == 'preference':
            scope = data.get('scope')
            if (scope == 'nexus' and store.selection['mode'] != 'nexus') or (scope == 'project' and not active):
                raise ProjectError('preference scope does not match the selected destination')
        elif not active and kind not in ('profile', 'reference'):
            raise ProjectError('ordinary capture belongs to the active project')

        def write(expected_token, *, proposal=None, write_guard=None):
            token = _capture_token(binding, expected_token)
            conditional = None
            if write_guard is not None:
                if (proposal is not None or not record_id or not isinstance(write_guard, dict)
                        or write_guard.keys() != {'versions', 'pin'} or not isinstance(write_guard['versions'], dict)):
                    raise ValueError('supply the original write guard and explicit target ID')
                versions = write_guard['versions']
                if write_guard['pin'] != _write_pin(expected_token, record_id, versions):
                    raise StaleView('write guard does not match this target and context')
                conditional = RecordCapture(store.capture_base(record_id, versions), versions)
            return _capture_at(store, binding, active, token, reason, kind, data, record_id, erase, proposal, conditional)

        yield store, binding, write


def _capture_at(store, binding, active, token, reason, kind, data, record_id, erase, proposal, conditional):
    if record_id and (not active and kind == 'reference' or not erase and kind == 'preference'):
        snapshot = proposal or conditional
        previous = snapshot.prior if snapshot is not None else store.lookup(record_id, token)
    if not active and kind == 'reference' and record_id:
        if previous and previous['record'].get('kind') != 'reference':
            raise ProjectError('only an existing Nexus reference may be edited across project boundaries')
    if record_id and not erase and kind == 'preference':
        if previous is not None:
            old = previous['record']
            if old.get('erased'):
                raise ValueError('erased records cannot be restored')
            fields = old.get('data', {})
            if old.get('kind') == 'preference' or (old.get('kind') == 'setting'
                                                   and fields.get('category') == 'preference'):
                if fields.get('scope') != data['scope']:
                    raise ProjectError('a correction cannot change preference scope')
            elif not active:
                raise ProjectError('only a Nexus preference may be corrected across project boundaries')
    result = local_write(store, token, kind, data, reason, record_id=record_id, erase=erase,
                         proposal=proposal, conditional=conditional)
    return {**result, 'changed': bool(result['changed']), 'token': binding + '.' + result['token']}


def capture(app, cwd, *, project_id, use_nexus, expected_token, reason, kind=None, data=None, record_id=None,
            erase=False, write_guard=None):
    """Capture at the explicitly selected destination; the caller obtains the owner's preference scope."""
    with capture_destination(app, cwd, project_id=project_id, use_nexus=use_nexus, reason=reason, kind=kind,
                             data=data, record_id=record_id, erase=erase) as (_, _, write):
        return write(expected_token, write_guard=write_guard)
