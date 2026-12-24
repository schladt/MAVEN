"""Activation only: bounded, session-local native reloads over one pinned Herdr connection."""
import json
import os
from pathlib import Path
import re
import time

from tools import fleet_agy_leader, fleet_identity, team_exit, team_launch
from . import rollout_sessions as inventory


class Hold(ValueError):
    pass


def _need(ok, reason):
    if not ok:
        raise Hold(reason)


def _frame(call, original, *, empty=False):
    """Check the foreground and turn on both sides of the complete screen read."""
    terminal, pid, app = original['terminal'], original['pid'], original['harness']
    row = call('terminal.get', terminal=terminal)
    fg = row.get('foreground') or {}
    _need(row.get('address') == terminal and row.get('created_ms') == original['created_ms']
          and row.get('state') == 'live' and row.get('screen') == 'exact' and row.get('reported') is True
          and fg.get('pid') == pid and fg.get('name') == app and row.get('turn') == original['turn']
          and inventory._harness((row.get('status') or {}).get('app')) == app and team_exit._quiet(row)
          and not (row.get('labels') or {}).get('maven_assignment'),
          'Original foreground, turn or idle state changed; inspect the original terminal.')
    _need(inventory._foreground(row, app) == dict(birth=original['birth'], workspace=original['workspace']),
          'Foreground process generation or workspace changed.')
    ready = False
    if app == 'omp':
        proof = fleet_identity.observe(pid)
        if proof:
            _need(proof['role'] == 'leader' and proof['terminal'] == terminal and proof.get('can_exit') is True,
                  'Worker, queued input, pending dialog or busy OMP session.')
            ready = proof.get('can_receive') is True
            _need(not empty or ready, 'OMP has pending input, a draft or a dialog.')
    else:
        try:
            proof = fleet_agy_leader.proof(call, terminal)
        except fleet_agy_leader.MissingProof:
            proof = None
        except ValueError:
            # Older AGY installations have no session endpoint. Never downgrade a prior proof.
            if original.get('session_id'):
                raise
            proof = None
    _need((proof or {}).get('session_id') == original.get('session_id') and
          (proof or {}).get('instance') == original.get('instance'), 'Session or conversation changed.')
    screen = call('terminal.read', terminal=terminal, lines=0)
    _need(screen.get('how') == 'screen' and screen.get('complete') is True and not screen.get('why'),
          'Incomplete terminal screen; check the editor manually.')
    after = call('terminal.get', terminal=terminal)
    _need(all(row.get(k) == after.get(k) for k in ('address', 'created_ms', 'state', 'screen', 'turn', 'foreground',
                                                   'status', 'status_ms', 'cols', 'rows', 'labels')),
          'Terminal changed during inspection; check it manually.')
    lines = [line.rstrip(' \r') for line in screen['text'].rstrip(' \r\n').split('\n')]
    if empty:
        _need(_editor(lines, app, row['cols'], '', ready), 'Draft, modal, active job or unsupported editor; no submission.')
    return lines, row['cols']


def _editor(lines, app, cols, command, ready=False):
    if app == 'agy':
        if len(lines) < 4 or not isinstance(cols, int) or cols < 40:
            return False
        top, text, bottom, footer = lines[-4:]
        return (top == '─' * cols and len(bottom) == cols and re.fullmatch(r'─+(?: ctx (?:100|[0-9]{1,2})% ─+)?', bottom)
                and re.fullmatch(r'\? for shortcuts {2,}\S.+', footer) is not None
                and text == ('> ' + command if command else '>'))
    if command:
        # Recognize the native completion itself, not a slash-like chat message.
        indexes = [i for i, text in enumerate(lines) if text == '╰─ /reload']
        if not indexes:
            return False
        i = indexes[-1]
        if not (i + 1 < len(lines) and re.match(r'❯ ↻ +reload +Reload:', lines[i+1])
                and all(line.startswith('  ') for line in lines[i+2:])):
            return False
        lines = lines[:i+1]
    if len(lines) < 3 or lines[-3] or not re.fullmatch(r' π > .+ > .+▶.*─+', lines[-2]):
        return False
    if command:
        return lines[-1] == '╰─ ' + command
    # A first-turn hint looks like right-aligned draft text. Require a second,
    # native witness that the actual editor buffer is empty for this case.
    return lines[-1] == '╰─' or bool(ready and re.fullmatch(r'╰─ {4,}⇧⇥ to change thinking effort', lines[-1]))


def _keys(call, row, keys):
    result = call('terminal.keys', terminal=row['terminal'], keys=keys)
    _need(result.get('turn') == row['turn'], 'Input outcome uncertain; inspect the terminal, do not replay.')


def _await(call, row, matches, *, seconds=2):
    deadline = time.monotonic() + seconds
    while True:
        lines, cols = _frame(call, row)
        if matches(lines, cols):
            return lines
        _need(time.monotonic() < deadline, 'Expected native screen not observed; inspect the terminal, do not replay.')
        time.sleep(0.1)


def _command(call, row, command):
    before, _ = _frame(call, row, empty=True)
    _keys(call, row, ['space' if c == ' ' else c for c in command])
    _await(call, row, lambda lines, cols: _editor(lines, row['harness'], cols, command))
    _keys(call, row, ['enter'])
    return before


def _reload(call, row):
    omp = row['harness'] == 'omp'
    before = _command(call, row, '/reload' if omp else '/skills reload')

    def receipt(lines, cols):
        if not _editor(lines, row['harness'], cols, '', ready=omp and bool(row.get('instance'))):
            return False
        if omp:
            return (len(lines) >= 5 and lines[-5:-3] != before[-5:-3]
                    and lines[-5].startswith((' Applied the held context changes.',
                                              ' Nothing to apply; the model already has the current context.',
                                              ' Reloaded; the model already has the current context.'))
                    and lines[-4] == ' Extension hooks and tools are unchanged; restart omp to apply their changes.')
        answer = '\n'.join(lines[:-4]).rstrip()
        match = re.search(r'(?:^|\n)> /skills reload\n +⎿ +Reloaded [0-9]+ skills:[^\n]*\.(?:\n [^\n]*)*$', answer)
        return match and not '\n'.join(before[:-4]).rstrip().endswith(match[0].strip())

    _await(call, row, receipt, seconds=6)
    _frame(call, row, empty=True)


def _panel(lines, actions):
    # Deliberately do not navigate. A different selection, disabled entry or
    # unfamiliar layout is never an invitation to try another key.
    body = [line.strip() for line in lines if line.strip()]
    if not body or not body[-1].startswith('? for shortcuts'):
        return False
    tail = body[-6 if actions else -5:-1]
    return (len(tail) == (5 if actions else 4) and tail[:2] == ['MCP Servers', 'Plugins (~/.gemini/config/plugins)']
            and re.fullmatch(r'>  ✓ maven  Tools: maven_[^\n]+', tail[2]) is not None
            and tail[3:] == (['[Restart]   Disable', 'Keyboard: ↑/↓ Navigate  ←/→ Action  enter Select  esc Cancel']
                             if actions else ['Keyboard: ↑/↓ Navigate  enter Actions  esc Exit']))


def _exclusive_agy(row, server, launcher, root):
    config = Path(fleet_agy_leader._process_cwd(row['pid'])) / '.agents/mcp_config.json'
    _need(config.resolve(strict=True) == config and config.is_file(), 'Check the physical workspace MCP config.')
    doc = json.loads(config.read_bytes())
    entry = doc.get('mcpServers', {}).get('maven')
    _need(isinstance(entry, dict) and entry.get('command') == str(launcher)
          and entry.get('args') == ['--root', str(root), 'mcp', '--project', server['project_id']]
          and entry.get('disabled', False) is False and entry.get('enabled', True) is True
          and 'maven' not in doc.get('disabledServers', ()), 'MCP disabled or workspace binding changed; no restart.')
    processes = inventory._processes()
    _need([pid for pid, (_, _, name) in processes.items() if inventory._harness(name) == 'agy'] == [row['pid']],
          'Antigravity may have shared clients; restart manually.')
    pid = server['pid']
    info = inventory._default_inspect_process(pid)
    _need(processes.get(pid, (None,))[0] == row['pid'] and info and info['uid'] == os.getuid()
          and inventory._mcp(pid, info, launcher, root) == server, 'MCP is no longer the original direct child.')


def _restart_agy(call, row, server, launcher, root):
    _exclusive_agy(row, server, launcher, root)
    _command(call, row, '/mcp')
    _await(call, row, lambda lines, _: _panel(lines, False))
    _keys(call, row, ['enter'])
    _await(call, row, lambda lines, _: _panel(lines, True))
    _exclusive_agy(row, server, launcher, root)
    _need(_panel(_frame(call, row)[0], True), 'Restart selection changed; inspect the MCP panel.')
    _keys(call, row, ['enter'])
    _await(call, row, lambda lines, _: _panel(lines, False), seconds=5)
    _keys(call, row, ['esc'])
    _await(call, row, lambda lines, cols: _editor(lines, 'agy', cols, ''))


def refresh_sessions(*, device_id, maven_bin, root, previous, coordinator=None, changed_hooks=()):
    """Caller reserves this single attempt durably. Inspection and verification never call it."""
    args = dict(device_id=device_id, maven_bin=maven_bin, root=root, previous=previous)
    snapshot = inventory.inspect_sessions(**args)
    originals = {inventory._key(r): r for r in previous['sessions']}
    results = {}
    deadline = time.monotonic() + 90
    for row in sorted(snapshot['sessions'], key=lambda r: r.get('terminal') == coordinator):
        app = row['harness']
        if app not in ('omp', 'agy') or row['activity'] == 'dead_or_replaced':
            continue
        key = inventory._key(row)
        result = results[key] = dict(acknowledged=False, hooks_changed=app in changed_hooks)
        try:
            prior = originals.get(key)
            _need(prior and row.get('birth') and row.get('core') and row.get('workspace') and
                  all(row.get(k) == prior.get(k) for k in ('birth','core','workspace','turn','instance')),
                  'No matching pre-switch foreground or turn; confirm the original session manually.')
            _need(row['activity'] in ('idle', 'done') and prior['activity'] in ('idle', 'done'),
                  'Busy, blocked or input pending at rollout; wait for an empty idle editor.')
            _need(not previous['issues'] and not snapshot['issues'] and time.monotonic() < deadline,
                  'Incomplete inventory or refresh budget exhausted.')
            if len(prior['mcp']) == 1:
                result['project_id'] = prior['mcp'][0].get('project_id')
            with team_launch._core(row['core']) as call:
                _need({'terminal.get', 'terminal.read', 'terminal.keys'} <= call.methods, 'Herdr lacks guarded input support.')
                _reload(call, row)
                result['acknowledged'] = True
                if app == 'agy' and row['mcp_status'] == 'path_mismatch':
                    _need(len(row['mcp']) == 1 and row['mcp'] == prior['mcp'], 'MCP identity changed or ambiguous.')
                    server, = row['mcp']
                    _restart_agy(call, row, server, maven_bin, root)
                    result['replaced_pid'] = server['pid']
        except Hold as exc:
            result['reason'] = str(exc)
        except inventory._OBSERVATION_ERRORS:
            result['reason'] = 'Cannot verify native state or delivery; inspect the original terminal, do not replay.'
    report = inventory.inspect_sessions(**args)
    for row in report['sessions']:
        result = results.get(inventory._key(row))
        old = originals.get(inventory._key(row))
        if result and row['activity'] != 'dead_or_replaced':
            if old and any(old.get(k) != row.get(k) for k in ('birth', 'core', 'workspace', 'turn', 'instance')):
                result.update(acknowledged=False, reason='Session changed during refresh; verify manually.')
            row['refresh'] = result
    return verified(report, report)


def verified(report, receipts):
    """Reconcile the original native acknowledgements with fresh live process evidence."""
    prior = {inventory._key(r): r for r in receipts['sessions'] if r.get('refresh')}
    for row in report['sessions']:
        old = prior.get(inventory._key(row))
        if not old or row['activity'] == 'dead_or_replaced' or any(
                old.get(k) != row.get(k) for k in ('birth', 'instance', 'core', 'workspace')):
            continue
        result = row['refresh'] = old['refresh']
        if not result['acknowledged']:
            if result.get('reason'):
                row['actions'] = [result['reason'], *row['actions']]
            continue
        components = row['loaded_components'] = {'skills': 'native_reload_confirmed', 'mcp': row['mcp_status'],
            'hooks_tools': 'restart_required' if result['hooks_changed'] else 'unchanged_by_rollout'}
        if row['harness'] == 'omp':
            components['context'] = 'native_reload_confirmed'
        server = row['mcp'][0] if len(row['mcp']) == 1 else None
        current = (server and server['status'] == 'path_match' and server['pid'] != result.get('replaced_pid')
                   and result.get('project_id') and server.get('project_id') == result['project_id'])
        if current and not result.get('reason') and not result['hooks_changed']:
            row.update(status='refreshed', actions=[])
        else:
            row['actions'] = (['Safely restart for changed hooks/tools; the native reload did not replace them.']
                              if result['hooks_changed'] else [])
            if not current:
                row['actions'].append('Verify enabled MAVEN MCP in this session; shared, missing or stale launcher proof.')
            if result.get('reason'):
                row['actions'].append(result['reason'])
    report['complete'] = not report['issues'] and all(r['status'] == 'refreshed' for r in report['sessions'])
    return report
