"""Private, session-bound project memory proposals. No sync, erasure or execution authority.

The leader provisions MAVEN_PROPOSAL_DIR=…/<assignment UUID>/<session UUID> (both
0700, absolute real path outside shared/versioned storage). `prepare` reads one
intentionally sanitized JSON document on stdin. A worker must omit credentials,
private source material and transcripts; grammar/credential checks are not DLP.
Review the private file itself; a proposal is neither approval nor proof of capture.
"""
import argparse
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import sys
from uuid import uuid4

from tools.address_registry import validate_registry_record
from tools.memory.boundary import BoundaryError
from tools.memory.validation import MemoryError as InvalidJSON, decode_json, reject_secrets
from tools.reconcile import ProposalCapture
from tools.reconcile_local import StaleView
from tools.reconcile_records import canonical, digest, record_uuid, validate_project_envelope
from tools.setup_common import SetupPending
from tools.turn_memory import LocalApplication, capture_destination

MAX_BYTES = 64 * 1024
_IDS = ('project_id', 'assignment_id', 'session_id', 'proposal_id', 'record_id')
_FIELDS = {'schema', *_IDS, 'use_nexus', 'expected_token', 'reason', 'kind', 'data'}
_SHA = re.compile('[0-9a-f]{64}')
_LEGACY_RECOVERY = ('This v1 proposal has no target-version evidence and its original token is stale. '
                    'Keep the original file and report. For an explicitly reviewed create only, apply these same '
                    'bytes with --if-absent. For an edit, separately review the current target and use normal '
                    'conditional local capture outside the old report. Decline the old proposal if confirmed '
                    'not applied; keep it held if uncertain.')


class InvalidProposal(ValueError):
    """Only fixed, content-free diagnostics cross the CLI boundary."""


def _document(raw):
    if len(raw) > MAX_BYTES:
        raise InvalidProposal('Proposal exceeds 64 KiB.')
    try:
        doc = decode_json(raw.decode('utf-8'))
        fields = _FIELDS if isinstance(doc, dict) and 'use_home' not in doc else (_FIELDS - {'use_nexus'}) | {'use_home'}
        if (not isinstance(doc, dict) or type(doc.get('schema')) is not int or doc['schema'] not in (1, 2)
                or doc.keys() != (fields if doc['schema'] == 1 else fields | {'expected_target'})
                or type(_nexus(doc)) is not bool):
            raise InvalidProposal('Expected an exact proposal document; see prepare --help.')
        if doc['schema'] == 2:
            target = doc['expected_target']
            if not isinstance(target, str) or target != 'absent' and not _SHA.fullmatch(target):
                raise InvalidProposal('Invalid proposal target pin.')
        for field in _IDS:
            record_uuid(doc[field])
        token = doc['expected_token']
        if not isinstance(token, str):
            raise ValueError
        binding, _, version = token.partition('.')
        if not _SHA.fullmatch(binding):
            raise ValueError
        record_uuid(version)
        reason = doc['reason']
        if not isinstance(reason, str) or not reason.strip() or len(reason) > 512 or '\0' in reason:
            raise ValueError
        reject_secrets(reason)
        # Validate a live authoring envelope. Only normal capture can set the actual write timestamp.
        entry = {'record': {'kind': doc['kind'], 'id': doc['record_id'], 'data': doc['data'],
                            'written_at': '1970-01-01T00:00:00Z'}, 'history': []}
        validate_project_envelope(entry, doc['project_id'], strict_current=True)
        validate_registry_record(entry['record'], doc['project_id'])
        # Reject invalid Unicode even in a reason (new records have no history yet).
        reason.encode('utf-8')
    except InvalidProposal:
        raise
    except (ValueError, InvalidJSON, RecursionError):
        raise InvalidProposal('Invalid proposal identity, destination token, record grammar or credential material.') from None
    return doc


@contextmanager
def _directory():
    path = Path(os.environ.get('MAVEN_PROPOSAL_DIR', ''))
    if not path.is_absolute() or '..' in path.parts or len(path.parts) < 3:
        raise InvalidProposal('Select an absolute private assignment/session directory in MAVEN_PROPOSAL_DIR.')
    for name in path.parts[-2:]:
        record_uuid(name)
    # Anchor every component; do not resolve through symlinks or reopen a checked path by name.
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(path.anchor, flags)
    try:
        for index, name in enumerate(path.parts[1:], 1):
            child = os.open(name, flags, dir_fd=fd)
            os.close(fd)
            fd = child
            if index >= len(path.parts) - 2:
                info = os.fstat(fd)
                if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
                    raise InvalidProposal('The assignment and session directories must be owner-only (0700).')
        yield fd, path.parts[-2:]
    finally:
        os.close(fd)


def _read_file(fd, name):
    # O_NONBLOCK avoids waiting on a planted FIFO before fstat can reject it.
    source = os.open(name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=fd)
    try:
        info = os.fstat(source)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1
                or stat.S_IMODE(info.st_mode) != 0o600 or info.st_size > MAX_BYTES):
            raise InvalidProposal('Expected a bounded, single-link owner-private regular file (0600).')
        with os.fdopen(source, 'rb', closefd=False) as stream:
            raw = stream.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            raise InvalidProposal('Proposal exceeds 64 KiB.')
        return raw
    finally:
        os.close(source)


def _check_session(doc, scope):
    if (doc['assignment_id'], doc['session_id']) != scope:
        raise InvalidProposal('Document does not belong to the selected assignment and session.')


def _nexus(doc):
    return doc.get('use_nexus', doc.get('use_home'))


def _report(doc, pin, status):
    return {**{key: doc[key] for key in _IDS}, 'kind': doc['kind'], 'use_nexus': _nexus(doc),
            'sha256': pin, 'status': status, 'cloud_checked': False}


def _destination(doc):
    return {k: doc[k] for k in ('project_id', 'kind', 'data', 'record_id', 'reason')} | {'use_nexus': _nexus(doc)}


def _observe(doc, cwd):
    app = LocalApplication()
    try:
        with capture_destination(app, cwd, **_destination(doc)) as (store, binding, _):
            scope, token = doc['expected_token'].split('.')
            if scope != binding:
                raise InvalidProposal('The supplied context token is not bound to this destination.')
            target = store.proposal_target(doc['record_id'], token)
            if target == 'erased':
                raise InvalidProposal('The target is erased; do not recreate it.')
            return target
    except StaleView:
        raise InvalidProposal('Context changed before the target could be pinned. Read the exact target again, '
                              'reconsider the draft and supply the matching fresh destination token.') from None
    finally:
        app.close()


def prepare(raw, cwd):
    doc = _document(raw)
    if doc['schema'] != 1:
        raise InvalidProposal('Supply a v1 draft; prepare derives the target pin from the selected destination.')
    name = doc['proposal_id'] + '.json'
    with _directory() as (fd, scope):
        _check_session(doc, scope)
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            previous = _read_file(fd, name)
        except FileNotFoundError:
            if 'use_home' in doc:
                raise InvalidProposal('New drafts use use_nexus; retained proposals keep their original bytes.')
            doc = {**doc, 'schema': 2, 'expected_target': _observe(doc, cwd)}
            payload = (canonical(doc) + '\n').encode('utf-8')
            if len(payload) > MAX_BYTES:
                raise InvalidProposal('Encoded proposal exceeds 64 KiB.')
            # Publish only a complete file; concurrent preparers use this directory lock.
            temp = '.proposal-' + str(uuid4())
            source = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=fd)
            try:
                with os.fdopen(source, 'wb') as stream:
                    os.fchmod(source, 0o600)
                    stream.write(payload)
                    stream.flush()
                    os.fsync(source)
                os.rename(temp, name, src_dir_fd=fd, dst_dir_fd=fd)
                os.fsync(fd)
            finally:
                try:
                    os.unlink(temp, dir_fd=fd)
                except FileNotFoundError:
                    pass
        else:
            # Retries (including v1) return the original bytes, never repin to a later target.
            saved = _document(previous)
            if saved['schema'] == 2:
                doc = {**doc, 'schema': 2, 'expected_target': saved['expected_target']}
            payload = (canonical(doc) + '\n').encode('utf-8')
            if previous != payload:
                raise InvalidProposal('This proposal ID already names different content; do not replace it.')
    return _report(doc, hashlib.sha256(payload).hexdigest(), 'prepared')


def _load(proposal_id, expected_pin=None):
    name = record_uuid(proposal_id) + '.json'
    with _directory() as (fd, scope):
        raw = _read_file(fd, name)
        pin = hashlib.sha256(raw).hexdigest()
        if expected_pin is not None and expected_pin != pin:
            return None, pin  # Do not interpret unreviewed replacement bytes.
        doc = _document(raw)
        _check_session(doc, scope)
        if doc['proposal_id'] != proposal_id:
            raise InvalidProposal('Selected ID does not match the private document.')
    return doc, pin


def validate(proposal_id):
    doc, pin = _load(proposal_id)
    return _report(doc, pin, 'validated')


def settle(proposal_id, sha256, cwd, *, inspect_only=False, if_absent=False):
    """Apply one exact reviewed file, or inspect its receipt without replaying it."""
    record_uuid(proposal_id)
    if not isinstance(sha256, str) or not _SHA.fullmatch(sha256):
        raise InvalidProposal('Supply the lowercase SHA-256 digest of the reviewed file bytes.')
    try:
        doc, pin = _load(proposal_id, sha256)
    except OSError:
        return {'proposal_id': proposal_id, 'status': 'unknown', 'cloud_checked': False,
                'next_action': 'Recover the original private file and inspect its exact receipt with status.'}
    if doc is None:
        return {'proposal_id': proposal_id, 'status': 'conflict', 'cloud_checked': False,
                'next_action': 'The private file changed. Review its actual contents and digest.'}
    if if_absent and (inspect_only or doc['schema'] != 1):
        raise InvalidProposal('--if-absent is only for an explicitly reviewed v1 create on apply.')
    delivery = 'worker-proposal:' + proposal_id  # Disjoint from canonical UUID communication handoffs.
    target = doc['record_id']
    target_pin = 'absent' if if_absent else doc.get('expected_target')
    stale_legacy = False
    app = LocalApplication()
    try:
        with capture_destination(app, cwd, **_destination(doc)) as (store, binding, write):
            expected = doc['expected_token']
            if not expected.startswith(binding + '.'):
                status = 'conflict'
            else:
                token, receipt, entry = store.receipt_view(delivery, target, include_unreceipted=not inspect_only)
                current = binding + '.' + token
                stale_legacy = receipt is None and target_pin is None and expected != current
                just_wrote = False
                if receipt is None and not inspect_only:
                    matches = (expected == current if target_pin is None else
                               target_pin == (digest(entry) if entry else 'absent'))
                    if matches:
                        write(current, proposal=ProposalCapture(delivery, pin, entry, target_pin))
                        just_wrote = True
                        _, receipt, entry = store.receipt_view(delivery, target)
                if receipt is None:
                    status = 'unknown' if inspect_only or just_wrote else 'conflict'
                elif (entry is not None and receipt == pin + ':' + digest(entry)
                      and entry['record'].get('kind') == doc['kind'] and entry['record']['id'] == target
                      and canonical(entry['record']['data']) == canonical(doc['data'])):
                    status = 'applied' if just_wrote else 'already_applied'
                else:
                    status = 'conflict'  # Even a later edit to the same wording is not the receipted version.
    except (OSError, sqlite3.Error, BoundaryError, SetupPending):
        status = 'unknown'  # A commit may have succeeded. Never retry a write to discover its outcome.
    except ValueError:
        status = 'conflict'  # Includes stale views, rebindings, cross-scope edits and invalid transitions.
    finally:
        app.close()
    result = _report(doc, pin, status)
    if status == 'conflict':
        result['next_action'] = 'Review the current binding and exact record; do not replay or replace a later edit.'
    if status == 'unknown':
        result['next_action'] = 'Inspect this exact proposal with status and check the local record before deciding.'
    if stale_legacy:
        result['next_action'] = _LEGACY_RECOVERY
    return result


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        # Never reflect arbitrary arguments (including accidentally pasted private JSON).
        super().error('invalid command or arguments; use --help')


def main(argv=None):
    parser = _Parser(prog='maven-proposal', description=__doc__)
    commands = parser.add_subparsers(dest='op', required=True)
    prep = commands.add_parser('prepare', help='pin the observed target and privately persist one sanitized draft',
                               description='Required stdin JSON keys: schema (1), project_id, assignment_id, session_id, '
                                           'proposal_id, record_id (canonical UUIDs), use_nexus (boolean), expected_token '
                                           '(observed destination context token), reason, kind and data. Limit: 64 KiB.')
    prep.add_argument('--cwd', default=None, help='absolute workspace for the retained token (default: current directory)')
    for op, help_text in [('validate', 'validate a private document and return its pin; never returns a body'),
                          ('apply', 'capture exactly the selected private document locally'),
                          ('status', 'inspect the exact receipt and record without replay')]:
        command = commands.add_parser(op, help=help_text)
        command.add_argument('--id', required=True, help='exact proposal UUID, never a path')
        if op == 'apply':
            command.add_argument('--if-absent', action='store_true',
                                 help='v1 only: explicitly reviewed create, never overwrite an existing or erased ID')
        if op != 'validate':
            command.add_argument('--sha256', required=True, help='digest of the reviewed file bytes')
            command.add_argument('--cwd', required=True, help='absolute selected workspace directory')
    args = parser.parse_args(argv)
    try:
        if args.op == 'prepare':
            result = prepare(sys.stdin.buffer.read(MAX_BYTES + 1), args.cwd or Path.cwd())
        elif args.op == 'validate':
            result = validate(args.id)
        else:
            result = settle(args.id, args.sha256, args.cwd, inspect_only=args.op == 'status',
                            if_absent=args.op == 'apply' and args.if_absent)
    except (ValueError, OSError, sqlite3.Error, BoundaryError, SetupPending) as exc:
        reason = str(exc) if isinstance(exc, InvalidProposal) else 'Private proposal or identifier unavailable or unsafe.'
        print(json.dumps({'status': 'blocked', 'reason': reason,
                          'next_action': 'Check the private assignment directory, IDs, and sanitized proposal grammar.'}),
              file=sys.stderr)
        return 2
    print(json.dumps(result, separators=(',', ':')))
    return 0 if result['status'] not in ('unknown', 'conflict') else 2


if __name__ == '__main__':
    raise SystemExit(main())
