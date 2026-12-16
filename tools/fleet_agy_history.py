"""Private projection of authenticated Antigravity CLI hooks, not an OMP transcript.

The documented transcript *path* is stable, its JSON schema isn't. Pin its bytes
incrementally and take tool identity, arguments and visible output only from the
paired native hooks. lastUserInput is neither attribution nor an interaction ID.
"""
from contextlib import contextmanager
import fcntl
import hashlib
import os
from pathlib import Path
import re
import stat
import subprocess
from typing import NamedTuple

from . import team_case as case, team_work as work
from .coordination import bounded_lock
from .reconcile_records import digest, record_uuid
from .team_work import _require


HISTORY = 'agy-history.jsonl'
CHECKPOINT = 'agy-history.json'
_LIMIT = 16 * 1024 * 1024
_GAP = 'Antigravity history is incomplete or changed. Preserve the original conversation and private case for review.'
_LEASE = 'Verify the exact idle Antigravity conversation and every child in the original profile. Do not resume or remove anything.'


def history_path(m):
    return case.assignment_path(m['cwd'], m['assignment_id'], m['session_id']) / HISTORY


def _path(m, sid):
    return Path(m['session_dir']) / record_uuid(sid) / '.system_generated' / 'logs' / 'transcript.jsonl'


def _identity(info):
    return {'dev': info.st_dev, 'ino': info.st_ino, 'size': info.st_size}


@contextmanager
def _log(directory, m, *, create=False, write=False):
    path = history_path(m)
    _require(case._private_dir(directory) == path.parent and m['route']['harness'] == 'agy', _GAP)
    flags = os.O_NOFOLLOW | os.O_NONBLOCK | (os.O_WRONLY | os.O_APPEND if write else os.O_RDONLY)
    if create:
        flags |= os.O_CREAT
    with os.fdopen(os.open(path, flags, 0o600), 'ab' if write else 'rb') as stream, bounded_lock(
            stream.fileno(), fcntl.LOCK_EX if write else fcntl.LOCK_SH, 2, _GAP):
        info = os.fstat(stream.fileno())
        case._regular(info)
        _require(info.st_size <= work.SESSION_SCAN_LIMIT and os.path.samestat(info, path.lstat()), _GAP)
        if create and not info.st_size and not os.path.lexists(directory / CHECKPOINT):
            head = {**_identity(info), **{k: m[k] for k in work.IDS}, 'chain': '', 'files': {}}
            raw = None
        else:
            raw = case.private_bytes(directory, CHECKPOINT, 1024 * 1024)
            head = work._decode(raw)
            _require(isinstance(head, dict) and all(head[k] == v for k, v in _identity(info).items()) and
                     all(head[k] == m[k] for k in work.IDS) and isinstance(head['files'], dict), _GAP)
        yield stream, head, raw
        if not write:
            after = path.lstat()
            _require(os.path.samestat(info, after) and info.st_ctime_ns == after.st_ctime_ns, _GAP)


@contextmanager
def _transcript(path):
    case._canonical(path)
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as stream:
        info = os.fstat(stream.fileno())
        _require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and info.st_nlink == 1
                 and not info.st_mode & 0o077 and info.st_size <= work.SESSION_SCAN_LIMIT, _GAP)
        yield stream, _identity(info)
        after = path.lstat()
        _require(os.path.samestat(info, after) and info.st_ctime_ns == after.st_ctime_ns, _GAP)


def _segment(stream, end):
    remaining = end - stream.tell()
    _require(remaining > 0, _GAP)
    hashed = hashlib.sha256()
    while remaining:
        chunk = stream.read(min(remaining, 1024 * 1024))
        _require(chunk, _GAP)
        remaining -= len(chunk)
        hashed.update(chunk)
    _require(chunk.endswith(b'\n'), _GAP)
    return hashed.hexdigest()


def _advance(chain, raw):
    hashed = hashlib.sha256(chain.encode('ascii'))
    hashed.update(raw)
    return hashed.hexdigest()


def record(directory, m, payload):
    """Record a launch-bound hook and return the transcript pin at a fully idle root Stop."""
    sid, root = record_uuid(payload['conversationId']), record_uuid(payload['rootConversationId'])
    path, kind = _path(m, sid), payload['hookEventName']
    _require(work._public(payload) and payload['cwd'] == m['cwd'] and payload['transcriptPath'] == str(path)
             and root == (m.get('conversation_id') or root) and kind in ('SessionStart', 'PreToolUse', 'PostToolUse', 'Stop'), _GAP)
    event = {'conversationId': sid, 'rootConversationId': root, 'hookEventName': kind, 'launch': m.get('launch_id')}
    if kind in ('PreToolUse', 'PostToolUse'):
        call = payload['toolCall']
        step = payload['stepIdx']
        _require(work._public(call) and isinstance(call['args'], dict) and type(step) is int and step >= 0, _GAP)
        event.update(stepIdx=step, id=work._id(call['id']), name=work._id(call['name']))
        if kind == 'PreToolUse':
            event['args'] = call['args']
        else:
            _require(isinstance(payload['result'], str) and isinstance(payload.get('error', ''), str), _GAP)
            event.update(args_sha256=digest(call['args']), result=payload['result'], failed=bool(payload.get('error')))
    elif kind == 'Stop':
        _require(type(payload['fullyIdle']) is bool, _GAP)
        event['fullyIdle'] = payload['fullyIdle']
    start = kind == 'SessionStart'
    with _log(directory, m, create=start and sid == root and not m.get('prior_launch'), write=True) as (stream, head, _):
        files = head['files']
        _require(head.setdefault('root', root) == root and (sid in files or start) and (sid == root or root in files), _GAP)
        previous = files.get(sid)
        idle_pin = None
        # SessionStart can precede creation of the documented transcript file.
        if start and not previous and not os.path.lexists(path):
            files[sid] = None
        else:
            with _transcript(path) as (source, current):
                if previous:
                    _require(all(previous[k] == current[k] for k in ('dev', 'ino')) and previous['size'] <= current['size'], _GAP)
                    source.seek(previous['size'])
                if current['size'] > source.tell():
                    event['end'] = current['size']
                    event['sha256'] = _segment(source, current['size'])
                files[sid] = current
                if kind == 'Stop' and sid == root and event['fullyIdle']:
                    idle_pin = os.fstat(source.fileno())
        raw = case._json(event)
        head['size'] += len(raw)
        _require(len(raw) <= _LIMIT and head['size'] <= work.SESSION_SCAN_LIMIT, _GAP)
        head['chain'] = _advance(head['chain'], raw)
        stream.write(raw)
        stream.flush()
        os.fsync(stream.fileno())
        case.private_write(directory, CHECKPOINT, head)
        return idle_pin


def _check_files(m, files, segments, idle, *, uninvoked):
    paths = {}
    for sid, pin in files.items():
        path = _path(m, sid)
        if uninvoked and pin is None:
            # SessionStart can be the last callback, before a transcript is created.
            _require(not segments[sid] and not os.path.lexists(case._canonical(path)), _GAP)
            paths[sid] = str(path)
            continue
        with _transcript(path) as (source, current):
            _require(pin and (pin['size'] or uninvoked) and all(current[k] == pin[k] for k in ('dev', 'ino')) and
                     (current['size'] == pin['size'] or sid not in idle and current['size'] > pin['size']), _GAP)
            for end, sha in segments[sid]:
                _require(type(end) is int and end <= pin['size'] and _segment(source, end) == sha, _GAP)
            _require(source.tell() == pin['size'], _GAP)
        paths[sid] = str(path)
    return paths


def _cancelled_read(m, pre, event):
    """A declined native read may have no PostToolUse. Never infer a result."""
    if (pre['name'] != 'read_file' or pre['conversationId'] != event['conversationId']
            or pre['launch'] != event['launch'] or 'end' not in pre or 'end' not in event):
        return False
    # Only use the first row after the request, inside the next hook's
    # authenticated segment. A live, unpinned transcript tail proves nothing.
    start, end = pre['end'], event['end']
    _require(type(start) is int and type(end) is int and 0 <= start < end, _GAP)
    if end - start > _LIMIT:
        return False
    with _transcript(_path(m, pre['conversationId'])) as (source, _):
        source.seek(start)
        segment = source.read(end - start)
    if not segment.endswith(b'\n') or hashlib.sha256(segment).hexdigest() != event['sha256']:
        return False
    try:
        row = work._decode(segment[:segment.index(b'\n')])
    except work.EvidenceError:
        return False
    return (isinstance(row, dict) and type(row.get('step_index')) is int and row['step_index'] == pre['stepIdx']
            and row.get('type') == 'GENERIC' and row.get('source') == 'MODEL' and row.get('status') == 'CANCELED')


def _view(event, m):
    args = event['args']
    wrapped = event['name'] == 'call_mcp_tool' and args.get('ToolName') == 'maven_context'
    if not wrapped and event['name'] != 'mcp_maven_maven_context':
        return None
    # Antigravity adds display text to the outer call. Keep it in the
    # pre/post argument digest, not in the MCP request being validated.
    if 'toolSummary' in args:
        if not isinstance(args['toolSummary'], str):
            return 'invalid'
        args = {k: v for k, v in args.items() if k != 'toolSummary'}
    if wrapped:
        if args.keys() != {'ServerName', 'ToolName', 'Arguments'} or args['ServerName'] != 'maven':
            return 'invalid'
        args = args['Arguments']
        if isinstance(args, str):
            try:
                args = work._decode(args.encode())
            except work.EvidenceError:
                return 'invalid'
    if (not isinstance(args, dict) or args.keys() - {'cwd', 'view'} or args.get('cwd') != m['cwd']
            or args.get('view', 'full') not in ('receipt', 'full')):
        return 'invalid'
    return args.get('view', 'full')


def _result(event):
    text = event['result']
    _require(isinstance(text, str) and type(event['failed']) is bool, _GAP)
    failed = event['failed']
    if event['name'] == 'run_command':
        # A successful tool invocation may describe a failed or still running process.
        failed |= not text.startswith('Command exited with code 0.\n\nCommand output:\n')
    return {'entry_id': event['id'], 'is_error': failed, 'text': [text] if text else [], 'readback_shape': 'text'}


def _requested_children(args):
    # Native releases use both one specification and a batch of specifications.
    keys = {'TypeName', 'Role', 'Prompt'}
    if 'Subagents' in args:
        specs = args['Subagents']
        _require(isinstance(specs, list) and specs and not keys.intersection(args), _GAP)
    else:
        specs = (args,)
    _require(all(isinstance(spec, dict) and all(isinstance(spec.get(k), str) and spec[k].strip() for k in keys)
                 for spec in specs), _GAP)
    return len(specs)


class _Snapshot(NamedTuple):
    entries: dict
    pins: dict
    ids: dict
    boundary: dict
    proof: str | None


def _read(directory, m, *, session_file=None, stopped=False, review=False, required_id=None, gaps=None, uninvoked=False):
    """Verify stream continuity, including both sides of a resume, before releasing any evidence."""
    entries, segments, pending, steps = {}, {}, {}, {}
    idle, calls = set(), set()
    starts_at = None
    requested_children = 0
    proof = latest = None
    chain, hashed = '', hashlib.sha256()
    boundary = m.get('resume_boundary')
    _require(boundary or not m.get('prior_launch'), _GAP)
    with _log(directory, m) as (stream, head, checkpoint):
        root = record_uuid(head['root'])
        path = str(_path(m, root))
        _require((not m.get('conversation_id') or root == m['conversation_id']) and
                 (not m.get('session_file') or path == m['session_file']) and
                 (session_file is None or path == str(session_file)), _GAP)
        if boundary:
            _require(all(type(boundary[k]) is int for k in ('dev', 'ino', 'size')) and 0 < boundary['size'] <= head['size']
                     and all(boundary[k] == head[k] for k in ('dev', 'ino')), _GAP)
        for raw in iter(lambda: stream.readline(_LIMIT + 1), b''):
            _require(len(raw) <= _LIMIT and raw.endswith(b'\n'), _GAP)
            hashed.update(raw)
            chain = _advance(chain, raw)
            event = work._decode(raw)
            _require(isinstance(event, dict) and event['rootConversationId'] == root, _GAP)
            sid, kind = record_uuid(event['conversationId']), event['hookEventName']
            if uninvoked:
                _require(sid == root and (kind == 'SessionStart' or kind == 'Stop' and event['fullyIdle'] is True), _GAP)
            _require((sid == root or root in segments) and (sid in segments or kind == 'SessionStart'), _GAP)
            if not boundary:
                _require(event['launch'] == m.get('launch_id'), _GAP)
            if kind == 'SessionStart':
                _require(sid not in segments or sid in idle and sid == root and event['launch'] != starts_at, _GAP)
                if sid == root:
                    starts_at = event['launch']
                segments.setdefault(sid, [])
            if 'end' in event:
                if len(pending) == 1 and kind in ('PreToolUse', 'Stop'):
                    key, pre = next(iter(pending.items()))
                    if _cancelled_read(m, pre, event):
                        del pending[key]
                        # Retain the unanswered call for independent close review,
                        # but never offer it as an operation for worker testimony.
                        if not review:
                            del entries[key]
                segments[sid].append((event['end'], event['sha256']))
            idle.discard(sid)
            if kind == 'Stop':
                _require(type(event['fullyIdle']) is bool, _GAP)
                if event['fullyIdle']:
                    _require(not any(e['conversationId'] == sid for e in pending.values()), _GAP)
                    idle.add(sid)
            elif kind in ('PreToolUse', 'PostToolUse'):
                ident, name, step = work._id(event['id']), work._id(event['name']), event['stepIdx']
                _require(type(step) is int and step >= 0, _GAP)
                key = sid + ':call:' + ident
                if kind == 'PreToolUse':
                    _require(ident not in calls and isinstance(event['args'], dict) and step > steps.get(sid, -1), _GAP)
                    calls.add(ident)
                    if pending and gaps is not None:
                        gaps.add('overlapping_calls')
                    steps[sid] = step
                    pending[key] = event
                    item = entries[key] = {'role': 'tool', 'operation_id': ident, 'name': name}
                    if review:
                        item['arguments'] = event['args']
                    if sid == root and not boundary and (view := _view(event, m)) is not None:
                        latest = (ident, view)
                        if required_id is None:
                            proof = None
                else:
                    pre = pending.pop(key, None)
                    _require(pre and pre['stepIdx'] == step and pre['name'] == name and pre['launch'] == event['launch']
                             and digest(pre['args']) == event['args_sha256'], _GAP)
                    result = _result(event)
                    if name == 'invoke_subagent' and not result['is_error']:
                        requested_children += _requested_children(pre['args'])
                    if review:
                        entries[key]['result'] = result
                    elif result['is_error'] or not result['text']:
                        entries[key]['uncertain'] = True
                    if (sid == root and latest and ident == latest[0] and latest[1] != 'invalid' and
                            required_id in (None, ident) and not result['is_error'] and work._context_matches(event['result'], latest[1], m)):
                        proof = ident
            else:
                _require(kind == 'SessionStart', _GAP)
                if uninvoked:
                    idle.add(root)  # Only the independently verified pre-MCP stop may lack Stop.
            if boundary and stream.tell() >= boundary['size']:
                _require(stream.tell() == boundary['size'] and hashed.hexdigest() == boundary['sha256'] and not pending
                         and idle == segments.keys(), _GAP)
                boundary = None
        _require(not boundary and root in segments and segments.keys() == head['files'].keys() and chain == head['chain'], _GAP)
        _require(not stopped or not pending and idle == segments.keys(), _GAP)
        _require(not stopped or requested_children < len(segments),
                 'Recover the Antigravity child conversation evidence before closing.')
        if not review:
            # The CLI publishing testimony can itself be the current run_command.
            # No earlier unfinished operation is an attestable journal identifier.
            _require(len(pending) <= 1 and all(e['name'] == 'run_command' and e['conversationId'] == root
                     and e['stepIdx'] == steps[root] for e in pending.values()), _GAP)
            for key in pending:
                del entries[key]
        ids = _check_files(m, head['files'], segments, idle, uninvoked=uninvoked)
        pins = {HISTORY: hashed.hexdigest(), CHECKPOINT: hashlib.sha256(checkpoint).hexdigest()}
        pin = {k: head[k] for k in ('dev', 'ino', 'size')} | {'sha256': pins[HISTORY]}
    return _Snapshot(entries, pins, ids, pin, proof)


def pin_resume_boundary(path, m):
    return _read(history_path(m).parent, m, session_file=path, stopped=True).boundary


def worker_context(path, m, required_id=None):
    proof = _read(history_path(m).parent, m, session_file=path, required_id=required_id).proof
    _require(proof, 'Call the assigned maven_context MCP tool with the exact project cwd and view="receipt" in Antigravity, then rerun maven-fleet hello.')
    return proof


def journal_operations(path, m):
    entries = _read(history_path(m).parent, m, session_file=path).entries
    for key, item in entries.items():
        if key.startswith(m['conversation_id'] + ':'):
            yield item['operation_id'], 'tool', item['name']


def verify_operation(path, m, doc):
    entries = _read(history_path(m).parent, m, session_file=path).entries
    item = entries.get(m['conversation_id'] + ':call:' + doc['operation_id'])
    _require(item, 'Use an exact completed root tool operation from maven-fleet journal-ids, not a child, prompt or result.')
    _require(doc['status'] != 'confirmed' or not item.get('uncertain'),
             'A failed or empty tool result cannot confirm an effect. Report attempted or unknown and retain a protected readback.')


def _uninvoked(directory, m, proof):
    _require(directory == history_path(m).parent and not any(m.get(k) for k in
             ('prior_launch', 'resume_boundary', 'conversation_id', 'session_file', 'start_acknowledged', 'ever_ready')), _GAP)
    root = proof['conversation_id']
    if root is None:
        _require(proof['session_file'] is None and not any(os.path.lexists(directory / name) for name in (HISTORY, CHECKPOINT))
                 and not _inventory(m), 'No unique pre-invocation conversation proof. Retain the original launch and profile.')
        return {}, {}, {}
    _require(proof['session_file'] == str(_path(m, root)), _GAP)
    snapshot = _read(directory, m, session_file=proof['session_file'], stopped=True, uninvoked=True)
    _idle_tree(m, root, {root}, _inventory(m))
    return {}, snapshot.pins, snapshot.ids


def native(directory, m, *, pre_hello=False, live_preview=False, gaps=None):
    if pre_hello:
        from .fleet_agy import verify_uninvoked
        _require(not live_preview, _GAP)
        proof = verify_uninvoked(m)
        if proof is not None:
            return _uninvoked(directory, m, proof)
    _require(pre_hello or m.get('conversation_id') and m.get('session_file'), _GAP)
    snapshot = _read(directory, m, stopped=not live_preview, review=True, gaps=gaps)
    _require(snapshot.entries or pre_hello, _GAP)
    if gaps is not None:
        gaps.add('opaque_history')  # Tool-only evidence never earns automatic owner-interaction review.
    if not live_preview:
        lease(m, list(snapshot.ids))
    return snapshot.entries, snapshot.pins, snapshot.ids


def _probe(m, *args):
    from .fleet_agy import _binary, native_environment
    env = native_environment(m)
    proc = subprocess.run([_binary(m), 'conversations', *args], cwd=m['cwd'], env=env,
                          stdin=subprocess.DEVNULL, capture_output=True, timeout=15, check=False)
    _require(proc.returncode == 0 and not proc.stderr and len(proc.stdout) <= _LIMIT, _LEASE)
    return [line for line in proc.stdout.decode('utf-8').splitlines() if line.strip()]


_ROW = r'([0-9a-f-]{36})\s+\d+(?:\.\d+)?\s*(?:[KMGT]i?)?B\s+\d{4}-\d{2}-\d{2} \d{2}:\d{2}\s+'


def _inventory(m):
    lines = _probe(m, 'list', '--limit', '0')
    count = lines and re.fullmatch(r'Saved conversations: (\d+)(?: \(total [^()]+\))?', lines[0])
    _require(count, _LEASE)
    if not int(count[1]) and len(lines) == 1:
        return {}
    _require(len(lines) >= 2 and lines[1].split() == ['ID', 'SIZE', 'MODIFIED', 'STATUS', 'TITLE'], _LEASE)
    result = {}
    for line in lines[2:]:
        row = re.fullmatch(_ROW + r'(idle|active)(?:\s+.*)?', line)
        _require(row and row[1] not in result, _LEASE)
        result[record_uuid(row[1])] = row[2]
    _require(int(count[1]) == len(result), _LEASE)
    return result


def _tree(m, root, expected):
    # The supported dry run, unlike list, identifies the entire native subtree.
    lines = _probe(m, 'clean', '--dry-run', root)
    _require(len(lines) == len(expected) + 3 and re.fullmatch(
        rf'Matched 1 main conversation\(s\) and {len(expected) - 1} subagent\(s\) to delete \(.+ on disk\):', lines[0])
        and lines[1].split() == ['ID', 'SIZE', 'MODIFIED', 'ROLE', 'TITLE']
        and lines[-1] == 'Dry run only; no changes made.', _LEASE)
    found = set()
    for line in lines[2:-1]:
        row = re.fullmatch(r'[ │├└─]*' + _ROW + r'(main|subagent)(?:\s+.*)?', line)
        _require(row and row[1] not in found and row[2] == ('main' if row[1] == root else 'subagent'), _LEASE)
        found.add(row[1])
    _require(found == expected, _LEASE)


def _idle_tree(m, root, expected, inventory):
    # Some inventories list only mains. An active descendant excludes its
    # entire subtree from clean, so insist on the complete dry-run tree too.
    _require(inventory.get(root) == 'idle' and all(inventory.get(sid, 'idle') == 'idle' for sid in expected), _LEASE)
    _tree(m, root, expected)


def _status(m, ids, *, allow_deleted):
    from .fleet_agy import verify_record
    proof = verify_record(m)
    root = record_uuid(proof['conversation_id'])
    _require(root == (m.get('conversation_id') or root) and proof['session_file'] == str(_path(m, root)), _LEASE)
    expected = {record_uuid(sid) for sid in ids}
    _require(len(expected) == len(ids), _LEASE)
    recorded = set(case.private_read(history_path(m).parent, CHECKPOINT)['files'])
    if expected == {m['session_id']} and not allow_deleted:
        # The initial leader probe knows only the logical Fleet UUID.
        expected = recorded
    _require(root in expected and expected == recorded, _LEASE)
    inventory = _inventory(m)
    if allow_deleted:
        _require(expected == {root}, 'Retain the reviewed Antigravity tree. The native list can omit children; '
                 'it cannot independently confirm removal of every descendant. Do not delete or replay work.')
        if root not in inventory:
            return True
    _idle_tree(m, root, expected, inventory)
    return False


def lease(m, ids):
    """Require positive idle status, not merely absence from a list of active sessions."""
    _status(m, ids, allow_deleted=False)


def deleted(m, ids):
    """Only a reviewed single conversation has unambiguous native absence readback."""
    return _status(m, ids, allow_deleted=True)
