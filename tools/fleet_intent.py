"""Hold a private native-leader plan until an explicit local owner approval."""
from pathlib import Path
import os
import re

from . import fleet_agy_runtime, fleet_presence, team_case, team_launch, team_policy
from .project import instance_home
from .reconcile_records import digest, record_uuid

_SEAT = ('machine_id', 'project_id', 'session_id', 'generation', 'binding', 'profile', 'cwd',
         'terminal', 'created_ms', 'pid', 'start', 'instance', 'harness')


def _seat(value):
    return {key: value[key] for key in _SEAT}


def _directory(request, *, create=False):
    root = team_case._private_dir(instance_home() / 'runtime' / 'fleet-intents', create=create)
    return team_case._private_dir(root / record_uuid(request), create=create)


def _read(request):
    try:
        directory = _directory(request)
        return directory, team_case.private_read(directory, 'plan.json')
    except FileNotFoundError:
        raise team_case.TeamInputError('No staged plan for this request. Do not submit a replacement.') from None


def _approval(directory):
    try:
        return team_case.private_read(directory, 'approval.json')
    except FileNotFoundError:
        return None


def stage(fleet, request, plan):
    if fleet.seat.get('harness') != 'agy':
        raise team_case.TeamInputError('Use the native OMP /fleet entry for OMP requests.')
    with fleet.write():
        saved, serial = fleet._settings()
        if not saved or 'proof' in saved:
            raise team_case.TeamInputError('Save one native worker choice before staging a plan.')
        version = fleet._settings_version(saved, serial)
        choice = {key: saved[key] for key in ('harness', 'model', 'effort')}
        if saved['harness'] == 'agy':
            choice['permissions'] = fleet._permission('agy')
    request = record_uuid(request)
    value = dict(schema=1, request_id=request, leader=_seat(fleet.seat), configured=version,
                 choice=choice, plan=plan)
    directory = _directory(request, create=True)
    try:
        team_case.private_create(directory, 'plan.json', value)
    except FileExistsError:
        if team_case.private_read(directory, 'plan.json') != value:
            raise team_case.TeamInputError('The original request has a different plan or leader. Review it; do not replace it.') from None
    return dict(status='awaiting_owner', request_id=request, digest=digest(value))


def _owner_client():
    # This local-machine API is for a trusted owner terminal or authenticated
    # dashboard backend, not a tool exposed to an agent. A Herdr process pin
    # proves a caller's identity, not the human approval of an action.
    require = team_case.TeamInputError
    if team_policy.is_worker() or any(os.environ.get(key) for key in ('MAVEN_TEAM_DIRECTORY', 'MAVEN_MCP_TEAM_DIRECTORY',
                                                                       'MAVEN_FLEET_INSTANCE', 'MAVEN_FLEET_PID')):
        raise require('Approve from the private owner UI or a separate owner shell, not an agent session.')
    pid = os.getppid()
    for _ in range(64):
        if pid <= 1:
            return
        if Path(fleet_agy_runtime.executable(pid)).name in ('omp', 'agy'):
            raise require('Approve from the private owner UI or a separate owner shell, not an agent session.')
        pid = fleet_agy_runtime.parent(pid)
    raise require('Unable to verify the local owner client.')


def _current(value):
    seat = value['leader']
    with team_launch._core(seat['machine_id']) as call:
        fresh = fleet_presence.endpoint(call, seat['machine_id'], seat['terminal'])
    if not fresh or _seat(fresh) != seat:
        raise team_case.TeamInputError('The original native leader changed. Review a new plan from the current seat.')


def _run(args):
    _owner_client()
    directory, value = _read(args.request)
    pin = digest(value)
    approved = _approval(directory)
    if args.command == 'plan-review':
        # Do not require the leader to be online to review the retained plan.
        return {'status': 'approved' if approved == {'digest': pin} else 'awaiting_owner', 'digest': pin,
                **{k: value[k] for k in ('request_id', 'configured', 'choice', 'plan')},
                'leader': {k: value['leader'][k] for k in ('project_id', 'machine_id', 'session_id', 'generation',
                                                          'cwd', 'terminal', 'created_ms', 'harness')}}
    if not re.fullmatch('[0-9a-f]{64}', args.digest) or pin != args.digest:
        raise team_case.TeamInputError('Approval digest does not match the exact staged plan.')
    _current(value)
    expected = {'digest': pin}
    try:
        team_case.private_create(directory, 'approval.json', expected)
    except FileExistsError:
        if _approval(directory) != expected:
            raise team_case.TeamInputError('Different approval already recorded. Inspect the original request.') from None
    return dict(status='approved', request_id=value['request_id'], digest=pin)


def approved_plan(fleet, request):
    directory, value = _read(request)
    if _approval(directory) != {'digest': digest(value)}:
        raise team_case.TeamInputError('The exact native plan is waiting for an explicit owner approval.')
    if _seat(fleet.seat) != value['leader']:
        raise team_case.TeamInputError('The original native leader changed. Review a new plan from the current seat.')
    return value['plan'], value['configured']


def register(commands):
    for op, help_text in (('plan-review', 'Read an exact private native leader plan for owner review.'),
                          ('plan-approve', 'Record explicit owner approval of an exact plan, without launching.')):
        cmd = commands.add_parser(op, help=help_text)
        cmd.add_argument('--request', required=True)
        if op == 'plan-approve':
            cmd.add_argument('--digest', required=True)
        cmd.set_defaults(run=_run)
