"""Suggest a private review. Only literal, independently corroborated routine work can qualify."""
from collections import defaultdict
import hashlib
import os
from pathlib import Path
import shlex

from . import team_case, team_work
from .address_local import worker_hold
from .reconcile_records import MAX_BATCH, digest, record_uuid
from .uninstall.common import read_private


# Bump on any change to what constitutes a match. Never carry votes across policies.
POLICY = 'routine-local-v1'
MIN_REVIEWS = 2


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


def _command(item, directory, m, work, events, text):
    args = item['arguments']
    if (args.keys() - {'i', 'command', 'timeout', 'pty', 'async', 'name', 'ready', 'notify'} or
            any(args.get(k) is not None for k in ('name', 'ready', 'notify')) or
            any(args.get(k) not in (None, False) for k in ('async', 'pty'))):
        return None
    source = args.get('command')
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
    suffix = ' --directory ' + shlex.quote(str(directory))
    status = reply.get('status')
    if status == 'ready' and command in ('hello --wait-ready' + suffix, 'hello' + suffix + ' --wait-ready'):
        if all(k in work['hello'] and reply.get(k) == work['hello'][k] for k in (*team_work.IDS, 'resolved_clis')):
            return 'hello'
    if status == 'journaled' and command.startswith('journal' + suffix):
        event = events.get(reply.get('event_id')) if isinstance(reply.get('event_id'), str) else None
        if event and _submission(command[len('journal' + suffix):], event, piped):
            return event['event_id']
    if reply == {'status': 'reported', 'verdict': work['report']['verdict']} and command.startswith('report' + suffix):
        if _submission(command[len('report' + suffix):], work['report'], piped):
            return 'report'
    request = m.get('exit_request') or {}
    if (status == 'ready_to_exit' and isinstance(request.get('id'), str) and
            command == 'ready-to-exit' + suffix + ' --request-id ' + request['id'] + ' --nothing-pending' and
            reply.get('request_id') == request['id'] and reply.get('terminal') == m['terminal'] and
            reply.get('report_sha256') == work['report_publication']['sha256']):
        return 'ready-to-exit'
    return None


def _tool(item, directory, m, work, events, links):
    result = item.get('result', {})
    if (item.get('attachment') or result.get('is_error') is not False or result.get('readback_shape') != 'text'
            or not result['text'][0].strip()):
        return None
    args, text = item['arguments'], result['text'][0]
    name = item['name']
    if not links:
        view = team_work._context_request(item, m)
        if view in ('receipt', 'full') and team_work._context_matches(text, view, m):
            return 'context'
        if name == 'bash':
            return _command(item, directory, m, work, events, text)
    raw = args.get('path')
    if not isinstance(raw, str) or not raw.isprintable() or any(c in raw for c in (':', '?', '#')):
        return None
    root = Path(m['cwd'])
    path = root / raw
    if name == 'read' and not links and args.keys() <= {'i', 'path', 'rev'} and args.get('rev') is None:
        if path in (directory / 'brief.md', directory / 'manifest.json'):
            return path.name
        if path.is_relative_to(root) and not set(path.relative_to(root).parts) & {'..', '.maven', '.git'}:
            return 'read'
    if name == 'write' and len(links) == 1 and args.keys() <= {'i', 'path', 'content'} and isinstance(args.get('content'), str):
        event = events[links[0]]
        if event['kind'] == 'action' and len(event['outputs']) == 1:
            output = event['outputs'][0]
            if path == root / output['path'] and hashlib.sha256(args['content'].encode()).hexdigest() == output['sha256']:
                return 'write'
    return None


def ready(directory, m, work, live):
    """Corroborate the existing supervised handshake, never request it or send input."""
    from .team_exit import _holds, _terminal_turn
    request = m.get('exit_request')
    if not isinstance(request, dict) or request.get('phase') != ('ready' if live else 'attempted'):
        return False
    target = request.get('target')
    if not isinstance(target, dict):
        return False
    try:
        record_uuid(request.get('id'))
    except ValueError:
        return False
    if m.get('fleet_launch'):
        native = m.get('native_identity')
        if not (m.get('start_acknowledged') is True and isinstance(native, dict) and
                native.get('pid') == target.get('pid') and native.get('start') == target.get('start')):
            return False
    if live:
        # A saved ready flag is not evidence that the same OMP session is
        # still idle in the same turn. Use the exit protocol's observers only.
        from . import team_launch
        with team_launch._core(m['machine']) as call:
            row = team_launch._observed(call, m)
            identity = team_launch._live_identity(m, row)
        if (identity['session_file'] != m['session_file'] or identity['pid'] != target.get('pid') or
                identity['start'] != target.get('start') or (row.get('foreground') or {}).get('pid') != identity['pid'] or
                _terminal_turn(row) not in (('idle', request.get('settled_turn')), ('done', request.get('settled_turn')))):
            return False
    fields = (*team_work.IDS, 'machine', 'profile', 'terminal', 'terminal_created_at', 'session_file', 'name', 'launch_id')
    holds = _holds(directory)
    with team_case.exit_case(directory) as (_, task_pin, state):
        return (state in ('in_progress', 'completed') and request.get('task_sha256') == task_pin
                and not holds['sources'] and type(request.get('hold_revision')) is int and request['hold_revision'] == holds['revision']
                and request.get('nothing_pending') is True and type(request.get('settled_turn')) is int
                and request['settled_turn'] >= 0 and type(target.get('pid')) is int and target['pid'] > 0 and target.get('start')
                and all(k in target and target[k] == m.get(k) for k in fields)
                and target.get('context_call_id') == work['hello']['context_call_id']
                and target.get('report_sha256') == work['report_publication']['sha256'])


def recommend(directory, m, evidence, template, *, live, gaps, decision_pin):
    """Do not complete exception fields or translate worker testimony into authority."""
    work = evidence['worker_testimony']
    report = work['report']
    events = {e['event_id']: e for e in work['journal']}
    transcript = evidence['transcript']
    review = {**template, 'entries': {}}
    issues = defaultdict(list)
    for gap in sorted(gaps):
        issues[gap] = []
    if report['verdict'] != 'complete':
        issues['partial_verdict'].append(report['verdict'])
    if work['report_publication']['status'] != 'published':
        issues['unpublished_report'] = []
    if 'output_disposition' in template:
        issues['changed_or_missing_output'].extend(template['output_disposition'])
    if 'output_addendum' in work:
        issues['output_addendum'] = []
    if report['open_questions']:
        issues['followup_required'].extend(template['followups'])
    for proposal in evidence['proposals']:
        issues['proposal_' + proposal['observed']].append(proposal['proposal_id'])
    for workflow in report['owner_workflows']:
        issues['owner_workflow'].append(workflow['workflow_id'])
    if 'prior_launch' in m or 'resume_boundary' in m:
        issues['resumed_session'] = []
    if not ready(directory, m, work, live):
        issues['exit_readiness'] = []
    operations = defaultdict(list)
    for key, item in transcript.items():
        operations[item['operation_id']].append(key)
        review['entries'][key] = {'disposition': '', 'events': [], 'decisions': []}
    for eid, event in events.items():
        keys = operations[event['operation_id']]
        if len(keys) != 1:
            issues['ambiguous_event' if keys else 'unlinked_event'].append(eid)
            continue
        row = review['entries'][keys[0]]
        row['events'].append(eid)
        if event['status'] != 'confirmed':
            issues['unresolved_event'].append(eid)
        if event['actor'] != 'worker' or event.keys() & {'authority', 'approval_excerpt', 'owner_workflow_id', 'receipt_id'}:
            issues['authority_or_receipt'].append(eid)
    for decision in report['decisions']:
        ident = decision['decision_id']
        issues['owner_decision'].append(ident)
        keys = operations[decision['interaction_id']]
        if len(keys) != 1 or transcript[keys[0]]['role'] != 'user':
            issues['unverified_owner'].append(ident)
            continue
        if 'proposal_id' in decision and template['proposals'][decision['proposal_id']]['disposition'] != 'applied':
            continue
        pin = decision_pin(ident)
        if not pin or pin != decision.get('entry_sha256', pin):
            issues['decision_readback'].append(ident)
            continue
        review['entries'][keys[0]]['decisions'].append(ident)

    argv = m.get('launch_argv', [])
    sequence, journaled, written, seen = [], set(), set(), set()
    published = False
    for key, item in transcript.items():
        row = review['entries'][key]
        role = item['role']
        kind = None
        if not key.startswith(m['session_id'] + ':'):
            issues['child_session'].append(key)
        if item.get('attachment'):
            issues['attachment'].append(key)
        if role == 'tool':
            result = item.get('result', {})
            if result.get('is_error') is not False or not result.get('text'):
                issues['unknown_effect'].append(key)
            kind = _tool(item, directory, m, work, events, row['events'])
            if kind in events:
                op = events[kind]['operation_id']
                if kind in journaled or op not in seen:
                    issues['journal_order'].append(key)
                journaled.add(kind)
                kind = 'journal'
            elif kind == 'write':
                path = events[row['events'][0]]['outputs'][0]['path']
                if path in written:
                    issues['repeated_output'].append(key)
                written.add(path)
            elif kind == 'report':
                if published or journaled != events.keys():
                    issues['report_order'].append(key)
                published = True
            elif kind == 'ready-to-exit' and not published:
                issues['readiness_order'].append(key)
            if not kind:
                issues['unverified_tool'].append(key)
        elif role == 'user' and not sequence and len(argv) >= 3 and argv[-3:-1] == ['--', '/callsign ' + m['name']] and item['text'] == [argv[-1]]:
            kind = 'bootstrap'
        elif role in ('user', 'agent'):
            issues['interaction_after_report' if published else 'owner_or_agent_interaction'].append(key)
        elif role == 'assistant' and item['text'] == [report['summary']]:
            kind = 'summary'
        else:
            issues['unsupported_message'].append(key)
        if role != 'tool' and row['events']:
            issues['non_tool_event'].append(key)
        if row['events'] or row['decisions']:
            row['disposition'] = 'reported'
        elif kind:
            row['disposition'] = 'nonmaterial'
        if published and kind not in ('report', 'ready-to-exit', 'summary', 'manifest.json'):
            issues['activity_after_report'].append(key)
        sequence.append(kind)
        seen.add(item['operation_id'])
    if written != {o['path'] for o in report['outputs']}:
        issues['uncorroborated_output'] = []
    if not published:
        issues['publication_call'] = []
    if not ('read' in sequence or written):
        issues['unobserved_work'] = []
    startup = ['bootstrap', 'context', 'hello'] if sequence[:1] == ['bootstrap'] else ['context', 'hello']
    if sequence[:len(startup)] != startup or sequence.count('hello') != 1 or sequence.count('ready-to-exit') != 1:
        issues['worker_handshake'] = []
    if not issues:
        scope = {k: m.get(k) for k in ('home', 'machine', 'profile', 'cwd', 'project_id', 'binding', 'fleet_launch')}
        return review, {}, digest([POLICY, scope, work['hello']['resolved_clis'], sequence])
    return review, dict(issues), None


def parity(app, m, signature):
    """Count distinct closed, manually adjudicated assignments. Never trust a submitted tally."""
    matches, sessions = set(), set()
    with app.local(m['cwd'], project_id=m['project_id']) as store:
        inventory = store.inventory(kind='task')
        items = inventory['items']
        for offset in range(0, len(items), MAX_BATCH):
            batch = [item['id'] for item in items[offset:offset + MAX_BATCH]]
            for envelope in store.read(batch, inventory['token'], include_history=False):
                task = envelope['record']
                data = task['data']
                marker = data.get('team_close') or {}
                comparison = marker.get('shadow') or {}
                if (comparison.get('policy') != POLICY or comparison.get('class_sha256') != signature or
                        comparison.get('reviewer') != 'leader' or task['id'] == m['assignment_id']):
                    continue
                sid = record_uuid(marker['session_id'])
                directory = team_case.assignment_path(m['cwd'], task['id'], sid)
                path = directory.parent / (sid + '.close.json')
                receipt = read_private(path)
                prior = receipt['manifest']
                if (receipt['phase'] != 'closed' or receipt['schema'] != 1 or receipt['verdict'] != 'complete' or
                        data['state'] != 'completed' or os.path.lexists(directory) or marker['receipt'] != str(path) or
                        prior['assignment_id'] != task['id'] or prior['session_id'] != sid or
                        any(prior[k] != m[k] for k in ('home', 'machine', 'profile', 'project_id', 'cwd', 'binding')) or
                        data['team_assignment'] != team_case._task_identity(directory, prior) or
                        any(marker[k] != receipt[k] for k in ('shadow', 'review_sha256', 'evidence_sha256')) or
                        receipt['review_sha256'] != comparison['recommended_sha256'] or sid in sessions or sid == m['session_id'] or
                        worker_hold(m['home'], m['machine'], m['project_id'], task['id'], sid, prior['number']) != 'closed'):
                    return 'conflict', len(matches)
                sessions.add(sid)
                matches.add(task['id'])
    return ('matched' if len(matches) >= MIN_REVIEWS else 'insufficient'), len(matches)
