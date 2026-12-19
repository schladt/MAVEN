"""Run, observe and close a MAVEN worker assignment locally."""
import argparse
import json
import sqlite3
import subprocess
import sys

from .memory.boundary import BoundaryError
from .coordination import fleet_timing


class Parser(argparse.ArgumentParser):
    def error(self, message):
        super().error('invalid command or arguments; use --help')


def main(argv=None):
    from . import fleet_identity, team_launch, team_work, team_close, team_revival, team_exit
    parser = Parser(prog='maven-fleet', description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    for module in (fleet_identity, team_launch, team_work, team_close, team_revival, team_exit):
        module.register(commands)
    # Worker bootstrap must not depend on loading the leader's discovery or queue stack.
    words = sys.argv[1:] if argv is None else argv
    if not words or words[0] not in commands.choices:
        from . import fleet_catalog, fleet_dispatch, fleet_intent, fleet_leader, fleet_routes, fleet_watch
        fleet_dispatch.register(commands)
        fleet_routes.register(commands)
        fleet_intent.register(commands)
        fleet_leader.register(commands)
        fleet_catalog.register(commands)
        fleet_watch.register(commands)
    args = parser.parse_args(argv)
    with fleet_timing() as timing:
        result = _run(args)
    # Keep timings out of the native startup receipt.
    if args.command in ('dispatch', 'select', 'cancel', 'revise', 'recover', 'supervise', 'spawn', 'resume', 'status', 'list', 'find', 'send', 'followup'):
        result = {**result, 'timing': timing}
    print(json.dumps(result, ensure_ascii=True))
    return 2 if result.get('status') in ('blocked', 'hold', 'unknown', 'incomplete', 'conflict', 'unavailable',
                                        'awaiting_leader', 'error',
                                        'ambiguous', 'unreachable', 'refused', 'offline') else 0


def _run(args):
    try:
        return args.run(args)
    except (OSError, KeyError, TypeError, UnicodeError, sqlite3.Error, subprocess.SubprocessError):
        result = {'status': 'blocked', 'error': 'assignment_unavailable',
                  'next_action': 'Inspect the original assignment, private paths and exact Herdr terminal. '
                                 'Do not repeat a launch or cleanup to find out what happened.'}
    except (ValueError, BoundaryError) as exc:
        # CLI validators can receive private JSON or subprocess output. Never echo
        # decoder, filesystem, or subprocess arguments into a team status report.
        from .team_case import TeamInputError
        detail = str(exc) if isinstance(exc, (TeamInputError, BoundaryError)) else None
        result = {'status': 'blocked', 'error': 'invalid_assignment', 'next_action': detail or
                  f'Check maven-fleet {args.command} --help, the selected project/task, and its original private session files.'}
    return result


if __name__ == '__main__':
    sys.exit(main())
