"""Activation only: bounded, session-local native reloads over one pinned Herdr connection."""
import json
import os
from pathlib import Path
import re
import select
import subprocess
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
    screen = call('terminal.read', terminal=terminal, lines=0)
    _need(screen.get('how') == 'screen' and screen.get('complete') is True and not screen.get('why'),
          'Incomplete terminal screen; check the editor manually.')
    lines = [line.rstrip(' \r') for line in screen['text'].rstrip(' \r\n').split('\n')]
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
    if empty and app == 'omp' and not proof and 'terminal.attach' in getattr(call, 'methods', ()):
        tail = _omp_tail(lines)
        if tail and tail[-1].startswith('╰─ '):
            ready = _suggestion(terminal, lines, tail)
            _need(ready and call('terminal.read', terminal=terminal, lines=0) == screen,
                  'OMP editor is not confirmed empty and stable; no submission.')
    after = call('terminal.get', terminal=terminal)
    _need(all(row.get(k) == after.get(k) for k in ('address', 'created_ms', 'state', 'screen', 'turn', 'foreground',
                                                   'status', 'status_ms', 'cols', 'rows', 'labels')),
          'Terminal changed during inspection; check it manually.')
    if empty:
        _need(_editor(lines, app, row['cols'], '', ready), 'Draft, modal, active job or unsupported editor; no submission.')
    return lines, row['cols']


# Herdr's plain read drops both cursor and color. Inspect only the initial paint
# of a watch-only attachment, without typing, resizing or retaining screen text.
_CURSOR = re.compile(rb'\x1b\[(\d+);(\d+)H\x1b\[0m')
_SGR = re.compile(r'\x1b\[[\d;]*m')
_FG = r'\x1b\[38;(?:2;\d+;\d+;\d+|5;\d+)m'


def _painted_suggestion(paint, lines, tail):
    cursor = _CURSOR.search(paint)
    if not cursor or cursor[2] != b'4':  # column immediately after "╰─ "
        return False
    start = paint.rfind(b'\x1b[H', 0, cursor.start())
    if start < 0:
        return False
    frame = paint[start + 3:cursor.start()].decode('utf-8').split('\r\n')
    # The observer may omit rows at the top. Match the actual bottom band,
    # editor and optional peer footer, not a lookalike in earlier output.
    index = len(frame) - (1 if lines[-1] == tail[-1] else 2)
    if index < 1 or cursor[1] != str(index + 1).encode():
        return False
    plain = [_SGR.sub('', line).rstrip(' ') for line in frame[index-1:]]
    if plain != lines[-len(plain):]:
        return False
    # Compare with OMP's muted π marker in this same theme. Typed input
    # (including a draft with the cursor moved Home) must not match.
    muted = re.search(rf'({_FG})(?:\x1b\[48;[0-9;]+m)?π', frame[index-1])
    return bool(muted and frame[index].endswith('╰─ \x1b[0m' + muted[1] + tail[-1][3:] + '\x1b[0m'))


def _suggestion(terminal, lines, tail):
    with subprocess.Popen(['hc', 'attach', '--observe', terminal], stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          env={**os.environ, 'PATH': team_launch.worker_path()}) as viewer:
        try:
            paint = bytearray()
            deadline = time.monotonic() + 1
            while len(paint) < 256 * 1024:
                left = deadline - time.monotonic()
                if left <= 0 or not select.select([viewer.stdout], [], [], left)[0]:
                    return False
                chunk = os.read(viewer.stdout.fileno(), 65536)
                if not chunk:
                    return False
                paint.extend(chunk)
                if _CURSOR.search(paint):
                    return _painted_suggestion(paint, lines, tail)
            return False
        finally:
            viewer.kill()  # Only the temporary read-only viewer, never the terminal.


def _omp_tail(lines, command=''):
    """Two possible receipt lines, blank gap, band and prompt; never skip draft lines."""
    end = len(lines)
    if end and re.fullmatch(r'⇄ [\w.-]+…(?: [\w.-]+…)*(?: \+\d+)?', lines[-1]):
        end -= 1
    if command:
        # The selected native completion must immediately follow the command.
        i = end - 1
        while i >= 0 and lines[i].startswith('  '):
            i -= 1
        if i < 1 or not re.match(r'❯ ↻ +reload +Reload:', lines[i]):
            return []
        end = i
    if end < 3 or not re.fullmatch(r' π > .+ > .+▶.*─+', lines[end-2]):
        return []
    gap = end - 3
    if re.fullmatch(r' {4,}(?:\U0001f511 WORK|\U0001f5a5\ufe0f? OMP): \S.*', lines[gap]):
        gap -= 1
    if gap < 0 or lines[gap]:
        return []
    return lines[max(0, gap-2):gap+1] + lines[end-2:end]


_AGY_STATUS = re.compile(r' {2,}auto · [\w .+-]+ · (?:none|low|medium|high|xhigh|max) · [▁-█] (?:100|[0-9]{1,2})%\([0-9]+[dhm]\)')


def _editor(lines, app, cols, command, ready=False):
    if app == 'agy':
        if len(lines) < 4 or not isinstance(cols, int) or cols < 40:
            return False
        footer = lines[-1]
        if command == '/mcp' and footer.startswith('esc to cancel'):
            if (len(lines) < 7 or not _AGY_STATUS.fullmatch(footer.removeprefix('esc to cancel'))
                    or lines[-4:-1] != ['> /mcp  Manage MCP servers', '', '  ↑/↓ Navigate · enter Select · tab Complete']):
                return False
            top, text, bottom = lines[-7:-4]
        else:
            if not (re.fullmatch(r'\? for shortcuts {2,}\S.+', footer)
                    or (command == '/skills reload' and _AGY_STATUS.fullmatch(footer))):
                return False
            top, text, bottom = lines[-4:-1]
        return (top == '─' * cols and len(bottom) == cols and re.fullmatch(r'─+(?: ctx (?:100|[0-9]{1,2})% ─+)?', bottom)
                and text == ('> ' + command if command else '>'))
    tail = _omp_tail(lines, command)
    if not tail:
        return False
    if command:
        return command == '/reload' and tail[-1] == '╰─ /reload'
    # A native empty-buffer witness or matching ghost paint is required for
    # any visible placeholder. Never infer emptiness from the words themselves.
    return tail[-1] == '╰─' or (ready and tail[-1].startswith('╰─ '))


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
        if omp:
            # Receipt text is not proof of readiness. _frame below checks the
            # live editor again, including suggestions drawn after /reload.
            tail = _omp_tail(lines)
            return (len(tail) == 5 and tail[:2] != _omp_tail(before)[-5:-3]
                    and tail[0].startswith((' Applied the held context changes.',
                                            ' Nothing to apply; the model already has the current context.',
                                            ' Reloaded; the model already has the current context.'))
                    and tail[1] == ' Extension hooks and tools are unchanged; restart omp to apply their changes.')
        if not _editor(lines, 'agy', cols, ''):
            return False
        answer = '\n'.join(lines[:-4]).rstrip()
        match = re.search(r'(?:^|\n)> /skills reload\n +⎿ +Reloaded [0-9]+ skills:[^\n]*\.(?:\n [^\n]*)*$', answer)
        return match and not '\n'.join(before[:-4]).rstrip().endswith(match[0].strip())

    _await(call, row, receipt, seconds=6)
    _frame(call, row, empty=True)


def _panel(lines, actions):
    # Deliberately do not navigate. A different selection, disabled entry or
    # unfamiliar layout is never an invitation to try another key.
    if not lines or not (re.fullmatch(r'\? for shortcuts {2,}\S.+', lines[-1]) or _AGY_STATUS.fullmatch(lines[-1])):
        return False
    body = [line.strip() for line in lines[:-1] if line.strip()]
    tail = body[-5 if actions else -4:]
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
