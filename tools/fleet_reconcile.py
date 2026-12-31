"""One reconciliation step from the chosen session, proved by its own live process or native hook."""
import json
import os
import sys

from . import fleet_identity
from .team_case import TeamInputError

_LOST = ('No reply from the MAVEN service, so the result is unknown. Repeat the same call with the same values: '
         'nothing is started or saved twice.')


def _caller():
    """OMP answers for the process that started this one. In AGY, this shell must run under the hook-proved conversation."""
    if os.environ.get('MAVEN_FLEET_PID'):
        proof = fleet_identity.calling('session', 'leader')
        if proof:
            return 'omp', proof['session_id']
    elif terminal := os.environ.get('HC_TERMINAL_ID'):
        from . import fleet_agy_leader, team_launch
        try:
            with team_launch._core() as call:
                return 'agy', fleet_agy_leader.proof(call, terminal, caller=True)['session_id']
        except (OSError, ValueError, KeyError):
            pass
    raise TeamInputError('This caller could not be verified as the main OMP or Antigravity conversation in its Herdr terminal. '
                         'Nothing was changed. Run this from the session the owner chose.')


def _run(args):
    from .maven import fleet, service

    harness, session = _caller()
    try:
        body = {} if sys.stdin.isatty() else json.loads(sys.stdin.read() or '{}')
    except ValueError:
        body = None
    if not isinstance(body, dict):
        raise TeamInputError('Give one JSON object on standard input. Nothing was changed.')
    known = {'harness': harness, 'session_id': session}
    if args.action == 'begin':
        # In AGY only its hook sees what the person typed. An agent's shell cannot start a run.
        if harness != 'omp':
            raise TeamInputError('Only the owner can start a reconciliation, by typing /maven-reconcile or from System & Health.')
        op, body = 'reconcile.begin', {'request': body['request'], 'command': body['command'], **known}
    else:
        op, body = 'reconcile.step', {**body, 'action': args.action, **known}
    try:
        result = service.request(fleet.profile(), op, body)
    except OSError:
        raise TeamInputError(_LOST) from None
    except ValueError as exc:
        raise TeamInputError(str(exc)) from None
    if result.get('error'):
        return {'status': 'blocked', 'next_action': result['error'], 'choices': result.get('choices', [])}
    result = {'status': 'ok', **result}
    if harness == 'agy' and result.get('text'):
        print(result.pop('text'))  # Readable as is, not as one escaped JSON string.
    return result


def register(commands):
    cmd = commands.add_parser('reconcile', help='One step of the reconciliation the owner started in this session')
    cmd.add_argument('action', choices=('begin', 'status', 'next', 'evidence', 'save_task', 'propose', 'finish', 'cancel'))
    cmd.set_defaults(run=_run)
