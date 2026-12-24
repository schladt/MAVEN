"""Read-only public Fleet integration and caller identity for local front ends."""
from contextlib import closing

from . import fleet_presence, fleet_routes, fleet_watch, team_case, team_launch, team_policy
from .maven import fleet
from .maven.store import Store
from .maven.portfolio import uid


def _same_selection(seat, args):
    if ((args.cwd is not None and str(team_case._canonical(args.cwd)) != seat['cwd'])
            or (args.session is not None and uid(args.session) != seat['session_id'])):
        raise team_case.TeamInputError('Use the exact workspace and native session of this leader.')


def status(args):
    try:
        seat = fleet_routes.current_leader()
    except fleet_presence.UNAVAILABLE:
        if team_policy.is_worker():
            raise team_case.TeamInputError('Use the registered leader, not its worker.') from None
        try:
            with team_launch._core() as call:
                native = fleet_presence.native_agy_caller(call, cwd=args.cwd)
            _same_selection(native, args)
        except fleet_presence.UNAVAILABLE:
            raise team_case.TeamInputError('No verified Fleet caller. Run this inside the exact registered Herdr leader.') from None
        home = fleet.profile()
        with closing(Store(home)) as store:
            project, _ = fleet.workspace(store, native['cwd'])
        if fleet_presence.registered_seat(home, native['machine_id'], project):
            raise team_case.TeamInputError('This project already has a local leader seat. Verify the original native '
                                         'session or use explicit handover; do not register another.')
        return {'schema': 1, 'status': 'unregistered', 'caller_verified': True, 'harness': 'agy',
                'project_id': project,
                **{k: native[k] for k in ('machine_id', 'session_id', 'cwd', 'terminal', 'created_ms')},
                'next_action': 'Register this exact native conversation from its own terminal; do not claim a different seat.'}
    _same_selection(seat, args)
    return {'schema': 1, 'status': 'verified', 'caller_verified': True,
            **{k: seat[k] for k in ('project_id', 'session_id', 'machine_id', 'generation', 'cwd', 'terminal',
                                     'created_ms', 'harness', 'profile')},
            'can_supervise_idle': seat.get('can_exit') is True, 'pin': fleet_routes._pin(seat),
            'watcher': 'watching' if fleet_watch.watching(seat) else 'not_running'}


def owner_seat(args):
    """Select one locally verified AGY leader for explicit owner settings only."""
    from .fleet_intent import _owner_client
    _owner_client()
    with team_launch._core() as call:
        stable = fleet_presence.core_id(call)
        seat = fleet_presence.endpoint(call, stable, args.terminal)
    if not seat or seat['harness'] != 'agy':
        raise team_case.TeamInputError('Select the exact live native AGY leader terminal.')
    _same_selection(seat, args)
    machines, _ = fleet_presence.registry()
    return seat | {'nickname': machines[stable]['nickname'], 'requests': [], 'choices': []}


def register(commands):
    leader = commands.add_parser('leader-status', help='Verify this native Herdr caller; no worker actions.')
    leader.add_argument('--cwd')
    leader.add_argument('--session')
    leader.set_defaults(run=status)
