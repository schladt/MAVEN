"""Run and reconcile a MAVEN worker assignment locally; never cloud-reconcile as part of close-out."""
import argparse
import json
import sqlite3
import subprocess
import sys

from .memory.boundary import BoundaryError
from .team_policy import WorkerRestricted


class Parser(argparse.ArgumentParser):
    def error(self, message):
        super().error('invalid command or arguments; use --help')


def main(argv=None):
    from . import team_launch, team_work, team_close, team_revival, team_exit
    parser = Parser(prog='maven-team', description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    for module in (team_launch, team_work, team_close, team_revival, team_exit):
        module.register(commands)
    args = parser.parse_args(argv)
    try:
        result = args.run(args)
    except WorkerRestricted as exc:
        result = exc.response()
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
                  f'Check maven-team {args.command} --help, the selected project/task, and its original private session files.'}
    print(json.dumps(result, ensure_ascii=True))
    return 2 if result.get('status') in ('blocked', 'hold', 'unknown', 'incomplete', 'conflict', 'unavailable',
                                        'cleanup_pending', 'review_required', 'awaiting_leader', 'error') else 0


if __name__ == '__main__':
    sys.exit(main())
