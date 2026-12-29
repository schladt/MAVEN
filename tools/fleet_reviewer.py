"""The Inbox Reviewer extension's calls to the local service, proved by its live OMP session."""
import hashlib
import json
import os
import sys

from . import fleet_identity, team_launch
from .team_case import TeamInputError

_TAIL = 8 * 1024 * 1024


def _seen(path):
    """Hash each complete review batch the native transcript holds, without returning any text."""
    from .maven.hooks import adapters

    found = {}
    # The verified process named this file. A long-lived session outgrows the capture limit, so read its end.
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), 'rb') as stream:
        size = os.fstat(stream.fileno()).st_size
        if size > _TAIL:
            stream.seek(size - _TAIL)
            stream.readline()  # Skip the entry this offset lands in.
        for line in stream:
            if b'MAVEN_DISCUSSION_BEGIN' not in line or not line.endswith(b'\n'):
                continue
            message = json.loads(line).get('message') or {}
            if message.get('role') != 'toolResult':
                continue
            text, _ = adapters._extract_text_blocks(message.get('content'))
            if text.startswith(adapters.DISCUSSION_BEGIN_MARKER) and (match := adapters._DELIVERY_MARKER_RE.search(text)):
                found[match[1]] = hashlib.sha256(text.encode()).hexdigest()
    return found


def _run(args):
    from .maven import fleet, service

    pid = os.environ.get('MAVEN_FLEET_PID', '')
    proof = fleet_identity.observe(int(pid)) if pid.isdigit() else None
    if (not proof or proof['role'] != 'reviewer' or proof['instance'] != os.environ.get('MAVEN_FLEET_INSTANCE')
            or not team_launch._caller_pid(proof['pid'])):
        raise TeamInputError('Use the Inbox tools inside the Inbox Reviewer session.')
    payload = json.load(sys.stdin)
    if args.action == 'act':
        # Only the extension, while running a tool the owner asked for, can name this request.
        if args.request not in proof['requests']:
            raise TeamInputError('Ask for this change in the Inbox Reviewer. Nothing was changed.')
        payload['request_id'] = args.request
    else:
        payload['seen'] = _seen(proof['session_file'])
    try:
        return service.request(fleet.profile(), 'reviewer.' + args.action, {**payload, 'session': proof['session_id']})
    except ValueError as exc:
        raise TeamInputError(str(exc)) from None


def register(commands):
    cmd = commands.add_parser('reviewer', help='Internal: the native Inbox Reviewer tools')
    cmd.add_argument('action', choices=('read', 'confirm', 'act'))
    cmd.add_argument('--request')
    cmd.set_defaults(run=_run)
