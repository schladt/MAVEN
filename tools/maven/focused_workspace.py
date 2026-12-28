"""Read-only project hint for the focused pane. Never establishes project authority."""
import json
from pathlib import Path
import re
import time

from . import portfolio
from .hooks.adapters import workspace_at


class _Deadline:
    def __init__(self):
        self.end = time.monotonic() + 2

    def is_set(self):
        return time.monotonic() >= self.end


def _remote(store, machine, terminal, cwd):
    from . import peer_hc, peer_herdr

    routes = store.db.execute("SELECT peer,configuration FROM hm_herdr WHERE receiver=0 "
                              "AND json_extract(review,'$.route')=?", (machine,)).fetchall()
    if len(routes) != 1:
        return None
    peer, configuration = routes[0]
    route, _ = peer_herdr._authorized(store, peer, False, configuration)
    address = f'{machine}/{terminal}'
    with peer_hc.channel(route['local_core'], _Deadline()) as call:
        peer_hc.connected(call, machine, route['remote_core'])
        row = call('terminal.get', terminal=address)
    # Herdr resolves foreground.cwd on the peer OS. Never stat a remote path
    # here or substitute the launch directory for a missing observation.
    foreground = row.get('foreground')
    if (row.get('state') == 'live' and row.get('address') == address
            and isinstance(foreground, dict) and foreground.get('cwd') == cwd):
        return peer
    return None


def _lookup(store, device, cwd):
    # Store.iter_list omits conflicted records, which would let a disputed
    # child inherit its parent. Consider every visible head at the closest root.
    paths = [str(cwd), *(str(p) for p in cwd.parents if p != p.parent)]
    rows = store.db.execute('''SELECT w.body, EXISTS(
            SELECT 1 FROM hm_revisions h WHERE h.visible=1 AND h.doc=w.doc AND h.seq<>w.seq)
        FROM hm_revisions w WHERE w.visible=1 AND w.kind='workspace'
        AND json_extract(w.body,'$.data.device_id')=?
        AND json_extract(w.body,'$.data.path') IN (SELECT value FROM json_each(?))
        ORDER BY length(json_extract(w.body,'$.data.path')) DESC''', (device, json.dumps(paths)))
    root = active = None
    for body, conflict in rows:
        row = json.loads(body)
        data = row['data']
        if root is not None and root != data['path']:
            break
        root = data['path']
        if conflict:
            return dict(status='ambiguous')
        if not data.get('detached'):
            if active is not None:
                return dict(status='ambiguous')
            active = row
    if active is None:
        return dict(status='unbound' if root is None else 'detached')
    project = portfolio.uid(active['project_id'])
    data = active['data']
    if (active['origin'] != device or data.get('project_id') != project or data.get('detached') is not False
            or type(data.get('inode')) is not int or data['inode'] <= 0):
        return dict(status='unavailable')
    if device == store.device_id and workspace_at(Path(root), [(project, data)]) != project:
        return dict(status='unavailable')
    try:
        record = store.get(project, 'project', project)
    except ValueError:  # Concurrent project heads.
        return dict(status='ambiguous')
    state = record and record['data'].get('state')
    if state not in ('active', 'archived'):
        return dict(status='unavailable')
    return dict(status='matched' if state == 'active' else 'archived', project_id=project)


def resolve(store, args):
    terminal, raw, machine = args.get('terminal'), args.get('cwd'), args.get('machine')
    if not isinstance(terminal, str) or not isinstance(raw, str) or not raw.startswith('/') or '\x00' in raw:
        return dict(status='unavailable')
    cwd = Path(raw)
    if machine is not None:
        if not isinstance(machine, str) or machine == 'self' or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,63}', machine):
            return dict(status='unavailable')
        terminal = terminal.removeprefix(machine + '/')
    if not re.fullmatch(r't[0-9a-z]+', terminal) or '..' in cwd.parts or store.revoked(store.device_id):
        return dict(status='unavailable')
    try:
        if machine is None:
            device = store.device_id
            cwd = cwd.resolve(strict=True)
            if not cwd.is_dir():
                return dict(status='unavailable')
        else:
            device = _remote(store, machine, terminal, raw)
            if not device:
                return dict(status='unavailable')
        if cwd == cwd.parent:
            return dict(status='unbound')
        with store.transaction(write=False):
            return _lookup(store, device, cwd)
    except (OSError, ValueError, KeyError):
        return dict(status='unavailable')
