"""Place native workers in their leader's shared Herdr grid without changing focus."""
from collections import Counter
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
    _require(isinstance(doc, dict) and isinstance(doc.get('spaces'), list),
             'Open the project root in a Herdr space on the selected core first; it has no shared project layout.')
    _require(type(version) is int and version > 0 and all(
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


def _destination(spaces, target, terminal=None):
    """Recover a lost placement reply only from the reserved tab and pane IDs."""
    matches = [s for s in spaces if s['id'] == target['space']]
    _require(len(matches) == 1 and matches[0]['folder'] == target['space_folder'],
             'Restore the original project space on this core before placing the worker.')
    space = matches[0]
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
                if address and address == terminal:
                    _require(node is pane, 'The worker already has a pane outside its reserved task slot.')
    if pane:
        _require(terminal and pane['content'].get('terminal') == terminal,
                 'The task pane no longer contains this worker.')
    return space, tab, pane


def plan(call, seat):
    """Place beside the registered caller, never in the focused or similarly named space."""
    doc, _ = _snapshot(call)
    spaces = doc['spaces']
    locations = _locations(spaces, seat['terminal'])
    _require(len(locations) == 1, 'Restore the registered leader pane before placing workers.')
    space, tab, pane = locations[0]
    target = dict(mode='workers', space=space['id'], space_folder=space['folder'],
                  leader=dict(terminal=seat['terminal'], created_ms=seat['created_ms'], tab=tab['id'], pane=pane['id']),
                  tab=f"maven-workers-{seat['project_id']}-{seat['session_id']}-{seat['generation']}",
                  tab_name=f"{seat['label']} - workers", pane='maven-pane-' + uuid4().hex)
    _destination(spaces, target)
    return target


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


def _project_spaces(call, spaces, folder):
    """Spaces that hold this folder's work, best first.

    Herdr keeps a terminal's launch folder as `cwd`, so a later `cd` does not count. A space can hold
    several projects. Its own folder setting is a fallback, unless its terminals were started elsewhere.
    """
    home = Path(folder).resolve()
    started, elsewhere = Counter(), set()
    for row in call('terminal.list')['terminals']:
        # Children and sessions MAVEN started follow a project's space. They never define it.
        if '/' in row['address'] or row.get('parent') or any(k.startswith('maven_') for k in row.get('labels') or {}):
            continue
        launched = Path(row['cwd']).resolve()
        for space, _, _ in _locations(spaces, row['address']):
            if launched == home:
                started[space['id']] += 1
            elif home not in launched.parents and launched not in home.parents:
                elsewhere.add(space['id'])
    return (sorted((s for s in spaces if started[s['id']]), key=lambda s: -started[s['id']])
            or [s for s in spaces if s['folder'] and Path(s['folder']).resolve() == home and s['id'] not in elsewhere])


def place_session(call, folder, terminal, name, previous=None):
    """Give a project session a tab in its project's space, creating the space if there is none.

    A session that already has a pane stays there. Its last pane is reused only in a space of this project.
    """
    from .team_launch import CoreError
    for _ in range(3):
        doc, version = _snapshot(call)
        if _locations(doc['spaces'], terminal):
            return
        suitable = _project_spaces(call, doc['spaces'], folder)
        prior = _locations(suitable, previous) if previous else []
        if prior:
            prior[0][2]['content'] = {'terminal': terminal}
        else:
            if suitable:
                space = suitable[0]
            else:
                space = dict(id='sp' + uuid4().hex, name='', folder=folder, tabs=[])
                doc['spaces'].append(space)
            tab = 'maven-tab-' + uuid4().hex
            space['tabs'].append(dict(id=tab, name=name, root=dict(id=tab, type='row', children=[
                dict(id='maven-pane-' + uuid4().hex, type='block', title=name, content={'terminal': terminal})])))
        try:
            call('doc.set', name='herdr-app', version=version, value=doc)
            return
        except CoreError as exc:
            if exc.kind != 'conflict':
                raise
    raise PlacementError('Herdr layout changed concurrently.')


def place(call, manifest):
    """Place by CAS; on lost acknowledgement recover only the original reserved slot."""
    from .team_launch import CoreError
    target, terminal = manifest['placement'], manifest['terminal']
    canonical, tab_name = manifest['name'], target['tab_name']
    for _ in range(3):
        doc, version = _snapshot(call)
        spaces = doc['spaces']
        space, tab, pane = _destination(spaces, target, terminal)
        changed = False
        if pane is None:
            pane = dict(id=target['pane'], type='block', content={'terminal': terminal})
            changed = True
            if tab is None:
                tab_id = target['tab']
                tab = dict(id=tab_id, name=tab_name, root=dict(id=tab_id, type='row', children=[pane]))
                space['tabs'].append(tab)
            else:
                root = tab['root']
                # Start side by side, then fill a second row before adding more columns.
                split = None
                if root['type'] == 'row' and len(root['children']) >= 2:
                    split = next((child for child in root['children'] if child['type'] == 'block'
                                  and child['id'].startswith('maven-pane-')), None)
                if split:
                    _below(root, split, pane)
                else:
                    root['children'].append(pane)
        if pane.get('title') != canonical:
            pane['title'] = canonical
            changed = True
        if tab['name'] != tab_name:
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
    _rename_app(space['id'], tab['id'], pane['id'], terminal, canonical, dedicated=False)
    return {'mode': target['mode'], 'space': space['id'], 'tab': tab['id'], 'pane': pane['id']}
