"""Leader close-out of one local Fleet assignment. Never replay an operation."""
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import sqlite3
import stat
import subprocess
import sys
from types import SimpleNamespace

from tools import fleet_cleanup, team_case, team_close_shadow, team_launch, team_proposals, team_readback, team_work
from tools.address_local import worker_hold, worker_state
from tools.memory.validation import MemoryError as UnsafeData, reject_secrets
from tools.memory.boundary import BoundaryError
from tools.reconcile import local_write
from tools.reconcile_records import digest, record_uuid, validate_current_data
from tools.setup_common import SetupPending
from tools.team_policy import is_worker
from tools.turn_memory import LocalApplication
from tools.uninstall.common import checked_path, file_digest, read_private, save_private


_FAILURES = (OSError, ValueError, KeyError, TypeError, IndexError, AttributeError, UnsafeData, BoundaryError,
             SetupPending, sqlite3.Error, subprocess.SubprocessError)
_HAND_BACK = (' Keep this case and number held for protected leader review; reconcile effects separately '
              'and stage any remaining work on a distinct task. Do not remove evidence to qualify.')
_CLOSE_REASON = 'Verified local team close-out'


class Incomplete(ValueError):
    """Content-free, actionable diagnosis; never echo an untrusted transcript."""


class ReviewNeeded(Incomplete):
    def __init__(self, pin, action, assessment):
        super().__init__(action)
        self.pin = pin
        self.assessment = assessment


def require(condition, recovery):
    if not condition:
        raise Incomplete(recovery)


def _sha(value):
    return isinstance(value, str) and re.fullmatch('[0-9a-f]{64}', value) is not None


def _pin(path):
    checked_path(path)
    require(stat.S_ISREG(path.lstat().st_mode), 'Inspect the expected regular file; links and special files are not evidence.')
    return file_digest(path)


def _private_pin(path):
    team_case._regular(path.lstat())
    return _pin(path)


def _agy(m):
    if 'route' not in m:
        return False
    require(m['route']['harness'] in ('agy', 'omp'), 'Inspect the original native worker route before close-out.')
    return team_launch.is_agy(m)


def _object(pairs):
    value = dict(pairs)
    require(len(value) == len(pairs), 'Recover the original evidence; duplicate JSON keys are ambiguous.')
    return value


def _lease(m, ids, *, reserved=False):
    if _agy(m):
        from . import fleet_agy_history
        return fleet_agy_history.lease(m, ids)
    # A transcript/manifest is not authority to execute a binary or inject a loader environment.
    if 'route' in m:
        from .fleet_catalog import verify_worker
        verify_worker(Path(m['home']), m)
    executable = shutil.which('omp', path=team_launch.worker_path())
    require(executable and Path(executable).is_absolute() and executable == m.get('worker_omp'),
            'Restore the verified omp executable on the leader PATH before inspecting leases.')
    allowed = {'HOME', 'PI_CONFIG_DIR', 'PI_CODING_AGENT_DIR', 'OMP_PROFILE', 'PI_PROFILE',
               'XDG_CONFIG_HOME', 'XDG_CACHE_HOME', 'XDG_STATE_HOME', 'XDG_DATA_HOME', 'XDG_RUNTIME_DIR'}
    require(m['omp_environment'].keys() <= allowed, 'Inspect the unexpected worker environment; do not execute its contents.')
    proc = subprocess.run([executable, 'session', 'lease', '--json', '--', *ids], env=team_launch.lease_environment(m),
                          cwd=m['cwd'], stdin=subprocess.DEVNULL, capture_output=True, timeout=15, check=False)
    require(proc.returncode == 0, 'Inspect the native lease probe on the worker machine; do not kill or resume to test it.')
    report = json.loads(proc.stdout, object_pairs_hook=_object)
    if reserved:
        require(report.keys() == {'held', 'unknown'} and report['unknown'] == [] and isinstance(report['held'], list)
                and sorted(report['held']) == sorted(ids),
                'Verify the OMP daemon and that the leader and worker share the exact lease namespace before cleanup.')
    else:
        require(report == {'held': [], 'unknown': []},
                'Have every owner workflow handed back and the root and child sessions exit; resolve unknown leases first.')


def _identifier(value):
    require(isinstance(value, str) and value and len(value) <= 512 and not any(ord(c) < 32 for c in value),
            'Recover the recorded session entry and operation identifiers.')
    return value


def _blocks(msg):
    content = msg.get('content')
    if isinstance(content, str):
        return [{'type': 'text', 'text': content}]
    require(isinstance(content, list) and all(isinstance(b, dict) for b in content),
            'Inspect the unsupported message content before closing.')
    return content


def _visible(block):
    return (block.get('channel') in (None, 'commentary', 'final') and not block.get('hidden')
            and block.get('visibility') in (None, 'public'))


def _transcript(path, m, root, *, gaps=None):
    """Read JSONL once. Never serialize the raw message, details, metadata or reasoning blocks."""
    require(path.is_absolute() and path == checked_path(path), 'Recover the exact unlinked session JSONL.')
    hashed = hashlib.sha256()
    header = None
    entries = {}
    calls = {}
    children = set()
    pending = set()
    if gaps is None:
        gaps = set()
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as stream:
        info = os.fstat(stream.fileno())
        require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and info.st_nlink == 1 and not info.st_mode & 0o077,
                'Recover the owner-private, single-link native transcript.')
        for line_no, raw in enumerate(iter(lambda: stream.readline(16 * 1024 * 1024 + 1), b''), 1):
            require(len(raw) <= 16 * 1024 * 1024, 'Inspect oversized native evidence locally before closing.')
            require(raw.endswith(b'\n'), 'Recover the partial final native transcript line.')
            hashed.update(raw)
            row = json.loads(raw, object_pairs_hook=_object)
            require(isinstance(row, dict), 'Inspect the malformed transcript line.')
            # OMP keeps its file-change journal beside task sidecars. Pin the
            # original bytes for review/cleanup; it is not a child conversation.
            # A child actually named "changes" still has a native header.
            if not root and line_no == 1 and path.name == 'changes.jsonl' and row.get('type') == 'change':
                for chunk in iter(lambda: stream.read(1024 * 1024), b''):
                    hashed.update(chunk)
                return None, {}, set(), hashed.hexdigest()
            if line_no == 1 and row.get('type') == 'title' and row.get('v') == 1:
                continue  # Native 256-byte physical title slot before the logical header.
            if header is None:
                require(row.get('type') == 'session' and row.get('version') == 3,
                        ('Inspect the exact root transcript' if root else 'Inspect the JSONL sidecar in the native artifact directory')
                        + ': expected an optional v1 title slot followed by the v3 session header. Preserve the original files.')
                sid = record_uuid(row.get('id'))
                if root:
                    require(sid == m['session_id'] and team_launch.same_cwd(row.get('cwd'), m['cwd']) and not row.get('parentSession'),
                            'The root transcript does not match the launch UUID and cwd.')
                else:
                    require(row.get('forkTrigger') == 'task' and isinstance(row.get('parentSession'), str),
                            'A child transcript has no exact task-parent link; inspect it without deleting it.')
                header = {'id': sid, 'parent': row.get('parentSession')}
                continue
            require(row.get('type') != 'session', 'Recover the transcript with one exact session header.')
            if row.get('type') != 'message':
                # Never reveal system prompts, summaries, injected extension context or private payloads.
                require(not (row.get('type') == 'custom_message' and row.get('attribution') == 'user'),
                        'Inspect the custom owner interaction; this transcript format is not supported for close-out.')
                # Native model selection can record an account digest beside
                # model_change. It is metadata, never a message or authority.
                account_pin = (row.get('type') == 'credential_pin' and _sha(row.get('hash'))
                               and isinstance(row.get('provider'), str) and row['provider']
                               and row.keys() <= {'type', 'provider', 'hash', 'id', 'parentId', 'timestamp', 'runtime'})
                # OMP records session and prompt-cache metadata between public
                # messages. A tool-start marker must refer to a pending call;
                # it is not itself a result or evidence of completion.
                if row.get('type') == 'custom':
                    if row.get('customType') in ('session_activation', 'session_exit', 'date-cwd-reminder', 'committed-head'):
                        continue
                    data = row.get('data')
                    if row.get('customType') == 'tool_execution_start' and isinstance(data, dict):
                        cid = data.get('toolCallId')
                        if isinstance(cid, str) and cid in pending and calls[cid]['name'] == data.get('toolName'):
                            continue
                if not account_pin and row.get('type') not in ('model_change', 'thinking_level_change', 'session_info', 'model_usage'):
                    gaps.add('opaque_history')
                continue
            if not _visible(row):
                gaps.add('opaque_history')
                continue
            msg = row['message']
            require(isinstance(msg, dict), 'Inspect the malformed native message.')
            role = msg['role']
            if role not in ('assistant', 'user', 'toolResult') or not _visible(msg):
                require(role not in ('bashExecution', 'pythonExecution') and msg.get('attribution') != 'user',
                        'Inspect this additional execution or owner interaction before closing.')
                gaps.add('opaque_history')
                continue
            eid = _identifier(row['id'])
            content = _blocks(msg)
            blocks = [b for b in content if _visible(b)]
            if any(b.get('type') != 'thinking' and (not _visible(b) or b.get('type') not in
                   (('text', 'toolCall') if role == 'assistant' else ('text',))) for b in content):
                gaps.add('opaque_history')
            if pending and role != 'toolResult':
                gaps.add('overlapping_calls')
            texts = [b['text'] for b in blocks if b.get('type') == 'text' and isinstance(b.get('text'), str)]
            attachment = any(b.get('type') in ('image','audio','file') or
                             b.get('type') == 'text' and not isinstance(b.get('text'), str) for b in blocks)
            if role == 'toolResult':
                cid = _identifier(msg['toolCallId'])
                call = calls.get(cid)
                require(call is not None and call['name'] == msg.get('toolName') and 'result' not in call,
                        'Reconcile the orphan, duplicate or mismatched native tool result.')
                require(type(msg.get('isError')) is bool, 'Recover the native tool result with its error status.')
                pending.discard(cid)
                call['result'] = {'entry_id': eid, 'text': texts, 'is_error': msg['isError']}
                if shape := team_readback.result_shape(blocks):
                    call['result']['readback_shape'] = shape
                if attachment:
                    call['attachment'] = True
                if call['name'] == 'task':
                    details = msg.get('details') or {}
                    child_ids = {_identifier(child['id']) for child in (details.get('results') or details.get('progress') or [])}
                    if not child_ids:
                        args = call['arguments']
                        child_ids = {_identifier(t.get('name')) for t in args.get('tasks', [args])}
                    require(child_ids, 'Recover the child identities for this task call.')
                    children.update(child_ids)
                continue
            if texts or role == 'user' or attachment:
                key = 'message:' + eid
                require(key not in entries, 'Inspect duplicate transcript entry IDs.')
                # Herdr delivers typed agent messages as native user turns. They are
                # evidence of communication, never a person granting authority.
                if role == 'user' and team_work.agent_notice(texts):
                    role = 'agent'
                entries[key] = {'role': role, 'operation_id': eid, 'text': texts}
                if attachment:
                    entries[key]['attachment'] = True
            if role == 'assistant':
                for block in blocks:
                    if block.get('type') != 'toolCall':
                        continue
                    cid, name = _identifier(block['id']), _identifier(block['name'])
                    require(cid not in calls and isinstance(block.get('arguments'), dict), 'Inspect the ambiguous native tool call.')
                    if pending:
                        gaps.add('overlapping_calls')
                    pending.add(cid)
                    calls[cid] = entries['call:' + cid] = {'role': 'tool', 'operation_id': cid, 'name': name,
                                                            'arguments': block['arguments']}
    require(header is not None, 'Recover the missing session header.')
    require(all('result' in c for c in calls.values() if c['name'] == 'task'),
            'Recover missing task results and child identities before closing a delegated session.')
    return header, entries, children, hashed.hexdigest()


def _gate_path(session):
    # OMP's per-transcript native publish gate, NOT the shared per-UUID ownership lease.
    return session.with_name('.' + session.name + '.lock.os')


def _gate_pin(path, *, remove_pin=None):
    checked_path(path)
    fd = os.open(path, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        require(stat.S_ISREG(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o600 and info.st_uid == os.getuid()
                and info.st_nlink == 1 and info.st_size == 0, 'Inspect the unexpected native publish-gate file; do not remove it.')
        # Linux OMP uses an OFD write lock (conflicts with POSIX lockf); Darwin/BSD use flock.
        acquire = fcntl.lockf if sys.platform == 'linux' else fcntl.flock
        acquire(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        current = path.lstat()
        require(os.path.samestat(info, current) and current.st_ctime_ns == info.st_ctime_ns,
                'Native session publish gate changed during inspection.')
        pin = digest(['omp-publish-gate-v1', info.st_dev, info.st_ino, info.st_ctime_ns])
        if remove_pin is not None:
            require(pin == remove_pin, 'The native publish gate is not the reviewed inode. Preserve it for inspection.')
            path.unlink()
        return pin
    finally:
        os.close(fd)


def _artifact_pin(path):
    """OMP can recognize child journals by header even with a non-jsonl suffix."""
    checked_path(path)
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW), 'rb') as stream:
        info = os.fstat(stream.fileno())
        team_case._regular(info)
        prefix = stream.read(1024 * 1024)  # The native session header reader's bound.
        if prefix.lstrip().startswith(b'{'):
            try:
                first, _ = json.JSONDecoder(object_pairs_hook=_object).raw_decode(prefix.decode('utf-8', 'replace').lstrip())
            except json.JSONDecodeError:
                pass  # Ordinary text and binary artifacts need not be JSON.
            else:
                require(first.get('type') not in ('session', 'title'),
                        'Inspect the nonstandard child transcript and its lease. Preserve the whole native tree.')
        hashed = hashlib.sha256(prefix)
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            hashed.update(chunk)
        after = path.lstat()
        require(os.path.samestat(info, after) and info.st_ctime_ns == after.st_ctime_ns,
                'An artifact changed during inspection. Preserve the whole native tree.')
        return hashed.hexdigest()


def _native(directory, m, *, pre_hello=False, live_preview=False, gaps=None):
    if _agy(m):
        from . import fleet_agy_history
        return fleet_agy_history.native(directory, m, pre_hello=pre_hello, live_preview=live_preview, gaps=gaps)
    sessions = team_case._private_dir(directory / 'sessions')
    root = Path(m.get('session_file') or '')
    require(m.get('session_dir') == str(sessions) and root.parent == sessions and root.name.endswith('_' + m['session_id'] + '.jsonl'),
            'Recover the exact session path from the verified launch and hello.')
    checked_path(root)
    artifacts = root.with_suffix('')
    gate = _gate_path(root)
    allowed = {root, artifacts, gate}
    require(all(item in allowed for item in sessions.iterdir()), 'Inspect additional sessions or artifacts; do not delete this directory.')
    files = [root]
    pins = {}
    if os.path.lexists(gate):
        pins[str(gate.relative_to(directory))] = _gate_pin(gate)
    if artifacts.exists() or artifacts.is_symlink():
        require(not artifacts.is_symlink() and artifacts.is_dir(), 'Inspect the exact omp artifacts directory.')
        for parent, dirs, names in os.walk(artifacts, onerror=_raise):
            folder = team_case._private_dir(Path(parent))
            info = folder.lstat()
            # Empty directories are part of the SDK's recursive deletion too.
            pins[str(folder.relative_to(directory)) + '/'] = digest(['omp-artifacts-v1', str(info.st_dev), str(info.st_ino)])
            for name in dirs:
                require(not (folder / name).is_symlink(), 'Preserve linked artifacts; inspect them before cleanup.')
            for name in sorted(names):
                path = folder / name
                if path.suffix == '.jsonl':
                    files.append(path)
                else:
                    require(not name.endswith('.jsonl.gz'), 'Preserve compressed native history until all child leases can be verified.')
                    pins[str(path.relative_to(directory))] = _artifact_pin(path)
    ids, parents, named, requested, evidence = {}, {}, set(), set(), {}
    for path in sorted(files, key=lambda p: (p != root, p)):
        header, entries, children, pin = _transcript(path, m, path == root, gaps=gaps)
        pins[str(path.relative_to(directory))] = pin
        if header is None:  # Pinned change journal, not a session or a held lease.
            continue
        require(entries or pre_hello, 'Recover the missing public interactions for the exact root or child session.')
        sid = header['id']
        require(sid not in ids, 'Inspect duplicate native session identities.')
        ids[sid] = str(path)
        parents[str(path)] = header['parent']
        if path != root:
            named.add((header['parent'], path.stem))
        requested.update((str(path), child) for child in children)
        evidence.update({sid + ':' + key: item for key, item in entries.items()})
    for current in parents:
        seen = set()
        while current != str(root):
            require(current not in seen and current in parents, 'Inspect the unrelated or cyclic child session link.')
            seen.add(current)
            current = parents[current]
    require(requested <= named, 'Recover every child transcript named in the native task results.')
    require(evidence or pre_hello, 'No public interaction evidence exists; recover the original session.')
    if not live_preview:
        _lease(m, list(ids))
    return evidence, pins, ids


def verify_stopped_session(directory, m):
    """Parent and case locks held; never acquire a lease, resume, remove or mutate anything."""
    app = LocalApplication()
    try:
        require(directory == team_case.assignment_path(m['cwd'], m['assignment_id'], m['session_id'])
                and not os.path.lexists(directory.parent / (m['session_id'] + '.close.json')),
                'This exact session must still belong to its original assignment, with no cleanup in progress.')
        _task(app, m)
        _lease(m, [m['session_id']])
        _native(directory, m)  # exact root/child identity graph and a fresh joint lease probe
    except Incomplete:
        raise
    except _FAILURES as exc:
        raise Incomplete('Inspect the original task binding, native session tree and closed leases before resuming.') from exc
    finally:
        app.close()


def _raise(error):
    raise error


def _retained_path(directory, m, pointer):
    path = Path(pointer)
    if not path.is_absolute():
        path = Path(m['cwd']) / path
    require(path.resolve() == path and not path.is_relative_to(directory.parents[1]),
            'Move deliverables or protected readbacks outside the transient team tree and pin the retained copy.')
    return path


def _output_pin(path):
    # Only a genuinely absent path is "missing"; never waive an unsafe path,
    # non-regular file, permission error, or a file that races the digest.
    checked_path(path, exists=False)
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    require(stat.S_ISREG(info.st_mode), 'Inspect the non-regular deliverable; do not treat it as missing or superseded.')
    return file_digest(path)


def _before_marker(entry, marker):
    # A lost final response can leave the marker committed. A settlement on
    # this assignment was already completed: ONLY the marker may differ.
    data = entry['record']['data']
    prior = [h for h in entry['history'] if h['reason'] == _CLOSE_REASON and h['record']['kind'] == 'task'
             and 'team_close' not in h['record']['data'] and {**h['record']['data'], 'team_close': marker} == data]
    require(len(prior) == 1, 'Inspect the changed settlement task and its close marker before releasing this worker.')
    return {'record': prior[0]['record'], 'history': [h for h in entry['history'] if h is not prior[0]]}


def _task(app, m, marker=None, *, readback=False, inspect_only=False, closing=False, settlements=()):
    with app.local(m['cwd'], project_id=m['project_id']) as store:
        require(store.root == Path(m['cwd']) and all(store.binding.get(k) == m['binding'][k]
                for k in ('instance_id', 'recovery_epoch')), 'The selected local project binding changed; inspect before continuing.')
        token = store.context_view(active=False, nexus=False)['token']
        entry = store.lookup(m['assignment_id'], token)
        require(entry and entry['record'].get('kind') == 'task', 'Recover the original live assignment task in the selected project.')
        data = entry['record']['data']
        assignment = data.get('team_assignment', {})
        directory = team_case.assignment_path(m['cwd'], m['assignment_id'], m['session_id'])
        require(assignment == team_case._task_identity(directory, m),
                'The task no longer identifies this exact worker assignment; inspect the original record.')
        if closing:
            require(not data.get('pending_work') and not data.get('pending_approvals'),
                    'Resolve all pending work and approvals before reviewing or cleaning up this worker.')
        # Check the pins in the same snapshot used for the final marker CAS.
        for link in settlements:
            if link['record_id'] == m['assignment_id']:
                proof = _before_marker(entry, marker) if marker and data.get('team_close') == marker else entry
            else:
                proof = store.lookup(link['record_id'], token)
            require(proof and digest(proof) == link['entry_sha256'],
                    'The reviewed settlement record changed. Inspect the original evidence before cleanup.')
        unaccepted = marker and marker.get('disposition') == 'never_started'
        preserve_state = unaccepted or marker and marker.get('verdict') in ('incomplete', 'blocked')
        if marker and data.get('team_close') == marker and (preserve_state or data['state'] == 'completed'):
            return data['state']
        require(not readback, 'Inspect the closed task receipt; do not replay or overwrite a later task edit.')
        # A leader may already have recorded the work. Only a close, not a
        # resume, can attach its receipt to that exact completed assignment.
        eligible = data['state'] in ('open', 'in_progress', 'blocked') or closing and data['state'] == 'completed'
        require((unaccepted or eligible) and 'team_close' not in data,
                'Inspect the task state and existing close marker. Do not reopen, resume or overwrite a different handback.')
        if marker and not inspect_only:
            # A partial or never-started handback closes the worker, not the task.
            updated = {**data, 'team_close': marker}
            if not preserve_state:
                updated['state'] = 'completed'
            result = local_write(store, token, 'task', updated, _CLOSE_REASON, record_id=m['assignment_id'])
            checked = store.lookup(m['assignment_id'], result['token'])
            require(checked and checked['record']['data'] == updated, 'Inspect the exact task readback without replaying the write.')
            return updated['state']
        return data['state']


def _proposals(app, m, directory, refs):
    pins = []
    for ref in refs:
        target = record_uuid(ref['record_id'])
        pid = record_uuid(ref['proposal_id'])
        raw = team_case.private_bytes(directory, pid + '.json', team_proposals.MAX_BYTES)
        doc = team_proposals._document(raw)
        require(hashlib.sha256(raw).hexdigest() == ref['sha256'] and doc['proposal_id'] == pid and doc['project_id'] == m['project_id']
                and doc['record_id'] == target and doc['assignment_id'] == m['assignment_id'] and doc['session_id'] == m['session_id'],
                'Recover the reviewed proposal bytes and exact assignment, session and record IDs.')
        with app.local(m['cwd'], project_id=doc['project_id'], use_home=doc['use_home']) as store:
            _, receipt, entry = store.receipt_view('worker-proposal:' + pid, target)
            current = digest(entry) if entry else None
            if receipt is None:
                state = 'unapplied'
            else:
                original = receipt.removeprefix(ref['sha256'] + ':')
                require(_sha(original) and original != receipt, 'The proposal ID has a mismatched receipt; preserve both for investigation.')
                state = 'superseded' if original != current else 'applied'
                if state == 'applied':
                    require(entry['record'].get('data') == doc['data'] and entry['record'].get('kind') == doc['kind'],
                            'The proposal receipt does not match the exact record readback.')
        pins.append({**ref, 'project_id': doc['project_id'], 'use_home': doc['use_home'], 'entry_sha256': current,
                     'receipt': receipt, 'observed': state})
    return pins


def _decision(app, m, ident):
    with app.local(m['cwd'], project_id=m['project_id']) as store:
        pin = team_work.accepted_decision_pin(store, store.context_view(active=False, nexus=False)['token'], record_uuid(ident))
        require(pin, 'Record the material decision in the selected project and link its accepted record ID; do not execute its action again.')
        return pin


def _followup(app, m, ident):
    require(ident and ident != m['assignment_id'], 'Hand back each open question to a distinct, existing follow-up task.')
    with app.local(m['cwd'], project_id=m['project_id']) as store:
        entry = store.lookup(record_uuid(ident), store.context_view(active=False, nexus=False)['token'])
        require(entry and entry['record'].get('kind') == 'task' and entry['record']['data']['state'] in ('open','in_progress','blocked'),
                'Open questions need a live follow-up task in this project, not a new execution.')
        return digest(entry)


def _publication_time(path):
    # Publication creates the receipt last. Replacing even identical bytes
    # must not let an old record pass by backdating a file's modification time.
    info = path.lstat()
    return max(info.st_ctime_ns, info.st_mtime_ns) if min(info.st_ctime_ns, info.st_mtime_ns) > 0 else None


def _settled_followup(app, m, row, times):
    require(times and all(times.values()), 'Settlement requires a verified report publication receipt and publication times, not staged testimony.')
    require(row.keys() == {'disposition', 'reason', 'record_id', 'entry_sha256'}
            and row['disposition'] == 'settled_by_leader' and _sha(row['entry_sha256']),
            'For settled_by_leader supply exactly the reason, record_id and current inventory digest (entry_sha256).')
    reason = row['reason']
    require(isinstance(reason, str) and reason.strip() and reason.isprintable() and len(reason) <= 512,
            'Explain briefly how the later record settles this question, without private content.')
    reject_secrets(reason)
    with app.local(m['cwd'], project_id=m['project_id']) as store:
        entry = store.lookup(record_uuid(row['record_id']), store.context_view(active=False, nexus=False)['token'])
    require(entry and digest(entry) == row['entry_sha256'] and not entry['record'].get('erased'),
            'Inspect the current settlement record in this project and pin its exact inventory digest.')
    record = entry['record']
    seconds, nanos = divmod(max(times.values()), 1_000_000_000)
    published = datetime.fromtimestamp(seconds, timezone.utc).replace(microsecond=nanos // 1000)
    now = datetime.now(timezone.utc)
    require(published < datetime.fromisoformat(record['written_at']) <= now,
            'Use a settlement recorded after verified report publication, or hand back the question to a live follow-up task.')
    kind, data = record['kind'], record['data']
    validate_current_data(kind, data)
    if kind == 'task':
        results = data.get('results')
        results = results if isinstance(results, list) else [results]
        require(data['state'] == 'completed' and results and all(isinstance(r, str) and r.strip() for r in results),
                'A settlement task must already be completed with actual results.')
    elif kind == 'outcome':
        require(published.astimezone().date().isoformat() <= data['occurred_on'] <= now.astimezone().date().isoformat(),
                'Verify an outcome dated on or after the report, not a later write about an earlier event.')
    else:
        require(kind == 'decision' and data['state'] == 'accepted',
                'Cite a later accepted decision, observed outcome or completed task with results; do not infer owner approval.')


def _agy_files(m):
    from . import fleet_agy, fleet_agy_history
    launches = [m, *m.get('launch_history', ())]
    if m.get('prior_launch'):
        launches.append(m['prior_launch'])
    return {fleet_agy_history.HISTORY, fleet_agy_history.CHECKPOINT, *(fleet_agy._record_name(item) for item in launches)}


def _files(directory, m, proposals):
    names = {'manifest.json', 'brief.md', 'hello.json', 'journal.jsonl', 'report.json', team_work.REPORT_RECEIPT, team_work.OUTPUT_ADDENDUM, 'close-evidence.json',
             *(record_uuid(p['proposal_id']) + '.json' for p in proposals)}
    if 'revival_scope' in m:
        from .team_revival import FILE
        names.add(FILE)
    agy = _agy(m)
    if agy:
        names.update(_agy_files(m))
    pins = {}
    for path in directory.iterdir():
        if not agy and path.name == 'sessions':
            team_case._private_dir(path)
            continue
        require(path.name in names, 'Preserve unclassified files outside the transient directory; update and review the report before cleanup.')
        pins[path.name] = _private_pin(path)
    return pins


def _testimony_links(dispositions, eligible, transcript):
    """Leader's crosswalk, never a change to what the worker said or approved."""
    require(isinstance(dispositions, dict) and dispositions.keys() == eligible.keys(),
            'Review each legacy unlinked worker event exactly once in journal_disposition.')
    by_entry = {}
    for eid, review in dispositions.items():
        require(isinstance(review, dict) and review.keys() == {'disposition', 'reason', 'entries'}
                and review['disposition'] == 'accept_as_testimony',
                'Only accept_as_testimony is supported; leave the case incomplete if the event cannot be corroborated.')
        reason, keys = review['reason'], review['entries']
        require(isinstance(reason, str) and reason.strip() and len(reason) <= 512 and reason.isprintable(),
                'Explain briefly why the cited native calls support this journal event; do not include private content.')
        reject_secrets(reason)
        require(isinstance(keys, list) and 0 < len(keys) <= len(transcript)
                and all(isinstance(k, str) and k in transcript and transcript[k]['role'] == 'tool' for k in keys)
                and len(set(keys)) == len(keys),
                'Link distinct exact tool-call entry keys from this evidence; a message, label or unknown ID cannot corroborate testimony.')
        for k in keys:
            by_entry.setdefault(k, []).append(eid)
    return by_entry


def _worker_identity(m, hello):
    named = m.get('observed_name') == hello.get('observed_name') == m['name']
    if not m.get('fleet_launch'):
        return named
    proof = m.get('native_identity')
    return (m.get('fleet_launch') is True and (named or m['observed_name'] is None and hello['observed_name'] is None)
            and isinstance(proof, dict) and type(proof.get('pid')) is int and proof['pid'] > 0
            and isinstance(proof.get('start'), str) and proof['start'].strip()
            and record_uuid(proof.get('instance')) == proof['instance'])


def _review(directory, m, app, review_path, *, shadow=False, legacy=None, terminal=None):
    if terminal is None:
        terminal = team_launch.observe_terminal(m)
    live = shadow and terminal == 'live'
    require(live or terminal == 'finished', 'Hand back owner work and exit the exact worker normally; keep its finished terminal for inspection.')
    if not live:
        _lease(m, [m['session_id']])
    gaps = set()
    transcript, native, ids = _native(directory, m, live_preview=live, gaps=gaps)
    if len(ids) > 1:
        gaps.add('child_session')
    work = team_work.read_evidence(directory, m)
    try:
        report = team_work.require_handback(work)
    except team_work.EvidenceError:
        if not shadow or not work['hello'] or not work['report']:
            raise
        # Point out outstanding handback problems before exit, never waive
        # them for a regular close or infer a disposition from this preview.
        gaps.add('incomplete_handback')
        report = work['report']
    require(_worker_identity(m, work['hello']) and work['hello']['session_file'] == m['session_file'],
            'Recover the verified worker identity and exact hello.')
    team_work.verify_context(m, m['session_file'], work['hello']['context_call_id'])
    events = {e['event_id']: e for e in work['journal']}
    outputs = {o['path']: o['sha256'] for o in report['outputs']}
    refs = {r['proposal_id']: r for r in report['proposals']}
    observed, exceptions = {}, {}
    for p, reported in outputs.items():
        path = _retained_path(directory, m, p)
        current = _output_pin(path)
        observed[str(path)] = current
        if current != reported:
            exceptions[p] = {'reported_sha256': reported, 'current_sha256': current}
    retained = {p: h for p, h in observed.items() if h is not None}
    proposals = _proposals(app, m, directory, list(refs.values()))
    files = _files(directory, m, proposals)
    require('journal.jsonl' in files and files.get('brief.md') == m['brief_sha256'], 'Recover the final journal and original pinned assignment brief.')
    publication = work['report_publication']
    verified = publication['status'] == 'published'
    require(files.get('report.json') == publication['sha256'] and
            (verified and team_work.REPORT_RECEIPT in files or
             publication.get('reason') == 'receipt_missing' and team_work.REPORT_RECEIPT not in files),
            'Report or publication receipt changed or failed verification. Preserve both; do not accept a mismatched receipt as staged testimony.')
    # The mutable manifest describes lifecycle status, not worker testimony. Pin it for deletion separately.
    work_pins = {k: v for k, v in files.items() if k not in ('manifest.json', 'close-evidence.json')}
    evidence = {'assignment_id': m['assignment_id'], 'session_id': m['session_id'], 'project_id': m['project_id'],
                'transcript': transcript, 'worker_testimony': work, 'native_files': native, 'worker_files': work_pins,
                'proposals': proposals, 'outputs': observed}
    publication_times = {}
    if verified and report['open_questions']:
        publication_times = {name: _publication_time(directory / name) for name in ('report.json', team_work.REPORT_RECEIPT)}
        evidence['publication_times_ns'] = publication_times
    if legacy is not None:
        # Reproduce the old projection, not a new adjudication. Only directory
        # ancestors already implied by reviewed files may acquire inode pins.
        old = legacy['native']
        parents = {str(parent) + '/' for name in old for parent in Path(name).parents
                   if parent != Path('.') and parent != Path('sessions')}
        require(not any(name.endswith('/') for name in old) and native.keys() - old.keys() == parents
                and old.items() <= native.items(),
                'Native files or directories differ from the legacy review. Retain the case for independent inspection.')
        evidence['native_files'] = old
    pin = digest(evidence)
    template = {'evidence_sha256': pin, 'entries': {k: {'disposition': '', 'events': [], 'decisions': []} for k in transcript},
                'receipts': {}, 'followups': {str(i): '' for i in range(len(report['open_questions']))},
                'proposals': {p['proposal_id']: {'disposition': 'applied' if p['observed'] == 'applied' else '', 'reason': ''}
                              for p in proposals}}
    if not verified:
        template['report_disposition'] = ''
    if exceptions:
        template['output_disposition'] = {p: {'disposition': '', 'current_sha256': pins['current_sha256'], 'reason': ''}
                                          for p, pins in exceptions.items()}
    operations = {entry['operation_id'] for entry in transcript.values()}
    unlinked = {eid: e for eid, e in events.items() if e['operation_id'] not in operations}
    # Journal grammar is already validated. Eligibility turns on authority,
    # not a second list of event kinds; forwarding still needs actual pins.
    reviewable = {eid for eid, e in unlinked.items() if e['actor'] == 'worker' and e['kind'] != 'owner_decision'
                  and not e.keys() & {'authority', 'approval_excerpt', 'owner_workflow_id'}
                  and (e['kind'] != 'forwarded_proposal' or e['proposals'])}
    if reviewable:
        template['journal_disposition'] = {eid: {'disposition': '', 'reason': '', 'entries': []} for eid in sorted(reviewable)}

    issues = team_close_shadow.recommend(directory, m, evidence, template, live=live, gaps=gaps)
    leader = not is_worker() and os.environ.get('HC_TERMINAL_ID') != m['terminal']
    automatic = not issues and not live and leader and review_path is None
    if automatic:
        require(worker_hold(m['home'], m['machine'], m['project_id'], m['assignment_id'], m['session_id'], m['number']) == 'active',
                'Inspect the current worker number hold before automated review.')
    assessment = {'phase': 'before_exit' if live else 'after_exit', 'exceptions': sorted(issues),
                  'automatic_eligible': automatic}
    if live:
        # The exit supervisor treats a saved review as a closing barrier.
        # A live preview must not place one or persist a moving snapshot.
        return {'status': 'shadow', **assessment,
                'next_action': ('Provisional assessment only. Resolve exceptions and supervise exit; '
                                'inspect the finished worker with ' + _command(directory) + ' --shadow.')}
    # A projection is not approval. Regenerate from original evidence on every
    # close and use the same validator for a routine or leader-edited review.
    if legacy is None:
        save_private(directory / 'close-evidence.json', {'untrusted_evidence': evidence, 'review_template': template,
                     'exceptions': issues, 'assessment': assessment})
    else:
        require(pin == legacy['evidence_sha256'] and files == legacy['transient'],
                'Legacy evidence changed. Preserve the original review and inspect this case independently.')
    if shadow:
        return {'status': 'shadow', **assessment, 'evidence_sha256': pin,
                'evidence_file': str(directory / 'close-evidence.json'),
                'next_action': ('Inspect the private recommendation and exceptions. No exit or cleanup was requested. '
                                'After supervised exit, rerun ' + _command(directory))}
    if reviewable != unlinked.keys():
        raise ReviewNeeded(pin, 'Only non-authority worker testimony can be corroborated this way; forwarded proposals need file pins. '
                                'Keep the private evidence for protected review; do not infer authority or change the journal.', assessment)
    if review_path is None and not automatic:
        action = ('Inspect the exceptions in private close-evidence.json. Check the evidence, complete the unresolved '
                  'fields in its prefilled review_template and save that object outside the case in an owner-private file. '
                  'Rerun ' + _command(directory) + ' --review FILE.')
        if issues.keys() & {'unknown_effect', 'unresolved_event', 'authority_or_receipt'}:
            action += ' Verify effects and authority against protected readbacks; never replay work or infer approval.'
        if not verified:
            action += ' This report has no publication receipt; use report_disposition=accept_as_testimony only if independently supported.'
        if publication_times:
            action += (' For each question, supply a live follow-up task ID or a settled_by_leader disposition '
                       'with reason, record_id and entry_sha256 for the later verified resolution.')
        if unlinked:
            action += ' For each legacy unlinked event, review the exact calls and fill journal_disposition; do not edit the journal.'
        if exceptions:
            action += ' Review each changed or missing deliverable in output_disposition. Do not claim the original bytes were verified.'
        raise ReviewNeeded(pin, action, assessment)
    require(not m.get('fleet_launch') or m.get('start_acknowledged') is True,
            'Recover the exact acknowledged worker launch; a report cannot replace its start acknowledgement.')
    doc = template if automatic else read_private(_retained_path(directory, m, review_path))
    if not (doc.get('evidence_sha256') == pin and set(doc) == set(template) and set(doc['entries']) == set(transcript)):
        raise ReviewNeeded(pin, 'Review the current evidence digest and every public interaction; the supplied review is stale or incomplete.', assessment)
    if not verified:
        require(doc['report_disposition'] == 'accept_as_testimony',
                'No publication receipt: compare the staged or legacy report against the transcript, journal and outputs. '
                'Only if supported, set report_disposition to accept_as_testimony. Otherwise keep the case incomplete.')
    dispositions = doc.get('output_disposition', {})
    require(isinstance(dispositions, dict) and dispositions.keys() == exceptions.keys(),
            'Give one output disposition per changed or missing path, and none for matching deliverables.')
    for p, pins in exceptions.items():
        row = dispositions[p]
        expected = 'missing' if pins['current_sha256'] is None else 'superseded_by_leader'
        require(isinstance(row, dict) and row.keys() == {'disposition', 'reason', 'current_sha256'}
                and row['disposition'] == expected and row['current_sha256'] == pins['current_sha256'],
                'Confirm the observed digest with superseded_by_leader only for your replacement, or missing with null '
                'only for an absent output. Leave unexplained changes incomplete.')
        reason = row['reason']
        require(isinstance(reason, str) and reason.strip() and reason.isprintable() and len(reason) <= 512,
                'Give a short sanitized reason for each output disposition.')
        reject_secrets(reason)
    receipts = doc['receipts']
    require(set(doc['proposals']) == set(refs) and isinstance(doc['followups'], dict)
            and doc['followups'].keys() == template['followups'].keys(),
            'Review every pinned proposal and give each question a follow-up task or verified settlement.')
    agent_inputs = {entry['operation_id'] for entry in transcript.values() if entry['role'] == 'agent'}
    require(not any(d['interaction_id'] in agent_inputs for d in report['decisions']) and
            not any(w['interaction_id'] in agent_inputs for w in report['owner_workflows']) and
            not any(e.get('authority', {}).get('interaction_id') in agent_inputs for e in events.values()),
            'An agent message is not owner authority. Refer to the genuine owner interaction or keep the action unresolved.')
    followups = []
    for i, question in enumerate(report['open_questions']):
        row = doc['followups'][str(i)]
        if isinstance(row, dict):
            require(leader and review_path is not None, 'Only the independent leader can review a post-report settlement.')
            _settled_followup(app, m, row, publication_times)
            publication = {**publication, 'file_times_ns': publication_times}
        else:
            row = {'record_id': row, 'entry_sha256': _followup(app, m, row)}
        followups.append({'question_sha256': digest(question), **row})
    for p in proposals:
        disposition = doc['proposals'][p['proposal_id']]
        expected = 'declined' if p['observed'] == 'unapplied' else p['observed']
        require(isinstance(disposition, dict) and set(disposition) == {'disposition','reason'} and disposition['disposition'] == expected,
                'A proposal needs exact applied readback, or an explicit declined/superseded disposition consistent with its receipt.')
        reason = disposition['reason']
        require(isinstance(reason, str) and len(reason) <= 512 and (not reason or reason.isprintable())
                and (expected == 'applied' or reason.strip()), 'Give a short sanitized reason for a declined or superseded proposal.')
        reject_secrets(reason)
        p.update(disposition=expected, reason=reason)
    used_receipts, linked, decision_pins = set(), set(), {}
    testimony = doc.get('journal_disposition', {})
    by_entry = _testimony_links(testimony, unlinked, transcript)
    decision_events = {}
    for decision in report['decisions']:
        ident = decision['decision_id']
        if 'proposal_id' in decision:
            # The report validator already bound this proposal to the exact decision ID.
            # A declined/superseded draft need not become the accepted decision.
            if doc['proposals'][decision['proposal_id']]['disposition'] != 'applied':
                continue
        else:
            decision_pins[ident] = _decision(app, m, ident)
            require(decision_pins[ident] == decision['entry_sha256'],
                    'The reported local decision changed; preserve the original report and inspect the record.')
        decision_events.setdefault(decision['interaction_id'], set()).add(ident)
    material_ids = {event['operation_id'] for event in events.values()}
    for event in events.values():
        if 'authority' in event:
            material_ids.update((event['authority']['operation_id'], event['authority']['interaction_id']))
    material_ids.update(item['interaction_id'] for item in (*report['owner_workflows'], *report['decisions']))
    for key, item in transcript.items():
        row = doc['entries'][key]
        require(isinstance(row, dict) and {'disposition','events','decisions'} <= row.keys() <= {'disposition','events','decisions','receipt_id','outcome'}
                and isinstance(row['events'], list) and isinstance(row['decisions'], list), 'Complete each typed close-review entry.')
        cited = row['events']
        if item['role'] == 'agent':
            require(not row['decisions'] and all(
                e in events and events[e]['actor'] != 'owner' and events[e]['kind'] != 'owner_decision'
                and 'approval_excerpt' not in events[e] for e in cited),
                'An agent message can report work, not grant approval or record an owner decision.')
        rid = row.get('receipt_id')
        uncertain = item['role'] == 'tool' and (not item.get('result') or item['result']['is_error'] or not item['result']['text'])
        routine = ((uncertain or item.get('attachment')) and item['operation_id'] not in material_ids and key not in by_entry
                   and team_readback.routine_nonmaterial(item, row, directory, saved_hello=work['hello']))
        if item.get('attachment') and not routine:
            require(rid, 'Inspect the native public attachment and link a protected readback; its contents were not copied into the projection.')
        outcome = row.get('outcome')
        require(outcome is None or rid and outcome in ('confirmed', 'no_effect'), 'Unknown effects cannot be closed; inspect independent status.')
        if row['disposition'] == 'recovered':
            require(not cited and item['role'] == 'tool' and rid and outcome,
                    'For an unjournaled action, link an independent protected readback and its verified outcome. Do not rewrite worker testimony.')
        else:
            require(row['disposition'] in ('nonmaterial', 'reported') and
                    (row['disposition'] == 'reported') == bool(cited or row['decisions'] or key in by_entry),
                    'Classify each interaction as nonmaterial, reported or recovered; link material actions and decisions.')
        operation = item['operation_id']
        if uncertain and not routine:
            require(rid and outcome, 'A call has no successful recorded result: inspect independent status and link a protected readback and outcome, never replay it.')
        for event_id in cited:
            require(event_id in events and event_id not in linked and event_id not in unlinked
                    and events[event_id]['operation_id'] == operation,
                    'A directly cited journal event must match the exact recorded operation ID; do not rewrite or double-count testimony.')
            linked.add(event_id)
        for event_id in [*cited, *by_entry.get(key, ())]:
            event = events[event_id]
            require(row['disposition'] == 'reported', 'Mark each tool call supporting journal testimony as reported.')
            if event_id in unlinked and event['status'] == 'confirmed':
                require(outcome != 'no_effect', 'A no-effect readback cannot corroborate testimony claiming a confirmed effect.')
            if event['kind'] == 'action' and (event['status'] != 'confirmed' or item['role'] != 'tool'):
                require(rid and outcome, 'Inspect independent status for an attempted, unknown or unobserved action and link the protected readback and outcome.')
            if event.get('receipt_id'):
                require(rid == event['receipt_id'], 'Link the exact protected receipt named by this journal event.')
            if event.get('authority'):
                used_receipts.add(event['authority']['receipt_id'])
            if event['kind'] == 'owner_decision':
                require(item['role'] == 'user' and row['decisions'],
                        'Link the accepted local decision to its genuine owner interaction.')
        require(decision_events.get(operation, set()) <= set(row['decisions']), 'Link the committed decision for this exact owner interaction.')
        for ident in row['decisions']:
            if ident not in decision_pins:
                decision_pins[ident] = _decision(app, m, ident)
        if rid:
            used_receipts.add(rid)
    require(linked | unlinked.keys() == events.keys() and set(receipts) == used_receipts and
            all(ds <= set(decision_pins) for ds in decision_events.values()), 'Reconcile every event, decision and protected receipt with its source.')
    for rid, receipt in receipts.items():
        require(set(receipt) == {'path', 'sha256'} and _sha(receipt['sha256']), 'Link each inspected protected receipt by retained path and SHA-256.')
        p = _retained_path(directory, m, receipt['path'])
        info = p.lstat()
        require(info.st_uid == os.getuid() and not info.st_mode & 0o077, 'Provide an owner-private protected receipt or status readback.')
        require(_pin(p) == receipt['sha256'], 'Recover or re-review the changed protected receipt.')
        retained[str(p)] = receipt['sha256']
    # Carry forward the pins the leader actually adjudicated. Only our own
    # generated review file changed in this snapshot.
    files['close-evidence.json'] = _pin(directory / 'close-evidence.json')
    receipt = {'schema': 1, 'phase': 'cleanup', 'manifest': m, 'evidence_sha256': pin, 'review_sha256': digest(doc),
            **({'reviewer': 'automatic'} if automatic else {}),
            'report_publication': {**publication, 'disposition': 'published' if verified else doc['report_disposition']},
            'verdict': report['verdict'], 'reason': report['summary'],
            **({'output_addendum': work['output_addendum'], 'output_addendum_sha256': digest(work['output_addendum'])}
               if 'output_addendum' in work else {}),
            'sessions': ids, 'native': native, 'transient': files, 'retained': retained,
            'output_disposition': {p: {**row, **exceptions[p]} for p, row in dispositions.items()},
            'receipt_links': {k: str(_retained_path(directory, m, r['path'])) for k,r in receipts.items()},
            'journal_disposition': {eid: {**v, 'original_operation_id': events[eid]['operation_id'],
                                          'event_sha256': digest(events[eid]),
                                          **({'proposal_ids': [p['proposal_id'] for p in events[eid]['proposals']]}
                                             if events[eid]['kind'] == 'forwarded_proposal' else {})}
                                    for eid, v in testimony.items()},
            'resolutions': {k: row for k, row in doc['entries'].items() if row['events'] or row['decisions'] or row.get('receipt_id')},
            'decisions': decision_pins, 'proposals': proposals, 'followups': followups}
    if legacy is not None:
        # Preserve the original reviewed marker byte-for-byte on upgrade.
        if 'shadow' in legacy:
            receipt['shadow'] = legacy['shadow']
        prior = {k: v for k, v in legacy.items() if k != 'next_action'}
        require(digest(prior) == digest({**receipt, 'native': legacy['native']}),
                'Original review or disposition differs. Retain the prior receipt; do not approve replacement evidence.')
        receipt['legacy_receipt_sha256'] = digest(legacy)
    receipt['approval_sha256'] = _approval_pin(receipt)
    return receipt


def _approval_pin(receipt):
    # Bind every immutable choice and the exact approved inventory, not the
    # mutable cleanup phase, a re-review barrier or a diagnostic.
    return digest({k: v for k, v in receipt.items() if k not in ('approval_sha256', 'phase', 'review_pending', 'next_action')})


def _binding(directory, app, receipt):
    m = receipt['manifest']
    require(directory.name == record_uuid(m['session_id']) and directory.parent.name == record_uuid(m['assignment_id'])
            and Path(m['cwd']) / '.maven' / 'team' == directory.parents[1] and app.home == Path(m['home'])
            and receipt['schema'] == 1 and _sha(receipt['review_sha256']) and _sha(receipt['evidence_sha256'])
            and ('approval_sha256' not in receipt or receipt['approval_sha256'] == _approval_pin(receipt)),
            'Inspect the durable receipt and original project/installation binding; do not act on an unrelated path.')
    require(receipt['phase'] in ('cleanup','purging','closed'), 'Inspect the incomplete durable close receipt.')
    if _agy(m):
        from . import fleet_agy
        fleet_agy._check_history_root(m)
        require(m['session_file'] == str(fleet_agy._transcript(m, m['conversation_id']))
                and receipt['sessions'][record_uuid(m['conversation_id'])] == m['session_file'],
                'Verify the original native agy HOME and conversation checkpoint.')
    else:
        root = Path(m['session_file'])
        require(m['session_dir'] == str(directory / 'sessions') and root.parent == directory / 'sessions'
                and root.name.endswith('_' + m['session_id'] + '.jsonl') and receipt['sessions'][m['session_id']] == str(root),
                'Inspect the original exact OMP session path before close-out.')
    with app.local(m['cwd'], project_id=m['project_id']) as store:
        require(store.root == Path(m['cwd']) and all(store.binding.get(k) == m['binding'][k] for k in ('instance_id', 'recovery_epoch')),
                'Inspect the changed installation or project binding; retain the original receipt.')
    return m


def _state(m, state):
    worker_state(m['home'], m['machine'], m['project_id'], m['assignment_id'], m['session_id'], state)


def _native_cleanup(directory, receipt, terminal):
    """Under parent and case locks; only the host SDK may remove an OMP tree."""
    m = receipt['manifest']
    ids = receipt['sessions']
    if _agy(m):
        if receipt['phase'] == 'purging':
            return None  # Native readback preceded the durable transition; proof files may now be gone.
        from . import fleet_agy_history
        _, pins, current = _native(directory, m, live_preview=True)
        require(pins == receipt['native'] and current == ids, 'AGY native history changed since review. Preserve the original evidence.')
        if fleet_agy_history.deleted(m, list(ids)):
            return None
        require(terminal == 'finished', 'Keep the original finished AGY terminal for native cleanup.')
        sid = record_uuid(m['conversation_id'])
        return (f'In the verified worker HOME {shlex.quote(m["agy_environment"]["HOME"])} review '
                f'agy conversations clean --dry-run {sid}. Only with separate '
                f'owner approval for exactly the reviewed IDs use agy conversations clean {sid}. '
                'This removes database entries only. Retain native artifacts and transcripts. Then rerun: ' + _command(directory))

    sessions = directory / 'sessions'
    root = Path(m['session_file'])
    artifacts, gate = root.with_suffix(''), _gate_path(root)
    remaining = os.path.lexists(root) or os.path.lexists(artifacts)
    if remaining:
        require(receipt['phase'] == 'cleanup' and terminal == 'finished',
                'Keep the exact finished terminal and inspect the native cleanup state. Do not resume this worker.')
        require(os.path.lexists(root), 'Native removal is partial. Preserve the remaining artifacts; do not delete them by hand.')
        _, pins, current = _native(directory, m, live_preview=True)
        require(pins == receipt['native'] and current == ids,
                'Native evidence changed since review. Preserve the exact pinned files and every child session.')
        action = fleet_cleanup.remove(directory, receipt, _lease)
        # The SDK may have removed everything before the pipe or process failed.
        if os.path.lexists(root):
            return action
        _lease(m, list(ids))
    if os.path.lexists(sessions):
        team_case._private_dir(sessions)
        require(all(p == gate for p in sessions.iterdir()),
                'Native removal is partial. Preserve the remaining sessions or artifacts for protected inspection.')
        if os.path.lexists(gate):
            require(receipt['native'].get(str(gate.relative_to(directory))) == _gate_pin(gate),
                    'Preserve the unreviewed native session publish gate.')
    require(all(not os.path.lexists(p) and not os.path.lexists(Path(p).with_suffix('')) for p in ids.values()),
            'Verify every exact root and child transcript and artifact directory has been removed natively.')
    return None


def _finish(directory, receipt, app, receipt_name):
    require(read_private(directory.parent / receipt_name) == receipt,
            'Inspect the durable receipt readback. Do not remove anything on an uncertain approval.')
    m = _binding(directory, app, receipt)
    require(not is_worker() and os.environ.get('HC_TERMINAL_ID') != m['terminal'],
            'Use an independent leader to finish the reviewed assignment.')
    require(not receipt.get('disposition') and not receipt.get('review_pending'),
            'A replacement review was not accepted. Keep all native evidence and complete --review before cleanup.')
    held = worker_hold(m['home'], m['machine'], m['project_id'], m['assignment_id'], m['session_id'], m['number'])
    require(m['state'] in ('ready', 'incomplete')
            and (held in ('active', 'incomplete') or held == 'closed' and receipt['phase'] == 'closed'),
            'Keep resumable or retired workers and their evidence. Inspect the exact worker number hold.')
    marker = {'session_id': m['session_id'], 'evidence_sha256': receipt['evidence_sha256'], 'review_sha256': receipt['review_sha256'],
              'terminal': m['terminal'], 'terminal_created_at': m['terminal_created_at'], 'observed_name': m['observed_name'],
              'receipt': str(directory.parent / receipt_name)}
    # Pre-verdict receipts could only close complete work; keep their markers byte-compatible.
    if 'verdict' in receipt:
        marker['verdict'] = receipt['verdict']
    if 'shadow' in receipt:
        marker['shadow'] = receipt['shadow']
    if 'reviewer' in receipt:
        marker['reviewer'] = receipt['reviewer']
    closed = {'status': 'closed', 'assignment_id': m['assignment_id'], 'receipt': marker['receipt'],
              'verdict': receipt.get('verdict', 'complete')}
    if receipt['phase'] == 'closed':
        require(not os.path.lexists(directory), 'An unexpected directory exists for this closed case; preserve and inspect it.')
        _task(app, m, marker, readback=True)
        _state(m, 'closed')  # Idempotent recovery if interrupted after the durable receipt.
        return closed
    settlements = [link for link in receipt['followups'] if link.get('disposition') == 'settled_by_leader']
    if settlements:
        publication = receipt['report_publication']
        require(publication['status'] == 'published' and publication['file_times_ns'].keys() == {'report.json', team_work.REPORT_RECEIPT},
                'Recover the verified publication evidence for this settlement.')
    if receipt['phase'] == 'cleanup' or os.path.lexists(directory):
        # Recheck the task and pending work even on a retry.
        _task(app, m, closing=True, settlements=settlements)
    for p, row in receipt.get('output_disposition', {}).items():
        if row['disposition'] == 'missing':
            require(_output_pin(_retained_path(directory, m, p)) is None,
                    'A reviewed missing deliverable has returned. Preserve it separately before continuing cleanup.')
    for p, h in receipt['retained'].items():
        require(_pin(_retained_path(directory, m, p)) == h, 'Retained output or receipt changed; recover the checked version before finalizing.')
    for ident, expected in receipt['decisions'].items():
        require(_decision(app, m, ident) == expected, 'Inspect the changed decision; do not execute it again.')
    for link in receipt['followups']:
        if link.get('disposition') != 'settled_by_leader':
            require(_followup(app, m, link['record_id']) == link['entry_sha256'], 'Inspect the changed follow-up task before completing the handback.')
    for ref in receipt['proposals']:
        with app.local(m['cwd'], project_id=ref['project_id'], use_home=ref['use_home']) as store:
            _, stamp, entry = store.receipt_view('worker-proposal:' + ref['proposal_id'], ref['record_id'])
            same_entry = (digest(entry) if entry else None) == ref['entry_sha256']
            # A task can be both a proposal target and the destination of our
            # final marker. After a lost final response, that verified write
            # itself changed the task hash. Never excuse an unrelated edit.
            own_marker = (not same_entry and receipt['phase'] == 'purging' and not os.path.lexists(directory)
                          and ref['project_id'] == m['project_id'] and ref['record_id'] == m['assignment_id']
                          and entry and entry['record'].get('data', {}).get('team_close') == marker)
            require((same_entry or own_marker) and stamp == ref['receipt'],
                    'Proposal disposition or readback changed since review. Reassess its receipt; do not replay the write.')
    if not _agy(m):
        _lease(m, list(receipt['sessions']))
    terminal = team_launch.observe_terminal(m)
    prior = team_launch._predecessor(m)
    require(terminal in ('finished', 'absent') and (not prior or team_launch.observe_terminal(prior) in ('finished', 'absent')),
            'The exact terminal is not finished; do not stop it.')
    if os.path.lexists(directory):
        with team_case.case_lock(directory):
            files = _files(directory, m, receipt['proposals'])
            expected = receipt['transient']
            require(all(expected.get(p) == h for p,h in files.items()) and (receipt['phase'] == 'purging' or files == expected),
                    'Case evidence changed since review. Recover the pinned files; do not purge unreviewed material.')
            if settlements:
                require(all(_publication_time(directory / p) == stamp for p, stamp in publication['file_times_ns'].items() if p in files),
                        'Report publication times changed since settlement review. Preserve the evidence for inspection.')
            if receipt['phase'] == 'cleanup':
                require(team_case.load_case(directory) == m, 'The worker manifest no longer matches this approval. Inspect it.')
            action = _native_cleanup(directory, receipt, terminal)
            if action:
                return {'status': 'cleanup_pending', 'receipt': marker['receipt'],
                        'reviewer': receipt.get('reviewer', receipt.get('shadow', {}).get('reviewer', 'leader')),
                        'session_id': m['session_id'], 'session_file': m['session_file'],
                        'review_sha256': receipt['review_sha256'], 'evidence_sha256': receipt['evidence_sha256'],
                        'next_action': action}
            if receipt['phase'] == 'cleanup':
                receipt['phase'] = 'purging'
                team_case.private_write(directory.parent, receipt_name, receipt)
            if not team_launch.all_terminals_absent(m):
                try:
                    team_launch.remove_terminal(m)
                except _FAILURES:
                    if not team_launch.all_terminals_absent(m):
                        raise
            require(team_launch.all_terminals_absent(m), 'Inspect terminal removal by exact immutable identity; never kill or remove a replacement.')
            if not _agy(m):
                gate = _gate_path(Path(m['session_file']))
                if os.path.lexists(gate):
                    pin = receipt['native'].get(str(gate.relative_to(directory)))
                    require(_sha(pin), 'Preserve the unreviewed native session publish gate.')
                    _gate_pin(gate, remove_pin=pin)
                sessions = directory / 'sessions'
                if os.path.lexists(sessions):
                    team_case._private_dir(sessions).rmdir()  # Empty staging directory only.
            for name, pin in files.items():
                p = directory / name
                require(_private_pin(p) == pin, 'A transient file changed during cleanup. Preserve it and inspect.')
                p.unlink()
            directory.rmdir()
    require(receipt['phase'] == 'purging' and not os.path.lexists(directory) and team_launch.all_terminals_absent(m),
            'Resolve the interrupted cleanup; do not close a task with unverified removals.')
    _task(app, m, marker, closing=True, settlements=settlements)
    receipt['phase'] = 'closed'
    receipt.pop('next_action', None)
    team_case.private_write(directory.parent, receipt_name, receipt)
    require(read_private(directory.parent / receipt_name) == receipt, 'Inspect the closed receipt before releasing the worker number.')
    _state(m, 'closed')
    return closed


def _command(directory):
    return 'maven-fleet close --directory ' + shlex.quote(str(directory))


def _pre_hello_history(entries, m):
    # A missing worker-side file cannot negate a positive publication receipt.
    # Unstructured diagnostics are not proof of inactivity; the leader reviews them.
    for entry in entries.values():
        if entry['role'] != 'tool':
            continue
        if entry['name'] in ('write', 'edit', 'ast_edit', 'task'):
            return False
        for text in entry.get('result', {}).get('text', ()):
            if '"status"' not in text:
                continue
            for line in text.splitlines():
                if not line.lstrip().startswith('{'):
                    continue
                try:
                    doc = json.loads(line)
                except ValueError:
                    continue
                if isinstance(doc, dict) and (doc.get('status') in ('journaled', 'reported') or
                        doc.get('status') in ('hello', 'ready') and doc.get('session_id') == m['session_id']):
                    return False
    return True


def _never_started(directory, app, name, receipt, attestation):
    """A handback, not a purge or a claim that the worker executed no commands."""
    from tools import team_revival

    fallback = _HAND_BACK
    with team_case.case_lock(directory):
        current = team_case.load_case(directory)
        m = receipt['manifest'] if receipt else current
        require(current == m or receipt and current == {**m, 'state': 'never_started'},
                'The retained manifest changed; inspect the pinned launch.' + fallback)
        args = m['home'], m['machine'], m['project_id'], m['assignment_id'], m['session_id'], m['number']
        held = worker_hold(*args)
        require(held in ('active', 'incomplete') or receipt and receipt['phase'] == 'closed' and held == 'closed',
                'Inspect the exact allocator hold before disposition.' + fallback)
        agy = _agy(m)
        require(not is_worker() and os.environ.get('HC_TERMINAL_ID') != m['terminal'],
                'Use an independent leader to review the stopped launch.' + fallback)
        require(m['state'] in ('launched', 'incomplete') and not m.get('ever_ready') and not m.get('start_acknowledged')
                and not any(k in m for k in ('prior_launch', 'resume_boundary', 'launch_history', 'exit_request'))
                and (agy or 'launch_id' not in m),
                'A never-ready handback requires the original pre-hello launch, not a ready or resumed case.' + fallback)
        argv = m['launch_argv']
        if agy:
            from . import fleet_agy
            require(argv == fleet_agy._argv(m), 'Inspect the original AGY launch selector.' + fallback)
        else:
            selector = ['--session-dir', m['session_dir'], '--session-id', m['session_id'], '--no-title']
            if 'route' in m:
                selector.extend(['--model', m['route']['model']])
                if m['route']['effort'] is not None:
                    selector.extend(['--thinking', m['route']['effort']])
            require(isinstance(argv, list) and '--' in argv and argv[:argv.index('--')][-len(selector):] == selector
                    and '--resume' not in argv[:argv.index('--')], 'Inspect the original fresh launch selector.' + fallback)
        require(isinstance(m['terminal'], str) and re.fullmatch(r't[0-9a-z]+', m['terminal'])
                and type(m['terminal_created_at']) is int and (agy or m['session_dir'] == str(directory / 'sessions')),
                'Recover the exact launch terminal receipt and private session directory.' + fallback)
        require(team_launch.observe_terminal(m) in ('finished', 'absent'),
                'Wait for the exact terminal to stop; never kill a replacement.' + fallback)
        allowed = {'manifest.json', 'brief.md', 'journal.jsonl'} | (_agy_files(m) if agy else {'sessions'})
        if 'revival_scope' in m:
            allowed.add(team_revival.FILE)
            require(team_case.private_read(directory, team_revival.FILE) == team_revival.new_journal(m),
                    'The coordination journal shows activity.' + fallback)
        require(all(p.name in allowed for p in directory.iterdir()),
                'A hello, report, proposal, review or other case file exists.' + fallback)
        if os.path.lexists(directory / 'journal.jsonl'):
            require(not team_case.private_bytes(directory, 'journal.jsonl', team_work.JOURNAL_LIMIT),
                    'The assignment journal records work.' + fallback)
        pins = {p.name: _private_pin(p) for p in directory.iterdir() if p.name not in ('sessions', 'manifest.json')}
        require(pins['brief.md'] == m['brief_sha256'], 'Inspect the changed assignment brief.' + fallback)
        if agy or any(team_case._private_dir(directory / 'sessions').iterdir()):
            # AGY can stop cleanly before MCP invocation or conversation creation.
            # Only its launch-bound adapter can prove that state and the idle inventory.
            launch = m
            if not agy:
                path = team_launch._session_file(m)
                require(m.get('session_file') in (None, path), 'Inspect the changed session path.' + fallback)
                launch = {**m, 'session_file': path}
            entries, native, ids = _native(directory, launch, pre_hello=True)
            require(_pre_hello_history(entries, m), 'Native history contains work or a positive worker receipt.' + fallback)
            pins.update(native)
        else:
            require(not m.get('session_file'), 'A previously observed transcript is missing.' + fallback)
            ids = {m['session_id']: None}
            _lease(m, list(ids))
        pin = digest({'manifest': m, 'files': pins, 'sessions': ids})
        marker = {'disposition': 'never_started', 'session_id': m['session_id'], 'evidence_sha256': pin,
                  'receipt': str(directory.parent / name)}
        if not receipt:
            state = _task(app, m, marker, inspect_only=True)
            if attestation != pin:
                return {'status': 'review_required', 'evidence_sha256': pin, 'directory': str(directory),
                        'assignment_id': m['assignment_id'], 'task_state': state, 'task_state_changed': False,
                        'next_action': ('Privately review this exact launch, native transcripts/artifacts, terminal history '
                                        'and any interrupted or external effects. Only if you can attest no successful hello, '
                                        'no ready/resume and assignment work was not accepted (bootstrap diagnostics may have run), use: '
                                        + _command(directory) + ' --never-started --attest-unaccepted ' + pin
                                        + '\nIf you cannot attest:' + fallback)}
            receipt = {'schema': 1, 'disposition': 'never_started', 'phase': 'reviewed', 'manifest': m,
                       'evidence_sha256': pin, 'retained_files': pins, 'sessions': ids, 'leader_attestation': attestation}
            team_case.private_create(directory.parent, name, receipt)
        require(receipt['schema'] == 1 and receipt['phase'] in ('reviewed', 'closed')
                and receipt['evidence_sha256'] == receipt['leader_attestation'] == pin
                and receipt['retained_files'] == pins and receipt['sessions'] == ids,
                'The retained evidence differs from the scoped disposition.' + fallback)
        if receipt['phase'] == 'reviewed':
            _task(app, m, marker)
            team_case.save_case(directory, {**m, 'state': 'never_started'})
            receipt['phase'] = 'closed'
            team_case.private_write(directory.parent, name, receipt)
        require(json.loads(team_case.private_bytes(directory.parent, name, 32 * 1024 * 1024)) == receipt and
                team_case.load_case(directory) == {**m, 'state': 'never_started'},
                'Inspect the retained manifest and close receipt before releasing the number.' + fallback)
        state = _task(app, m, marker, readback=True)
        _state(m, 'closed')  # Existing/future collective claims are untouched and still constrain allocation.
        return {'status': 'closed', **marker, 'assignment_id': m['assignment_id'], 'retained_directory': str(directory),
                'task_state': state, 'task_state_changed': False}


def _stopped_incomplete(directory, m):
    """Prove inactivity, not the correctness or completeness of the work."""
    require(m['state'] == 'incomplete' and m['assignment_id'] != m['session_id'],
            'Only a managed, incomplete worker can be retired.')
    work = team_work.read_evidence(directory, m)
    team_work.require_handback(work)
    exit_request = m.get('exit_request', {})
    target = exit_request.get('target', {})
    agy = _agy(m)
    # Older AGY cases exited by hand after readiness; new ones reserve the Herdr keys attempt.
    if agy:
        require(m.get('start_acknowledged') is True and type(exit_request.get('settled_turn')) is int
                and exit_request['settled_turn'] >= 0 and record_uuid(exit_request['id'])
                and all(target.get(k) == m['native_identity'][k] for k in ('pid', 'start')),
                'Verify the acknowledged AGY launch and manual readiness for this exact native worker.')
    require(exit_request.get('phase') in (('ready', 'attempted') if agy else ('attempted',)) and exit_request.get('nothing_pending') is True
            and work['report_publication']['status'] == 'published'
            and target.get('report_sha256') == work['report_publication']['sha256']
            and target.get('context_call_id') == work['hello']['context_call_id']
            and _worker_identity(m, work['hello']) and work['hello']['session_file'] == m['session_file']
            and (not agy or target.get('conversation_id') == m['conversation_id'])
            and all(target.get(k) == m.get(k) for k in (*team_work.IDS, 'terminal', 'terminal_created_at',
                                                       'name', 'machine', 'profile', 'launch_id', 'session_file')),
            'Recover the matching worker exit handback and published report. Do not infer a stopped worker.')
    require(team_launch.observe_terminal(m) in ('finished', 'absent'),
            'The worker terminal is still live. Do not release the number.')
    if agy:
        _, pins, ids = _native(directory, m)
        return {'sessions': sorted(ids), 'native_missing': False, 'evidence_sha256': digest(pins)}
    root = Path(m['session_file'])
    sessions = team_case._private_dir(directory / 'sessions')
    require(root.parent == sessions and str(sessions) == m['session_dir']
            and root.name.endswith('_' + m['session_id'] + '.jsonl'), 'Inspect the original worker session path.')
    if os.path.lexists(root):
        _, pins, ids = _native(directory, m)
        return {'sessions': sorted(ids), 'native_missing': False, 'evidence_sha256': digest(pins)}

    # A prior close snapshot was built from the full native tree. Use it only when
    # the tree is gone, never to ignore a partial tree, new sidecar or live lease.
    require(not any(sessions.iterdir()), 'Inspect the partial native session tree; do not remove evidence.')
    snapshot = json.loads(team_case.private_bytes(directory, 'close-evidence.json', 32 * 1024 * 1024),
                          object_pairs_hook=_object)
    evidence = snapshot['untrusted_evidence']
    pin = digest(evidence)
    files = _files(directory, m, evidence['proposals'])
    require(pin == snapshot['review_template']['evidence_sha256']
            and all(evidence[k] == m[k] for k in team_work.IDS)
            and evidence['worker_testimony'] == work
            and evidence['worker_files'] == {k: v for k, v in files.items() if k not in ('manifest.json', 'close-evidence.json')},
            'Recover the original close snapshot and unchanged worker evidence.')
    native = evidence['native_files']
    ids = sorted({record_uuid(key.split(':', 1)[0]) for key in evidence['transcript']})
    transcripts = [p for p in native if p.endswith('.jsonl') and Path(p).name != 'changes.jsonl']
    require(m['session_id'] in ids and str(root.relative_to(directory)) in transcripts
            and len(ids) == len(transcripts) and all(_sha(h) for h in native.values()),
            'The original root and child session identities could not all be established.')
    _lease(m, ids)
    return {'sessions': ids, 'native_missing': True, 'evidence_sha256': pin}


def _abandon(args):
    from tools.address_local import _abandon_worker
    from tools.team_exit import active_holds

    directory = Path(args.directory)
    reason = args.reason.strip()
    require(reason and reason.isprintable() and len(reason) <= 512, 'Supply a short, sanitized reason for retirement.')
    reject_secrets([reason])
    name = record_uuid(directory.name) + '.close.json'
    with team_case.case_lock(directory.parent), team_case.case_lock(directory):
        require(not active_holds(directory), 'Resolve outstanding leader holds before retiring a worker.')
        m = team_case.load_case(directory)
        held = worker_hold(m['home'], m['machine'], m['project_id'], m['assignment_id'], m['session_id'], m['number'])
        receipt = team_case.private_read(directory.parent, name) if os.path.lexists(directory.parent / name) else None
        require(held == 'incomplete' or held == 'abandoned' and receipt,
                'Keep the original hold. Only an incomplete, stopped assignment qualifies.')
        if receipt is not None:
            require(receipt.get('phase') == 'abandoned' and receipt.get('manifest') == m and receipt.get('reason') == reason,
                    'A different disposition already exists. Preserve the original receipt.')
        if held == 'incomplete':
            proof = _stopped_incomplete(directory, m)
            candidate = dict(schema=1, phase='abandoned', manifest=m, reason=reason, reconciled=False, **proof)
            # Persist first. An interruption holds the number; recovery rechecks
            # identity and leases without changing the original task or evidence.
            with team_case._bound_case(directory) as (current, task):
                require(current == m and 'team_close' not in task['data'], 'Inspect the changed assignment or existing handback.')
                if receipt is None:
                    team_case.private_create(directory.parent, name, candidate)
                else:
                    require(receipt == candidate, 'Preserve the changed evidence and prior retirement receipt.')
                _abandon_worker(m)
        return {'status': 'abandoned', 'assignment_id': m['assignment_id'], 'session_id': m['session_id'],
                'receipt': str(directory.parent / name), 'retained_directory': str(directory),
                'reconciled': False, 'task_state_changed': False, 'number_released': True}


def _dispatch_matches(m, expected):
    from .team_exit import _matches
    pins = {'assignment_id', 'session_id', 'terminal', 'terminal_created_at', 'binding', 'launch_id', 'native_identity'}
    return (isinstance(expected, dict) and pins <= expected.keys() and expected['native_identity'].get('instance')
            and m.get('fleet_launch') is True and m.get('start_acknowledged') is True
            and all(_matches(m, key, value) for key, value in expected.items()))


def close_finished(directory, expected):
    """Supervise a first close only. An existing receipt belongs to cleanup_reviewed."""
    return close(SimpleNamespace(directory=directory, review=None, resumable=False), expected=expected or {})


def cleanup_reviewed(directory, expected):
    """Recover an already approved exact dispatch. Never create or revise a review."""
    from . import team_exit
    app = LocalApplication()
    try:
        directory = Path(directory)
        team_exit._select(directory)
        name = directory.name + '.close.json'
        with team_case.case_lock(directory.parent):
            require(not team_exit.active_holds(directory), 'Exit/close is on hold. Wait for every issuing leader to release it.')
            require(os.path.lexists(directory.parent / name),
                    'No durable review exists. Review the exact stopped worker independently with maven-fleet close.')
            receipt = read_private(directory.parent / name)
            m = receipt['manifest']
            require(_dispatch_matches(m, expected) and receipt.get('approval_sha256')
                    and receipt.get('phase') in ('cleanup', 'purging', 'closed') and not receipt.get('disposition'),
                    'Preserve the evidence. Inspect the original dispatch, acknowledged launch and approved close receipt.')
            return _finish(directory, receipt, app, name)
    except _FAILURES as exc:
        return {'status': 'incomplete', 'next_action': str(exc) if isinstance(exc, (Incomplete, team_case.TeamInputError, team_work.EvidenceError))
                else 'Inspect the exact approved worker, holds, terminal, native sessions and private receipt. Retry close after recovery.'}
    finally:
        app.close()


def close(args, *, expected=None):
    upgrade = getattr(args, 'upgrade_review', None)
    shadow = getattr(args, 'shadow', False)
    never_started = getattr(args, 'never_started', False)
    attestation = getattr(args, 'attest_unaccepted', None)
    directory = Path(args.directory)
    app = LocalApplication()
    m = None
    receipt = None
    try:
        require(directory.is_absolute() and directory == directory.resolve() and directory.parents[1].name == 'team'
                and directory.parents[2].name == '.maven', 'Select the absolute original private .maven/team/assignment/session directory.')
        receipt_name = record_uuid(directory.name) + '.close.json'
        record_uuid(directory.parent.name)
        with team_case.case_lock(directory.parent):
            from .team_exit import active_holds
            if expected is not None and os.path.lexists(directory.parent / receipt_name):
                return None
            require(not active_holds(directory), 'Exit/close is on hold. Preserve this assignment until each issuing leader releases its hold.')
            if upgrade is not None:
                require(upgrade and not (shadow or never_started or attestation or args.resumable or args.review
                                         or args.reason or args.next_step or is_worker()),
                        'Supply only the original independent leader review for one stopped omp worker.')
                receipt = read_private(directory.parent / receipt_name)
                m = _binding(directory, app, receipt)
                require(not _agy(m) and m.get('fleet_launch') is True and m.get('start_acknowledged') is True
                        and m.get('native_identity', {}).get('instance') and os.environ.get('HC_TERMINAL_ID') != m['terminal']
                        and receipt['phase'] == 'cleanup' and 'approval_sha256' not in receipt
                        and not receipt.get('disposition') and not receipt.get('review_pending')
                        and m['state'] in ('ready', 'incomplete') and receipt['verdict'] == 'complete'
                        and worker_hold(m['home'], m['machine'], m['project_id'], m['assignment_id'],
                                        m['session_id'], m['number']) in ('active', 'incomplete'),
                        'Only a complete, previously reviewed legacy omp dispatch can be upgraded.')
                with team_case.case_lock(directory):
                    require(team_case.load_case(directory) == m, 'The previously reviewed launch changed; retain its evidence.')
                    _task(app, m, closing=True)
                    revised = _review(directory, m, app, upgrade, legacy=receipt)
                    require(read_private(directory.parent / receipt_name) == receipt,
                            'The prior review changed during inspection. Do not replace it.')
                    team_case.private_write(directory.parent, receipt_name, revised)
                # No deletion in this command. Normal supervision independently
                # rechecks the bound dispatch, all pins, leases and terminal.
                return {'status': 'cleanup_pending', 'review_sha256': revised['review_sha256'],
                        'next_action': 'Return to the original leader for verified native cleanup.'}
            if shadow:
                require(not (never_started or attestation or args.resumable or args.review or args.reason or args.next_step),
                        'Use --shadow separately from review, resume and handback modes.')
                require(not os.path.lexists(directory.parent / receipt_name),
                        'A durable disposition already exists. Preserve the reviewed evidence; do not replace it with a preview.')
                with team_case.case_lock(directory):
                    m = team_case.load_case(directory)
                    _task(app, m, closing=True)
                    return _review(directory, m, app, None, shadow=True)
            if os.path.lexists(directory.parent / receipt_name):
                receipt = read_private(directory.parent / receipt_name)
                require(not is_worker() and os.environ.get('HC_TERMINAL_ID') != receipt['manifest'].get('terminal'),
                        'Use an independent leader to recover the existing close disposition.')
                require(not args.resumable, 'Cleanup is already recorded; preserve the original reviewed evidence.')
                require(receipt.get('phase') != 'abandoned',
                        'This assignment was retired without reconciliation. Keep its evidence; do not run cleanup.')
                if receipt.get('disposition') == 'never_started':
                    require(not args.review and not args.resumable, 'Retry the retained never-started handback without other close modes.')
                    return _never_started(directory, app, receipt_name, receipt, attestation)
                require(not never_started and not attestation, 'Finish the existing regular close review without changing disposition.')
                if args.review:
                    # Only supersede a review while every original session and artifact still exists.
                    _binding(directory, app, receipt)
                    require(receipt['phase'] == 'cleanup', 'Partial purge cannot be re-reviewed; recover from the durable receipt.')
                    with team_case.case_lock(directory):
                        require(all((directory / name).is_dir() if name.endswith('/') else (directory / name).is_file()
                                    for name in receipt['native'])
                                and all((directory / name).is_file() for name in receipt['transient']),
                                'Part of the original evidence has been removed. Do not rebaseline a partial case.')
                        current = team_case.load_case(directory)
                        _task(app, current, closing=True)
                        receipt['review_pending'] = True
                        team_case.private_write(directory.parent, receipt_name, receipt)
                        revised = _review(directory, current, app, args.review)
                        require(receipt['sessions'].items() <= revised['sessions'].items(),
                                'One of the originally reviewed native session identities changed; retain the case.')
                        team_case.private_write(directory.parent, receipt_name, revised)
                        receipt = revised
            else:
                if never_started:
                    require(not args.review and not args.resumable and not args.reason and not args.next_step,
                            'Use --never-started separately from other close modes.')
                    return _never_started(directory, app, receipt_name, None, attestation)
                require(not attestation, 'Use a scoped attestation only with --never-started.')
                with team_case.case_lock(directory):
                    m = team_case.load_case(directory)
                    if args.resumable:
                        require(args.reason and args.reason.strip() and args.next_step and args.next_step.strip() and not args.review,
                                'Provide --reason and --next-step for a resumable assignment.')
                        require(all(isinstance(t, str) and t.isprintable() and len(t) <= 512 for t in (args.reason, args.next_step)),
                                'Use short, sanitized resume reasons and next steps, not source material.')
                        require(team_launch.observe_terminal(m) == 'finished', 'Exit the exact worker normally before marking it resumable.')
                        verify_stopped_session(directory, m)
                        m.update(state='resumable', reason=args.reason, next_step=args.next_step)
                        reject_secrets([args.reason, args.next_step])
                        team_case.save_case(directory, m)
                        _state(m, 'resumable')
                        next_command = (_command(directory) if os.path.lexists(directory / 'report.json') else
                                        'maven-fleet resume --directory ' + shlex.quote(str(directory)))
                        return {'status': 'resumable', 'reason': args.reason, 'next_step': args.next_step, 'next_action': next_command,
                                'worker_resume_target': m['session_file'], 'worker_profile': m['profile']}
                    require(not is_worker() and os.environ.get('HC_TERMINAL_ID') != m.get('terminal'),
                            'Use an independent leader to review this worker.')
                    require(m['state'] in ('ready', 'incomplete'), 'Preserve a held or resumable worker; do not review it for cleanup.')
                    if expected is not None:
                        require(_dispatch_matches(m, expected) and m['state'] == 'ready'
                                and worker_hold(m['home'], m['machine'], m['project_id'], m['assignment_id'],
                                                m['session_id'], m['number']) == 'active',
                                'Inspect the original dispatch, acknowledged launch and exact active worker. Do not close a replacement.')
                    # An uncertain terminal or a stale dispatch must never change
                    # the worker's publishing state, even on a supervisor retry.
                    terminal = team_launch.observe_terminal(m)
                    if terminal == 'live':
                        if expected is not None:
                            return None
                        return {'status': 'incomplete', 'next_action': 'Hand back owner work, write the final journal/report and exit normally before close-out.'}
                    require(terminal == 'finished', 'Keep the exact finished worker terminal available for verified close-out.')
                    _task(app, m, closing=True)
                    try:
                        receipt = _review(directory, m, app, args.review, terminal=terminal)
                    except _FAILURES as exc:
                        action = str(exc) if isinstance(exc, (Incomplete, team_work.EvidenceError)) else 'Inspect missing, malformed or unavailable local evidence and exact lease/terminal identity; recover it before retrying.'
                        if m['state'] == 'ready':
                            m['ever_ready'] = True
                        m.update(state='incomplete', next_step=action)
                        team_case.save_case(directory, m)
                        _state(m, 'incomplete')
                        result = {'status': 'incomplete', 'next_action': action}
                        if isinstance(exc, ReviewNeeded):
                            result.update(exc.assessment)
                            result['evidence_sha256'] = exc.pin
                            result['evidence_file'] = str(directory / 'close-evidence.json')
                        return result
                    team_case.private_create(directory.parent, receipt_name, receipt)
            try:
                return _finish(directory, receipt, app, receipt_name)
            except _FAILURES as exc:
                if receipt['phase'] != 'closed':
                    _binding(directory, app, receipt)
                    receipt['next_action'] = str(exc) if isinstance(exc, Incomplete) else 'Inspect the held case and interrupted cleanup. Retry the same close command after recovering exact evidence.'
                    team_case.private_write(directory.parent, receipt_name, receipt)
                raise
    except _FAILURES as exc:
        if isinstance(exc, ReviewNeeded):
            return {'status': 'incomplete', **exc.assessment, 'next_action': str(exc), 'evidence_sha256': exc.pin, 'evidence_file': str(directory / 'close-evidence.json')}
        action = str(exc) if isinstance(exc, (Incomplete, team_work.EvidenceError, team_case.TeamInputError)) else 'Inspect the original binding, held worker number, private case and durable receipt; fix the unavailable evidence and retry the same close command.'
        if shadow:
            return {'status': 'incomplete', 'exceptions': ['evidence_unavailable'], 'next_action': action}
        if (never_started or isinstance(receipt, dict) and receipt.get('disposition') == 'never_started') and _HAND_BACK not in action:
            action += _HAND_BACK
        return {'status': 'incomplete', 'next_action': action}
    finally:
        app.close()


def register(subparsers):
    parser = subparsers.add_parser('abandon', help='Retire one stopped incomplete worker without reconciling or deleting evidence.')
    parser.add_argument('--directory', required=True)
    parser.add_argument('--reason', required=True)
    parser.set_defaults(run=_abandon)
    parser = subparsers.add_parser('close', help='Generate the close review for one local assignment, or retain it for resume.')
    parser.add_argument('--directory', required=True)
    parser.add_argument('--shadow', action='store_true', help='Preview exceptions without closing. Only a finished worker gets a private review template.')
    parser.add_argument('--review', help='Private leader review resolving exceptions in the current close-evidence.json review_template.')
    parser.add_argument('--upgrade-review', metavar='FILE', help='Revalidate the exact original legacy omp review without deleting anything.')
    parser.add_argument('--never-started', action='store_true', help='Retain and hand back an exact stopped, never-ready assignment.')
    parser.add_argument('--attest-unaccepted', metavar='SHA256', help='Leader reviewed this pinned launch: no successful hello/ready or assignment work accepted.')
    parser.add_argument('--resumable', action='store_true')
    parser.add_argument('--reason')
    parser.add_argument('--next-step')
    parser.set_defaults(run=close)
