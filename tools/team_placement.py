"""Place the existing terminal in Herdr's machine-owned shared layout, never its screen-local view.

herdr-app 0.1.21 terminal.keep implicitly uses the focused pane; pane.split starts
another process. Neither can put an existing worker below an explicit pane without
steering the user's screen. doc.get/set on the verified hc connection are the same
versioned compare-and-set protocol Herdr uses for its shared spaces/tabs/pane tree.
"""
import os
from pathlib import Path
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


def _workers(space, leader):
    matches = [t for t in space['tabs'] if t['name'] == 'workers']
    _require(len(matches) <= 1, 'Rename duplicate workers tabs in the project space so there is at most one.')
    _require(not matches or not leader or matches[0]['id'] != leader['tab'],
             'Name the leader tab something other than workers; it must remain separate.')
    return matches[0] if matches else None


def _destination(call, spaces, target):
    matches = [s for s in spaces if s['id'] == target['space']]
    _require(len(matches) == 1 and matches[0]['folder'] == target['space_folder'],
             'Restore the original project space on this core before placing the worker.')
    space = matches[0]
    leader = target.get('leader')
    if target['mode'] == 'workers':
        return space, _workers(space, leader), None
    row = call('terminal.get', terminal=leader['terminal'])
    locations = _locations([space], leader['terminal'])
    _require(row.get('state') == 'live' and row.get('created_ms') == leader['created_ms'] and len(locations) == 1
             and locations[0][1]['id'] == leader['tab'] and locations[0][2]['id'] == leader['pane'],
             'Restore the exact live leader pane in the original project space for the below-leader placement.')
    return locations[0]


def plan(call, manifest, mode):
    from .team_revival import _caller_pid
    from .team_launch import same_cwd
    _require(mode in ('workers', 'below-leader'), 'Select --placement workers or --placement below-leader.')
    doc, _ = _snapshot(call)
    spaces = doc['spaces']
    if existing := manifest.get('placement'):
        _require(mode == existing['mode'], 'Use the original placement for this retained worker.')
        _destination(call, spaces, existing)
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
        _require(mode == 'workers', 'Run --placement below-leader inside the project leader’s own Herdr pane.')
        matches = [s for s in spaces if Path(s['folder']).is_absolute() and Path(s['folder']).resolve() == Path(manifest['cwd'])]
        _require(len(matches) == 1, 'Open exactly one Herdr space for this project root, or run spawn in its leader pane.')
        space = matches[0]
    if mode == 'workers':
        _workers(space, leader)
    return {'mode': mode, 'space': space['id'], 'space_folder': space['folder'], **({'leader': leader} if leader else {})}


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


def place(call, manifest):
    """CAS only. On a lost acknowledgement the next status finds the existing exact pane."""
    from .team_launch import CoreError
    target = manifest['placement']
    for _ in range(3):
        doc, version = _snapshot(call)
        spaces = doc['spaces']
        space, tab, anchor = _destination(call, spaces, target)
        found = _locations(spaces, manifest['terminal'])
        if found:
            _require(len(found) == 1 and found[0][0] is space and found[0][1] is tab,
                     'The worker already has a pane outside its target. Inspect it in Herdr; do not launch another worker.')
            pane = found[0][2]
            if anchor:
                _require(_under(tab['root'], anchor, pane), 'The worker already has a pane, but not below the leader. Inspect it in Herdr.')
        else:
            # The app usually removes an exited pane. If it is still present at cutover,
            # keep its slot, but only for this exact predecessor receipt.
            prior = manifest.get('prior_launch') or {}
            receipt = prior.get('placement_receipt') or {}
            old = _locations([space], prior['terminal']) if receipt and tab else []
            if (len(old) == 1 and old[0][1] is tab and old[0][2]['id'] == receipt['pane']
                    and (not anchor or _under(tab['root'], anchor, old[0][2]))):
                pane = old[0][2]
                pane['content']['terminal'] = manifest['terminal']
            else:
                pane = dict(id='maven-pane-' + uuid4().hex, type='block', content={'terminal': manifest['terminal']})
                if tab is None:
                    tab_id = 'maven-tab-' + uuid4().hex
                    tab = dict(id=tab_id, name='workers', root=dict(id=tab_id, type='row', children=[pane]))
                    space['tabs'].append(tab)
                elif anchor:
                    _below(tab['root'], anchor, pane)
                else:
                    tab['root']['children'].append(pane)
            try:
                result = call('doc.set', name='herdr-app', version=version, value=doc)
            except CoreError as exc:
                if exc.kind != 'conflict':
                    raise
                continue  # Re-resolve against the user's new layout; never overwrite a stale revision.
            _require(type(result.get('version')) is int and result['version'] > version,
                     'Unconfirmed Herdr layout write. Inspect this assignment with status; do not respawn.')
        return {'mode': target['mode'], 'space': space['id'], 'tab': tab['id'], 'pane': pane['id']}
    raise PlacementError('Herdr layout changed concurrently. Recheck status on this assignment after layout changes settle.')
