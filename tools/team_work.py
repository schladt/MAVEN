"""Worker testimony, not execution authority. Check-ins read files; they never send messages."""
from collections import deque
from contextlib import closing, contextmanager
import hashlib
import os
from pathlib import Path, PurePosixPath
import re
import shlex
import shutil
import stat
import subprocess
import sys
import time

from tools import team_case as case
from tools.address_names import canonical_name, machine_id
from tools.coordination import CoordinationBusy
from tools.memory.validation import MemoryError as InvalidJSON, decode_json, reject_secrets
from tools.project import instance_home
from tools.reconcile import select_project
from tools.reconcile_records import canonical, digest, record_uuid
from tools.team_launch import CollectiveError, is_agy, required_clis
from tools.team_proposals import InvalidProposal, validate as validate_proposal
from tools.turn_memory import LocalApplication

DOC_LIMIT = 64 * 1024
JOURNAL_LIMIT = 1024 * 1024
MAX_EVENTS = 1024
SESSION_LINE_LIMIT = 2 * 1024 * 1024
SESSION_SCAN_LIMIT = 512 * 1024 * 1024
IDS = ('project_id', 'assignment_id', 'session_id')
REPORT_RECEIPT = 'report.receipt.json'
OUTPUT_ADDENDUM = 'report.outputs.addendum.json'
BASE = {'schema', *IDS}
ACTORS = ('owner', 'worker', 'leader')
CONTEXT_TOOLS = ('mcp__maven_context', 'mcp__maven_maven_context', 'maven_context')


class EvidenceError(ValueError):
    """A fixed, content-free instruction suitable to return to the caller."""


def _require(ok, message='Invalid worker evidence. Check the schema and selected assignment.'):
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
        raise EvidenceError('Credential-shaped material is not evidence. Use a protected receipt ID.') from None


def _short(text, maximum=320, field='Text'):
    _require(isinstance(text, str) and 0 < len(text) <= maximum and text.isprintable() and text.strip() == text,
             f'{field} must be a nonempty printable single line, at most {maximum} characters, without surrounding whitespace.')
    _require(not re.search(r'(?i)\b(?:password|passwd|api[_ -]?key|access[_ -]?token|approval[_ -]?token|secret)\s*[:=]', text),
             'Use a sanitized summary or protected receipt ID, never raw material or tokens.')
    return text


def _usable_id(value):
    return isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:|@-]{0,191}', value) is not None


def _id(value, field='Identifier'):
    _require(_usable_id(value),
             f'{field} must start with an ASCII letter or digit and use only letters, digits or _.:|@- (192 characters max).')
    return value


def _list(items, validator, field, *, key=None, limit=64):
    _require(isinstance(items, list) and len(items) <= limit, f'{field} must be a JSON array of at most {limit} items.')
    seen = set()
    for index, item in enumerate(items):
        try:
            validator(item)
            ident = item[key] if key else item
            _require(ident not in seen, 'Duplicate evidence ID, path or summary.')
            seen.add(ident)
        except EvidenceError as exc:
            raise EvidenceError(f'{field}[{index}]: {exc}') from None


def _pin(item):
    _require(isinstance(item['sha256'], str) and re.fullmatch('[0-9a-f]{64}', item['sha256']),
             'sha256 must contain the exact 64 lowercase hexadecimal digest characters.')


def _output_path(value):
    path = PurePosixPath(_short(value, 384))
    _require(path.parts and str(path) == value and not path.is_absolute() and
             not set(path.parts).intersection({'..', '.maven', '.git'}) and
             '\\' not in value and ':' not in value, 'Output paths must be relative deliverables in the project.')
    return value


def _output(item):
    _fields(item, {'path', 'sha256'})
    _output_path(item['path'])
    _pin(item)


def _target(raw, m):
    """Only a literal project path, never a selector, special tree or shell expansion."""
    _require(isinstance(raw, str) and not raw.startswith('~') and not set('?#').intersection(raw))
    path = PurePosixPath(raw)
    _require(str(path) == raw and not {part.casefold() for part in path.parts} & {'.maven', '.git'})
    return _output_path(str(path.relative_to(m['cwd'])) if path.is_absolute() else raw)


def _completed_text(item):
    result = item.get('result', {})
    texts = result.get('text')
    if (not item.get('attachment') and result.get('is_error') is False and result.get('readback_shape') == 'text'
            and isinstance(texts, list) and len(texts) == 1 and isinstance(texts[0], str)):
        return texts[0].strip()
    return ''


def _file_result(item):
    text = _completed_text(item)
    return bool(text and not re.search(
        r'(?i)\b(?:failed|failure|errors?|denied|rejected|cancelled|canceled|aborted|pending|skipped|'
        r'incomplete|refused|unable|unsuccessful|unknown|unsupported|not (?:written|saved|applied|created|updated|modified))\b',
        text.partition('\n')[0]))


def _file_argument(args, names):
    keys = args.keys() & names
    _require(len(keys) == 1)
    return args[keys.pop()]


_AGY_PATHS = {'path', 'Path', 'FilePath', 'TargetFile'}
_AGY_CONTENT = {'content', 'Content', 'CodeContent'}


def direct_write(item, m):
    """Return the exact requested write pin, not a claim about bytes currently on disk."""
    name, args = item.get('name'), item.get('arguments')
    if name not in ('write', 'write_file', 'write_to_file') or not isinstance(args, dict) or not _file_result(item):
        return None
    try:
        if is_agy(m):
            if name not in ('write_file', 'write_to_file') or args.keys() - _AGY_PATHS - _AGY_CONTENT - {
                    'Overwrite', 'EmptyFile', 'Description', 'toolSummary'} or args.get('EmptyFile'):
                return None
            path = _file_argument(args, _AGY_PATHS)
            content = _file_argument(args, _AGY_CONTENT)
        else:
            if name != 'write' or args.keys() - {'i', 'path', 'content'}:
                return None
            path, content = args.get('path'), args.get('content')
        if isinstance(content, str):
            return _target(path, m), hashlib.sha256(content.encode()).hexdigest()
    except ValueError:
        pass
    return None


def _proposal(item):
    _fields(item, {'proposal_id', 'record_id', 'sha256'})
    _uuid(item['proposal_id'], 'proposal_id')
    _uuid(item['record_id'], 'record_id')
    _pin(item)


def _artifacts(doc):
    _list(doc['outputs'], _output, 'outputs', key='path')
    _list(doc['proposals'], _proposal, 'proposals', key='proposal_id')


def _event(doc, m):
    _fields(doc, BASE | {'event_id', 'scope', 'kind', 'actor', 'operation', 'operation_id', 'status', 'outputs', 'proposals'},
            {'owner_workflow_id', 'approval_excerpt', 'receipt_id', 'authority'})
    _base(doc, m)
    _uuid(doc['event_id'], 'event_id')
    _require(doc['scope'] == m['assignment_id'], 'scope must be the exact assignment_id.')
    _require(doc['actor'] in ACTORS, 'actor must be owner, worker or leader. Only the verified worker’s own callsign '
             'may be submitted in place of worker.')
    _require(doc['kind'] in ('action', 'forwarded_proposal', 'owner_decision', 'milestone'),
             'kind must be action, forwarded_proposal, owner_decision or milestone.')
    if is_agy(m):
        _require(doc['actor'] == 'worker' and doc['kind'] != 'owner_decision' and not
                 doc.keys() & {'approval_excerpt', 'authority', 'owner_workflow_id'},
                 'Antigravity tool hooks cannot establish human authority. Have the leader review the original interaction.')
    _require(doc['status'] in ('attempted', 'confirmed', 'unknown'), 'status must be attempted, confirmed or unknown.')
    _short(doc['operation'], field='operation')
    _id(doc['operation_id'], 'operation_id')
    _artifacts(doc)
    if 'approval_excerpt' in doc:
        _short(doc['approval_excerpt'], 120, 'approval_excerpt')
    if 'receipt_id' in doc:
        _id(doc['receipt_id'], 'receipt_id')
    if 'owner_workflow_id' in doc:
        _uuid(doc['owner_workflow_id'], 'owner_workflow_id')
    if 'authority' in doc:
        authority = doc['authority']
        _fields(authority, {'actor', 'operation_id', 'interaction_id', 'receipt_id'})
        _require(authority['actor'] in ACTORS, 'authority.actor must be owner, worker or leader.')
        for key in ('operation_id', 'interaction_id', 'receipt_id'):
            _id(authority[key], 'authority.' + key)
    return doc


def _workflow(item):
    _fields(item, {'workflow_id', 'interaction_id', 'status', 'event_ids'})
    _uuid(item['workflow_id'], 'workflow_id')
    _id(item['interaction_id'], 'interaction_id')
    _require(item['status'] in ('active', 'handed_back', 'completed'), 'status must be active, handed_back or completed.')
    _list(item['event_ids'], _uuid, 'event_ids')


def _decision(item):
    _fields(item, {'decision_id', 'interaction_id'}, {'proposal_id', 'entry_sha256'})
    _uuid(item['decision_id'], 'decision_id')
    _id(item['interaction_id'], 'interaction_id')
    _require(('proposal_id' in item) != ('entry_sha256' in item),
             'Link either the typed proposal_id or the accepted local decision’s inventory digest (entry_sha256).')
    if 'proposal_id' in item:
        _uuid(item['proposal_id'], 'proposal_id')
    else:
        _require(isinstance(item['entry_sha256'], str) and re.fullmatch('[0-9a-f]{64}', item['entry_sha256']),
                 'entry_sha256 must be the exact lowercase inventory digest of the accepted local decision.')


def accepted_decision_pin(store, token, ident):
    entry = store.lookup(ident, token)
    if entry and entry['record'].get('kind') == 'decision' and entry['record']['data']['state'] == 'accepted':
        return digest(entry)
    return None


def _report(doc, m, events=None):
    lists = ('sources', 'observations', 'inferences', 'open_questions')
    _fields(doc, BASE | {'verdict', 'summary', 'outputs', 'proposals', 'actions', 'decisions', 'owner_workflows', *lists})
    _base(doc, m)
    _require(doc['verdict'] in ('complete', 'incomplete', 'blocked'), 'verdict must be complete, incomplete or blocked.')
    _short(doc['summary'], 512, 'summary')
    for key in lists:
        _list(doc[key], _short, key, limit=32)
    _artifacts(doc)
    _list(doc['actions'], _uuid, 'actions', limit=MAX_EVENTS)
    _list(doc['decisions'], _decision, 'decisions', key='decision_id')
    _list(doc['owner_workflows'], _workflow, 'owner_workflows', key='workflow_id')
    _require(not is_agy(m) or not (doc['owner_workflows'] or doc['decisions']),
             'Antigravity tool evidence cannot attest owner decisions or workflows. Refer these to the leader.')
    proposals = {p['proposal_id']: p['record_id'] for p in doc['proposals']}
    for item in doc['decisions']:
        if 'proposal_id' in item:
            _require(proposals.get(item['proposal_id']) == item['decision_id'], 'Decision lacks its exact proposed record.')
    if events is not None:
        by_id = {e['event_id']: e for e in events}
        _require(all(e in by_id for e in doc['actions']),
                 'actions must reference published journal event_id values. Journal the supported testimony first; do not replay the work.')
        for item in doc['owner_workflows']:
            _require(all(by_id.get(e, {}).get('owner_workflow_id') == item['workflow_id'] for e in item['event_ids']),
                     'Owner workflow references another workflow or an absent event.')
        decisions = {e['operation_id'] for e in events if e['kind'] == 'owner_decision' and e['actor'] == 'owner'}
        _require(all(d['interaction_id'] in decisions for d in doc['decisions']), 'Decision lacks its owner interaction.')
    return doc


def _missing_clis(resolved, manifest):
    # Validate the worker's testimony, not the reader's (possibly remote) filesystem.
    # An assignment predating CLI pins can still have a historical PATH receipt.
    unpinned = 'required_clis' not in manifest
    names = required_clis(manifest, fleet=unpinned and isinstance(resolved, dict) and 'maven-team' not in resolved)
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
    _require(len(lines) <= MAX_EVENTS, 'Stored journal exceeds its event limit. Preserve it for leader review.')
    events = []
    for index, line in enumerate(lines, 1):
        try:
            _require(0 < len(line) <= DOC_LIMIT, 'Expected one nonempty JSON event of at most 64 KiB.')
            events.append(_event(_decode(line), m))
        except EvidenceError as exc:
            raise EvidenceError(f'Stored journal record {index}: {exc} Preserve it for leader review; do not rewrite it.') from None
    _require(len({e['event_id'] for e in events}) == len(events), 'A journal event ID is reused.')
    return events


def _scope(directory, m):
    _require(hashlib.sha256(case.private_bytes(directory, 'brief.md', DOC_LIMIT)).hexdigest() == m['brief_sha256'],
             'The staged assignment scope changed. Preserve the case for the leader; do not publish evidence.')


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
        return None  # Historical testimony cannot identify a currently verified worker.
    return validate_hello(doc, manifest)


def _receipt(manifest, sha):
    return {'schema': 1, **{k: manifest[k] for k in IDS}, 'sha256': sha}


def _publication(raw, manifest, read_receipt):
    """Private same-owner provenance, not a signature. Never infer acceptance from report contents alone."""
    sha = hashlib.sha256(raw).hexdigest() if raw is not None else None
    try:
        receipt = read_receipt()
    except (OSError, subprocess.SubprocessError, case.TeamInputError, EvidenceError):
        reason = 'receipt_unreadable'
    else:
        if raw is None and receipt is None:
            return {'status': 'absent', 'sha256': None}
        if raw is None:
            reason = 'report_missing'
        elif receipt is None:
            reason = 'receipt_missing'
        elif receipt == case._json(_receipt(manifest, sha)):
            return {'status': 'published', 'sha256': sha}
        else:
            reason = 'receipt_mismatch'
    return {'status': 'unverified', 'sha256': sha, 'reason': reason}


def _local_publication(directory, raw, manifest):
    return _publication(raw, manifest, lambda: _optional(directory, REPORT_RECEIPT, DOC_LIMIT))


def read_evidence(directory, manifest, *, preview_outputs=False):
    """Local, lock-held snapshot. A missing artifact is not a successful worker report."""
    _scope(directory, manifest)
    hello = _optional(directory, 'hello.json', DOC_LIMIT)
    journal = _optional(directory, 'journal.jsonl', JOURNAL_LIMIT)
    _require(hello is None or journal is not None, 'The verified worker journal is missing. Inspect the case; do not replay actions.')
    events = _events(journal, manifest)
    report = _optional(directory, 'report.json', DOC_LIMIT)
    evidence = {'hello': _current_hello(_decode(hello) if hello is not None else None, manifest),
                'journal': events, 'report': _report(_decode(report), manifest, events) if report is not None else None,
                'report_publication': _local_publication(directory, report, manifest)}
    stored = _optional(directory, OUTPUT_ADDENDUM, DOC_LIMIT)
    accepted = manifest.get('reviewed_outputs_sha256')
    if stored is not None or preview_outputs or accepted is not None:
        candidate = _output_addendum(evidence, journal)
        payload = case._json(candidate)
        _require(len(payload) <= DOC_LIMIT, 'Output addendum exceeds the private evidence limit.')
        _require(stored is None or stored == payload, 'The output addendum no longer matches the original report and journal. Preserve the case.')
        _require((preview_outputs and accepted is None) or (stored is not None and accepted == digest(candidate)),
                 'No matching leader acceptance for this output addendum. Review its pins from the original assignment.')
        evidence['output_addendum'] = candidate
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


def pin_resume_boundary(path, m=None):
    """Pin a stopped, independently selected native session before resuming it."""
    if m is not None and is_agy(m):
        from . import fleet_agy_history
        return fleet_agy_history.pin_resume_boundary(path, m)
    with _session_stream(path) as (stream, info, start, _):
        sha = _prefix(stream, start, info.st_size)
        after = os.fstat(stream.fileno())
        _require((info.st_size, info.st_ctime_ns) == (after.st_size, after.st_ctime_ns),
                 'Prior worker session changed while its resume boundary was being pinned.')
        return {'size': info.st_size, 'dev': info.st_dev, 'ino': info.st_ino, 'sha256': sha}


def _session_rows(stream, end, *, line_limit=SESSION_LINE_LIMIT):
    """Read the snapshot in bounded pieces; an opaque row is a barrier, never evidence."""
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


def agent_notice(texts):
    """Typed agent transport can appear as a native user turn; it is not owner authority."""
    return any(text.lstrip().startswith(('[agent via Herdr:', '[agent via herdr from ',
                                         '<hc from=', '[collective] message from peer ')) for text in texts)


def _journal_operations(path, m):
    """Project only identifiers from the independently observed root, never arguments, prose or result rows."""
    if is_agy(m):
        from . import fleet_agy_history
        yield from fleet_agy_history.journal_operations(path, m)
        return
    from tools.team_launch import same_cwd
    with _session_stream(path) as (stream, info, _, header):
        _require(header.get('version') == 3 and header.get('id') == m['session_id'] and
                 same_cwd(header.get('cwd'), m['cwd']) and not header.get('parentSession'),
                 'Native root session does not match this assignment.')
        _require(info.st_size - stream.tell() <= SESSION_SCAN_LIMIT, 'Worker session exceeds the bounded inspection limit.')
        for row in _session_rows(stream, info.st_size, line_limit=16 * 1024 * 1024):
            _require(row is not None and row.get('type') != 'session',
                     'Cannot identify journal operations in oversized or mixed-session evidence. Preserve the native files.')
            msg = row.get('message')
            if row.get('type') != 'message' or not _public(row) or not _public(msg):
                continue
            role = msg.get('role')
            if role not in ('assistant', 'user') or not _usable_id(row.get('id')):
                continue
            content = msg.get('content')
            if isinstance(content, str):
                content = ({'type': 'text', 'text': content},)
            elif not isinstance(content, list):
                continue
            interaction = agent = False
            for block in content:
                if not _public(block):
                    continue
                kind = block.get('type')
                if kind == 'text' and isinstance(block.get('text'), str):
                    interaction = True
                    if role == 'user' and not agent:
                        agent = agent_notice((block['text'],))
                elif kind in ('image', 'audio', 'file'):
                    interaction = True
                elif (role == 'assistant' and kind == 'toolCall' and _usable_id(block.get('id'))
                      and isinstance(block.get('arguments'), dict) and _usable_id(block.get('name'))):
                    yield block['id'], 'tool', block['name']
            if interaction:
                yield row['id'], 'agent' if agent else role, None


def _journal_ids(path, m, before):
    recent = deque(maxlen=32)
    if before is not None:
        _id(before, '--before')
    for ident, role, name in _journal_operations(path, m):
        if ident == before:
            break
        item = {'operation_id': ident, 'role': role}
        if name is not None:
            item['tool_name'] = name
        try:
            reject_secrets(item)
        except InvalidJSON:
            continue  # Never print credential-shaped metadata.
        recent.append(item)
    else:
        _require(before is None, 'Use an exact listed operation_id for --before.')
    return {'status': 'journal_ids', 'operations': list(recent)}


def _verify_journal_operation(path, m, doc):
    if is_agy(m):
        from . import fleet_agy_history
        fleet_agy_history.verify_operation(path, m, doc)
        return
    authority = doc.get('authority', {})
    ident, source = doc['operation_id'], authority.get('interaction_id')
    roles = {}
    for key, role, _ in _journal_operations(path, m):
        if key == ident or key == source:
            roles[key] = 'ambiguous' if key in roles else role
    role = roles.get(ident)
    _require(role and role != 'ambiguous',
             'operation_id must identify one visible native tool call or public interaction in this worker session. '
             'Use maven-fleet journal-ids --directory "$MAVEN_TEAM_DIRECTORY"; for delegated work cite the actual '
             'root task call and describe what it established. Do not replay work or invent a label.')
    _require((doc['actor'] != 'owner' and doc['kind'] != 'owner_decision') or role == 'user',
             'Owner testimony must cite a genuine public owner interaction, not an agent message or a tool call.')
    _require(role != 'agent' or 'approval_excerpt' not in doc,
             'An agent notice cannot supply owner approval.')
    if authority:
        _require(roles.get(source) not in ('agent', 'ambiguous') and
                 (authority['actor'] != 'owner' or roles.get(source) == 'user'),
                 'Use the genuine authority interaction; an agent notice is not owner authority.')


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
        from . import fleet_agy_history
        return fleet_agy_history.worker_context(path, m, required_id)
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


def _worker_environment(directory):
    terminal = os.environ.get('HC_TERMINAL_ID')
    _require(os.environ.get('MAVEN_ROLE') == 'worker' and os.environ.get('MAVEN_TEAM_DIRECTORY') == str(directory)
             and terminal and re.fullmatch(r't[0-9a-z]+', terminal),
             'Run this inside the assigned worker terminal with its launch environment.')
    return terminal


def _worker_terminal(directory, m):
    _require(_worker_environment(directory) == m.get('terminal'),
             'Run this inside the assigned worker terminal with its launch environment.')


def _submission(action, directory, input_file):
    if input_file is None:
        raw = sys.stdin.buffer.read(DOC_LIMIT + 1)
        _require(len(raw) <= DOC_LIMIT, 'Evidence exceeds 64 KiB. Use protected pointers and minimal summaries.')
        _require(raw and not raw.isspace(), f'No {action} JSON on stdin. Redirect one UTF-8 JSON object into maven-fleet {action}, '
                              'or use --input-file NAME for a private draft in this case.')
    else:
        _require(input_file not in ('journal.jsonl', 'report.json', REPORT_RECEIPT, OUTPUT_ADDENDUM),
                 'Select an unpublished draft, not the official journal, report or publication receipt.')
        try:
            raw = case.private_bytes(directory, input_file, DOC_LIMIT)
        except case.TeamInputError as exc:
            raise EvidenceError(f'--input-file: {exc}') from None
        except OSError:
            raise EvidenceError('--input-file must name an existing, readable, single-link private (0600) regular draft '
                                'in the selected case directory, not a path or symlink.') from None
        _require(raw and not raw.isspace(), f'The selected draft is empty. Supply one {action} JSON object, not an empty file.')
    return _decode(raw)


def _complete_report(doc, events):
    # A final report cannot be revised to add omitted journal evidence at close-out.
    _require(len(doc['actions']) == len(events), 'The final report must include every published event_id in actions.')
    outputs = {o['path']: o['sha256'] for o in doc['outputs']}
    refs = {p['proposal_id']: p for p in doc['proposals']}
    for e in events:
        _require(all(outputs.get(o['path']) == o['sha256'] for o in e['outputs']) and
                 all(refs.get(p['proposal_id']) == p for p in e['proposals']),
                 'Include the exact output and proposal pins from every journal event in the final report.')


def _output_addendum(evidence, journal):
    report = evidence['report']
    pub = evidence['report_publication']
    _require(pub['status'] == 'published' and report['verdict'] in ('blocked', 'incomplete'),
             'Output recovery is only for a command-published blocked or incomplete report.')
    reported = {o['path'] for o in report['outputs']}
    missing = {o['path']: o for event in evidence['journal'] for o in event['outputs'] if o['path'] not in reported}
    _require(missing, 'No journal output paths are absent from this report.')
    return {'schema': 1, **{k: report[k] for k in IDS}, 'report_sha256': pub['sha256'],
            'journal_sha256': hashlib.sha256(journal).hexdigest(), 'outputs': list(missing.values())}


def require_handback(evidence):
    """Stopping a worker requires a full accounting, not a successful work verdict."""
    report = evidence['report']
    _require(report and evidence['hello'], 'Recover the verified worker hello and final report before handback.')
    if report['verdict'] != 'complete':
        _require(evidence['report_publication']['status'] == 'published',
                 'An incomplete or blocked handback needs its matching publication receipt; do not accept a staged report.')
    workflows = report['owner_workflows']
    _require(all(w['status'] != 'active' for w in workflows) and
             {e['owner_workflow_id'] for e in evidence['journal'] if 'owner_workflow_id' in e}
             <= {w['workflow_id'] for w in workflows},
             'Hand back every owner workflow before exit or cleanup; do not infer authority from a missing workflow.')
    if 'output_addendum' in evidence:
        report = {**report, 'outputs': report['outputs'] + evidence['output_addendum']['outputs']}
    _complete_report(report, evidence['journal'])
    return report


_LIVE_RECOVERY = ('Cannot verify the live worker terminal, native session and caller. Have the leader inspect '
                  'maven-fleet status for this case; do not publish from another process or terminal.')
_BUSY_RECOVERY = ('The bounded wait for the case, installation or project lock expired before publication. '
                  'This invocation published nothing. Let the current operation finish, then submit '
                  'the same command and unchanged evidence in the original worker; do not replay the work.')
_ALREADY_STARTED = ('This launch already acknowledged release. Check maven-fleet status and checkin with the leader '
                    'before continuing in this worker. Do not restart the brief or repeat any work.')


def _same_launch(launch, current):
    fields = (*IDS, 'machine', 'profile', 'cwd', 'name', 'brief_sha256', 'required_clis', 'fleet_launch',
              'launch_id', 'launch_argv', 'resume_boundary', 'route', 'session_dir', 'worker_agy')
    if launch['state'] != 'launching' or launch.get('terminal') is not None:
        fields += ('terminal', 'terminal_created_at')
    _require(all(current.get(k) == launch.get(k) for k in fields) and
             all(not launch.get(k) or current.get(k) == launch[k] for k in ('native_identity', 'session_file', 'conversation_id')),
             'Worker launch changed during verification. Do not start work or publish from this terminal.')


def _worker_case(action, directory, launch=None, *, startup_deadline=None):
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
    states = ('launched', 'ready') if action == 'hello' else ('ready',)
    _require(m['state'] in states, 'Check launch status. Only a verified ready worker can publish evidence.')
    if action != 'hello' and m.get('fleet_launch'):
        _require(m.get('start_acknowledged') is True and m.get('native_identity'),
                 'Wait for maven-fleet hello --wait-ready to acknowledge this launch before publishing evidence.')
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
    raw = _optional(directory, 'hello.json', DOC_LIMIT)
    previous = _decode(raw) if raw is not None else None
    prior = _prior_hello(m) if 'resume_boundary' in m else None
    doc = {**{k: m[k] for k in (*IDS, 'machine', 'profile', 'cwd', 'brief_sha256')}, 'schema': 1, 'role': 'worker',
           **{k: obs[k] for k in ('observed_name', 'terminal', 'session_file')},
           'context_call_id': context_call_id, 'resolved_clis': resolved}
    if is_agy(m):
        doc['conversation_id'] = obs['conversation_id']
    if raw is None:
        _require(prior is None, 'The pinned prior hello is missing. Preserve the case for recovery.')
    elif prior is not None and previous == prior:
        _require(_optional(directory, 'report.json', DOC_LIMIT) is None,
                 'A final report already exists. Preserve the evidence for leader close-out, not a new hello.')
        _require(prior['context_call_id'] != context_call_id, 'Resumed worker reused an old context call ID.')
        _require(_optional(directory, 'journal.jsonl', JOURNAL_LIMIT) is not None,
                 'The prior journal is missing. Preserve the original case for recovery.')
    else:
        validate_hello(previous, m)
        _require(previous['session_file'] == doc['session_file'], 'Existing hello identifies a different native session.')
        # A grant appearing or disappearing later does not change the original observation.
        doc['observed_name'] = previous['observed_name']
        if prior is not None and previous['context_call_id'] != context_call_id:
            verify_context(m, obs['session_file'], previous['context_call_id'])
    pin = identity is not None and not m.get('native_identity')
    if pin:
        m['native_identity'] = identity
    if is_agy(m) and (not m.get('conversation_id') or not m.get('session_file')):
        m.update(conversation_id=doc['conversation_id'], session_file=doc['session_file'])
        pin = True
    validate_hello(doc, m)
    _require(len(canonical(doc).encode()) + 1 <= DOC_LIMIT, 'Worker hello exceeds the evidence size limit.')
    if pin:
        case.save_case(directory, m)  # A nameless hello must never precede its independently observed pin.
    if raw is None:
        if _optional(directory, 'journal.jsonl', JOURNAL_LIMIT) is None:
            case.private_write_bytes(directory, 'journal.jsonl', b'')
        case.private_create(directory, 'hello.json', doc)
    elif previous != doc:
        case.private_write(directory, 'hello.json', doc)
    if 'worker_path_blocked' in m:
        del m['worker_path_blocked']
        case.save_case(directory, m)
    return doc


def _worker_command(action, directory, *, input_file=None, before=None, wait_ready=False, summary=None, outputs=None):
    from tools.team_launch import worker_observation
    automatic = summary is not None
    _require(not outputs or automatic, 'Use --output with report --summary, or supply the full report as JSON.')
    if automatic:
        _require(action == 'report' and input_file is None, 'Use either report --summary or --input-file, not both.')
        _short(summary, 512, 'summary')
        _list(outputs or [], _output_path, '--output')
    deadline = time.monotonic() + 90 if wait_ready else None
    launch = _worker_case(action, directory, startup_deadline=deadline)
    if action == 'hello':
        _require(not wait_ready or launch.get('start_acknowledged') is not True, _ALREADY_STARTED)
        # Check before observing the terminal: the observation itself needs hc.
        resolved, missing = _worker_paths(launch)
        if missing:
            with case.case_lock(directory):
                m = _worker_case(action, directory, launch)
                # An accepted start is irreversible, even if a later shell loses its PATH.
                _require(m.get('start_acknowledged') is not True, _ALREADY_STARTED)
                check = {'resolved_clis': resolved, 'missing_clis': missing}
                changed = m.get('worker_path_blocked') != check or m['state'] != 'launched'
                if m['state'] == 'ready':
                    m['ever_ready'] = True
                m.update(worker_path_blocked=check, state='launched')
                result = path_blocked(m)
                if changed:
                    case.save_case(directory, m)
                return result
    elif action != 'journal-ids' and input_file is None and not automatic:
        # Never hold the case lock (or let a live observation age) waiting on a pipe.
        doc = _submission(action, directory, None)
    # Neither a core call nor a slow native context scan may stall leader release.
    try:
        obs = worker_observation(launch)
    except CollectiveError as exc:
        return {'status': 'blocked', **{k: launch[k] for k in IDS}, **exc.diagnostic(directory, launch)}
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        raise EvidenceError(_LIVE_RECOVERY) from None
    if action == 'hello':
        scope = launch
        if is_agy(launch):
            _observed_identity(launch, obs)
            scope = {**launch, 'conversation_id': obs['conversation_id']}
        context_call_id = _worker_context(obs['session_file'], scope)
        with case.case_lock(directory):
            m = _worker_case(action, directory, launch)
            _require(not wait_ready or m.get('start_acknowledged') is not True, _ALREADY_STARTED)
            doc = _save_hello(directory, m, obs, context_call_id, resolved)
        if wait_ready:
            return _wait_for_leader(directory, doc, launch=m, until=deadline)
        return {'status': 'hello', **{k: doc[k] for k in (*IDS, 'resolved_clis')}}
    with case.case_lock(directory):
        m = _worker_case(action, directory, launch)
        _observed_identity(m, obs)
        raw_hello = _optional(directory, 'hello.json', DOC_LIMIT)
        hello = _current_hello(_decode(raw_hello) if raw_hello is not None else None, m)
        _require(hello is not None, 'The ready worker hello is missing. Preserve this case and have the leader inspect status.')
        _require(hello['session_file'] == obs['session_file'],
                 'The live native session differs from the verified worker hello. Preserve this case; do not publish.')
        if action == 'journal-ids':
            return _journal_ids(obs['session_file'], m, before)
        journal = _optional(directory, 'journal.jsonl', JOURNAL_LIMIT)
        _require(journal is not None, 'The verified worker journal is missing. Preserve the case for review; do not recreate it.')
        events = _events(journal, m)
        additions = []
        if automatic:
            from .team_capture import handback
            doc, additions = handback(m, hello, events, summary, outputs or [])
            events.extend(additions)
        else:
            if is_agy(m) and action == 'report':
                verify_context(m, obs['session_file'], hello['context_call_id'])
            if input_file is not None:
                doc = _submission(action, directory, input_file)
        # Accept explicit worker-authored spellings only here, after the live observation.
        # Stored testimony and authority remain canonical and strictly validated.
        if isinstance(doc, dict):
            if action == 'journal' and doc.get('actor') == m['name']:
                doc['actor'] = 'worker'
            elif action == 'report' and doc.get('verdict') == 'completed':
                doc['verdict'] = 'complete'
        if action == 'journal':
            _event(doc, m)
        else:
            _report(doc, m, events)
            _complete_report(doc, events)
        decisions = {d['proposal_id'] for d in doc.get('decisions', []) if 'proposal_id' in d}
        for index, p in enumerate(doc['proposals']):
            _require(os.environ.get('MAVEN_PROPOSAL_DIR') == str(directory),
                     'The worker proposal directory differs from this case. Use the original verified worker environment.')
            try:
                validated = validate_proposal(p['proposal_id'])
            except (OSError, InvalidProposal):
                raise EvidenceError(f'proposals[{index}]: cannot validate the private typed proposal. Use maven-proposal '
                                    'validate --id with its full proposal UUID in the assigned worker; do not reapply it.') from None
            _require(all(validated[k] == p[k] for k in p) and all(validated[k] == m[k] for k in IDS) and
                     (p['proposal_id'] not in decisions or validated['kind'] == 'decision'),
                     'Proposal identity, record kind, or digest differs from the bound typed proposal.')
            _require(not automatic or validated['kind'] != 'decision',
                     'For decision proposals use the full JSON report with the exact owner interaction and decision link.')
        if action == 'journal':
            for old in events:
                if old['event_id'] == doc['event_id']:
                    _require(old == doc, 'Event ID already names different testimony. Append a new event; do not replace it.')
                    return {'status': 'journaled', 'event_id': doc['event_id']}
            _require(not any(os.path.lexists(directory / name) for name in ('report.json', REPORT_RECEIPT)),
                     'A final report or publication receipt already exists. Do not append or change testimony; use leader close-out.')
            line = (canonical(doc) + '\n').encode('utf-8')
            _require(len(line) <= DOC_LIMIT and len(journal) + len(line) <= JOURNAL_LIMIT and len(events) < MAX_EVENTS,
                     'Journal capacity reached. Preserve it and request leader close-out.')
            _verify_journal_operation(obs['session_file'], m, doc)
            try:
                case.private_write_bytes(directory, 'journal.jsonl', journal + line)
            except OSError:
                raise EvidenceError('Journal write not confirmed. Have the leader use checkin to inspect the original '
                                    'event_id and testimony before any resubmission. Never replay the underlying work.') from None
            return {'status': 'journaled', 'event_id': doc['event_id']}
        payload = case._json(doc)
        _require(len(payload) <= DOC_LIMIT, 'Encoded report exceeds 64 KiB. Use protected pointers and minimal summaries.')
        previous = _optional(directory, 'report.json', DOC_LIMIT)
        if previous is None:
            _require(not os.path.lexists(directory / REPORT_RECEIPT),
                     'A publication receipt exists without its report. Preserve the case; do not recreate the report.')
            direct = [d for d in doc['decisions'] if 'entry_sha256' in d]
            if direct:
                with closing(LocalApplication()) as app, app.local(m['cwd'], project_id=m['project_id']) as store:
                    token = store.context_view(active=False, nexus=False)['token']
                    for d in direct:
                        _require(accepted_decision_pin(store, token, d['decision_id']) == d['entry_sha256'],
                                 'Verify the accepted decision in this project and use its exact current inventory digest.')
            try:
                if additions:
                    lines = [case._json(event) for event in additions]
                    _require(len(events) <= MAX_EVENTS and all(len(line) <= DOC_LIMIT for line in lines)
                             and len(journal) + sum(map(len, lines)) <= JOURNAL_LIMIT,
                             'Journal capacity reached. Preserve it and request leader close-out.')
                    # One atomic append of the complete validated batch. An interrupted retry
                    # recognizes these events by native operation, without replaying the tools.
                    case.private_write_bytes(directory, 'journal.jsonl', b''.join([journal, *lines]))
                # Create the receipt last. A crash between files leaves inspectable testimony, not proof.
                case.private_create(directory, 'report.json', doc)
                case.private_create(directory, REPORT_RECEIPT, _receipt(m, hashlib.sha256(payload).hexdigest()))
            except OSError:
                raise EvidenceError('Report publication not confirmed. Have the leader use checkin to inspect the journal, '
                                    'report and its receipt. Do not copy a draft over report.json or repeat work.') from None
        else:
            _require(not additions and previous == payload,
                     'A different final report already exists. Preserve it for leader close-out; do not replace it.')
            _require(_local_publication(directory, previous, m)['status'] == 'published',
                     'The existing report has no matching publication receipt. Preserve it for explicit leader review; '
                     'do not resubmit it as published.')
        return {'status': 'reported', 'verdict': doc['verdict']}


def _remote_file(route, path, *, byte_limit, optional=False, offset=None, limit=None):
    page = ['--offset', str(offset), '--limit', str(limit)] if offset is not None else []
    result = subprocess.run(['hc', 'file', 'read', '--on', route, *page, str(path)],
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
    from tools.fleet_routes import verified_route
    route = verified_route(args.observer, args.machine)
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
    raw = _remote_file(route, directory / 'journal.jsonl', offset=args.offset, limit=args.limit + 1,
                       byte_limit=JOURNAL_LIMIT, optional=hello is None)
    lines = raw.splitlines() if raw is not None else []
    _require(len(lines) <= args.limit + 1 and args.offset - 1 + len(lines) <= MAX_EVENTS)
    more = len(lines) > args.limit
    entries = _events(b''.join(line + b'\n' for line in lines[:args.limit]), m)
    # The digest covers the whole file, not parsed JSON or a reconstructed line page.
    def whole(name):
        return _remote_file(route, directory / name, byte_limit=DOC_LIMIT, optional=True)

    report_raw = whole('report.json')
    report = _report(_decode(report_raw), m) if report_raw is not None else None
    publication = _publication(report_raw, m, lambda: whole(REPORT_RECEIPT))
    from . import team_revival
    revival = team_revival.summary(document(team_revival.FILE), m) if 'revival_scope' in m else None
    return _page(m, hello, entries, report, publication, args.offset, more, 'herdr_file_pull', revival)


def _page(m, hello, entries, report, publication, offset, more, transport, revival):
    result = {**{k: m[k] for k in IDS}, 'status': 'checked_in', 'transport': transport, 'testimony_only': True,
              'hello': hello, 'journal': entries, 'report': report, 'report_publication': publication,
              'next_offset': offset + len(entries) if more else None}
    if revival is not None:
        from .team_revival import next_cue_at
        result['revival'] = {**revival, 'next_cue_at': next_cue_at(m, revival) if report is None else None}
    if publication['status'] == 'unverified':
        result.update(status='report_unverified', next_action='Publication is unverified. Preserve the evidence for '
                      'leader review; do not recreate a missing file, overwrite the report or replay work.')
    elif hello is None or report is None:
        result.update(status='awaiting_report' if hello else 'awaiting_hello',
                      next_action='Consult the next file check-in after the worker publishes evidence; do not replay actions.')
    return result


_AWAITING_LEADER_ACTION = ('Hello is saved. Ask the leader to check maven-fleet status for this directory; '
                           'repeat hello --wait-ready once in this worker. Do not start on a timeout.')


def _acknowledge(directory, m, hello, until):
    from tools.team_launch import worker_observation
    try:
        obs = worker_observation(m)
        _observed_identity(m, obs)
        _require(m['session_file'] == hello['session_file'] == obs['session_file'] and
                 m.get('observed_name') == hello['observed_name'] and
                 _worker_context(obs['session_file'], m) == hello['context_call_id'])
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        # Unlike a failed initial observation, this follows hello publication.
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
            saved = _decode(case.private_bytes(directory, 'hello.json', DOC_LIMIT))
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
        action = args.work_action
        directory = Path(args.directory)
        _require(directory.is_absolute() and str(directory) == str(args.directory) and '..' not in directory.parts,
                 'Select the exact absolute assignment/session directory.')
        if action != 'checkin':
            input_file = getattr(args, 'input_file', None)
            try:
                return _worker_command(action, directory, input_file=input_file, before=getattr(args, 'before', None),
                                       wait_ready=getattr(args, 'wait_ready', False), summary=getattr(args, 'summary', None),
                                       outputs=getattr(args, 'output', None))
            except CoordinationBusy:
                return {'status': 'blocked', 'error': 'worker_case_busy', 'next_action': _BUSY_RECOVERY}
        _require(1 <= args.offset <= MAX_EVENTS + 1 and 1 <= args.limit <= 64, 'Use a one-based offset and a limit of 1–64.')
        if any((args.machine, args.observer, args.cwd, args.assignment_id, args.session_id)):
            return _remote(args, directory)
        with case.case_lock(directory):
            m = case.load_case(directory)
            ev = read_evidence(directory, m)
            if blocked := path_blocked(m):
                return blocked
        start = args.offset - 1
        return _page(m, ev['hello'], ev['journal'][start:start + args.limit], ev['report'], ev['report_publication'], args.offset,
                     len(ev['journal']) > start + args.limit, 'local_files', ev.get('revival'))
    except (OSError, subprocess.SubprocessError, KeyError, TypeError, UnicodeError, InvalidJSON, RecursionError, ValueError) as exc:
        # Schemas, remote diagnostics, transcript text, paths and input cannot escape on error.
        return {'status': 'blocked', 'error': 'worker_evidence_unavailable',
                'next_action': str(exc) if isinstance(exc, (EvidenceError, case.TeamInputError)) else
                'Check the exact launch identity, worker MCP context, private evidence and command schema before proceeding.'}


def register(subparsers):
    for name, help_text in [('hello', 'Verify the worker PATH, MCP context, terminal, native session and any observed grant.'),
                            ('journal', 'Append one sanitized, scoped material event.'),
                            ('journal-ids', 'List the latest 32 public root interaction and tool-call IDs, oldest first; no contents.'),
                            ('report', 'Publish the final sanitized, scoped worker report.'),
                            ('checkin', 'Read reported evidence only; no sends or execution.')]:
        parser = subparsers.add_parser(name, help=help_text)
        parser.add_argument('--directory', required=True, help='Exact absolute path to the assignment/session case.')
        if name in ('journal', 'report'):
            parser.add_argument('--input-file', metavar='NAME',
                                help='Read one unpublished UTF-8 JSON object from this 0600 draft in the case directory '
                                     '(basename only, at most 64 KiB). Default: read one JSON object from stdin.')
            parser.description = ('Use the assigned ready worker terminal. Required: schema (integer 1), project_id, '
                                  'assignment_id and session_id (exact manifest UUIDs), outputs [{path,sha256}], '
                                  'proposals [{proposal_id,record_id,sha256}], and ' +
                ('event_id (new UUID), scope (assignment_id), actor (owner/worker/leader), kind '
                 '(action/forwarded_proposal/owner_decision/milestone), operation, operation_id, status '
                 '(attempted/confirmed/unknown). Use journal-ids for the native tool-call or public interaction ID; '
                 'do not invent a label. The verified worker’s own callsign as actor is stored as worker.' if name == 'journal' else
                 'verdict (complete/incomplete/blocked), summary, sources, observations, inferences, open_questions '
                 '(arrays of single-line strings), actions (published event UUIDs), decisions, owner_workflows (arrays). '
                 'Each decision links decision_id and the genuine owner interaction_id to either entry_sha256 '
                 '(accepted local decision inventory digest) or proposal_id (typed proposal). '
                 'The verdict completed is stored as complete. An unchanged final report is idempotent; a different '
                 'report cannot replace it.'))
        if name == 'report':
            parser.description = ('For a routine complete handback use --summary with optional --output paths. '
                                  'For exceptions supply JSON instead. JSON format: ' + parser.description)
            parser.add_argument('--summary', help='Publish a complete report from verified native calls and retained outputs.')
            parser.add_argument('--output', action='append', metavar='RELATIVE',
                                help='Require this project-relative deliverable among observed outputs (repeatable).')
        if name == 'journal-ids':
            parser.add_argument('--before', metavar='ID', help='List the preceding page ending just before this native ID.')
        if name == 'hello':
            parser.add_argument('--wait-ready', action='store_true', help='Wait up to 90 seconds for leader verification and acknowledge release once.')
        if name == 'checkin':
            parser.add_argument('--offset', type=int, default=1, help='First journal event (one-based).')
            parser.add_argument('--limit', type=int, default=16, help='At most 1–64 journal events per page.')
            for key, text in [('machine', 'Remote worker stable machine ID'), ('observer', 'Local stable machine ID'),
                              ('cwd', 'Local bound project directory'), ('assignment-id', 'Exact remote task UUID'),
                              ('session-id', 'Exact remote session UUID')]:
                parser.add_argument('--' + key, help=text + ' (all five required for a Herdr file pull).')
        parser.set_defaults(run=_run, work_action=name)
