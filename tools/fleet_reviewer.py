"""The Inbox Reviewer extension's calls to the local service, proved by its live OMP session."""
import json
import sys

from . import fleet_identity
from .team_case import TeamInputError


def _run(args):
    from .maven import fleet, service
    from .maven.hooks import adapters

    proof = fleet_identity.calling('reviewer')
    if not proof:
        raise TeamInputError('Use the Inbox tools inside the Inbox Reviewer session.')
    payload = json.load(sys.stdin)
    if args.action == 'act':
        # Only the extension, while running a tool the owner asked for, can name this request.
        if args.request not in proof['requests']:
            raise TeamInputError('Ask for this change in the Inbox Reviewer. Nothing was changed.')
        payload['request_id'] = args.request
    else:
        payload['seen'] = adapters.delivered_blocks(proof['session_file'], 'reviewer')
    try:
        return service.request(fleet.profile(), 'reviewer.' + args.action, {**payload, 'session': proof['session_id']})
    except ValueError as exc:
        raise TeamInputError(str(exc)) from None


def register(commands):
    cmd = commands.add_parser('reviewer', help='Internal: the native Inbox Reviewer tools')
    cmd.add_argument('action', choices=('read', 'confirm', 'act'))
    cmd.add_argument('--request')
    cmd.set_defaults(run=_run)
