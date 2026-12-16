"""Worker startup handshake and read-only check-in for the exact Fleet case."""
from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
import re
import shlex
import shutil
import stat
import subprocess
import time

from tools import team_case as case
from tools.address_names import canonical_name, machine_id
from tools.coordination import CoordinationBusy
from tools.memory.validation import MemoryError as InvalidJSON, decode_json, reject_secrets
from tools.project import instance_home
from tools.reconcile import select_project
from tools.reconcile_records import record_uuid
from tools.team_launch import CollectiveError, is_agy, required_clis

DOC_LIMIT = 64 * 1024
SESSION_LINE_LIMIT = 2 * 1024 * 1024
SESSION_SCAN_LIMIT = 512 * 1024 * 1024
IDS = ('project_id', 'assignment_id', 'session_id')
BASE = {'schema', *IDS}
CONTEXT_TOOLS = ('mcp__maven_context', 'mcp__maven_maven_context', 'maven_context')


class EvidenceError(ValueError):
    """A fixed, content-free instruction suitable to return to the caller."""


def _require(ok, message='Invalid worker startup data. Check the exact assignment.'):
    if not ok:
        raise EvidenceError(message)


def _fields(doc, required, optional=()):
    _require(isinstance(doc, dict), 'Expected one JSON object, not an array, string or JSONL stream.')
    missing = required - doc.keys()
    if missing:
        raise EvidenceError('Missing required fields: ' + ', '.join(sorted(missing)) + '.')
    allowed = required.union(optional)
    if not doc.keys() <= allowed:
        # Keys, like values, may contain confidential text. List only our own schema names.
        raise EvidenceError('Unexpected fields. Allowed fields: ' + ', '.join(sorted(allowed)) + '.')


def _decode(raw):
    try:
        return decode_json(raw.decode('utf-8'))
    except (InvalidJSON, UnicodeError, RecursionError):
        raise EvidenceError('Expected bounded UTF-8 JSON with no duplicate fields.') from None


def _uuid(value, field='ID'):
    try:
        return record_uuid(value)
    except ValueError:
        raise EvidenceError(f'{field} must be a full lowercase hyphenated UUID, not a name, prefix or tool-call ID.') from None


def _base(doc, m):
    _require(type(doc['schema']) is int and doc['schema'] == 1, 'Set schema to the integer 1.')
    for key in IDS:
        _require(_uuid(doc[key], key) == m[key], f'{key} must match this assignment manifest exactly.')
    try:
        reject_secrets(doc)
    except InvalidJSON:
        raise EvidenceError('Credential-shaped material is not allowed in worker hello.') from None


def _id(value):
    _require(isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:|@-]{0,191}', value),
             'Invalid native context call ID.')
    return value


def _missing_clis(resolved, manifest):
    # Validate paths reported by the worker, not the reader's (possibly remote) filesystem.
    # An assignment predating CLI pins can still have a historical PATH receipt.
    unpinned = 'required_clis' not in manifest
    names = required_clis(manifest, fleet=unpinned and isinstance(resolved, dict) and 'maven-team' not in resolved)
    _require(isinstance(resolved, dict) and resolved.keys() <= set(names) and
             all(isinstance(path, str) and path.isprintable() and Path(path).is_absolute()
                 and Path(path).name == name for name, path in resolved.items()),
             'The worker CLI check must identify the absolute executable path for each resolved command.')
    return [name for name in names if name not in resolved]


def path_blocked(manifest):
    """A failed current PATH observation supersedes any earlier successful hello."""
    if 'worker_path_blocked' not in manifest:
        return None
    check = manifest['worker_path_blocked']
    _fields(check, {'resolved_clis', 'missing_clis'})
    _require(check['missing_clis'] and check['missing_clis'] == _missing_clis(check['resolved_clis'], manifest))
    try:
        reject_secrets([*check['missing_clis'], *check['resolved_clis'].values()])
    except InvalidJSON:
        raise EvidenceError('Credential-shaped material is not allowed in the worker CLI check.') from None
    return {**{k: manifest[k] for k in IDS}, 'status': 'blocked', 'error': 'worker_clis_missing', **check,
            'next_action': 'Make the missing executables available on PATH in the assigned worker shell, '
                           'then rerun maven-fleet hello in that terminal.'}


def _worker_paths(manifest):
    path = os.environ.get('PATH', '')  # Never substitute the leader's PATH or a platform default.
    resolved, missing = {}, []
    for name in required_clis(manifest, fleet='required_clis' not in manifest):
        found = shutil.which(name, path=path)
        if found is None:
            missing.append(name)
        else:
            resolved[name] = str(Path(found).absolute())
    return resolved, missing


def validate_hello(doc, m):
    keys = ('machine', 'profile', 'cwd', 'terminal')
    if is_agy(m):
        keys += ('conversation_id',)
        _uuid(m.get('conversation_id'), 'conversation_id')
    _fields(doc, BASE | {*keys, 'observed_name', 'session_file', 'role', 'context_call_id', 'brief_sha256'}, {'resolved_clis'})
    _require(isinstance(doc['brief_sha256'], str) and re.fullmatch('[0-9a-f]{64}', doc['brief_sha256'])
             and doc['brief_sha256'] == m['brief_sha256'], 'Worker hello does not bind the recorded assignment brief.')
    _require(isinstance(doc['terminal'], str) and re.fullmatch(r't[0-9a-z]+', doc['terminal'])
             and machine_id(doc['profile']) == doc['profile'] and machine_id(doc['machine']) == doc['machine'])
    _require(all(doc[k] == m[k] for k in keys) and doc['role'] == 'worker'
             and (doc['observed_name'] == m['name'] or doc['observed_name'] is None and m.get('native_identity'))
             and isinstance(doc['session_file'], str) and Path(doc['session_file']).is_absolute()
             and (not m.get('session_file') or doc['session_file'] == m['session_file']))
    _id(doc['context_call_id'])
    if m.get('fleet_launch') or 'required_clis' in m or 'resolved_clis' in doc:
        _require(not _missing_clis(doc.get('resolved_clis'), m), 'Worker hello lacks a required CLI path.')
        # Executable names (e.g. passwd) are data, not credential field names.
        _base({**doc, 'resolved_clis': list(doc['resolved_clis'].values())}, m)
    else:
        _base(doc, m)
    return doc


def _read_hello(directory):
    try:
        doc = _decode(case.private_bytes(directory, 'hello.json', DOC_LIMIT))
    except FileNotFoundError:
        return None
    _require(isinstance(doc, dict), 'Worker hello must be a JSON object.')
    return doc


def _scope(directory, m):
    _require(hashlib.sha256(case.private_bytes(directory, 'brief.md', DOC_LIMIT)).hexdigest() == m['brief_sha256'],
             'The staged assignment scope changed. Have the leader inspect the original case before starting.')


def _prior_hello(m):
    prior = m['prior_launch']
    # The task retains its original CLI pin. Apply the launch version and process
    # identity of the worker that actually supplied this receipt, not its successor's.
    return validate_hello(prior['hello'], {**m, 'terminal': prior['terminal'],
                           'fleet_launch': prior.get('fleet_launch'), 'native_identity': prior.get('native_identity')})


def _current_hello(doc, manifest):
    if doc is None or 'worker_path_blocked' in manifest:
        return None
    if 'resume_boundary' in manifest and doc == _prior_hello(manifest):
        return None  # This hello belongs to the previous launch.
    return validate_hello(doc, manifest)


def _public(block):
    return (isinstance(block, dict) and block.get('channel') in (None, 'commentary', 'final')
            and not block.get('hidden') and block.get('visibility') in (None, 'public'))


def _context_request(block, m):
    """None for unrelated calls, 'invalid' for a context call that cannot prove this scope."""
    name, args = block.get('name'), block.get('arguments')
    if not isinstance(args, dict):
        return 'invalid' if name in CONTEXT_TOOLS else None
    cwd = m['cwd']
    if name in CONTEXT_TOOLS:
        view = args.get('view', 'full')
        if (args.keys() <= {'cwd', 'session_id', 'view'} and args.get('cwd') == cwd and
                args.get('session_id', m['session_id']) == m['session_id'] and view in ('full', 'receipt')):
            return view
        return 'invalid'
    # Match the standalone bridge command, never a filter, wrapper or pasted output.
    command = args.get('command')
    if name != 'bash' or not isinstance(command, str) or not command.startswith('mcp__maven_context '):
        return None
    exact = 'mcp__maven_context ' + shlex.quote(cwd)
    if (args.keys() <= {'i', 'command', 'async', 'pty', 'name', 'ready', 'notify', 'timeout'} and
            not any(args.get(k) for k in ('async', 'pty', 'name', 'ready'))):
        command = command.removesuffix(' --session-id ' + m['session_id'])
        if command == exact or command == exact + ' --view full':
            return 'full'
        if command == exact + ' --view receipt':
            return 'receipt'
    return 'invalid'


@contextmanager
def _session_stream(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(fd)
        _require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and info.st_nlink == 1
                 and not info.st_mode & 0o077, 'Cannot inspect an owner-private worker session file.')

        def header_line():
            raw = stream.readline(DOC_LIMIT + 1)
            _require(len(raw) <= DOC_LIMIT and raw.endswith(b'\n'), 'The session header is missing or partial.')
            row = _decode(raw)
            _require(isinstance(row, dict))
            return row

        start = 0
        header = header_line()
        if header.get('type') == 'title':
            # This fixed OMP slot may change on resume. The session header and
            # every subsequent pre-resume byte remain in the pinned prefix.
            start = stream.tell()
            _require(start == 256 and header.get('v') == 1, 'Unsupported OMP title slot.')
            header = header_line()
        _require(header.get('type') == 'session', 'Native worker session header is missing.')
        yield stream, info, start, header


def _prefix(stream, start, size):
    _require(type(size) is int and stream.tell() <= size <= SESSION_SCAN_LIMIT,
             'Resume needs a bounded, complete prior session prefix.')
    stream.seek(start)
    remaining = size - start
    hashed = hashlib.sha256()
    while remaining:
        chunk = stream.read(min(remaining, 1024 * 1024))
        _require(chunk, 'The prior session was truncated.')
        hashed.update(chunk)
        remaining -= len(chunk)
    _require(chunk.endswith(b'\n'), 'The prior session did not end on a complete JSONL line.')
    return hashed.hexdigest()


def pin_resume_boundary(path):
    """Pin the pre-resume OMP EOF so only a fresh context receipt can release startup."""
    with _session_stream(path) as (stream, info, start, _):
        sha = _prefix(stream, start, info.st_size)
        after = os.fstat(stream.fileno())
        _require((info.st_size, info.st_ctime_ns) == (after.st_size, after.st_ctime_ns),
                 'Prior worker session changed while its resume boundary was being pinned.')
        return {'size': info.st_size, 'dev': info.st_dev, 'ino': info.st_ino, 'sha256': sha}


def _session_rows(stream, end, *, line_limit=SESSION_LINE_LIMIT):
    """Read the snapshot in bounded pieces; an oversized row cannot prove a context result."""
    pos = stream.tell()
    limit = pos + SESSION_SCAN_LIMIT
    opaque = False
    while pos < end:
        line = stream.readline(min(line_limit + 1, end - pos))
        pos += len(line)
        _require(pos <= limit, 'Worker session exceeds the bounded inspection limit.')
        if not line.endswith(b'\n'):
            _require(line and pos < end, 'Worker session has a partial record.')
            opaque = True
        elif opaque or len(line) > line_limit:
            opaque = False
            yield None
        else:
            row = _decode(line)
            _require(isinstance(row, dict))
            yield row


def _context_matches(text, view, m):
    try:
        result = decode_json(text)
    except InvalidJSON:
        # OMP can include an elision marker and a human-readable artifact footer.
        # Never reconstruct the JSON, follow the artifact, or accept a partial projection.
        return False
    if (not isinstance(result, dict) or result.get('status') not in ('consulted', 'partial') or
            result.get('team_role') != 'worker'):
        return False
    if view == 'receipt':
        return (result.get('project_id') == m['project_id'] and
                result.get('root_sha256') == hashlib.sha256(m['cwd'].encode()).hexdigest())
    active = result.get('active')
    return isinstance(active, dict) and active.get('project_id') == m['project_id'] and active.get('root') == m['cwd']


_RECEIPT_RECOVERY = ('In the assigned worker connection call maven_context with the exact project cwd and view="receipt" '
                     '(bash: mcp__maven_context <shell-quoted-project-root> --view receipt, with no pipe or wrapper), '
                     'then rerun maven-fleet hello in that terminal.')


def _worker_context(path, m, required_id=None):
    """Project only the correlated public tool result; never retain text or thinking blocks."""
    if is_agy(m):
        from . import fleet_agy
        return fleet_agy.worker_context(path, m, required_id)
    from tools.team_launch import same_cwd
    with _session_stream(path) as (stream, info, start, header):
        _require(header.get('version') == 3 and header.get('id') == m['session_id'] and
                 same_cwd(header.get('cwd'), m['cwd']) and not header.get('parentSession'),
                 'Session header does not match this assignment.')
        if 'resume_boundary' in m:
            boundary = m['resume_boundary']
            _fields(boundary, {'size', 'dev', 'ino', 'sha256'})
            _require(type(boundary['dev']) is int and type(boundary['ino']) is int and type(boundary['size']) is int
                     and (info.st_dev, info.st_ino) == (boundary['dev'], boundary['ino'])
                     and info.st_size >= boundary['size'], 'Prior session file identity or length changed.')
            _require(_prefix(stream, start, boundary['size']) == boundary['sha256'],
                     'The prior session prefix changed; do not accept a resumed hello.')
            # The stream is at the exact pre-resume EOF. No earlier call or
            # result, even half of a matching pair, can attest the new worker.
        elif m.get('prior_launch'):
            raise EvidenceError('The resumed launch has no pinned transcript boundary.')
        # A pinned verification stops at the original receipt, not subsequent work.
        call = proof = None
        seen_calls = set()
        for entry in _session_rows(stream, info.st_size):
            if entry is None:
                call = proof = None  # An uninspected row could contain a newer or conflicting call.
                continue
            _require(entry.get('type') != 'session', 'Context receipt is not from the selected native root session.')
            if entry.get('type') != 'message' or not _public(entry):
                continue
            msg = entry.get('message')
            _require(isinstance(msg, dict))
            if not _public(msg):
                continue
            if msg.get('role') == 'assistant' and isinstance(msg.get('content'), list):
                for block in msg['content']:
                    if not _public(block) or block.get('type') != 'toolCall':
                        continue
                    ident = block.get('id')
                    if isinstance(ident, str) and 0 < len(ident) <= 192:
                        if ident in seen_calls:
                            call = proof = None  # A result with this ID cannot distinguish the two commands.
                            continue
                        seen_calls.add(ident)
                    view = _context_request(block, m)
                    if view is not None:
                        call = None if view == 'invalid' else (_id(block.get('id')), block['name'], view)
                        proof = None
            elif msg.get('role') == 'toolResult' and call and (msg.get('toolCallId'), msg.get('toolName')) == call[:2]:
                call_id, _, view = call
                call = None
                content = msg.get('content')
                if msg.get('isError') is not False or not isinstance(content, list) or len(content) != 1:
                    continue
                block = content[0]
                if not _public(block) or block.get('type') != 'text' or not isinstance(block.get('text'), str):
                    continue
                if _context_matches(block['text'], view, m):
                    proof = call_id
                    if proof == required_id:
                        return proof  # Do not inspect the worker's subsequent conversation.
    _require(proof is not None, _RECEIPT_RECOVERY)
    return proof


def verify_context(manifest, session_file, context_call_id):
    """Check a pinned hello against the session file independently observed by the leader."""
    _require(_worker_context(session_file, manifest, _id(context_call_id)) == context_call_id,
             'Hello does not identify a successful worker context result in this session.')


def _worker_environment(directory):
    terminal = os.environ.get('HC_TERMINAL_ID')
    _require(os.environ.get('MAVEN_ROLE') == 'worker' and os.environ.get('MAVEN_TEAM_DIRECTORY') == str(directory)
             and terminal and re.fullmatch(r't[0-9a-z]+', terminal),
             'Run this inside the assigned worker terminal with its launch environment.')
    return terminal


def _worker_terminal(directory, m):
    _require(_worker_environment(directory) == m.get('terminal'),
             'Run this inside the assigned worker terminal with its launch environment.')


_LIVE_RECOVERY = ('Cannot verify the live worker terminal, native session and caller. Have the leader inspect '
                  'maven-fleet status for this case; do not start from another process or terminal.')
_BUSY_RECOVERY = ('The Fleet case or project lock is busy. Rerun the same startup or check-in command '
                  'when the lock clears; do not restart the work.')
_ALREADY_STARTED = ('This launch already acknowledged release. Check maven-fleet status and checkin with the leader '
                    'before continuing in this worker. Do not restart the brief or repeat any work.')


def _same_launch(launch, current):
    fields = (*IDS, 'machine', 'profile', 'cwd', 'name', 'brief_sha256', 'required_clis', 'fleet_launch',
              'launch_id', 'launch_argv', 'resume_boundary', 'route', 'session_dir', 'worker_agy')
    if launch['state'] != 'launching' or launch.get('terminal') is not None:
        fields += ('terminal', 'terminal_created_at')
    _require(all(current.get(k) == launch.get(k) for k in fields) and
             all(not launch.get(k) or current.get(k) == launch[k] for k in ('native_identity', 'session_file', 'conversation_id')),
             'Worker launch changed during verification. Do not start work from this terminal.')


def _worker_case(directory, launch=None, *, startup_deadline=None):
    m = case.load_case(directory)
    if startup_deadline is not None and m['state'] == 'launching' and m.get('terminal') is None:
        # The process can start before the leader records (or recovers) terminal.run.
        # Observe only this intent; never claim a terminal from the worker's environment.
        _worker_environment(directory)
        launch = m
        while m['state'] == 'launching' and m.get('terminal') is None:
            remaining = startup_deadline - time.monotonic()
            _require(remaining > 0, 'No terminal receipt yet. Have the leader recover this launch with maven-fleet status, '
                     'then repeat hello --wait-ready in this worker. Do not begin work or launch another worker.')
            time.sleep(min(remaining, 0.5))
            m = case.private_read(directory, 'manifest.json')
            _same_launch(launch, m)
        m = case.load_case(directory)
    if launch is not None:
        _same_launch(launch, m)
    _worker_terminal(directory, m)
    _require(m['state'] in ('launched', 'ready'), 'Check launch status before starting this worker.')
    _scope(directory, m)
    return m


def _observed_identity(m, obs):
    if is_agy(m):
        _require(m.get('fleet_launch') and (not m.get('conversation_id') or m['conversation_id'] == obs['conversation_id']),
                 _LIVE_RECOVERY)
        _uuid(obs['conversation_id'], 'conversation_id')
    _require(obs['terminal'] == m['terminal'] and (not m.get('session_file') or obs['session_file'] == m['session_file'])
             and (obs['observed_name'] == m['name'] or obs['observed_name'] is None and m.get('fleet_launch')),
             _LIVE_RECOVERY)
    if not m.get('fleet_launch') and not m.get('native_identity'):
        return None  # A legacy grant cannot manufacture a native instance pin.
    identity = {k: obs[k] for k in ('pid', 'start', 'instance')}
    _require(all(identity.values()) and (not m.get('native_identity') or m['native_identity'] == identity), _LIVE_RECOVERY)
    return identity


def _save_hello(directory, m, obs, context_call_id, resolved):
    identity = _observed_identity(m, obs)
    previous = _read_hello(directory)
    prior = _prior_hello(m) if 'resume_boundary' in m else None
    doc = {**{k: m[k] for k in (*IDS, 'machine', 'profile', 'cwd', 'brief_sha256')}, 'schema': 1, 'role': 'worker',
           **{k: obs[k] for k in ('observed_name', 'terminal', 'session_file')},
           'context_call_id': context_call_id, 'resolved_clis': resolved}
    if is_agy(m):
        doc['conversation_id'] = obs['conversation_id']
    if previous is None:
        _require(prior is None, 'The pinned prior hello is missing. Preserve the original case.')
    elif previous == prior:
        _require(prior['context_call_id'] != context_call_id, 'Resumed worker reused an old context call ID.')
    else:
        validate_hello(previous, m)
        _require(previous['session_file'] == doc['session_file'], 'Existing hello identifies a different native session.')
        # A grant appearing or disappearing later does not change the original observation.
        doc['observed_name'] = previous['observed_name']
    pin = identity is not None and not m.get('native_identity')
    if pin:
        m['native_identity'] = identity
    if is_agy(m) and (not m.get('conversation_id') or not m.get('session_file')):
        m.update(conversation_id=doc['conversation_id'], session_file=doc['session_file'])
        pin = True
    validate_hello(doc, m)
    _require(len(case._json(doc)) <= DOC_LIMIT, 'Worker hello exceeds the size limit.')
    if pin:
        case.save_case(directory, m)  # A nameless hello must never precede its independently observed pin.
    if previous is None:
        case.private_create(directory, 'hello.json', doc)
    elif previous != doc:
        case.private_write(directory, 'hello.json', doc)
    if 'worker_path_blocked' in m:
        del m['worker_path_blocked']
        case.save_case(directory, m)
    return doc


def _hello(directory, *, wait_ready):
    from tools.team_launch import worker_observation
    deadline = time.monotonic() + 90 if wait_ready else None
    launch = _worker_case(directory, startup_deadline=deadline)
    _require(not wait_ready or launch.get('start_acknowledged') is not True, _ALREADY_STARTED)
    # Check before observing the terminal: the observation itself needs hc.
    resolved, missing = _worker_paths(launch)
    if missing:
        with case.case_lock(directory):
            m = _worker_case(directory, launch)
            # An accepted start is irreversible, even if a later shell loses its PATH.
            _require(m.get('start_acknowledged') is not True, _ALREADY_STARTED)
            check = {'resolved_clis': resolved, 'missing_clis': missing}
            changed = m.get('worker_path_blocked') != check or m['state'] != 'launched'
            if m['state'] == 'ready':
                m['ever_ready'] = True
            m.update(worker_path_blocked=check, state='launched')
            if changed:
                case.save_case(directory, m)
            return path_blocked(m)
    # Neither a core call nor a native context scan may stall leader release.
    try:
        obs = worker_observation(launch)
        _observed_identity(launch, obs)
    except CollectiveError as exc:
        return {'status': 'blocked', **{k: launch[k] for k in IDS}, **exc.diagnostic(directory, launch)}
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        raise EvidenceError(_LIVE_RECOVERY) from None
    scope = {**launch, 'conversation_id': obs['conversation_id']} if is_agy(launch) else launch
    context_call_id = _worker_context(obs['session_file'], scope)
    with case.case_lock(directory):
        m = _worker_case(directory, launch)
        _require(not wait_ready or m.get('start_acknowledged') is not True, _ALREADY_STARTED)
        doc = _save_hello(directory, m, obs, context_call_id, resolved)
    if wait_ready:
        return _wait_for_leader(directory, doc, launch=m, until=deadline)
    return {'status': 'hello', **{k: doc[k] for k in (*IDS, 'resolved_clis')}}


def _remote_document(route, directory, name, *, optional=False):
    result = subprocess.run(['hc', 'file', 'read', '--on', route, '--offset', '1', '--limit', '257', str(directory / name)],
                            stdin=subprocess.DEVNULL, capture_output=True, timeout=20, check=False)
    if result.returncode == 3 and optional:
        return None
    _require(not result.returncode, 'Remote check-in unavailable. Check the route and exact case on the worker machine.')
    _require(len(result.stdout) <= DOC_LIMIT and len(result.stdout.splitlines()) < 257, 'Remote startup data exceeds the read limit.')
    doc = _decode(result.stdout)
    _require(isinstance(doc, dict), 'Remote startup document must be a JSON object.')
    return doc


def _remote_checkin(args, directory):
    # File pulls have no terminal recipient or reply chain. Do not resolve human
    # names, list peers, send input, or pretend a local path is the remote case.
    _require(all((args.machine, args.observer, args.cwd, args.assignment_id, args.session_id)))
    a, s = record_uuid(args.assignment_id), record_uuid(args.session_id)
    _require(directory.parts[-4:] == ('.maven', 'team', a, s) and '..' not in directory.parts)
    home = instance_home()
    project = select_project(args.cwd, home)
    _require(project is not None, 'Select a locally bound project before checking in.')
    from tools.fleet_routes import verified_route
    route = verified_route(args.observer, args.machine)
    _require(route and route != 'self', 'No configured remote Herdr route. Check the local machine directory; do not guess an alias.')
    m = _remote_document(route, directory, 'manifest.json')
    _require(type(m.get('schema')) is int and m['schema'] == 1 and
             (m.get('project_id'), m.get('assignment_id'), m.get('session_id'), m.get('machine'), m.get('cwd')) ==
             (project['project_id'], a, s, args.machine, str(directory.parents[3])), 'Remote manifest does not match the exact selection.')
    _require(m.get('number') is not None and m.get('name') == canonical_name(m['slug'], m['nickname'], m['number']),
             'Remote manifest does not identify a canonical worker name.')
    return _checkin(directory, m, lambda name: _remote_document(route, directory, name, optional=name == 'hello.json'),
                    'herdr_file_pull')


def _checkin(directory, m, read, transport):
    blocked = path_blocked(m)
    hello = None if blocked else _current_hello(read('hello.json'), m)
    result = {**{key: m.get(key) for key in (*IDS, 'machine', 'state', 'terminal')},
              'status': 'checked_in', 'directory': str(directory), 'transport': transport,
              'session_file': hello['session_file'] if hello else m.get('session_file'),
              'start_acknowledged': m.get('start_acknowledged') is True, 'hello': hello}
    if blocked:
        return result | blocked
    if 'revival_scope' in m:
        from . import team_revival
        revival = team_revival.summary(read(team_revival.FILE), m)
        result['revival'] = {**revival, 'next_cue_at': team_revival.next_cue_at(m, revival)}
    return result


_AWAITING_LEADER_ACTION = ('Hello is saved. Ask the leader to check maven-fleet status for this directory; '
                           'repeat hello --wait-ready once in this worker. Do not start on a timeout.')


def _acknowledge(directory, m, hello, until):
    from tools.team_launch import worker_observation
    try:
        obs = worker_observation(m)
        _observed_identity(m, obs)
        _require(m['session_file'] == hello['session_file'] == obs['session_file'] and
                 m.get('observed_name') == hello['observed_name'])
        verify_context(m, obs['session_file'], hello['context_call_id'])
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        # Unlike a failed initial observation, this follows saving the hello.
        raise EvidenceError('Hello was saved, but the live session or worker context changed before release. '
                            'Do not start. Have the leader inspect maven-fleet status for this case.') from None
    try:
        with case.case_lock(directory), case.bound_case(directory, active=True) as current:
            _same_launch(m, current)
            _worker_terminal(directory, current)
            _scope(directory, current)
            _require(current.get('start_acknowledged') is not True, _ALREADY_STARTED)
            _require(current['state'] == 'ready' and current.get('observed_name') == hello['observed_name'],
                     'Leader release changed. Check maven-fleet status; do not begin work.')
            saved = _read_hello(directory)
            _require(_current_hello(saved, current) == hello, 'Worker hello changed before release. Do not begin work.')
            if time.monotonic() >= until:
                return False
            current['start_acknowledged'] = True
            case.save_case(directory, current)
            return True
    except CoordinationBusy:
        raise EvidenceError('Hello is saved, but the release check could not acquire the case or task lock. '
                            'Repeat hello --wait-ready in this worker after contention clears. Do not start yet.') from None
    except OSError:
        raise EvidenceError('Start acknowledgement is unconfirmed. Check maven-fleet status with the leader '
                            'before continuing; do not restart the brief or repeat work.') from None


def _wait_for_leader(directory, hello, timeout=90, *, launch=None, until=None):
    """Observe release, then commit this worker's acknowledgement before authorizing work."""
    if until is None:
        until = time.monotonic() + timeout
    result = {k: hello[k] for k in (*IDS, 'resolved_clis')}
    while True:
        m = case.private_read(directory, 'manifest.json')
        _worker_terminal(directory, m)
        _require(all(m.get(key) == hello[key] for key in IDS),
                 'Assignment identity changed during startup. Do not begin work.')
        if launch is None:
            launch = m
        _same_launch(launch, m)
        _require(m['state'] in ('launched', 'ready'),
                 'This launch is no longer awaiting release. Do not begin work; check with the leader.')
        remaining = until - time.monotonic()
        if remaining <= 0:
            break
        if m['state'] == 'ready':
            if not _acknowledge(directory, m, hello, until):
                break
            return {**result, 'status': 'ready',
                    'next_action': 'Load normal project context and carry out your staged brief now. Do not repeat earlier work.'}
        time.sleep(min(remaining, 0.5))
    return {**result, 'status': 'awaiting_leader', 'next_action': _AWAITING_LEADER_ACTION}


def _run(args):
    try:
        directory = Path(args.directory)
        _require(directory.is_absolute() and str(directory) == args.directory and '..' not in directory.parts,
                 'Select the exact absolute assignment/session directory.')
        if args.work_action == 'hello':
            return _hello(directory, wait_ready=args.wait_ready)
        if any((args.machine, args.observer, args.cwd, args.assignment_id, args.session_id)):
            return _remote_checkin(args, directory)
        with case.case_lock(directory):
            m = case.load_case(directory)
            return _checkin(directory, m, lambda name: _read_hello(directory) if name == 'hello.json' else
                            case.private_read(directory, name), 'local_files')
    except CoordinationBusy:
        return {'status': 'blocked', 'error': 'worker_case_busy', 'next_action': _BUSY_RECOVERY}
    except (OSError, subprocess.SubprocessError, KeyError, TypeError, UnicodeError, InvalidJSON, RecursionError, ValueError) as exc:
        return {'status': 'blocked', 'error': 'worker_startup_unavailable',
                'next_action': str(exc) if isinstance(exc, (EvidenceError, case.TeamInputError)) else
                'Check the exact case directory, launch identity and scoped worker context receipt.'}


def register(subparsers):
    hello = subparsers.add_parser('hello', help='Verify the worker PATH, MCP context, terminal and native session.')
    hello.add_argument('--directory', required=True, help='Exact absolute path to the assignment/session case.')
    hello.add_argument('--wait-ready', action='store_true', help='Wait up to 90 seconds for leader release and acknowledge it once.')
    hello.set_defaults(run=_run, work_action='hello')

    checkin = subparsers.add_parser('checkin', help='Read the recorded worker startup status and terminal/session location.')
    checkin.add_argument('--directory', required=True, help='Exact absolute path to the assignment/session case.')
    for key, text in [('machine', 'Remote worker stable machine ID'), ('observer', 'Local stable machine ID'),
                      ('cwd', 'Local bound project directory'), ('assignment-id', 'Exact remote task UUID'),
                      ('session-id', 'Exact remote session UUID')]:
        checkin.add_argument('--' + key, help=text + ' (all five required for a Herdr file pull).')
    checkin.set_defaults(run=_run, work_action='checkin')
