"""Typed commands for the local owner runtime. Peer frames never dispatch commands."""
from __future__ import annotations

from pathlib import Path

from . import peer_herdr, peer_identity as identity, peer_integrity, peer_pickup, peer_routes, peer_stream, peer_transport
from .peer_routes import run, tick
from .peer_revision import digest, identifier


def _fields(args, required=(), optional=()):
    if not isinstance(args, dict) or not set(required) <= args.keys() or args.keys() - set(required) - set(optional):
        raise ValueError('Incorrect arguments for peer operation')


def _preview(store, public, fingerprint):
    if not isinstance(public, dict) or public.get('fingerprint') != fingerprint:
        raise ValueError('Check the independently verified peer fingerprint')
    peer = identifier(public.get('device_id'))
    with store.transaction():
        projects = set()
        denied = allowed = 0
        for row in store.db.execute('SELECT DISTINCT project_id,kind,id FROM hm_revisions WHERE ready=1'):
            if store.permitted(*row, peer_id=peer):
                projects.add(row[0])
                allowed += 1
            else:
                denied += 1
        preview = dict(device_id=peer, fingerprint=fingerprint, projects=sorted(projects), eligible=allowed,
                       excluded=denied, future_projects=True, local_credentials=False, originals=False,
                       sequence=store.sequence(), controls=digest(store.controls()))
        return dict(preview, preview=digest(preview))


def _status(store, selected=None):
    with store.transaction(write=False):
        return _snapshot(store, selected)


def _snapshot(store, selected):
    peers = []
    conflicts = len(store.conflicts())
    for peer in identity.peers(store):
        if selected is not None and peer['device_id'] != selected:
            continue
        state = peer_stream.status(store, peer['device_id'])
        if peer['revoked']:
            state.update(next_action='Review residual copies and rotate affected credentials; enroll a fresh identity')
        route = peer_routes.status(store, peer['device_id'])
        if route.get('transport') == 'herdr':
            route.update(sent=state['received_by_peer'], remaining=state['remaining'])
            route['complete'] = bool(route['verified'] and state['matched_at'] and not route['remaining']
                                     and not state['delayed_gaps'] and not state['published_unconfirmed']
                                     and not conflicts)
        peers.append({**peer, **state, 'route': route})
    if selected is not None and not peers:
        raise ValueError('Unknown peer; verify identity before admission')
    return dict(device_id=store.device_id, peers=peers, sequence=store.sequence(), conflicts=conflicts,
                projection_epoch=store.projection_epoch(), cleanup_pending=store.cleanup_pending(),
                integrity=peer_integrity.status(store))


def _exchange(store, op, args):
    _fields(args, ('peer_id', 'host', 'port'), ('timeout',))
    return peer_transport.exchange(store, **args, server=op == 'peer.listen')


def _reconcile(store, args):
    _fields(args, (), ('routes', 'project_id'))
    routes = args.get('routes', [])
    if not isinstance(routes, list):
        raise ValueError('Supply explicit private peer routes')
    found = {}
    for route in routes:
        _fields(route, ('peer_id', 'host', 'port'), ('timeout',))
        peer = identifier(route['peer_id'])
        if peer in found:
            raise ValueError('Choose one route per enrolled peer')
        identity.trusted(store, peer)
        found[peer] = route
    results = []
    for peer in identity.peers(store):
        device = peer['device_id']
        state = 'revoked' if peer['revoked'] else 'unconfirmed'
        if device in found:
            try:
                transfer = _exchange(store, 'peer.sync', found[device])
            except ValueError as exc:
                results.append(dict(peer_id=device, state='unconfirmed', next_action=str(exc)))
                continue
            coverage = transfer['coverage']
            state = ('partial' if transfer['more'] or not coverage['matched_at'] or coverage['delayed_gaps']
                     else 'converged_at_observation')
        results.append(dict(peer_id=device, state=state, coverage=peer_stream.status(store, device)))
    return dict(peers=results, conflicts=store.conflicts(args.get('project_id')), sequence=store.sequence())


def handle(store, op: str, args: dict) -> dict:
    if op in ('peer.object.pull', 'peer.object.serve'):
        from . import peer_objects
        return peer_objects.handle(store, op, args)
    if op == 'peer.identity':
        _fields(args)
        return identity.identity(store)
    if op in ('peer.preview', 'peer.admit'):
        _fields(args, ('identity', 'fingerprint'), ('approved', 'preview'))
        with store.transaction():
            view = _preview(store, args['identity'], args['fingerprint'])
            if op == 'peer.preview':
                return view
            if args.get('approved') is not True or args.get('preview', view['preview']) != view['preview']:
                raise ValueError('Owner confirmation for this exact peer and disclosure scope is required')
            if view['excluded'] and not args.get('preview'):
                raise ValueError('Review excluded material with peer.preview before accepting restricted coverage')
            return identity.admit(store, args['identity'], args['fingerprint'])
    if op == 'peer.revoke':
        _fields(args, ('peer_id',))
        with store.transaction():
            result = identity.revoke(store, args['peer_id'])
            return dict(result, cleanup_verified=False, next_action='Review residual copies and rotate affected credentials')
    if op in ('peer.herdr.preview', 'peer.herdr.configure'):
        return peer_herdr.setup(store, op, args)
    if op == 'peer.configure':
        _fields(args, ('peer_id', 'host', 'port', 'server'), ('interval',))
        return peer_routes.configure(store, **args)
    if op == 'peer.disable':
        _fields(args, ('peer_id',))
        return peer_routes.disable(store, **args)
    if op == 'peer.tick':
        _fields(args)
        return tick(store)
    if op == 'peer.status':
        _fields(args, (), ('peer_id',))
        return _status(store, args.get('peer_id'))
    if op == 'peer.conflicts':
        _fields(args, (), ('project_id',))
        return {'items': store.conflicts(**args)}
    if op == 'peer.resolve':
        _fields(args, ('project_id', 'kind', 'id', 'data', 'heads', 'request_id'))
        return store.resolve(args['project_id'], args['kind'], args['id'], args['data'],
                             heads=args['heads'], request_id=args['request_id'])
    if op == 'peer.erase':
        _fields(args, ('project_id', 'kind', 'id'))
        return store.erase(args['project_id'], args['kind'], args['id'])
    if op == 'peer.restrict':
        _fields(args, ('scope', 'value'), ('devices', 'destinations'))
        return store.restrict(**args)
    if op in ('peer.sync', 'peer.listen'):
        return _exchange(store, op, args)
    if op == 'peer.reconcile':
        return _reconcile(store, args)
    if op in ('peer.pickup', 'peer.publish'):
        _fields(args, ('peer_id', 'directory'))
        if store.db.in_transaction:
            raise ValueError('End the local transaction before storage access')
        action = peer_pickup.pickup if op == 'peer.pickup' else peer_pickup.publish
        directory = Path(identifier(args['directory']))
        if not directory.is_absolute() or '..' in directory.parts or directory.resolve().is_relative_to(store.root):
            raise ValueError('Select a separate absolute pickup directory')
        return action(store, args['peer_id'], directory)
    raise ValueError('Unsupported peer operation')
