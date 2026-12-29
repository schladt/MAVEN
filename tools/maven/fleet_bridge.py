"""Owner-channel observation of an existing, locally enrolled plain Fleet worker.

No launch, recovery, input, terminal reads or lifecycle transitions in Fleet.
"""
from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path

from .. import address_local, fleet_presence, team_case
from . import fleet, portfolio, workforce
from .peer_revision import revision_id


_SELECT = {'project_id', 'workspace_id', 'assignment_id', 'session_id'}
_EXTRA = {'fleet_bridge.inspect': set(), 'fleet_bridge.bind': {'request_id'},
          'fleet_bridge.refresh': {'expected', 'request_id'}}


def _require(ok):
    if not ok:
        raise ValueError('Fleet evidence changed or unavailable. Inspect the original local case, seat and native worker.')


def _workspace(store, args):
    p = args['project_id']
    task = store.get(p, 'task', args['assignment_id'])
    workspace = store.get(p, 'workspace', args['workspace_id'])
    _require(workspace and task and task['data'].get('state') == 'in_progress' and not task['data'].get('moved_to'))
    root = Path(workspace['data']['path'])
    _require(fleet.workspace(store, root) == (p, workspace))
    return root, workspace['revision']


def _receipt(m):
    from .. import fleet_dispatch, team_exit

    home = Path(m['home'])
    key = m['machine'], m['project_id'], m['assignment_id']
    with closing(address_local.connect(home, read_only=True)) as db:
        db.execute('BEGIN')
        job = db.execute(f'''SELECT session,terminal,created,launch,instance,leader,generation,binding,
                          profile,nickname,scope,route,brief_sha256,state FROM {fleet_dispatch._QUEUE}
                          WHERE machine=? AND project=? AND assignment=?''', key).fetchone()
        _require(job and job['state'] in ('ready', 'hold') and job['launch'] and job['instance'] == job['launch'])
        generation = address_local.seat_generation(db, *key[:2], job['leader'])
        proof = address_local.leader_proof(db, *key[:2], generation)
        _require(generation == job['generation'] and proof and proof['terminal'] != m['terminal'])
        _require(proof['binding'] == job['binding'] == m['binding'])
        expected = dict(assignment_id=key[2], session_id=job['session'], terminal=job['terminal'],
                        terminal_created_at=job['created'], launch_id=job['launch'], binding=m['binding'],
                        native_identity={'instance': job['instance']}, profile=job['profile'], nickname=job['nickname'],
                        route=json.loads(job['route']), brief_sha256=job['brief_sha256'])
        _require(team_exit._dispatch_matches(m, expected))
        scope = revision_id(job['scope']) if job['scope'] is not None else portfolio.digest(key)
        return job['leader'], generation, proof, scope, job['state']


def _observe(directory, args):
    from .. import fleet_plain, team_exit, team_launch

    # Check selectors before following any workspace or installation in a manifest.
    m = team_case.private_read(directory, 'manifest.json')
    _require(isinstance(m, dict) and m.get('plain_worker') is True and m.get('fleet_launch') is True and m.get('native_identity')
             and m.get('start_acknowledged') is True and m['state'] == 'ready'
             and m['home'] == str(fleet.profile()) and Path(m['cwd']) == directory.parents[3]
             and all(m[k] == args[k] for k in ('project_id', 'assignment_id', 'session_id')))
    fleet_plain.validate_route(m['route'], m['profile'], m['worker_permissions'])
    leader_session, generation, proof, scope, queued = receipt = _receipt(m)
    machine = m['machine']
    with team_launch._core(machine) as call:
        _require(fleet_presence.core_id(call) == machine)
        # caller=False: the service is never the invoking leader and must not
        # register, refresh or hand over a seat to make an observation succeed.
        leader = fleet_presence.endpoint(call, machine, proof['terminal'], caller=False)
        _require(leader and (leader['session_id'], leader['generation']) == (leader_session, generation)
                 and leader['project_id'] == m['project_id'] and leader['cwd'] == m['cwd']
                 and leader_session != m['session_id'])
        worker = fleet_presence.worker(call, leader, directory, machine, m['session_id'])
    _require(worker['plain_worker'] and worker['assignment_id'] == m['assignment_id']
             and all(worker[k] == m['native_identity'][k] for k in ('pid', 'start', 'instance')))
    activity = worker['activity']
    status, turn = activity['status'], activity['turn']
    _require(status in ('working', 'blocked', 'error', 'idle', 'done') and type(turn) is int and turn > 0)
    _require(queued == 'ready' or status in ('blocked', 'error'))
    # No project/case/Store lock spans Herdr or process observation.
    with team_case.case_lock(directory.parent), team_case.case_lock(directory), team_case.bound_case(directory, active=True) as current:
        _require(current == m and not team_exit.active_holds(directory) and not team_exit._attempted(m))
        brief = team_case.private_bytes(directory, 'brief.md', 65536)
        _require(sha256(brief).hexdigest() == m['brief_sha256'] and _receipt(current) == receipt)
    pin = dict(machine=machine, terminal=worker['terminal'], terminal_created_at=worker['created_ms'],
               launch_id=portfolio.uid(m['launch_id']), session_id=m['session_id'])
    identity = dict(pin=pin, harness=worker['harness'], model=m['route']['model'], scope=scope,
                    leader_session=leader_session, generation=generation, brief_sha256=m['brief_sha256'],
                    binding=worker['binding'], process=portfolio.digest(m['native_identity']))
    return identity, brief.decode('utf-8'), status, turn


def _record(store, op, args, identity, brief, result):
    p, key = args['project_id'], args['assignment_id']
    token = portfolio.digest([store.device_id, p, key, identity])
    turn, status = result['turn'], result['native_status']
    request = portfolio.digest([op, args])
    db = store.db
    db.execute('''CREATE TABLE IF NOT EXISTS hm_fleet_links(
        project TEXT, assignment TEXT, proof TEXT NOT NULL, turn INTEGER NOT NULL,
        request TEXT NOT NULL, revision TEXT NOT NULL, PRIMARY KEY(project,assignment))''')
    link = db.execute('SELECT * FROM hm_fleet_links WHERE project=? AND assignment=?', (p, key)).fetchone()
    record = store.get(p, 'assignment', key)
    base = dict(project_id=p, assignment_id=key, pin=identity['pin'])
    if link:
        _require(link['proof'] == token and turn >= link['turn'] and record)
        data = record['data']
        _require(data['device'] == store.device_id and data['task_id'] == key and data['last_turn'] <= turn
                 and data['brief_digest'] == portfolio.digest(brief)
                 and all(data[k] == identity[k] for k in ('pin', 'scope', 'model', 'harness')))
        if link['request'] == request and link['revision'] == record['revision']:
            return dict(result, revision=record['revision'], state=data['state'], replayed=True)
        _require(op == 'fleet_bridge.refresh' and args['expected'] == record['revision']
                 and data['state'] in ('reserved', 'running', 'blocked'))
    else:
        _require(op == 'fleet_bridge.bind' and not record)
        # The launch referenced the private brief before native turn one.
        record = workforce.handle(store, 'workforce.assign', dict(base, turn=0, task_id=key,
            request_id='fleet-bind:' + request, brief=brief, scope=identity['scope'],
            harness=identity['harness'], model=identity['model']))
    state = {'working': 'running', 'blocked': 'blocked', 'error': 'blocked'}.get(status)
    if state and (state != record['data']['state'] or turn > record['data']['last_turn']):
        record = workforce.handle(store, 'workforce.observe', dict(base, status=state, turn=turn,
            request_id='fleet-observe:' + request, expected=record['revision'], brief_digest=portfolio.digest(brief)))
    db.execute('INSERT INTO hm_fleet_links(project,assignment,proof,turn,request,revision) VALUES(?,?,?,?,?,?) ON CONFLICT(project,assignment) DO UPDATE SET proof=excluded.proof,turn=excluded.turn,request=excluded.request,revision=excluded.revision',
               (p, key, token, turn, request, record['revision']))
    return dict(result, revision=record['revision'], state=record['data']['state'], replayed=False)


def handle(store, op, args):
    if op not in _EXTRA or not isinstance(args, dict) or args.keys() != _SELECT | _EXTRA[op]:
        raise ValueError('Select the local workspace, project, assignment and session. Never submit native metadata.')
    for key in ('project_id', 'assignment_id', 'session_id'):
        portfolio.uid(args[key])
    portfolio.required(args['workspace_id'], 'workspace ID')
    if op != 'fleet_bridge.inspect':
        portfolio.required(args['request_id'], 'request ID')
    if op == 'fleet_bridge.refresh':
        revision_id(args['expected'])
    _require(not store.db.in_transaction)
    root, binding = _workspace(store, args)
    try:
        directory = team_case.assignment_path(root, args['assignment_id'], args['session_id'])
        with fleet.use_profile(store.root):
            identity, brief, status, turn = _observe(directory, args)
    except fleet_presence.UNAVAILABLE:
        raise ValueError('Cannot verify the original registered Fleet seat, case and live worker. Inspect locally; do not relaunch.') from None
    # The stable seat generation survives an independently verified leader restart;
    # the native worker process, launch and workspace may never silently change.
    result = dict(project_id=args['project_id'], assignment_id=args['assignment_id'],
                  pin=identity['pin'], harness=identity['harness'], native_status=status, turn=turn,
                  review_required=status in ('done', 'idle', 'blocked', 'error'))
    with store.transaction(write=op != 'fleet_bridge.inspect'):
        _require(_workspace(store, args) == (root, binding))
        if op == 'fleet_bridge.inspect':
            return result
        return _record(store, op, args, identity, brief, result)
