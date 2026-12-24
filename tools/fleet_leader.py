"""Read-only public Fleet integration and caller identity for local front ends."""
from pathlib import Path

from . import fleet_presence, fleet_routes, fleet_watch, team_case, team_launch, team_policy
from .project import instance_home
from .reconcile import select_project
from .reconcile_records import record_uuid


def _same_selection(seat, args):
    if ((args.cwd is not None and str(team_case._canonical(args.cwd)) != seat['cwd'])
            or (args.session is not None and record_uuid(args.session) != seat['session_id'])):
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
        home = instance_home()
        selected = select_project(native['cwd'], home)
        if not selected or selected['root'] != native['cwd']:
            raise team_case.TeamInputError('Open the exact enabled Fleet project root in this native conversation.')
        if fleet_presence.registered_seat(home, native['machine_id'], selected['project_id']):
            raise team_case.TeamInputError('This project already has a local leader seat. Verify the original native '
                                         'session or use explicit handover; do not register another.')
        return {'schema': 1, 'status': 'unregistered', 'caller_verified': True, 'harness': 'agy',
                'project_id': selected['project_id'],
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


def _skill_roots(harness, config, context):
    from .harness import HARNESS_PATHS, agy_skill_roots
    if harness == 'agy':
        return agy_skill_roots(config, context)
    default_config = Path(HARNESS_PATHS[harness][0])
    if config.parts[-len(default_config.parts):] != default_config.parts:
        return ()  # No guess for a custom layout.
    base = config.parents[len(default_config.parts) - 1]
    return (base / HARNESS_PATHS[harness][2],)


def integration_status(args):
    from . import harness
    from .mcp.context import serving_build
    from .update import verify_fleet_launcher
    home = instance_home()
    targets = harness.installed_targets(home)
    changes = harness.recorded_integration_plan(home, targets)
    try:
        verify_fleet_launcher(home)
        launcher = 'current'
    except (OSError, ValueError):
        launcher = 'unverified'
    rows = {}
    for name in (args.harness,) if args.harness else ('omp', 'agy'):
        profiles = []
        controls = {'config', 'context', 'extension' if name == 'omp' else 'native-hook'}
        for selected, config, context in targets['profiles']:
            if name != selected:
                continue
            pair = [str(config), str(context)]
            receipt_paths = {config, context, targets['adapters'].get((name, config, context))}
            entries = [change for change in changes if change.receipt['harness'] == name and
                       (change.receipt.get('profile') == pair or change.path in receipt_paths)]
            components = {c.receipt['target']: ('conflict' if c.receipt.get('conflict') else
                          'missing' if c.before is None else 'drift' if c.before != c.after else 'current')
                          for c in entries}
            for slot in controls - components.keys():
                components[slot] = 'missing'
            paths = _skill_roots(name, config, context)
            recorded = [path for path in paths if path in targets['skill_roots']]
            roots = [{'path': str(path), 'present': path.is_dir(), 'recorded': path in recorded,
                      'public_skill_present': any(harness.public_skill_entries(path))} for path in paths]
            # Custom-profile installations can explicitly record one skill root;
            # do not claim it is discovered from a guessed native layout.
            skill = 'unverified'
            if recorded:
                try:
                    harness.verify_skill_bundle(home, recorded)
                    skill = ('shadowed' if any(root['public_skill_present'] and not root['recorded'] for root in roots)
                             else 'current')
                except (OSError, ValueError):
                    skill = 'drift'
            profiles.append(dict(config=str(config), context=str(context), components=components,
                                 public_skill=skill, skill_roots=roots))
        rows[name] = {'status': ('not_configured' if not profiles else 'current'
                                 if launcher == 'current' and all(p['public_skill'] == 'current' and
                                     all(value == 'current' for value in p['components'].values()) for p in profiles)
                                 else 'review_required'), 'profiles': profiles}
    return dict(schema=1, status='observed', serving_build=serving_build(Path(__file__).resolve().parents[1]),
                launcher=launcher, harnesses=rows, unresolved_count=len(targets['unresolved']),
                native_load_checked=False, private_skill_contents_checked=False)


def register(commands):
    leader = commands.add_parser('leader-status', help='Verify this native Herdr caller; no worker actions.')
    leader.add_argument('--cwd')
    leader.add_argument('--session')
    leader.set_defaults(run=status)
    health = commands.add_parser('integration-status', help='Inspect offline OMP/AGY ownership and drift.')
    health.add_argument('--harness', choices=('omp', 'agy'))
    health.set_defaults(run=integration_status)
