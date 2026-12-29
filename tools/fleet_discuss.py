"""The OMP extension's calls for one Discuss with… request, proved by its live session."""
import json
import sys

from . import fleet_identity
from .team_case import TeamInputError


def _run(args):
    from .maven import fleet, service

    proof = fleet_identity.calling('session', 'leader')
    if not proof:
        raise TeamInputError('Discussions are delivered by the MAVEN extension inside the selected session.')
    body = {'id': json.load(sys.stdin)['id'], 'harness': 'omp', 'session_id': proof['session_id']}
    try:
        return {'status': 'ok', **service.request(fleet.profile(), 'discussion.' + args.action, body)}
    except ValueError as exc:
        raise TeamInputError(str(exc)) from None


def register(commands):
    cmd = commands.add_parser('discuss', help='Internal: load or put back one Discuss with… request')
    cmd.add_argument('action', choices=('read', 'release'))
    cmd.set_defaults(run=_run)
