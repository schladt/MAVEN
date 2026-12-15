"""One exact deletion through the supervising leader's inherited OMP SDK channel."""
import hashlib
import os
import secrets
import socket

from . import team_case, team_exit, team_launch
from .address_local import worker_hold
from .reconcile_records import canonical


UNAVAILABLE = ('Keep the reviewed session for the original leader’s next automatic cleanup check. If still pending, '
               'refresh /fleet there with the reviewed extension and an OMP SDK supporting conditional session deletion. '
               'Do not resume or erase files by hand.')
_INTERRUPTED = ('Native deletion was not confirmed. Inspect this exact session and its artifacts; rerun close for '
                'readback. Do not resume, replay work or remove partial evidence.')
_ERRORS = {
    'unsupported': UNAVAILABLE,
    'unavailable': 'Verify the original leader, its active profile and pending approvals before retrying cleanup.',
    'leased': 'Check the OMP daemon and every root and child lease; wait for each owner to hand back and exit.',
    'changed': 'The SDK could not confirm the reviewed private tree. Preserve it and inspect the exact receipt and files.',
}


def _exchange(channel, nonce, action, **fields):
    channel.sendall((canonical(dict(nonce=nonce, action=action, **fields)) + '\n').encode('ascii'))
    with channel.makefile('rb') as stream:
        reply = stream.readline(128)
    prefix = (nonce + ' ').encode('ascii')
    if not reply.startswith(prefix) or not reply.endswith(b'\n'):
        raise OSError('Unverified OMP response')
    return reply[len(prefix):-1].decode('ascii')


def remove(directory, receipt, verify_leases):
    """Caller holds both case locks. A reply is diagnostic, never proof of removal."""
    m = receipt['manifest']
    if (os.environ.get('MAVEN_FLEET_CLEANUP_FD') != '3' or os.environ.get('MAVEN_FLEET_PID') != str(os.getppid())
            or not m.get('fleet_launch') or not m.get('start_acknowledged') or not m.get('native_identity')
            or not receipt.get('approval_sha256')):
        return UNAVAILABLE
    with team_launch._core(m['machine']) as call:
        seat = team_exit._leader(call, directory, m, automatic=True)
    team_exit.require(m['omp_environment'] == team_launch._environment(m),
                      'Restore the original OMP profile and storage environment before cleanup.')
    nonce = secrets.token_hex(16)
    # Authorize the receipt already verified under lock, not a later path occupant.
    pin = hashlib.sha256(team_case._json(receipt)).hexdigest()
    try:
        # No command listener or path supplied by a transcript. Only the reviewed
        # extension's own recover/supervise child inherits this duplex descriptor.
        with socket.fromfd(3, socket.AF_UNIX, socket.SOCK_STREAM) as channel:
            channel.settimeout(12)
            answer = _exchange(channel, nonce, 'reserve', assignment=directory.parent.name, session=directory.name, pin=pin)
            if answer != 'reserved':
                return _ERRORS.get(answer, _INTERRUPTED)
            committing = False
            try:
                # The SDK can make process-local claims without a running daemon.
                # An independent CLI must see ALL reservations before we commit.
                verify_leases(m, list(receipt['sessions']), reserved=True)
                team_exit.require(team_launch.observe_terminal(m) == 'finished',
                                  'Keep the original finished terminal for exact native cleanup.')
                # Unlike auto-exit, explicit review can hold an incomplete worker.
                with team_case._bound_case(directory, exiting=True) as (current, task), team_exit._reservation(m, seat, False):
                    data = task['data']
                    team_exit.require(current == m and not data.get('pending_work') and not data.get('pending_approvals')
                                      and not team_exit.active_holds(directory)
                                      and worker_hold(m['home'], m['machine'], m['project_id'], m['assignment_id'],
                                                      m['session_id'], m['number']) in ('active', 'incomplete'),
                                      'Inspect the original worker hold, pending work, approvals and task before cleanup.')
                    committing = True
                    answer = _exchange(channel, nonce, 'commit')
                    return _ERRORS.get(answer, _INTERRUPTED)
            finally:
                if not committing:
                    _exchange(channel, nonce, 'cancel')
    except OSError:
        # The peer may have committed and lost its reply. Only absence readback
        # under both locks can advance the receipt, never a blind retry.
        return _INTERRUPTED
