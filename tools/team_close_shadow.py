"""Generate a private close review from this launch's corroborated operations only."""
from collections import defaultdict
from pathlib import Path
import re
import shlex

from . import team_case, team_launch, team_readback, team_work
from .reconcile_records import digest, record_uuid


def _literal(word):
    # shlex.split alone would erase the difference between a literal and a
    # command substitution. Require an exact round-trip to a quoted argument.
    try:
        value, = shlex.split(word)
    except ValueError:
        return None
    if word in (shlex.quote(value), "'" + value.replace("'", "'\\''") + "'"):
        return value
    return None


def _submission(source, document, piped):
    if piped is not None and not source:
        payload = piped
    elif piped is None and source.startswith(" <<'JSON'\n") and source.endswith('\nJSON'):
        payload = source[len(" <<'JSON'\n"):-len('\nJSON')]
    elif piped is None and source.startswith(" <<< '"):
        payload = _literal(source[5:])
    else:
        return False
    try:
        return bool(payload) and team_case._json(team_work._decode(payload.encode())) == team_case._json(document)
    except (ValueError, RecursionError):
        return False


def _consume(source, value, *, directory=False):
    """Consume exactly one literal shell word, preserving all remaining syntax."""
    words = [shlex.quote(value), "'" + value.replace("'", "'\\''") + "'"]
    if not any(c in value for c in ('$', '`', '"', '\\', '!')):
        words.append('"' + value + '"')
    if directory:
        words.append('"$MAVEN_TEAM_DIRECTORY"')
    for word in words:
        prefix = ' ' + word
        if source == prefix or source.startswith(prefix + ' '):
            return source[len(prefix):]
    return None


def _shortcut(source, report):
    # The shortcut discovers every write. --output can assert a subset of
    # those paths; the independent operation comparison below still covers all.
    if report['verdict'] != 'complete' or any(report[k] for k in (
            'decisions', 'owner_workflows', 'proposals', 'open_questions', 'observations', 'inferences', 'sources')):
        return False
    try:
        words = shlex.split(source)
    except ValueError:
        return False
    summary = False
    remaining = {o['path'] for o in report['outputs']}
    if len(words) % 2:
        return False
    for i in range(0, len(words), 2):
        flag, value = words[i], words[i + 1]
        if flag == '--summary' and not summary and value == report['summary']:
            summary = True
        elif flag == '--output' and value in remaining:
            remaining.remove(value)
        else:
            return False
        if not source.startswith(' ' + flag + ' '):
            return False
        source = _consume(source[len(flag) + 1:], value)
        if source is None:
            return False
    return summary and not source


def _command(item, directory, m, work, events, text):
    args = item['arguments']
    if team_launch.is_agy(m):
        prefix = 'Command exited with code 0.\n\nCommand output:\n'
        if (not text.startswith(prefix) or args.get('IsDaemon') or args.get('BypassSandbox') or
                args.keys() - {'CommandLine', 'WaitMsBeforeAsync', 'IsDaemon', 'BypassSandbox',
                               'NotificationTimeoutSeconds', 'toolSummary'}):
            return None
        text = text[len(prefix):]
        source = args.get('CommandLine')
    else:
        if (args.keys() - {'i', 'command', 'timeout', 'pty', 'async', 'name', 'ready', 'notify'} or
                any(args.get(k) is not None for k in ('name', 'ready', 'notify')) or
                any(args.get(k) not in (None, False) for k in ('async', 'pty'))):
            return None
        source = args.get('command')
        if source == 'mcp__maven_context --help':
            return 'context_help'
        body, _, footer = text.rstrip().rpartition('\n')
        if team_readback._TOOK.fullmatch(footer):
            text = body
    if not isinstance(source, str) or not source.startswith(('maven-fleet ', 'maven-team ', "printf '%s' ")):
        return None
    try:
        reply = team_work._decode(text.encode())
    except (ValueError, RecursionError):
        return None
    if not isinstance(reply, dict):
        return None
    piped = None
    if source.startswith("printf '%s' "):
        word, _, source = source[len("printf '%s' "):].rpartition(' | ')
        piped = _literal(word)
        if not piped or reply.get('status') not in ('journaled', 'reported'):
            return None
    binary, _, command = source.partition(' ')
    if binary not in ('maven-team', 'maven-fleet') or binary not in work['hello'].get('resolved_clis', {}):
        return None
    verb, _, source = command.partition(' --directory')
    tail = _consume(source, str(directory), directory=True)
    if tail is None:
        return None
    status = reply.get('status')
    if status == 'ready' and (verb, tail) in (('hello --wait-ready', ''), ('hello', ' --wait-ready')):
        if all(k in work['hello'] and reply.get(k) == work['hello'][k] for k in (*team_work.IDS, 'resolved_clis')):
            return 'hello'
    if status == 'journaled' and verb == 'journal':
        event = events.get(reply.get('event_id')) if isinstance(reply.get('event_id'), str) else None
        if event and _submission(tail, event, piped):
            return event['event_id']
    if reply == {'status': 'reported', 'verdict': work['report']['verdict']} and verb == 'report':
        if _submission(tail, work['report'], piped):
            return 'report'
        if piped is None and binary == 'maven-fleet' and _shortcut(tail, work['report']):
            return 'shortcut'
    request = m.get('exit_request') or {}
    if (status == 'ready_to_exit' and isinstance(request.get('id'), str) and verb == 'ready-to-exit' and
            tail == ' --request-id ' + request['id'] + ' --nothing-pending' and
            reply.get('request_id') == request['id'] and reply.get('terminal') == m['terminal'] and
            reply.get('report_sha256') == work['report_publication']['sha256']):
        return 'ready-to-exit'
    return None


def _read_path(raw, directory, root):
    if not isinstance(raw, str) or not raw or not raw.isprintable() or raw.startswith(('~', '//')):
        return None
    path, sep, selector = raw.partition(':')
    if not path or sep and not re.fullmatch(r'(?:raw:)?[0-9,+-]+(?::raw)?|raw', selector):
        return None
    path = root / path
    if path in (directory / 'brief.md', directory / 'manifest.json'):
        return path.name
    if path.is_relative_to(root) and not any(
            part.casefold() in ('..', '.maven', '.git') for part in path.relative_to(root).parts):
        return 'read'
    return None


def _read(name, args, directory, m):
    root = Path(m['cwd'])
    if team_launch.is_agy(m):
        if name not in ('read_file', 'view_file', 'view_file_outline', 'list_dir', 'grep_search', 'find_by_name'):
            return None
        keys = args.keys() & {'Path', 'AbsolutePath', 'FilePath', 'DirectoryPath', 'SearchPath'}
        if len(keys) != 1:
            return None
        return _read_path(args[keys.pop()], directory, root)
    if name == 'read' and args.keys() <= {'i', 'path', 'rev'} and args.get('rev') is None:
        return _read_path(args.get('path'), directory, root)
    if name == 'glob' and args.keys() <= {'i', 'path', 'hidden', 'gitignore', 'limit'} or (
            name == 'grep' and args.keys() <= {'i', 'pattern', 'path', 'case', 'gitignore', 'skip'}
            and isinstance(args.get('pattern'), str)):
        paths = args.get('path') or '.'
        if isinstance(paths, str) and all(_read_path(p.removeprefix('!'), directory, root) == 'read'
                                          for p in paths.split(';')):
            return 'read'
    return None


def _tool(item, directory, m, work, events, links):
    text = team_work._completed_text(item)
    if not text:
        return None
    if links:
        if len(links) == 1:
            event = events[links[0]]
            if event['kind'] == 'action' and len(event['outputs']) == 1:
                output = event['outputs'][0]
                if team_work.direct_write(item, m) == (output['path'], output['sha256']):
                    return 'write'
        return None
    args = item['arguments']
    name = item['name']
    agy = team_launch.is_agy(m)
    if agy:
        from . import fleet_agy_history
        view = fleet_agy_history._view({'name': name, 'args': args}, m)
    else:
        view = team_work._context_request(item, m)
    if view in ('receipt', 'full') and team_work._context_matches(text, view, m):
        return 'context' if item['operation_id'] == work['hello']['context_call_id'] else 'context_read'
    if name == ('run_command' if agy else 'bash'):
        return _command(item, directory, m, work, events, text)
    return _read(name, args, directory, m)


def _summary(texts, summary, m, *, ready):
    if len(texts) != 1:
        return False
    body, sep, trailer = texts[0].partition('\n')
    if body != summary and not (ready and body == 'Ready to exit.'):
        return False
    if not sep:
        return True
    from .project import project_label
    label = project_label(Path(m['cwd']), {**m['binding'], 'project_id': m['project_id']})
    return trailer.removeprefix('\n') in (
        f'MAVEN · {label}: no local change.', f'MAVEN · {label}: saved locally.')


def _prompt_text(item, m):
    """Accept only the native date/cwd preamble, never arbitrary injected instructions."""
    texts = item['text']
    if not texts:
        return None
    if texts[0].startswith('<system-reminder>'):
        header = (r"<system-reminder>\nToday: \d{4}-\d\d-\d\d; current working directory: '" + re.escape(m['cwd'])
                  + r"'\. Do not repeat this information in your reply\.\n</system-reminder>\n?")
        match = re.match(header, texts[0])
        if match:
            if len(texts) == 2 and match.end() == len(texts[0]):
                return texts[1]
            if len(texts) == 1:
                return texts[0][match.end():]
    return texts[0] if len(texts) == 1 else None


def _confirmation(text, m):
    """A literal readiness question is not an instruction or an owner decision."""
    request = m.get('exit_request') or {}
    if not request.get('id') or not text:
        return False
    body = 'Confirm exit request ' + request['id'] + '.'
    if text == body:
        return True
    return re.fullmatch(
        r'\[collective\] message from peer `([a-zA-Z0-9_.-]+)` to you \(`' + re.escape(m['name']) +
        r'`\):\n\n' + re.escape(body) + r'\n\nReply with the `peer_send` tool addressed to `\1` '
        r'if a response is useful\. [0-9]+ relay hops remain in this chain\.', text) is not None


def _agy_handback(directory, m):
    # Tool hooks alone cannot account for user turns. Only the supervisor
    # witnesses the exact startup and the acknowledged exit --notify paste.
    from . import fleet_agy
    request = m.get('exit_request') or {}
    proof = fleet_agy._receipt(m)
    return (proof.get('closed') is True and proof.get('routine_handback') == {
        'request_id': request.get('id'), 'settled_turn': request.get('settled_turn'),
        'intent': digest(['handback', str(directory), request.get('target')])})


def ready(directory, m, work, live):
    """Corroborate the existing supervised handshake, never request it or send input."""
    from .team_exit import _holds, _in_foreground, _terminal_turn, _turn_observation
    request = m.get('exit_request')
    agy = team_launch.is_agy(m)
    if not isinstance(request, dict) or request.get('phase') != ('ready' if live or agy else 'attempted'):
        return False
    target = request.get('target')
    if not isinstance(target, dict):
        return False
    try:
        record_uuid(request.get('id'))
    except ValueError:
        return False
    native = m.get('native_identity')
    if not (m.get('fleet_launch') is True and m.get('start_acknowledged') is True and isinstance(native, dict)
            and native.get('pid') == target.get('pid') and native.get('start') == target.get('start')):
        return False
    if live:
        # A saved ready flag does not prove this exact turn is still idle.
        with team_launch._core(m['machine']) as call:
            row = team_launch._observed(call, m)
            identity = team_launch._live_identity(m, row)
        row = _turn_observation(m, row, identity)
        if (identity['session_file'] != m['session_file'] or identity['pid'] != target.get('pid') or
                identity['start'] != target.get('start') or not _in_foreground(m, row, identity) or
                _terminal_turn(row) not in (('idle', request.get('settled_turn')), ('done', request.get('settled_turn')))):
            return False
    fields = (*team_work.IDS, 'machine', 'profile', 'terminal', 'terminal_created_at', 'session_file', 'name', 'launch_id')
    holds = _holds(directory)
    with team_case.exit_case(directory) as (current, task_pin, state):
        return (current == m and state in ('in_progress', 'completed') and request.get('task_sha256') == task_pin
                and (not agy or target.get('conversation_id') == m['conversation_id'])
                and not holds['sources'] and type(request.get('hold_revision')) is int and request['hold_revision'] == holds['revision']
                and request.get('nothing_pending') is True and type(request.get('settled_turn')) is int
                and request['settled_turn'] >= 0 and type(target.get('pid')) is int and target['pid'] > 0 and target.get('start')
                and all(k in target and target[k] == m.get(k) for k in fields)
                and target.get('context_call_id') == work['hello']['context_call_id']
                and target.get('report_sha256') == work['report_publication']['sha256'])


def recommend(directory, m, evidence, review, *, live, gaps):
    """Fill only independently corroborated rows. Never turn testimony into authority."""
    work = evidence['worker_testimony']
    report = work['report']
    events = {e['event_id']: e for e in work['journal']}
    transcript = evidence['transcript']
    agy = team_launch.is_agy(m)
    root = m['conversation_id'] if agy else m['session_id']
    issues = defaultdict(list)
    for gap in sorted(gaps):
        if gap != 'opaque_history' or not agy or live or not _agy_handback(directory, m):
            issues[gap] = []
    if report['verdict'] != 'complete':
        issues['partial_verdict'].append(report['verdict'])
    if work['report_publication']['status'] != 'published':
        issues['unpublished_report'] = []
    if 'output_disposition' in review:
        issues['changed_or_missing_output'].extend(review['output_disposition'])
    if 'output_addendum' in work:
        issues['output_addendum'] = []
    if report['open_questions']:
        issues['followup_required'].extend(review['followups'])
    for proposal in evidence['proposals']:
        issues['proposal_' + proposal['observed']].append(proposal['proposal_id'])
    for workflow in report['owner_workflows']:
        issues['owner_workflow'].append(workflow['workflow_id'])
    for decision in report['decisions']:
        issues['owner_decision'].append(decision['decision_id'])
    if 'prior_launch' in m or 'resume_boundary' in m:
        issues['resumed_session'] = []
    if m['state'] != 'ready':
        issues['held_for_review'] = []
    if not ready(directory, m, work, live):
        issues['exit_readiness'] = []

    operations = defaultdict(list)
    for key, item in transcript.items():
        operations[item['operation_id']].append(key)
    unresolved = set()
    for eid, event in events.items():
        keys = operations[event['operation_id']]
        if len(keys) != 1:
            issues['ambiguous_event' if keys else 'unlinked_event'].append(eid)
            unresolved.update(keys)
            continue
        key, = keys
        row = review['entries'][key]
        row['events'].append(eid)
        if event['status'] != 'confirmed':
            issues['unresolved_event'].append(eid)
            unresolved.add(key)
            if event['kind'] == 'action':
                row.setdefault('receipt_id', '')
                row['outcome'] = None
        if event['actor'] != 'worker' or event.keys() & {'authority', 'approval_excerpt', 'owner_workflow_id', 'receipt_id'}:
            issues['authority_or_receipt'].append(eid)
            unresolved.add(key)
        if 'receipt_id' in event:
            row['receipt_id'] = event['receipt_id']
            review['receipts'][event['receipt_id']] = {'path': '', 'sha256': ''}
        if 'authority' in event:
            review['receipts'][event['authority']['receipt_id']] = {'path': '', 'sha256': ''}

    argv = m.get('launch_argv', [])
    bootstrap = not agy and len(argv) >= 3 and argv[-3:-1] == ['--', '/callsign ' + m['name']]
    sequence, journaled, written, seen = [], set(), {}, set()
    publication_key = None

    def flag(key, issue):
        issues[issue].append(key)
        unresolved.add(key)

    for key, item in transcript.items():
        row = review['entries'][key]
        role = item['role']
        kind = None
        prompt = _prompt_text(item, m) if role in ('user', 'agent') else None
        if not key.startswith(root + ':'):
            flag(key, 'child_session')
        if item.get('attachment'):
            flag(key, 'attachment')
        if role == 'tool':
            result = item.get('result', {})
            if result.get('is_error') is not False or not result.get('text'):
                flag(key, 'unknown_effect')
            kind = _tool(item, directory, m, work, events, row['events'])
            if kind in events:
                op = events[kind]['operation_id']
                if kind in journaled or op not in seen:
                    flag(key, 'journal_order')
                journaled.add(kind)
                kind = 'journal'
            elif kind == 'write':
                eid, = row['events']
                path = events[eid]['outputs'][0]['path']
                if path in written:
                    flag(key, 'repeated_output')
                written[path] = eid
            elif kind in ('report', 'shortcut'):
                # A shortcut submits its verified writes and report together.
                covered = journaled if kind == 'report' else journaled.union(written.values())
                if publication_key or covered != events.keys():
                    flag(key, 'report_order')
                if kind == 'shortcut' and report['actions'] != list(events):
                    flag(key, 'journal_order')
                publication_key = key
                kind = 'report'
            elif kind == 'ready-to-exit':
                if not publication_key:
                    flag(key, 'readiness_order')
                if 'exit_readiness' in issues:
                    unresolved.add(key)
            if not kind:
                flag(key, 'unverified_tool')
        elif role == 'user' and bootstrap and not sequence and prompt == argv[-2]:
            kind = 'callsign'
        elif role == 'user' and bootstrap and sequence in ([], ['callsign']) and prompt == argv[-1]:
            kind = 'bootstrap'
        elif role in ('user', 'agent'):
            if publication_key and _confirmation(prompt, m) and 'confirmation' not in sequence and 'ready-to-exit' not in sequence:
                kind = 'confirmation'
            else:
                flag(key, 'interaction_after_report' if publication_key else 'owner_or_agent_interaction')
        elif role == 'assistant' and publication_key and _summary(item['text'], report['summary'], m, ready='ready-to-exit' in sequence):
            kind = 'summary'
        else:
            flag(key, 'unsupported_message')
        if role != 'tool' and row['events']:
            flag(key, 'non_tool_event')
        if publication_key and kind not in ('report', 'ready-to-exit', 'summary', 'confirmation'):
            flag(key, 'activity_after_report')
        if kind and key not in unresolved:
            row['disposition'] = 'reported' if row['events'] else 'nonmaterial'
        sequence.append(kind)
        seen.add(item['operation_id'])
    if written.keys() != {o['path'] for o in report['outputs']}:
        issues['uncorroborated_output'] = []
    if not publication_key:
        issues['publication_call'] = []
    if 'read' not in sequence and not written:
        issues['unobserved_work'] = []
    startup = []
    if sequence[:1] == ['callsign']:
        startup.append('callsign')
    if bootstrap:
        startup.append('bootstrap')
    if 'context_help' in sequence:
        startup.append('context_help')
    startup.extend(('context', 'hello'))
    if sequence[:len(startup)] != startup or sequence.count('hello') != 1 or sequence.count('ready-to-exit') != 1:
        issues['worker_handshake'] = []
    # A gap in the handback as a whole has no individual tool row to
    # adjudicate. Leave the publication itself open for the leader instead.
    if publication_key and issues.keys() & {
            'opaque_history', 'overlapping_calls', 'resumed_session', 'worker_handshake', 'exit_readiness',
            'partial_verdict', 'held_for_review', 'unobserved_work', 'incomplete_handback'}:
        review['entries'][publication_key]['disposition'] = ''
    return dict(issues)
