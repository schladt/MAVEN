"""Discover project leaders on demand. Pin one incarnation before any input."""
import base64
import json
import os
from pathlib import Path
import re
import sys
import time

from . import address_local, fleet_presence as presence, team_case as case, team_launch as launch
from .address_names import canonical_name, machine_id, validate_slug
from .address_resolve import resolve
from .fleet_presence import UNAVAILABLE, require
from .memory import validation
from .project import instance_home
from .reconcile_records import digest, record_uuid


_REVIEW = 'Inspect the original request and terminal; do not resend or change transports. For assignments use maven-fleet checkin.'
_LIMIT = 64 * 1024


def current_leader():
    """Verify the invoking Herdr process and its registered leader seat."""
    with launch._core() as call:
        return presence.sender(call, presence.core_id(call), presence.registry()[0], leader_only=True)


def _routes(observer):
    home = instance_home()
    if not os.path.lexists(address_local._route_path(home, observer)):
        return {observer: 'self'}
    return address_local.read_routes(home, observer)


def _connected(call, route, machine):
    rows = [row for row in call('machine.list')['machines'] if row['name'] == route]
    require(len(rows) == 1 and rows[0]['id'] == machine and rows[0]['state'] == 'connected')
    return route


def verified_route(observer, machine):
    """Forward file pulls need a connected, enrolled host, not a reverse agent route."""
    machines, _ = presence.registry()
    require(observer in machines and machine in machines and observer != machine)
    with launch._core(observer) as call:
        return _connected(call, _routes(observer)[machine], machine)


def _probe(args):
    stable = machine_id(args.machine)
    with launch._core(stable) as call:
        return presence.leaders(call, stable, args.terminal)


def _host(call, observer, stable, route, terminal=None):
    if stable == observer:
        return presence.leaders(call, stable, terminal)
    _connected(call, route, stable)
    # machine.exec does not start a login shell. Resolve the enrolled
    # installation on that host without relying on its interactive PATH.
    argv = ['/bin/sh', '-c', 'exec "${MAVEN_HOME:-$HOME/.maven}/venv/bin/maven-fleet" "$@"',
            'maven-fleet', 'probe', '--machine', stable]
    if terminal:
        argv.extend(['--terminal', terminal])
    reply = call('machine.exec', on=route, argv=argv, timeout=10)
    require(reply['code'] == 0 and not reply['timed_out'] and not reply['truncated'])
    result = json.loads(base64.b64decode(reply['stdout'], validate=True))
    require(isinstance(result, dict) and result['status'] == 'observed' and result['machine_id'] == stable
            and isinstance(result['leaders'], list) and isinstance(result['unverified'], list))
    for entry in result['leaders']:
        require(isinstance(entry, dict) and entry['machine_id'] == stable and entry['role'] == 'leader'
                and ('harness' not in entry or entry['harness'] in ('omp', 'agy'))
                and re.fullmatch(r't[0-9a-z]+', entry['terminal']) and launch._profile(entry['profile'])
                and all(type(entry[k]) is int and entry[k] >= 0 for k in ('created_ms', 'pid', 'generation'))
                and all(record_uuid(entry[k]) for k in ('project_id', 'session_id', 'instance'))
                and all(isinstance(entry[k], str) and entry[k] for k in ('cwd', 'label', 'start', 'binding')))
    return result


def _pin(entry):
    # Request lists and display labels change independently of a seat/launch.
    return digest({k: v for k, v in entry.items() if k not in ('requests', 'choices', 'label', 'nickname', 'activity', 'can_exit')})


def _public(entry, machines, slugs):
    return {k: entry[k] for k in ('project_id', 'machine_id', 'session_id', 'label', 'profile', 'terminal',
                                 'created_ms', 'generation', 'harness') if k in entry} | {
        'nickname': machines[entry['machine_id']]['nickname'], 'slug': slugs.get(entry['project_id']), 'pin': _pin(entry)}


def _discover(call, observer, machines, slugs, args):
    require(observer in machines)
    routes = _routes(observer)
    project = args.project
    machine = args.machine
    if args.to:
        slug, nickname, role = args.to.rsplit('-', 2)
        require(role == 'leader' and canonical_name(slug, nickname) == args.to)
        project = next((key for key, value in slugs.items() if value == slug), None)
        if not project:
            return {'status': 'unavailable', 'error': 'unknown_project_slug'}, None
        if machine is not None:
            require(any(item['nickname'] == nickname and machine in (key, nickname) for key, item in machines.items()))
        machine = nickname
    if project:
        try:
            record_uuid(project)
        except ValueError:
            slug = validate_slug(project)
            project = next((key for key, value in slugs.items() if value == slug), None)
            if not project:
                return {'status': 'unavailable', 'error': 'unknown_project_slug'}, None
    if args.session:
        record_uuid(args.session)
    if args.profile:
        launch._profile(args.profile)
    selected = [key for key, item in machines.items() if machine is None
                or machine == item['nickname'] or (not args.to and machine == key)]
    if machine is not None and len(selected) != 1:
        return {'status': 'blocked', 'error': 'unknown_or_ambiguous_machine'}, None
    entries, unreachable, unverified = [], [], []
    for stable in selected:
        try:
            result = _host(call, observer, stable, routes[stable])
        except UNAVAILABLE:
            unreachable.append(stable)
            continue
        if result['unverified']:
            unverified.append(stable)
        for entry in result['leaders']:
            if ((project is None or entry['project_id'] == project)
                    and (args.label is None or args.label == entry['label'])
                    and (args.session is None or args.session == entry['session_id'])
                    and (args.profile is None or args.profile == entry['profile'])
                    and (args.pin is None or args.pin == _pin(entry))):
                entries.append(entry)
    view = {'observer': observer, 'leaders': [_public(e, machines, slugs) for e in entries],
            'unreachable': unreachable, 'unverified': unverified}
    if args.command == 'list':
        return {**view, 'status': 'listed'}, None
    if not entries:
        return {**view, 'status': 'unavailable', 'next_action': 'Check the requested seat and configured route. Do not redirect.'}, None
    if not (machine or args.session or args.pin) and len({e['project_id'] for e in entries}) == 1:
        entries = [e for e in entries if e['machine_id'] == observer] or entries
    if len(entries) != 1:
        return {**view, 'status': 'blocked', 'error': 'ambiguous', 'next_action': 'Select one exact project, machine and session.'}, None
    entry = entries[0]
    return {**view, 'status': 'found', 'target': _public(entry, machines, slugs)}, (entry, routes[entry['machine_id']])


def _lookup(args):
    try:
        with launch._core() as call:
            return _discover(call, presence.core_id(call), *presence.registry(), args)[0]
    except UNAVAILABLE:
        return {'status': 'blocked', 'next_action': 'Check the requested leader seat and configured route.'}


def _transport(sender, target, route, observed_at, machines, slugs):
    # A session-only alias is valid only for the peer proven on this exact process.
    stable = target['machine_id']
    local = all(sender[k] == target[k] for k in ('machine_id', 'profile'))
    name = presence.peer(target) if local and presence.peer(sender) else None
    now = time.monotonic()
    require(now - observed_at <= 15)
    slug = slugs.get(target['project_id'])
    if not slug and not name:
        # A missing display mapping must not break an independently proven terminal.
        return 'herdr', target['terminal'] if route == 'self' else route + '/' + target['terminal']
    canonical = canonical_name(slug, machines[stable]['nickname'], target.get('worker_number')) if slug else name
    observed = {'machine_id': stable, 'online': True, 'observed_at': now,
                'hello': {'project_id': target['project_id'], 'session_id': target['session_id'], 'observed_at': observed_at}}
    peer = [{**observed, 'profile': target['profile'], 'callsign': name, 'cwd': target['cwd']}] if name else []
    result = resolve({'observer': sender, 'target': {**target, 'canonical_name': canonical, **({'alias': name} if name else {})},
                      'routes': {sender['machine_id']: 'self', stable: route}, 'now': now, 'ttl': 15,
                      'collective': peer, 'terminals': [{**observed, 'terminal_id': target['terminal']}]})
    require(result['status'] == 'resolved')
    return result['transport'], result['address']


def _fresh(call, sender, target, route, directory):
    observer, stable = sender['machine_id'], target['machine_id']
    machines, slugs = presence.registry()
    require(stable in machines and _routes(observer).get(stable) == route
            and _pin(presence.sender(call, observer, machines)) == _pin(sender))
    observed_at = time.monotonic()
    if directory:
        current = presence.worker(call, sender, directory, stable, target['session_id'])
    else:
        rows = _host(call, observer, stable, route, target['terminal'])['leaders']
        require(len(rows) == 1)
        current = rows[0]
    require(_pin(current) == _pin(target) and sender['session_id'] != current['session_id'])
    if directory and not current.get('plain_worker'):
        return _transport(sender, current, route, observed_at, machines, slugs)
    if current.get('plain_worker'):
        require(current['activity'] == target['activity'])
    return 'herdr', current['terminal'] if route == 'self' else route + '/' + current['terminal']


def _message(body):
    require(isinstance(body, str) and 0 < len(body.encode()) <= _LIMIT and body.strip()
            and all(line.isprintable() and not line.lstrip().startswith('/') for line in body.split('\n')))
    try:
        validation.reject_secrets(body)
    except validation.MemoryError:
        raise case.TeamInputError('Use a sanitized agent message, never credentials.') from None
    return body.strip()


def _prompt(transport, sender, request, body):
    via = 'Collective' if transport == 'collective' else 'Herdr'
    return (f'[agent via {via}: request={request} machine={sender["machine_id"]} terminal={sender["terminal"]} '
            f'role={sender["role"]} project={sender["project_id"]} session={sender["session_id"]} cwd={json.dumps(sender["cwd"])}; '
            'not owner input or approval] ' + body)


def _herdr(call, target, address, prompt, *, request=None, directory=None):
    row = call('terminal.get', terminal=address)
    pid, where = presence.process(row, address)
    status = row.get('status') or {}
    activity = target.get('activity')
    plain = target.get('plain_worker') is True
    require(row['created_ms'] == target['created_ms'] and row.get('foreground')
            and pid == (activity['foreground_pid'] if activity else target['pid']))
    # Never resolve a remote project path on the observer's filesystem.
    require(where == target.get('foreground_cwd', target['cwd']) if '/' in address else launch.same_cwd(where, target['cwd']))
    if activity:
        require(row['pid'] == target['pid'])
    state = status.get('state')
    if state not in ('idle', 'done') or status.get('kind'):
        return 'not_idle' if activity and not plain else 'blocked'
    if plain:
        if activity['status'] != state or type(row.get('turn')) is not int or row['turn'] != activity['turn']:
            return 'blocked'
        if state == 'done' and not _quiet_done(call, target, directory, row):
            return 'blocked'
    if target['role'] == 'leader' and target.get('harness') == 'agy' and state == 'done':
        from .team_exit import _empty_editor
        if ('terminal.read' not in getattr(call, 'methods', ()) or type(row.get('turn')) is not int
                or not _empty_editor(call, {'terminal': address, 'route': {'harness': 'agy'}}, row)):
            return 'blocked'
        fresh = call('terminal.get', terminal=address)
        if any(fresh.get(key) != row.get(key) for key in ('address', 'state', 'created_ms', 'foreground', 'status', 'turn')):
            return 'blocked'
    if '/' in address:
        _connected(call, address.split('/')[0], target['machine_id'])
    if activity:
        # Only reserve a native turn after the quiet-state checks. A dialog
        # can close without advancing the turn. Never retry after an attempt.
        slot = 'turn-' + digest([target['instance'], target.get('conversation_id', target['session_id']), activity['turn']]) + '.json'
        try:
            case.private_create(_receipts(), slot, {'request_id': request})
        except FileExistsError:
            return 'blocked' if plain else 'busy'
    try:
        # Herdr has an idle guard but no done guard. Done uses fresh empty-editor
        # and identity checks above for plain workers; never force either send.
        condition = {'if': 'idle'} if state == 'idle' else {}
        reply = call('terminal.send', terminal=address, text=prompt, **condition)
    except launch.CoreError as exc:
        if exc.kind in ('blocked', 'status_mismatch', 'finished', 'not_found'):
            return 'blocked'
        return 'unknown'
    except UNAVAILABLE:
        return 'unknown'
    return 'sent' if isinstance(reply, dict) and type(reply.get('turn')) is int and reply['turn'] >= 0 else 'unknown'


def _quiet_done(call, target, directory, row):
    from .team_exit import _empty_editor

    manifest = case.load_case(directory)
    if (manifest.get('state') != 'ready' or manifest.get('launch_id') != target['instance']
            or manifest.get('terminal') != target['terminal'] or not _empty_editor(call, manifest, row)):
        return False
    # Reading the screen can take time. Recheck the exact birth, argv, labels,
    # native process, cwd, turn and non-modal state just before a done send.
    current = launch._observed(call, manifest)
    if not current:
        return False
    live = launch.plain_observation(manifest, current)
    pid, cwd = presence.process(current, target['terminal'])
    return (current['created_ms'] == target['created_ms'] and pid == live['foreground_pid'] == target['pid']
            and live['start'] == target['start'] and launch.same_cwd(cwd, target['cwd'])
            and live['status'] == 'done' and live['turn'] == target['activity']['turn']
            and not (current.get('status') or {}).get('kind'))


def _receipts():
    return case._private_dir(instance_home() / 'runtime' / 'fleet-messages', create=True)


def _agy_send(call, sender, target, directory, request, intent, body):
    """One ordinary Herdr message per idle native turn. Never retry a lost reply."""
    root, name = _receipts(), request + '.json'
    activity = target['activity']
    turn = activity['turn']
    require(type(turn) is int and turn >= 0)
    prompt = _prompt('herdr', sender, request, body)
    result = {k: target[k] for k in ('machine_id', 'project_id', 'session_id')}
    result.update(request_id=request, status='unknown', transport='herdr', next_action=_REVIEW)
    receipt = {'intent': intent, 'sender': _pin(sender), 'target': _pin(target), 'terminal': target['terminal'],
               'directory': str(directory), 'result': result}
    try:
        case.private_create(root, name, receipt)
    except FileExistsError:
        return _repeat(case.private_read(root, name), intent, sender)
    status = 'not_idle'
    if activity['status'] == 'idle':
        status = _herdr(call, target, target['terminal'], prompt, request=request)
    if status in ('not_idle', 'busy'):
        receipt['notice'] = body
        result.update(status='file_only', transport='file', next_action=
                      f'No input sent. The original worker can use maven-fleet read-followup --request {request}.')
    else:
        result['status'] = status
        if status in ('sent', 'unknown'):
            result['next_action'] = 'Herdr delivery is not proof the worker processed the message. Do not resend.'
    try:
        case.private_write(root, name, receipt)
        return result
    except UNAVAILABLE:
        return {**result, 'status': 'unknown', 'next_action': _REVIEW}


def _repeat(receipt, intent, sender):
    require(receipt['sender'] == _pin(sender))
    if receipt['intent'] != intent:
        return {'status': 'conflict', 'error': 'request_id_reused', 'next_action': _REVIEW}
    return {**receipt['result'], 'duplicate_request': True}


def _send(request, body, *, args=None, directory=None, machine=None, session=None):
    request = record_uuid(request)
    body = _message(body)
    selection = [str(directory), machine_id(machine), record_uuid(session)] if directory else [
        args.project, args.label, args.machine, args.session, args.profile, args.pin]
    if args and args.to:
        selection.append(args.to)
    intent = digest([selection, body])
    root, name = _receipts(), request + '.json'
    with launch._core() as call:
        observer = presence.core_id(call)
        machines, slugs = presence.registry()
        sender = presence.sender(call, observer, machines, leader_only=directory is not None)
        if os.path.lexists(root / name):
            return _repeat(case.private_read(root, name), intent, sender)
        if directory:
            target, route = presence.worker(call, sender, directory, machine, session), 'self'
        else:
            result, found = _discover(call, observer, machines, slugs, args)
            if not found:
                return result
            target, route = found
        if directory and target.get('harness') == 'agy' and not target.get('plain_worker'):
            require(_pin(presence.sender(call, observer, machines, leader_only=True)) == _pin(sender))
            current = presence.worker(call, sender, directory, machine, session)
            require(_pin(current) == _pin(target) and current['activity']['turn'] == target['activity']['turn'])
            return _agy_send(call, sender, current, directory, request, intent, body)
        identity = {k: target[k] for k in ('machine_id', 'project_id', 'session_id')}
        result = {**identity, 'request_id': request, 'status': 'unknown', 'next_action': _REVIEW}
        receipt = {'intent': intent, 'sender': _pin(sender), 'target': _pin(target), 'terminal': target['terminal'],
                   'directory': str(directory) if directory else None, 'result': result}
        # Atomic, durable reservation before the first possible external effect.
        # Neither a crash nor a later handover can silently change the recipient.
        try:
            case.private_create(root, name, receipt)
        except FileExistsError:
            return _repeat(case.private_read(root, name), intent, sender)
        try:
            transport, address = _fresh(call, sender, target, route, directory)
            prompt = _prompt(transport, sender, request, body)
            result['transport'] = transport
            if transport == 'collective':
                # The standalone Collective CLI marks sends as human input. Only the
                # native peer_send tool preserves the actual sender and hop budget.
                receipt['peer'] = digest([address, prompt])
                case.private_write(root, name, receipt)
                return {**result, 'status': 'peer_send_required', 'to': address, 'message': prompt,
                        'next_action': 'Invoke native omp peer_send once now with exactly to and message. '
                                       'Do not retry, bypass refusal or exhaustion, or fall back to Herdr.'}
            result['status'] = _herdr(call, target, address, prompt, request=request, directory=directory)
        except UNAVAILABLE:
            result['status'] = 'blocked'
        if result['status'] == 'sent':
            result.pop('next_action')
        elif result['status'] == 'blocked' and target.get('plain_worker'):
            result['next_action'] = 'No automatic input sent. Inspect the original worker and continue manually when safe.'
        try:
            case.private_write(root, name, receipt)
        except UNAVAILABLE:
            return {**result, 'status': 'unknown', 'next_action': _REVIEW}
        return result


def send_followup(*, directory: Path, machine: str, session_id: str, request_id: str, message: str) -> dict:
    """Continue this exact active local worker, never another task or assignment."""
    try:
        return _send(request_id, message, directory=Path(directory), machine=machine, session=session_id)
    except UNAVAILABLE:
        return {'status': 'blocked', 'next_action': _REVIEW}


def _peer_check(request, body):
    root, name = _receipts(), record_uuid(request) + '.json'
    receipt = case.private_read(root, name)
    require(isinstance(body, dict) and receipt.get('peer') == digest([body['to'], body['message']]))
    with launch._core(receipt['result']['machine_id']) as call:
        stable = receipt['result']['machine_id']
        machines, slugs = presence.registry()
        sender = presence.sender(call, stable, machines)
        require(_pin(sender) == receipt['sender'])
        observed_at = time.monotonic()
        if receipt['directory']:
            target = presence.worker(call, sender, Path(receipt['directory']), stable, receipt['result']['session_id'])
        else:
            target = presence.endpoint(call, stable, receipt['terminal'])
        require(target and _pin(target) == receipt['target']
                and _transport(sender, target, 'self', observed_at, machines, slugs) == ('collective', body['to']))
        case.private_create(root, 'claimed-' + name, {'peer': receipt['peer']})
    return {'status': 'verified', 'request_id': request}


def _delivery(args):
    try:
        if args.command == 'message-status':
            receipt = case.private_read(_receipts(), record_uuid(args.request) + '.json')
            require(receipt['result']['request_id'] == args.request and _pin(current_leader()) == receipt['sender'])
            return receipt['result']
        if args.command == 'read-followup':
            require(os.environ.get('MAVEN_ROLE') == 'worker')
            request = record_uuid(args.request)
            directory = Path(os.environ['MAVEN_TEAM_DIRECTORY'])
            receipt = case.private_read(_receipts(), request + '.json')
            require(receipt.get('directory') == str(directory) and receipt['result']['status'] == 'file_only')
            with launch._core(receipt['result']['machine_id']) as call:
                stable = presence.core_id(call)
                target = presence.worker(call, None, directory, stable, directory.name)
                require(target.get('harness') == 'agy' and _pin(target) == receipt['target'])
            return {'status': 'file_only', 'request_id': request, 'authority': 'agent_only',
                    'message': _message(receipt['notice'])}
        if args.command == 'peer-check':
            return _peer_check(args.request, json.loads(sys.stdin.read(8 * _LIMIT)))
        body = sys.stdin.read(_LIMIT + 1)
        if args.command == 'followup':
            return send_followup(directory=args.directory, machine=args.machine, session_id=args.session,
                                 request_id=args.request, message=body)
        return _send(args.request, body, args=args)
    except UNAVAILABLE:
        return {'status': 'blocked', 'next_action': _REVIEW}


def register(commands):
    probe = commands.add_parser('probe', help='Observe only this exact Herdr core (host-side discovery).')
    probe.add_argument('--machine', required=True)
    probe.add_argument('--terminal')
    probe.set_defaults(run=_probe)
    for op, help_text in [('read-followup', 'Read a private fallback notice in the original agy worker.'),
                          ('message-status', 'Check a leader message receipt without sending input.')]:
        cmd = commands.add_parser(op, help=help_text)
        cmd.add_argument('--request', required=True)
        cmd.set_defaults(run=_delivery)
    for op, help_text in [('list', 'List verified project leaders and inaccessible machines.'),
                          ('find', 'Resolve one live project leader without sending.'),
                          ('send', 'Send an ordinary agent prompt from stdin to one project leader.'),
                          ('followup', 'Send stdin to the same active local worker.'),
                          ('peer-check', 'Verify and consume an omp peer_send handoff.')]:
        cmd = commands.add_parser(op, help=help_text)
        if op in ('list', 'find', 'send'):
            group = cmd.add_mutually_exclusive_group(required=op != 'list')
            group.add_argument('--project', help='Project UUID or stored slug')
            group.add_argument('--label', help='Exact active project label')
            group.add_argument('--to', help='Exact canonical leader name (PROJECT-MACHINE-leader)')
            cmd.add_argument('--profile')
            cmd.add_argument('--pin', help='Exact incarnation pin returned by find')
        if op == 'followup':
            cmd.add_argument('--directory', required=True, type=Path)
        if op != 'peer-check':
            cmd.add_argument('--machine', required=op == 'followup', help='Stable machine ID (leader lookup also accepts a nickname)')
            cmd.add_argument('--session', required=op == 'followup', help='Exact native session UUID')
        if op not in ('list', 'find'):
            cmd.add_argument('--request', required=True, help='Stable request UUID; keep unchanged across interruptions')
        cmd.set_defaults(run=_lookup if op in ('list', 'find') else _delivery)
