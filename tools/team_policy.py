"""Team-role convention for trusted agents; names and request parameters never grant authority."""
import json
import os
import sys
from uuid import UUID


class WorkerRestricted(ValueError):
    code = 'worker_read_only'
    next_action = ('Send a typed proposal or the requested operation to the project leader. '
                   'The leader reviews it and uses the normal MAVEN path; do not retry as a worker.')

    def __init__(self, operation):
        super().__init__(f'{operation} requires the project leader')

    def response(self):
        return {'status': 'blocked', 'error': self.code, 'detail': str(self), 'next_action': self.next_action}


def is_worker():
    """Unmanaged installs remain compatible. Unknown explicit roles cannot enable writes."""
    return os.environ.get('MAVEN_ROLE') not in (None, '', 'leader')


def leader_only(operation):
    """Call at the entry to a leader-owned command, before even planning its effects."""
    if is_worker():
        raise WorkerRestricted(operation)


def guard_cli(operation):
    try:
        leader_only(operation)
    except WorkerRestricted as exc:
        print(json.dumps(exc.response()), file=sys.stderr)
        return False
    return True


def _delegated_invocation(args):
    # The leader selects ONE invocation, not every command of an adapter. Its
    # normal grant, policy revision, consumption and owner checks still run.
    params = args.get('parameters')
    invocation = params.get('invocation') if isinstance(params, dict) else None
    claimed = invocation.get('invocation_id') if isinstance(invocation, dict) else None
    if (os.environ.get('MAVEN_ROLE') != 'worker' or not isinstance(claimed, str)
            or claimed != os.environ.get('MAVEN_DELEGATED_INVOCATION')):
        return False
    try:
        return str(UUID(claimed)) == claimed
    except ValueError:
        return False


def enforce_tool(name, args):
    if not is_worker() or name in ('maven_context', 'maven_orient', 'maven_local_read'):
        return
    action = args.get('action')
    if name == 'maven_workspace':
        if action in ('intake-pending', 'receipt'):
            return
        req = args.get('request')
        if action == 'status' and (req is None or isinstance(req, dict) and (
                req.get('output') is None or req.get('check') is True)):
            return
    elif name == 'maven_git' and (action == 'status' or action == 'recover' and args.get('approval') is None):
        return
    elif name == 'maven_secrets' and action in ('list', 'lookup'):
        return  # ensure_store only reads an existing binding under the worker role.
    elif name == 'maven_secret_adapter' and (action in ('policy', 'grant_document') or
                                              action == 'execute' and _delegated_invocation(args)):
        return
    # Unknown/new tools are deliberately not presumed to be pure reads.
    raise WorkerRestricted(name)
