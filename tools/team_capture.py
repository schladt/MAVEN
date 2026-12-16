"""Project verified root calls into ordinary worker testimony. Never execute a transcript."""
import os
from pathlib import Path
import re
import shlex
import stat
from uuid import UUID, uuid5

from . import team_work as work
from .team_work import EvidenceError, _require
from .uninstall.common import checked_path, file_digest


_MANUAL = (' Inspect checkin and journal-ids in the same worker. Account for exceptions with journal and the full '
           'JSON report; do not repeat the work.')
_UNCERTAIN = 'Cannot confirm a unique, completed public root operation from the native evidence.' + _MANUAL
_OUTPUT = ('Use --output only for retained, regular project files from observed writes or edits. '
           'Check the path, current bytes and any earlier journal pins.' + _MANUAL)
_READS = {'read', 'grep', 'glob', 'find', 'ls', 'web_search', 'read_file', 'list_dir', 'grep_search',
          'find_by_name', 'view_file', 'view_file_outline', 'search_web', 'list_resources', 'read_resource'}


def _root(m, hello):
    """Use the same native parser as close, without child traversal, lease probes or cleanup."""
    path = Path(hello['session_file'])
    context = hello['context_call_id']
    gaps = set()
    try:
        if work.is_agy(m):
            from . import fleet_agy_history as agy
            snapshot = agy._read(agy.history_path(m).parent, m, session_file=path, review=True,
                                 required_id=context, gaps=gaps)
            _require(snapshot.proof == context and len(snapshot.ids) == 1, _UNCERTAIN)
            entries = snapshot.entries.values()
        else:
            from . import team_close
            before = path.lstat()
            _require(before.st_size <= work.SESSION_SCAN_LIMIT, _UNCERTAIN)
            work.verify_context(m, path, context)
            _, native, _, _ = team_close._transcript(path, m, True, gaps=gaps)
            after = path.lstat()
            _require(os.path.samestat(before, after) and before.st_ctime_ns == after.st_ctime_ns
                     and 'opaque_history' not in gaps, _UNCERTAIN)
            entries = native.values()
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
        raise EvidenceError(_UNCERTAIN) from None
    calls, seen = {}, set()
    for item in entries:
        ident = item['operation_id']
        _require(ident not in seen, _UNCERTAIN)
        seen.add(ident)
        if item['role'] == 'tool':
            calls[ident] = item
    _require(context in calls, _UNCERTAIN)
    return calls, 'overlapping_calls' in gaps


def _fleet_command(source):
    # Only exempt a standalone setup/publication command. A pipe, substitution,
    # shell wrapper or second command is not the publication itself.
    if not isinstance(source, str) or not source.startswith(('maven-fleet ', 'maven-team ')):
        return None
    literal = re.sub(r"'[^']*'|\"\$MAVEN_TEAM_DIRECTORY\"|\"[^\"\\$`!]*\"", '', source)
    if not re.fullmatch(r'[\w .=/+,:@%-]+', literal):
        return None
    words = shlex.split(source)
    if len(words) > 1 and words[1] in ('hello', 'journal', 'journal-ids', 'report', 'checkin', 'read-followup'):
        return words[1]
    return None


def _edit_targets(args, m):
    if work.is_agy(m):
        return [work._file_argument(args, work._AGY_PATHS)]
    # Structured edits identify their file directly. In the free-form OMP
    # grammar only unescaped, line-leading @@:open headers name files.
    if 'path' in args:
        _require(not args.keys() & {'input', 'patch'} and not any(isinstance(e, dict) and 'path' in e
                 for e in args.get('edits', [])), _UNCERTAIN)
        return [args['path']]
    if 'edits' in args:
        _require(isinstance(args['edits'], list) and args['edits'] and not args.keys() & {'input', 'patch'}, _UNCERTAIN)
        return [edit['path'] for edit in args['edits']]
    patch = work._file_argument(args, {'input', 'patch'})
    _require(isinstance(patch, str) and patch.startswith('@@:open '), _UNCERTAIN)
    return [line[8:] for line in patch.split('\n') if line.startswith('@@:open ')]


def _material(item, m):
    """Return a content-free description and exact targets, not an inferred external effect."""
    name, args = item['name'], item['arguments']
    if direct := work.direct_write(item, m):
        path, sha = direct
        return 'Completed a native file write.', {path: sha}
    if work.is_agy(m) and name == 'write_file' and not args.keys() - work._AGY_PATHS - {'toolSummary'}:
        # A path without the original content has no independent comparison.
        _require(work._file_result(item) and re.match(r'(?i)^(?:successfully )?(?:wrote|written|created|saved)\b',
                 work._completed_text(item)), _UNCERTAIN)
        return 'Completed a native file write.', {work._target(work._file_argument(args, work._AGY_PATHS), m): None}
    if name in (('edit_file', 'replace_file_content', 'multi_replace_file_content') if work.is_agy(m) else ('edit',)):
        _require(work._file_result(item), _UNCERTAIN)
        return 'Completed a native file edit.', {work._target(raw, m): None for raw in _edit_targets(args, m)}
    text = work._completed_text(item)
    _require(text, _UNCERTAIN)
    if name == ('run_command' if work.is_agy(m) else 'bash'):
        source = args.get('CommandLine' if work.is_agy(m) else 'command')
        _require(isinstance(source, str) and source.strip() and not any(
                 args.get(k) for k in ('name', 'async', 'pty', 'ready', 'IsDaemon')) and
                 not re.search(r'(?im)^(?:\[exit code [1-9]|Command exited with code [1-9]|Background job|'
                               r'Running in background|\[backgrounded|proc://|error\b|failed\b)', text), _UNCERTAIN)
        return 'The native shell returned without a tool error; no additional effect inferred.', {}
    if work.is_agy(m) and name == 'call_mcp_tool' and args.get('ServerName') == 'maven':
        name, args = args.get('ToolName'), args.get('Arguments')
        if isinstance(args, str):
            args = work._decode(args.encode())
    if name in ('maven_local_write', 'mcp__maven_local_write', 'mcp__maven_maven_local_write', 'mcp_maven_maven_local_write'):
        reply = work._decode(text.encode())
        _require(isinstance(args, dict) and args.get('cwd') == m['cwd'] and not args.get('use_home')
                 and args.get('kind') != 'decision' and not args.get('erase') and args.get('project_id') == m['project_id']
                 and isinstance(reply, dict) and reply.get('status') == 'local' and work._uuid(reply.get('id'))
                 and args.get('id') in (None, reply['id']), _UNCERTAIN)
        return 'The local store confirmed record ' + reply['id'] + '.', {}
    raise EvidenceError(_UNCERTAIN)


def _pin(m, path, expected):
    try:
        target = checked_path(Path(m['cwd']) / work._target(path, m))
        info = target.lstat()
        _require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, _OUTPUT)
        sha = file_digest(target)
        _require(expected in (None, sha), _OUTPUT)
        return {'path': path, 'sha256': sha}
    except (OSError, ValueError):
        raise EvidenceError(_OUTPUT) from None


def handback(m, hello, events, summary, declared):
    """Prepare the full batch in memory. The caller validates and publishes under the case lock."""
    _require(all(e['status'] == 'confirmed' and e['kind'] != 'owner_decision' and 'owner_workflow_id' not in e
                 for e in events), 'Resolve owner workflows, decisions or uncertain actions in the full JSON report.' + _MANUAL)
    namespace = UUID(m['session_id'])
    # Reconstruct an interrupted batch, rather than treating its prior pins as
    # independent evidence if a native call or result has since disappeared.
    prior = {e['operation_id']: e for e in events if e['event_id'] == str(uuid5(namespace, e['operation_id']))}
    recorded = {e['operation_id'] for e in events if e['actor'] == 'worker' and e['kind'] == 'action'} - prior.keys()
    refs = {p['proposal_id']: p for e in events for p in e['proposals']}
    final = {o['path']: (None, o['sha256']) for e in events if e['operation_id'] not in prior for o in e['outputs']}
    calls, overlapping = _root(m, hello)
    base = {'schema': 1, **{k: m[k] for k in work.IDS}}
    additions = {}
    started = False
    for ident, item in calls.items():
        name, args = item['name'], item['arguments']
        if ident == hello['context_call_id']:
            started = True
        if name in _READS or name in work.CONTEXT_TOOLS or name in ('mcp_maven_maven_context', 'maven_local_read',
                'mcp__maven_local_read', 'mcp__maven_maven_local_read', 'mcp_maven_maven_local_read'):
            continue
        if work.is_agy(m) and name == 'call_mcp_tool' and args.get('ServerName') == 'maven' and args.get('ToolName') in (
                'maven_context', 'maven_local_read'):
            continue
        if name in ('bash', 'run_command'):
            source = args.get('command' if name == 'bash' else 'CommandLine')
            if verb := _fleet_command(source):
                _require('result' in item or verb == 'report' and ident == next(reversed(calls)), _UNCERTAIN)
                continue
            if source == 'mcp__maven_context --help' or work._context_request(item, m) in ('receipt', 'full'):
                continue
        if ident in recorded and name not in ('write', 'edit', 'write_file', 'write_to_file', 'edit_file',
                                             'replace_file_content', 'multi_replace_file_content'):
            continue
        _require(started or ident in recorded, _UNCERTAIN)
        try:
            description, targets = _material(item, m)
        except (ValueError, KeyError, TypeError):
            raise EvidenceError(_UNCERTAIN) from None
        for path, expected in targets.items():
            _require(not overlapping or path not in final or ident in recorded, _UNCERTAIN)
            final[path] = (None if ident in recorded else ident), expected
        if ident in recorded:
            continue
        additions[ident] = {**base, 'event_id': str(uuid5(namespace, ident)), 'scope': m['assignment_id'],
                            'kind': 'action', 'actor': 'worker', 'status': 'confirmed', 'operation_id': ident,
                            'operation': description, 'outputs': [], 'proposals': []}
    _require(set(declared) <= final.keys() and len(final) <= 64, _OUTPUT)
    outputs = []
    for path in sorted(final):
        ident, expected = final[path]
        pin = _pin(m, path, expected)
        outputs.append(pin)
        # The final bytes are evidence only for the last sequential edit, never an intermediate version.
        if ident is not None:
            additions[ident]['outputs'].append(pin)
    _require(all(additions.get(ident) == event for ident, event in prior.items()), _UNCERTAIN)
    batch = [work._event(e, m) for ident, e in additions.items() if ident not in prior]
    report = {**base, 'summary': summary, 'verdict': 'complete', 'outputs': outputs, 'proposals': list(refs.values()),
              'actions': [e['event_id'] for group in (events, batch) for e in group], 'decisions': [], 'owner_workflows': [],
              'sources': [], 'observations': [], 'inferences': [], 'open_questions': []}
    return report, batch
