"""Worker testimony, not execution authority. Check-ins read files; they never send messages."""
from contextlib import contextmanager
import hashlib
import os
from pathlib import Path, PurePosixPath
import re
import shlex
import shutil
import stat
import subprocess
import sys

from tools import team_case as case
from tools.address_local import read_routes
from tools.address_names import canonical_name, machine_id
from tools.memory.validation import MemoryError as InvalidJSON, decode_json, reject_secrets
from tools.project import instance_home
from tools.reconcile import select_project
from tools.reconcile_records import canonical, record_uuid
from tools.team_launch import required_clis
from tools.team_policy import WorkerRestricted, leader_only
from tools.team_proposals import validate as validate_proposal

DOC_LIMIT = 64 * 1024
JOURNAL_LIMIT = 1024 * 1024
MAX_EVENTS = 1024
SESSION_LINE_LIMIT = 2 * 1024 * 1024
SESSION_SCAN_LIMIT = 512 * 1024 * 1024
IDS = ('project_id', 'assignment_id', 'session_id')
BASE = {'schema', *IDS}
ACTORS = ('owner', 'worker', 'leader')
CONTEXT_TOOLS = ('mcp__maven_context', 'mcp__maven_maven_context', 'maven_context')


class EvidenceError(ValueError):
    """A fixed, content-free instruction suitable to return to the caller."""


def _require(ok, message='Invalid worker evidence. Check the schema and selected assignment.'):
    if not ok:
        raise EvidenceError(message)


def _fields(doc, required, optional=()):
    _require(isinstance(doc, dict) and required <= doc.keys() <= required.union(optional))


def _decode(raw):
    try:
        return decode_json(raw.decode('utf-8'))
    except (InvalidJSON, UnicodeError, RecursionError):
        raise EvidenceError('Expected bounded UTF-8 JSON with no duplicate fields.') from None


def _base(doc, m):
    _require(type(doc['schema']) is int and doc['schema'] == 1 and
             all(record_uuid(doc[k]) == m[k] for k in IDS))
    try:
        reject_secrets(doc)
    except InvalidJSON:
        raise EvidenceError('Credential-shaped material is not evidence. Use a protected receipt ID.') from None


def _short(text, maximum=320):
    _require(isinstance(text, str) and 0 < len(text) <= maximum and text.isprintable() and text.strip() == text)
    _require(not re.search(r'(?i)\b(?:password|passwd|api[_ -]?key|access[_ -]?token|approval[_ -]?token|secret)\s*[:=]', text),
             'Use a sanitized summary or protected receipt ID, never raw material or tokens.')
    return text


def _id(value):
    _require(isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:|@-]{0,191}', value))
    return value


def _list(items, validator, *, key=None, limit=64):
    _require(isinstance(items, list) and len(items) <= limit)
    seen = set()
    for item in items:
        validator(item)
        ident = item[key] if key else item
        _require(ident not in seen, 'Duplicate evidence ID, path or summary.')
        seen.add(ident)


def _pin(item):
    _require(isinstance(item['sha256'], str) and re.fullmatch('[0-9a-f]{64}', item['sha256']))


def _output(item):
    _fields(item, {'path', 'sha256'})
    path = PurePosixPath(_short(item['path'], 384))
    _require(path.parts and str(path) == item['path'] and not path.is_absolute() and
             not set(path.parts).intersection({'..', '.maven', '.git'}) and
             '\\' not in str(path) and ':' not in str(path), 'Output paths must be relative deliverables in the project.')
    _pin(item)


def _proposal(item):
    _fields(item, {'proposal_id', 'record_id', 'sha256'})
    record_uuid(item['proposal_id'])
    record_uuid(item['record_id'])
    _pin(item)


def _artifacts(doc):
    _list(doc['outputs'], _output, key='path')
    _list(doc['proposals'], _proposal, key='proposal_id')


def _event(doc, m):
    _fields(doc, BASE | {'event_id', 'scope', 'kind', 'actor', 'operation', 'operation_id', 'status', 'outputs', 'proposals'},
            {'owner_workflow_id', 'approval_excerpt', 'receipt_id', 'authority'})
    _base(doc, m)
    record_uuid(doc['event_id'])
    _require(doc['scope'] == m['assignment_id'] and doc['actor'] in ACTORS and
             doc['kind'] in ('action', 'forwarded_proposal', 'owner_decision', 'milestone') and
             doc['status'] in ('attempted', 'confirmed', 'unknown'))
    _short(doc['operation'])
    _id(doc['operation_id'])
    _artifacts(doc)
    if 'approval_excerpt' in doc:
        _short(doc['approval_excerpt'], 120)
    if 'receipt_id' in doc:
        _id(doc['receipt_id'])
    if 'owner_workflow_id' in doc:
        record_uuid(doc['owner_workflow_id'])
    if 'authority' in doc:
        authority = doc['authority']
        _fields(authority, {'actor', 'operation_id', 'interaction_id', 'receipt_id'})
        _require(authority['actor'] in ACTORS)
        for key in ('operation_id', 'interaction_id', 'receipt_id'):
            _id(authority[key])
    return doc


def _workflow(item):
    _fields(item, {'workflow_id', 'interaction_id', 'status', 'event_ids'})
    record_uuid(item['workflow_id'])
    _id(item['interaction_id'])
    _require(item['status'] in ('active', 'handed_back', 'completed'))
    _list(item['event_ids'], record_uuid)


def _decision(item):
    _fields(item, {'decision_id', 'proposal_id', 'interaction_id'})
    for key in ('decision_id', 'proposal_id'):
        record_uuid(item[key])
    _id(item['interaction_id'])


def _report(doc, m, events=None):
    lists = ('sources', 'observations', 'inferences', 'open_questions')
    _fields(doc, BASE | {'verdict', 'summary', 'outputs', 'proposals', 'actions', 'decisions', 'owner_workflows', *lists})
    _base(doc, m)
    _require(doc['verdict'] in ('complete', 'incomplete', 'blocked'))
    _short(doc['summary'], 512)
    for key in lists:
        _list(doc[key], _short, limit=32)
    _artifacts(doc)
    _list(doc['actions'], record_uuid, limit=MAX_EVENTS)
    _list(doc['decisions'], _decision, key='decision_id')
    _list(doc['owner_workflows'], _workflow, key='workflow_id')
    proposals = {p['proposal_id']: p['record_id'] for p in doc['proposals']}
    for item in doc['decisions']:
        _require(proposals.get(item['proposal_id']) == item['decision_id'], 'Decision lacks its exact proposed record.')
    if events is not None:
        by_id = {e['event_id']: e for e in events}
        _require(all(e in by_id for e in doc['actions']), 'Action is missing its journal evidence.')
        for item in doc['owner_workflows']:
            _require(all(by_id.get(e, {}).get('owner_workflow_id') == item['workflow_id'] for e in item['event_ids']),
                     'Owner workflow references another workflow or an absent event.')
        decisions = {e['operation_id'] for e in events if e['kind'] == 'owner_decision' and e['actor'] == 'owner'}
        _require(all(d['interaction_id'] in decisions for d in doc['decisions']), 'Decision lacks its owner interaction.')
    return doc


def _missing_clis(resolved, manifest):
    # Validate the worker's testimony, not the reader's (possibly remote) filesystem.
    names = required_clis(manifest)
    _require(isinstance(resolved, dict) and resolved.keys() <= set(names) and
             all(isinstance(path, str) and path.isprintable() and Path(path).is_absolute()
                 and Path(path).name == name for name, path in resolved.items()),
             'Worker CLI evidence must identify the absolute executable path for each resolved command.')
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
        raise EvidenceError('Credential-shaped material is not worker CLI evidence.') from None
    return {**{k: manifest[k] for k in IDS}, 'status': 'blocked', 'error': 'worker_clis_missing', **check,
            'next_action': 'Make the missing executables available on PATH in the assigned worker shell, '
                           'then rerun maven-team hello in that terminal.'}


def _worker_paths(manifest):
    path = os.environ.get('PATH', '')  # Never substitute the leader's PATH or a platform default.
    resolved, missing = {}, []
    for name in required_clis(manifest):
        found = shutil.which(name, path=path)
        if found is None:
            missing.append(name)
        else:
            resolved[name] = str(Path(found).absolute())
    return resolved, missing


def validate_hello(doc, m):
    keys = ('machine', 'profile', 'cwd', 'terminal')
    _fields(doc, BASE | {*keys, 'observed_name', 'session_file', 'role', 'context_call_id', 'brief_sha256'}, {'resolved_clis'})
    _require(isinstance(doc['brief_sha256'], str) and re.fullmatch('[0-9a-f]{64}', doc['brief_sha256'])
             and doc['brief_sha256'] == m['brief_sha256'], 'Worker hello does not bind the recorded assignment brief.')
    _require(isinstance(doc['terminal'], str) and re.fullmatch(r't[0-9a-z]+', doc['terminal'])
             and machine_id(doc['profile']) == doc['profile'] and machine_id(doc['machine']) == doc['machine'])
    _require(all(doc[k] == m[k] for k in keys) and doc['role'] == 'worker' and doc['observed_name'] == m['name']
             and isinstance(doc['session_file'], str) and Path(doc['session_file']).is_absolute()
             and (not m.get('session_file') or doc['session_file'] == m['session_file']))
    _id(doc['context_call_id'])
    if 'required_clis' in m or 'resolved_clis' in doc:
        _require(not _missing_clis(doc.get('resolved_clis'), m), 'Worker hello lacks a required CLI path.')
        # Executable names (e.g. passwd) are data, not credential field names.
        _base({**doc, 'resolved_clis': list(doc['resolved_clis'].values())}, m)
    else:
        _base(doc, m)
    return doc


def _optional(directory, name, limit):
    try:
        return case.private_bytes(directory, name, limit)
    except FileNotFoundError:
        return None


def _events(raw, m):
    if not raw:
        return []
    _require(raw.endswith(b'\n'), 'The journal has a partial last record; preserve the file for recovery.')
    lines = raw.split(b'\n')[:-1]
    _require(len(lines) <= MAX_EVENTS and all(0 < len(line) <= DOC_LIMIT for line in lines))
    events = [_event(_decode(line), m) for line in lines]
    _require(len({e['event_id'] for e in events}) == len(events), 'A journal event ID is reused.')
    return events


def _scope(directory, m):
    _require(hashlib.sha256(case.private_bytes(directory, 'brief.md', DOC_LIMIT)).hexdigest() == m['brief_sha256'],
             'The staged assignment scope changed. Preserve the case for the leader; do not publish evidence.')


def _current_hello(doc, manifest):
    if (doc is None or 'worker_path_blocked' in manifest or
            ('resume_boundary' in manifest and doc == manifest['prior_launch']['hello'])):
        return None  # Historical testimony cannot identify a currently verified worker.
    return validate_hello(doc, manifest)


def read_evidence(directory, manifest):
    """Local, lock-held snapshot. A missing artifact is not a successful worker report."""
    _scope(directory, manifest)
    hello = _optional(directory, 'hello.json', DOC_LIMIT)
    journal = _optional(directory, 'journal.jsonl', JOURNAL_LIMIT)
    _require(hello is None or journal is not None, 'The verified worker journal is missing. Inspect the case; do not replay actions.')
    events = _events(journal, manifest)
    report = _optional(directory, 'report.json', DOC_LIMIT)
    evidence = {'hello': _current_hello(_decode(hello) if hello is not None else None, manifest),
                'journal': events, 'report': _report(_decode(report), manifest, events) if report is not None else None}
    if 'revival_scope' in manifest:
        from . import team_revival
        evidence['revival'] = team_revival.summary(case.private_read(directory, team_revival.FILE), manifest)
    return evidence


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
            # every subsequent pre-resume byte remain in the evidence digest.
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
        _require(chunk, 'Prior session evidence was truncated.')
        hashed.update(chunk)
        remaining -= len(chunk)
    _require(chunk.endswith(b'\n'), 'The prior session did not end on a complete JSONL line.')
    return hashed.hexdigest()


def pin_resume_boundary(path):
    """Pin a stopped, independently selected native session before the leader resumes it."""
    leader_only('pin stopped worker evidence for resume')
    with _session_stream(path) as (stream, info, start, _):
        sha = _prefix(stream, start, info.st_size)
        after = os.fstat(stream.fileno())
        _require((info.st_size, info.st_ctime_ns) == (after.st_size, after.st_ctime_ns),
                 'Prior worker session changed while its resume boundary was being pinned.')
        return {'size': info.st_size, 'dev': info.st_dev, 'ino': info.st_ino, 'sha256': sha}


def _session_rows(stream, end):
    """Read the snapshot in bounded pieces; an opaque row is a barrier, never evidence."""
    pos = stream.tell()
    limit = pos + SESSION_SCAN_LIMIT
    opaque = False
    while pos < end:
        line = stream.readline(min(SESSION_LINE_LIMIT + 1, end - pos))
        pos += len(line)
        _require(pos <= limit, 'Worker hello exceeds the session inspection limit.')
        if not line.endswith(b'\n'):
            _require(line and pos < end, 'Worker session has a partial record.')
            opaque = True
        elif opaque or len(line) > SESSION_LINE_LIMIT:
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
                     'then rerun maven-team hello in that terminal.')


def _worker_context(path, m, required_id=None):
    """Project only the correlated public tool result; never retain text or thinking blocks."""
    from tools.team_launch import same_cwd
    with _session_stream(path) as (stream, info, start, header):
        _require(header.get('id') == m['session_id'] and same_cwd(header.get('cwd'), m['cwd']),
                 'Session header does not match this assignment.')
        if 'resume_boundary' in m:
            boundary = m['resume_boundary']
            _fields(boundary, {'size', 'dev', 'ino', 'sha256'})
            _require(type(boundary['dev']) is int and type(boundary['ino']) is int and type(boundary['size']) is int
                     and (info.st_dev, info.st_ino) == (boundary['dev'], boundary['ino'])
                     and info.st_size >= boundary['size'], 'Prior session file identity or length changed.')
            _require(_prefix(stream, start, boundary['size']) == boundary['sha256'],
                     'Prior session evidence changed; do not accept a resumed hello.')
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


def _worker_terminal(directory, m):
    _require(os.environ.get('MAVEN_ROLE') == 'worker' and os.environ.get('MAVEN_TEAM_DIRECTORY') == str(directory)
             and m.get('terminal') and os.environ.get('HC_TERMINAL_ID') == m['terminal'],
             'Run this inside the assigned worker terminal with its launch environment.')


def _worker(m):
    from tools.team_launch import worker_observation
    obs = worker_observation(m)
    _require(obs['terminal'] == m['terminal'] and obs['observed_name'] == m['name'], 'Worker observation does not match.')
    return obs


def _worker_command(action, directory):
    with case.case_lock(directory):
        m = case.load_case(directory)
        states = ('launched', 'ready') if action == 'hello' else ('ready',)
        _require(m['state'] in states, 'Check launch status. Only a verified ready worker can publish evidence.')
        _scope(directory, m)
        _worker_terminal(directory, m)
        if action == 'hello':
            # Check before observing the terminal: the observation itself needs hc.
            resolved, missing = _worker_paths(m)
            if missing:
                check = {'resolved_clis': resolved, 'missing_clis': missing}
                changed = m.get('worker_path_blocked') != check or m['state'] != 'launched'
                if m['state'] == 'ready':
                    m['ever_ready'] = True
                m.update(worker_path_blocked=check, state='launched')
                result = path_blocked(m)
                if changed:
                    case.save_case(directory, m)
                return result
        obs = _worker(m)
        if action == 'hello':
            resumed = 'resume_boundary' in m
            raw = _optional(directory, 'hello.json', DOC_LIMIT)
            previous = _decode(raw) if raw is not None else None
            prior = m['prior_launch']['hello'] if resumed else None
            if resumed and previous == prior:
                _require(_optional(directory, 'report.json', DOC_LIMIT) is None,
                         'A final report already exists. Preserve the evidence for leader close-out, not a new hello.')
            doc = {**{k: m[k] for k in (*IDS, 'machine', 'profile', 'cwd', 'brief_sha256')}, 'schema': 1, 'role': 'worker',
                   **{k: obs[k] for k in ('observed_name', 'terminal', 'session_file')},
                   'context_call_id': _worker_context(obs['session_file'], m), 'resolved_clis': resolved}
            validate_hello(doc, m)
            _require(len(canonical(doc).encode()) + 1 <= DOC_LIMIT, 'Worker hello exceeds the evidence size limit.')
            if raw is None:
                _require(prior is None, 'The pinned prior hello is missing. Preserve the case for recovery.')
                if _optional(directory, 'journal.jsonl', JOURNAL_LIMIT) is None:
                    case.private_write_bytes(directory, 'journal.jsonl', b'')
                case.private_create(directory, 'hello.json', doc)
            else:
                if resumed and previous == prior:
                    _require(prior['context_call_id'] != doc['context_call_id'], 'Resumed worker reused an old context call ID.')
                    _require(_optional(directory, 'journal.jsonl', JOURNAL_LIMIT) is not None,
                             'The prior journal is missing. Preserve the original case for recovery.')
                    case.private_write(directory, 'hello.json', doc)
                else:
                    validate_hello(previous, m)
                    _require(all(previous[k] == v for k, v in doc.items() if k not in ('context_call_id', 'resolved_clis')),
                             'Existing hello is not the prior launch pinned by the leader.')
                    if resumed:
                        verify_context(m, obs['session_file'], previous['context_call_id'])
                    if previous.get('resolved_clis') != resolved or previous['context_call_id'] != doc['context_call_id']:
                        case.private_write(directory, 'hello.json', doc)
            if 'worker_path_blocked' in m:
                del m['worker_path_blocked']
                case.save_case(directory, m)
            return {'status': 'hello', **{k: m[k] for k in IDS}, 'resolved_clis': resolved}
        hello = validate_hello(_decode(case.private_bytes(directory, 'hello.json', DOC_LIMIT)), m)
        _require(hello['session_file'] == obs['session_file'])
        raw = sys.stdin.buffer.read(DOC_LIMIT + 1)
        _require(len(raw) <= DOC_LIMIT, 'Evidence exceeds 64 KiB. Use protected pointers and minimal summaries.')
        doc = _decode(raw)
        journal = case.private_bytes(directory, 'journal.jsonl', JOURNAL_LIMIT)
        events = _events(journal, m)
        if action == 'journal':
            _event(doc, m)
        else:
            _report(doc, m, events)
        decisions = {d['proposal_id'] for d in doc.get('decisions', [])}
        for p in doc['proposals']:
            _require(os.environ.get('MAVEN_PROPOSAL_DIR') == str(directory))
            validated = validate_proposal(p['proposal_id'])
            _require(all(validated[k] == p[k] for k in p) and all(validated[k] == m[k] for k in IDS) and
                     (p['proposal_id'] not in decisions or validated['kind'] == 'decision'),
                     'Proposal identity, record kind, or digest differs from the bound typed proposal.')
        if action == 'journal':
            for old in events:
                if old['event_id'] == doc['event_id']:
                    _require(old == doc, 'Event ID already names different testimony. Append a new event; do not replace it.')
                    return {'status': 'journaled', 'event_id': doc['event_id']}
            line = (canonical(doc) + '\n').encode('utf-8')
            _require(len(line) <= DOC_LIMIT and len(journal) + len(line) <= JOURNAL_LIMIT and len(events) < MAX_EVENTS,
                     'Journal capacity reached. Preserve it and request leader close-out.')
            case.private_write_bytes(directory, 'journal.jsonl', journal + line)
            return {'status': 'journaled', 'event_id': doc['event_id']}
        payload = (canonical(doc) + '\n').encode('utf-8')
        _require(len(payload) <= DOC_LIMIT)
        case.private_write_bytes(directory, 'report.json', payload)
        return {'status': 'reported', 'verdict': doc['verdict']}


def _remote_file(route, path, *, offset, limit, byte_limit, optional=False):
    result = subprocess.run(['hc', 'file', 'read', '--on', route, '--offset', str(offset), '--limit', str(limit), str(path)],
                            stdin=subprocess.DEVNULL, capture_output=True, timeout=20, check=False)
    if result.returncode:
        if optional and result.returncode == 3:
            return None
        raise EvidenceError('Remote read not confirmed. Check the route and private case on the worker machine; do not send or retry an operation.')
    _require(len(result.stdout) <= byte_limit, 'Remote evidence exceeded the bounded read.')
    return result.stdout


def _remote(args, directory):
    # File pulls have no terminal recipient or reply chain. Do not resolve human
    # names, list peers, send input, or pretend a local path is the remote case.
    _require(all((args.machine, args.observer, args.cwd, args.assignment_id, args.session_id)))
    a, s = record_uuid(args.assignment_id), record_uuid(args.session_id)
    _require(directory.parts[-4:] == ('.maven', 'team', a, s) and '..' not in directory.parts)
    home = instance_home()
    project = select_project(args.cwd, home)
    _require(project is not None, 'Select a locally bound project before pulling evidence.')
    route = read_routes(home, args.observer).get(args.machine)
    _require(route and route != 'self', 'No configured remote Herdr route. Check the local machine directory; do not guess an alias.')

    def document(name, optional=False):
        raw = _remote_file(route, directory / name, offset=1, limit=257, byte_limit=DOC_LIMIT, optional=optional)
        if raw is None:
            return None
        _require(len(raw.splitlines()) < 257)
        return _decode(raw)

    m = document('manifest.json')
    _require(isinstance(m, dict) and type(m.get('schema')) is int and m['schema'] == 1 and
             (m.get('project_id'), m.get('assignment_id'), m.get('session_id'), m.get('machine'), m.get('cwd')) ==
             (project['project_id'], a, s, args.machine, str(directory.parents[3])), 'Remote manifest does not match the exact selection.')
    _require(m.get('number') is not None and m.get('name') == canonical_name(m['slug'], m['nickname'], m['number']),
             'Remote manifest does not identify a canonical worker name.')
    if blocked := path_blocked(m):
        return blocked
    hello = _current_hello(document('hello.json', optional=True), m)
    if hello is None:
        return {'status': 'awaiting_hello', 'next_action': 'Verify startup on the selected worker machine; do not send input.'}
    raw = _remote_file(route, directory / 'journal.jsonl', offset=args.offset, limit=args.limit + 1,
                       byte_limit=JOURNAL_LIMIT)
    lines = raw.splitlines()
    _require(len(lines) <= args.limit + 1 and args.offset - 1 + len(lines) <= MAX_EVENTS)
    more = len(lines) > args.limit
    entries = _events(b''.join(line + b'\n' for line in lines[:args.limit]), m)
    report = document('report.json', optional=True)
    if report is not None:
        _report(report, m)  # A check-in page need not contain its report's entire action history.
    from . import team_revival
    revival = team_revival.summary(document(team_revival.FILE), m) if 'revival_scope' in m else None
    return _page(m, hello, entries, report, args.offset, more, 'herdr_file_pull', revival)


def _page(m, hello, entries, report, offset, more, transport, revival):
    result = {**{k: m[k] for k in IDS}, 'status': 'checked_in', 'transport': transport, 'testimony_only': True,
              'hello': hello, 'journal': entries, 'report': report, 'next_offset': offset + len(entries) if more else None}
    if revival is not None:
        from .team_revival import next_cue_at
        result['revival'] = {**revival, 'next_cue_at': next_cue_at(m, revival) if report is None else None}
    if hello is None or report is None:
        result.update(status='awaiting_report' if hello else 'awaiting_hello',
                      next_action='Consult the next file check-in after the worker publishes evidence; do not replay actions.')
    return result


def _run(args):
    try:
        action = args.work_action
        if action == 'checkin':
            leader_only('maven-team checkin')
        directory = Path(args.directory)
        _require(directory.is_absolute() and str(directory) == str(args.directory) and '..' not in directory.parts,
                 'Select the exact absolute assignment/session directory.')
        if action != 'checkin':
            return _worker_command(action, directory)
        _require(1 <= args.offset <= MAX_EVENTS + 1 and 1 <= args.limit <= 64, 'Use a one-based offset and a limit of 1–64.')
        if any((args.machine, args.observer, args.cwd, args.assignment_id, args.session_id)):
            return _remote(args, directory)
        with case.case_lock(directory):
            m = case.load_case(directory)
            ev = read_evidence(directory, m)
            if blocked := path_blocked(m):
                return blocked
        start = args.offset - 1
        return _page(m, ev['hello'], ev['journal'][start:start + args.limit], ev['report'], args.offset,
                     len(ev['journal']) > start + args.limit, 'local_files', ev.get('revival'))
    except WorkerRestricted as exc:
        return exc.response()
    except (OSError, subprocess.SubprocessError, KeyError, TypeError, UnicodeError, InvalidJSON, RecursionError, ValueError) as exc:
        # Schemas, remote diagnostics, transcript text, paths and input cannot escape on error.
        return {'status': 'blocked', 'error': 'worker_evidence_unavailable',
                'next_action': str(exc) if type(exc) is EvidenceError else
                'Check the exact launch identity, worker MCP context, private evidence and command schema before proceeding.'}


def register(subparsers):
    for name, help_text in [('hello', 'Verify the worker PATH, MCP context, terminal, session and granted name.'),
                            ('journal', 'Append one sanitized, scoped material event from stdin.'),
                            ('report', 'Publish a sanitized, scoped worker report from stdin.'),
                            ('checkin', 'Read reported evidence only; no sends or execution.')]:
        parser = subparsers.add_parser(name, help=help_text)
        parser.add_argument('--directory', required=True, help='Exact absolute path to the assignment/session case.')
        if name == 'checkin':
            parser.add_argument('--offset', type=int, default=1, help='First journal event (one-based).')
            parser.add_argument('--limit', type=int, default=16, help='At most 1–64 journal events per page.')
            for key, text in [('machine', 'Remote worker stable machine ID'), ('observer', 'Local stable machine ID'),
                              ('cwd', 'Local bound project directory'), ('assignment-id', 'Exact remote task UUID'),
                              ('session-id', 'Exact remote session UUID')]:
                parser.add_argument('--' + key, help=text + ' (all five required for a Herdr file pull).')
        parser.set_defaults(run=_run, work_action=name)
