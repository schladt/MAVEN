"""Trusted MAVEN workers operate normally; only the leader reconciles project databases."""
import json
import os
import sys


class WorkerRestricted(ValueError):
    code = 'worker_reconcile_restricted'
    next_action = 'Keep local changes and ask the project leader to reconcile. Do not switch roles to retry.'

    def response(self):
        return {'status': 'blocked', 'error': self.code, 'detail': str(self), 'next_action': self.next_action}


def is_worker():
    # Unmanaged sessions retain normal access. An unknown role is not a leader.
    return os.environ.get('MAVEN_ROLE') not in (None, '', 'leader')


def require_reconcile_leader():
    if is_worker():
        raise WorkerRestricted('Only the project leader can reconcile MAVEN databases.')


def guard_cli(operation):
    """Shared CLI hook, also called by installed private skills such as maven-ir."""
    if operation in ('memory.reconcile', 'reconcile', 'maven_reconcile'):
        try:
            require_reconcile_leader()
        except WorkerRestricted as exc:
            print(json.dumps(exc.response()), file=sys.stderr)
            return False
    return True
