"""Place the existing terminal in Herdr's machine-owned shared layout, never its screen-local view.

herdr-app 0.1.21 terminal.keep implicitly uses the focused pane; pane.split starts
another process. Neither can put an existing worker below an explicit pane without
steering the user's screen. doc.get/set on the verified hc connection are the same
versioned compare-and-set protocol Herdr uses for its shared spaces/tabs/pane tree.
"""
import json
import os
from pathlib import Path
import subprocess
from uuid import uuid4


class PlacementError(ValueError):
    pass


def _require(ok, message):
    if not ok:
        raise PlacementError(message)


def _nodes(node):
    yield node
    if node['type'] != 'block':
        for child in node['children']:
            yield from _nodes(child)


def _valid_node(node):
    if not isinstance(node, dict) or not isinstance(node.get('id'), str) or not node['id']:
        return False
    if node.get('type') == 'block':
        return isinstance(node.get('content'), dict)
    return (node.get('type') in ('row', 'column', 'stack') and isinstance(node.get('children'), list)
            and all(_valid_node(child) for child in node['children']))


def _snapshot(call):
    result = call('doc.get', name='herdr-app')
    _require(isinstance(result, dict), 'Cannot read a versioned Herdr layout on the selected core.')
    doc, version = result.get('value'), result.get('version')
    _require(isinstance(doc, dict) and doc.get('spaces'),
             'Open the project root in a Herdr space on the selected core first; it has no shared project layout.')
    _require(type(version) is int and version > 0 and isinstance(doc['spaces'], list) and all(
        isinstance(s, dict) and isinstance(s.get('id'), str) and s['id'] and isinstance(s.get('folder'), str)
        and isinstance(s.get('tabs'), list) and all(isinstance(t, dict) and isinstance(t.get('id'), str) and t['id']
        and isinstance(t.get('name'), str) and _valid_node(t.get('root')) and t['root']['type'] in ('row', 'column')
        and t['root']['id'] == t['id'] for t in s['tabs']) for s in doc['spaces']),
        'Unrecognized Herdr shared layout. Use a compatible Herdr app/core; no layout was replaced.')
    return doc, version


def _locations(spaces, terminal):
    return [(s, t, n) for s in spaces for t in s['tabs'] for n in _nodes(t['root'])
            if n.get('content', {}).get('terminal') == terminal]


def _rename_app(space, tab, pane, terminal, name, *, dedicated):
    """The desktop command always receives explicit identifiers; never target by focus."""
    from .team_launch import worker_path
    env = {**os.environ, 'PATH': worker_path()}

    def app(*args):
        result = subprocess.run(['herdr-app', *args], capture_output=True, text=True,
                                env=env, timeout=3)
        if result.returncode:
            raise PlacementError('Herdr desktop naming unavailable.')
        return result.stdout

    try:
        layout = json.loads(app('ls'))
        slots = [(s, t, p) for s in layout['spaces'] if s['machine'] is None
                 for t in s['tabs'] for p in t['terminals']
                 if p['terminal'] == terminal or p['pane'] == pane]
        if len(slots) != 1:
            return False
        s, t, p = slots[0]
        if (s['id'], t['id'], p['pane'], p['terminal']) != (space, tab, pane, terminal):
            return False
        if p.get('name') != name:
            app('do', 'pane.rename', json.dumps({'pane': pane, 'name': name}))
        if dedicated and len(t['terminals']) == 1 and t.get('name') != name:
            app('do', 'tab.rename', json.dumps({'id': tab, 'name': name}))
        return True
    except (ValueError, KeyError, TypeError, OSError, subprocess.SubprocessError):
        return False


def name_leader(call, terminal, created_ms, name):
    """Rename only the bound leader's existing pane (and its dedicated tab, if any)."""
    from .team_launch import CoreError
    try:
        doc, version = _snapshot(call)
    except PlacementError:
        return False
    found = _locations(doc['spaces'], terminal)
    if len(found) != 1:
        return False
    row = call('terminal.get', terminal=terminal)
    if (row.get('address'), row.get('created_ms'), row.get('state')) != (terminal, created_ms, 'live'):
        return False
    space, tab, pane = found[0]
    dedicated = sum(n['type'] == 'block' for n in _nodes(tab['root'])) == 1
    if pane.get('title') == name and (not dedicated or tab['name'] == name):
        return True
    if _rename_app(space['id'], tab['id'], pane['id'], terminal, name, dedicated=dedicated):
        return True
    # The project may be headless. The name belongs to the existing shared
    # pane, not to a terminal title, a new pane, or the focused desktop view.
    pane['title'] = name
    if dedicated:
        tab['name'] = name
    try:
        result = call('doc.set', name='herdr-app', version=version, value=doc)
    except CoreError:
        return False
    return isinstance(result, dict) and type(result.get('version')) is int and result['version'] > version


def _workers(space, leader):
    matches = [t for t in space['tabs'] if t['name'] == 'workers']
    _require(len(matches) <= 1, 'Rename duplicate workers tabs in the project space so there is at most one.')
    _require(not matches or not leader or matches[0]['id'] != leader['tab'],
             'Name the leader tab something other than workers; it must remain separate.')
    return matches[0] if matches else None


def _task_slot(spaces, space, target, terminal, prior):
    """A title is editable. Only the reserved IDs can identify this task after a lost reply."""
    previous = prior.get('terminal')
    tab = pane = None
    for s in spaces:
        for t in s['tabs']:
            if t['id'] == target['tab']:
                _require(s is space and tab is None, 'The reserved task tab moved or its ID is ambiguous.')
                tab = t
            for node in _nodes(t['root']):
                if node['id'] == target['tab']:
                    _require(node is t['root'], 'The reserved task tab ID is in use by another layout node.')
                if node['id'] == target['pane']:
                    _require(t is tab and pane is None and node['type'] == 'block',
                             'The reserved task pane moved or its ID is ambiguous.')
                    pane = node
                address = node.get('content', {}).get('terminal')
                if address and address in (terminal, previous):
                    _require(node is pane, 'The worker already has a pane outside its reserved task slot.')
    if tab is not None:
        if pane is None and target['mode'] == 'workers':
            return tab, None  # Another worker already created the leader's tab.
        _require(pane is not None, 'The reserved task tab was edited; restore the original worker pane.')
        address = pane['content'].get('terminal')
        if not terminal or address != terminal:
            receipt = prior.get('placement_receipt')
            _require(previous and address == previous and receipt and
                     all(receipt.get(k) == target[k] for k in ('mode', 'space', 'tab', 'pane')),
                     'The task pane no longer matches the exact predecessor receipt.')
    return tab, pane


def _destination(call, spaces, target, terminal=None, prior=None):
    matches = [s for s in spaces if s['id'] == target['space']]
    _require(len(matches) == 1 and matches[0]['folder'] == target['space_folder'],
             'Restore the original project space on this core before placing the worker.')
    space = matches[0]
    if 'tab' in target:
        tab, pane = _task_slot(spaces, space, target, terminal, prior or {})
        return space, tab, pane
    leader = target.get('leader')
    if target['mode'] == 'workers':
        return space, _workers(space, leader), None
    row = call('terminal.get', terminal=leader['terminal'])
    locations = _locations([space], leader['terminal'])
    _require(row.get('state') == 'live' and row.get('created_ms') == leader['created_ms'] and len(locations) == 1
             and locations[0][1]['id'] == leader['tab'] and locations[0][2]['id'] == leader['pane'],
             'Restore the exact live leader pane in the original project space for the below-leader placement.')
    return locations[0]


def plan(call, manifest, mode, seat=None):
    from .team_revival import _caller_pid
    from .team_launch import same_cwd
    _require(mode in ('tab', 'workers', 'below-leader'), 'Select --placement tab, workers or below-leader.')
    doc, _ = _snapshot(call)
    spaces = doc['spaces']
    if existing := manifest.get('placement'):
        _require(mode == existing['mode'], 'Use the original placement for this retained worker.')
        # On resume the stopped worker is still current until the new intent is saved.
        _destination(call, spaces, existing, prior=manifest)
        return existing
    leader = None
    if terminal := os.environ.get('HC_TERMINAL_ID'):
        row = call('terminal.get', terminal=terminal)
        locations = _locations(spaces, terminal)
        _require(row.get('address') == terminal and row.get('state') == 'live' and type(row.get('pid')) is int
                 and _caller_pid(row['pid']) and type(row.get('created_ms')) is int and len(locations) == 1
                 and (same_cwd(row.get('cwd'), manifest['cwd']) or same_cwd((row.get('foreground') or {}).get('cwd'), manifest['cwd'])),
                 'Run spawn from the actual leader terminal in the project root with a pane on the selected core.')
        space, tab, pane = locations[0]
        leader = dict(terminal=terminal, created_ms=row['created_ms'], tab=tab['id'], pane=pane['id'])
    else:
        _require(mode != 'below-leader', 'Run --placement below-leader inside the project leader’s own Herdr pane.')
        matches = [s for s in spaces if Path(s['folder']).is_absolute() and Path(s['folder']).resolve() == Path(manifest['cwd'])]
        _require(len(matches) == 1, 'Open exactly one Herdr space for this project root, or run spawn in its leader pane.')
        space = matches[0]
    target = {'mode': mode, 'space': space['id'], 'space_folder': space['folder']}
    if leader:
        target['leader'] = leader
    if mode == 'workers' and seat:
        # A native restart keeps the seat; a handover gets a different tab.
        _require(leader and leader['terminal'] == seat['terminal'] and leader['created_ms'] == seat['created_ms'],
                 'Restore the registered leader pane before placing workers.')
        target.update(tab=f"maven-workers-{seat['project_id']}-{seat['session_id']}-{seat['generation']}",
                      tab_name=f"{seat['label']} - workers", pane='maven-pane-' + uuid4().hex)
        _destination(call, spaces, target)
    elif mode == 'tab':
        target.update(tab='maven-tab-' + uuid4().hex, pane='maven-pane-' + uuid4().hex)
        _destination(call, spaces, target)
    elif mode == 'workers':
        _workers(space, leader)
    return target


def _under(root, anchor, pane):
    return any(n['type'] == 'column' and any(a is anchor and b is pane for a, b in zip(n['children'], n['children'][1:]))
               for n in _nodes(root))


def _below(root, anchor, pane):
    for parent in _nodes(root):
        for index, child in enumerate(parent.get('children', ())):
            if child is anchor:
                # Keep the original slot and all of the leader pane's other properties.
                wrapper = {'id': 'maven-split-' + uuid4().hex, 'type': 'column', 'children': [child, pane]}
                if 'size' in child:
                    wrapper['size'] = child.pop('size')
                parent['children'][index] = wrapper
                return
    raise PlacementError('The leader pane has no splittable parent.')


def _shared_slot(spaces, space, tab, anchor, terminal, prior):
    found = _locations(spaces, terminal)
    if found:
        _require(len(found) == 1 and found[0][0] is space and found[0][1] is tab,
                 'The worker already has a pane outside its target. Inspect it in Herdr; do not launch another worker.')
        pane = found[0][2]
        if anchor:
            _require(_under(tab['root'], anchor, pane), 'The worker already has a pane, but not below the leader. Inspect it in Herdr.')
        return pane
    receipt = prior.get('placement_receipt')
    old = _locations([space], prior['terminal']) if receipt and tab else []
    if (len(old) == 1 and old[0][1] is tab and old[0][2]['id'] == receipt['pane']
            and (not anchor or _under(tab['root'], anchor, old[0][2]))):
        return old[0][2]
    return None


def place(call, manifest):
    """Place by CAS; on lost acknowledgement recover only the original reserved slot."""
    from .team_launch import CoreError
    target, terminal = manifest['placement'], manifest['terminal']
    prior = manifest.get('prior_launch') or {}
    reserved = 'tab' in target
    canonical = manifest['name'] if manifest.get('plain_worker') else None
    tab_name = target.get('tab_name') or (manifest['name'] if target['mode'] == 'tab' else 'workers')
    for _ in range(3):
        doc, version = _snapshot(call)
        spaces = doc['spaces']
        space, tab, anchor = _destination(call, spaces, target, terminal, prior)
        pane = anchor if reserved else _shared_slot(spaces, space, tab, anchor, terminal, prior)
        changed = False
        if pane is None:
            pane_id = target['pane'] if reserved else 'maven-pane-' + uuid4().hex
            pane = dict(id=pane_id, type='block', content={'terminal': terminal})
            changed = True
            if tab is None:
                tab_id = target['tab'] if reserved else 'maven-tab-' + uuid4().hex
                tab = dict(id=tab_id, name=tab_name, root=dict(id=tab_id, type='row', children=[pane]))
                space['tabs'].append(tab)
            elif anchor:
                _below(tab['root'], anchor, pane)
            else:
                root = tab['root']
                # Start side by side, then fill a second row before adding more columns.
                split = None
                if 'tab_name' in target and root['type'] == 'row' and len(root['children']) >= 2:
                    split = next((child for child in root['children'] if child['type'] == 'block'
                                  and child['id'].startswith('maven-pane-')), None)
                if split:
                    _below(root, split, pane)
                else:
                    root['children'].append(pane)
        elif pane['content']['terminal'] != terminal:
            # Herdr may not yet have removed the exited predecessor. Keep its exact slot.
            pane['content']['terminal'] = terminal
            changed = True
        if canonical and pane.get('title') != canonical:
            pane['title'] = canonical
            changed = True
        if canonical and reserved and tab['name'] != tab_name:
            tab['name'] = tab_name
            changed = True
        if not changed:
            break
        try:
            result = call('doc.set', name='herdr-app', version=version, value=doc)
        except CoreError as exc:
            if exc.kind != 'conflict':
                raise
            continue  # Re-resolve against the user's new layout; never overwrite a stale revision.
        _require(isinstance(result, dict) and type(result.get('version')) is int and result['version'] > version,
                 'Unconfirmed Herdr layout write. Inspect this assignment with status; do not respawn.')
        break
    else:
        raise PlacementError('Herdr layout changed concurrently. Recheck status on this assignment after layout changes settle.')
    if canonical:
        _rename_app(space['id'], tab['id'], pane['id'], terminal, canonical, dedicated=target['mode'] == 'tab')
    return {'mode': target['mode'], 'space': space['id'], 'tab': tab['id'], 'pane': pane['id']}
