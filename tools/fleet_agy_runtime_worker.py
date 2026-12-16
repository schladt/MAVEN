"""One Herdr root, one native foreground TUI. Only this process writes launch proof."""
import hashlib
import os
from pathlib import Path
import signal
import subprocess
import time
from uuid import uuid4

from . import fleet_agy as agy, fleet_agy_runtime as wire, team_case as case, team_launch as launch
from .fleet_agy_runtime import require
from .reconcile_records import record_uuid


def _state(payload):
    state = payload['agent_state']
    require(state in ('idle', 'working', 'tool_use', 'initializing', 'authenticating', 'reviewing', 'error'))
    count = [payload.get(k, 0) for k in ('pending_input_count', 'task_count')]
    subagents = payload.get('subagents', [])
    require(all(type(n) is int and n >= 0 for n in count) and isinstance(subagents, list)
            and all(isinstance(s, dict) and s.get('status') in ('running', 'completed') for s in subagents)
            and type(payload.get('tool_confirmation_pending', False)) is bool)
    if state == 'error':
        return 'error'
    if state in ('authenticating', 'reviewing') or payload.get('tool_confirmation_pending'):
        return 'blocked'
    if state == 'idle' and not any(count) and not any(s['status'] == 'running' for s in subagents):
        return 'idle'
    return 'working'


def _account(payload):
    email, tier = payload['email'], payload['plan_tier']
    require(isinstance(email, str) and email.strip().count('@') == 1 and isinstance(tier, str) and tier.strip())
    return hashlib.sha256(email.strip().casefold().encode()).hexdigest(), tier


class Worker:
    def __init__(self, directory, m, child, proof):
        self.directory, self.m, self.child, self.proof = directory, m, child, proof
        self.status_model = None
        self.conversation = m.get('conversation_id')
        self.mcp = self.account = self.status = self.file_id = None
        self.turn = 0
        self.active_child = False
        self.status_conversation = None
        self.context_id = None
        self.startup_deadline = time.monotonic() + 12
        self.check = 'native foreground process'

    def invalidate(self, reason):
        if not self.proof.get('invalid'):
            self.proof.update(invalid=True, reason=reason)
            case.private_write(self.directory, agy._record_name(self.m), self.proof)

    def reject(self, op):
        # Only fixed check names, never an exception, path or native payload.
        stage = op if op in ('status', 'mcp', 'supervisor') else 'callback'
        self.invalidate(f'Check agy {stage}: failed {self.check} verification. Inspect the original terminal.')

    def _waiting(self, field):
        self.check = field + ' continuity'
        require(not self.account)
        self.check = field + ' startup deadline'
        require(time.monotonic() <= self.startup_deadline)
        self.status = 'blocked'
        return 'Fleet: waiting for ' + field

    def _bind(self, conversation):
        self.check = 'root conversation'
        require(record_uuid(conversation) and (not self.conversation or self.conversation == conversation))
        self.conversation = conversation

    def _transcript(self, conversation, reported):
        # Never read a hint. Only the canonical, public transcript is evidence.
        self.check = 'transcript path'
        path = agy._transcript(self.m, conversation)
        if reported == str(path):
            return
        brain = Path(self.m['session_dir'])
        alias = brain.parent.with_name('antigravity') / 'brain' / path.relative_to(brain)
        require(reported == str(alias))
        self.check = 'display transcript alias isolation'
        require(not os.path.lexists(alias) and alias.resolve() == alias)

    def _status(self, data):
        m, route = self.m, self.m['route']
        self.check = 'product'
        require(data['product'] == 'antigravity')
        self.check = 'working directory'
        require(launch.same_cwd(data['cwd'], m['cwd']))
        self.check = 'workspace'
        workspace = data['workspace']
        for key in ('current_dir', 'project_dir'):
            self.check = 'workspace ' + key
            require(launch.same_cwd(workspace[key], m['cwd']))
        self.check = 'session and conversation match'
        require(data['session_id'] == data['conversation_id'])
        self.check = 'default agent'
        require(not data.get('agent'))
        self.check = 'agent state and pending work'
        status = _state(data)
        self.check = 'sandbox policy'
        require(data['sandbox']['enabled'] is True)
        # Native status can omit the mode until after sign-in, even while idle.
        if not data.get('cycle_mode'):
            return self._waiting('Auto mode')
        self.check = 'Auto mode'
        require(data['cycle_mode'] == 'auto')
        conversation = data['conversation_id']
        if not conversation:
            self.check = 'empty conversation'
            require(conversation == '' and not self.status_conversation)
            return self._waiting('conversation')
        self._bind(conversation)
        if data.get('transcript_path') in (None, ''):
            return self._waiting('transcript path')
        self._transcript(conversation, data['transcript_path'])
        # Initial status can precede native account and model hydration. It
        # cannot authorize a callback, extend the deadline or refresh identity.
        if not self.account and data['agent_state'] in ('initializing', 'authenticating'):
            return self._waiting('native identity')
        model = data.get('model')
        self.check = 'model'
        require(model is None or isinstance(model, dict))
        if not model or model.get('id') in (None, ''):
            return self._waiting('model')
        if self.status_model is None:
            from .fleet_catalog import agy_status_model
            self.check = 'selected route'
            self.status_model = agy_status_model(Path(m['home']), m)
        self.check = 'selected model'
        require(model['id'] == self.status_model)
        self.check = 'selected effort'
        require(model.get('effort') == route['effort'])
        if data.get('email') in (None, '') or data.get('plan_tier') in (None, ''):
            return self._waiting('native account and plan')
        self.check = 'account and plan format'
        account = _account(data)
        self.check = 'selected account and plan'
        require(not self.account or self.account == account)
        if not self.account:
            agy._verify_account(m, *account)
        self.account = account
        self.status_conversation = conversation
        self.active_child = any(s['status'] == 'running' for s in data.get('subagents', []))
        if status != self.status:
            if status == 'idle':
                self.turn += 1
            self.proof['status'] = status
            case.private_write(self.directory, agy._record_name(m), self.proof)
        self.status = status
        self._publish_context()
        return 'Fleet: ' + status

    def _identified(self):
        return self.status_conversation and self.status_conversation == self.conversation and self.account

    def authorize(self, op, peer):
        """Authenticate the status subprocess or this launch's native MCP server."""
        if op == 'context':
            require(self.mcp and peer == self.mcp['pid'])
            self._server()
            return
        parent = wire.parent(peer)
        if op == 'status':
            require(parent == self.child.pid)
        else:
            require(op == 'mcp')
            if parent != self.child.pid:
                require(wire.parent(parent) == self.child.pid
                        and wire.executable(parent) == self.proof['native']['executable'])
        return parent

    def _server(self):
        self.check = 'worker MCP process'
        require(self.mcp and self.authorize('mcp', self.mcp['pid']) == self.mcp['parent']
                and launch._process_start(self.mcp['pid']) == self.mcp['start']
                and launch._process_start(self.mcp['parent']) == self.mcp['parent_start'])

    def _file(self):
        path = agy._transcript(self.m, self.conversation)
        identity = agy._transcript_identity(path)
        if self.file_id and self.file_id != identity:
            self.invalidate('Native agy transcript was replaced. Preserve the original case.')
            raise ValueError('Native transcript was replaced.')
        self.file_id = identity
        return path

    def _publish_context(self):
        if not self.context_id or 'context' in self.proof or not self._identified() or self.status in ('blocked', 'error'):
            return
        self._server()
        try:
            self._file()
        except FileNotFoundError:
            return  # The native public transcript can appear after the first status callback.
        self.proof['context'] = {'id': self.context_id, 'conversation_id': self.conversation, 'file_id': self.file_id,
                                 'project_id': self.m['project_id'],
                                 'root_sha256': hashlib.sha256(self.m['cwd'].encode()).hexdigest()}
        case.private_write(self.directory, agy._record_name(self.m), self.proof)

    def _context(self, data):
        receipt = data['receipt']
        require(data['cwd'] == self.m['cwd'] and receipt['project_id'] == self.m['project_id']
                and receipt['root_sha256'] == hashlib.sha256(self.m['cwd'].encode()).hexdigest()
                and receipt['team_role'] == 'worker' and receipt['status'] in ('consulted', 'partial'),
                'The context receipt must select this worker project and root.')
        if self.context_id is None:
            self.context_id = str(uuid4())
        self._publish_context()
        return {}

    def callback(self, op, peer, data):
        m = self.m
        self.check = 'live native process'
        require(not self.proof.get('invalid') and self.child.poll() is None)
        self.check = 'Herdr terminal'
        require(data['terminal'] == m['terminal'])
        self.check = 'worker role and assignment directory'
        require(data['role'] == 'worker' and data['directory'] == str(self.directory))
        self.check = 'installation and native home'
        require(data['installation'] == m['home'] and data['home'] == m['agy_environment']['HOME'])
        if op == 'mcp':
            self.check = 'single worker MCP connection'
            require(not self.mcp)
            self.check = 'worker MCP process'
            parent = self.authorize(op, peer)
            self.mcp = {'pid': peer, 'parent': parent, 'start': launch._process_start(peer),
                        'parent_start': launch._process_start(parent)}
            require(self.mcp['start'] and self.mcp['parent_start'])
            return {}
        self.check = 'callback payload format'
        require(isinstance(data['payload'], dict))
        if op == 'status':
            return self._status(data['payload'])
        require(op == 'context')
        return self._context(data['payload'])

    def observe(self):
        m = self.m
        require(not self.proof.get('invalid') and self.child.poll() is None)
        # Native status is event-driven. Herdr delivery independently checks for a quiet foreground.
        require(self._identified())
        self._server()
        path = self._file()
        self._publish_context()
        return {'identity': self.proof['identity'], 'terminal': m['terminal'], 'role': 'worker', 'route': m['route'],
                'cwd': m['cwd'], 'native': self.proof['native'], 'conversation_id': self.conversation,
                'session_file': str(path), 'file_id': self.file_id, 'account_sha256': self.account[0],
                'plan_tier': self.account[1], 'status': self.status, 'turn': self.turn,
                'active_child': self.active_child}


def _intent(args):
    from .fleet_catalog import verify_worker
    directory = Path(os.environ['MAVEN_TEAM_DIRECTORY'])
    terminal = os.environ['HC_TERMINAL_ID']
    with case.bound_case(directory, active=True) as m:
        require(m['launch_id'] == os.environ['MAVEN_AGY_LAUNCH'])
    require(m['state'] in ('launching', 'launched') and args == agy._argv(m)[len(agy._adapter(m['home'])) + 1:]
            and Path.cwd() == Path(m['cwd']) and os.isatty(0) and os.tcgetpgrp(0) == os.getpid()
            and all(os.environ.get(k) == v for k, v in agy.environment(directory, m, os.environ['PATH']).items()))
    with launch._core(m['machine']) as call:
        row = launch._match(call('terminal.get', terminal=terminal), m)
        require(row['state'] == 'live' and row['address'] == terminal and row['pid'] == os.getpid())
    m.update(terminal=terminal, terminal_created_at=row['created_ms'])
    verify_worker(Path(m['home']), m)
    require(str(agy._wiring(m)) == m['session_dir'] and m['worker_agy'] == m['route']['executable'])
    return directory, m


def run(args):
    os.umask(0o077)
    directory, m = _intent(args)
    pid = os.getpid()
    identity = {'pid': pid, 'instance': str(uuid4()), 'start': launch._process_start(pid)}
    require(identity['start'])
    proof = {'identity': identity, 'session_id': m['session_id'], 'launch_id': m['launch_id'], 'terminal': m['terminal'],
             'terminal_created_at': m['terminal_created_at'],
             'token_sha256': hashlib.sha256(m['agy_token'].encode()).hexdigest()}
    case.private_create(directory, agy._record_name(m), proof)
    env = agy.environment(directory, m, os.environ['PATH'])
    env.update(MAVEN_AGY_SUPERVISOR=str(pid))
    for key in ('HC_TERMINAL_ID', 'HC_SESSION', 'HC_SOCKET', 'TERM', 'TERM_PROGRAM', 'COLORTERM', 'LANG', 'LC_CTYPE',
                'TMPDIR', 'XDG_RUNTIME_DIR'):
        if key in os.environ:
            env[key] = os.environ[key]
    with wire.listener(m['launch_id']) as server:
        # The lookup path can move on upgrade. Bind the actual TUI and its
        # bridge to this launch's resolved target, not the next installation.
        binary = agy._binary(m)
        child = subprocess.Popen(args[1:], executable=binary, env=env)
        # Keep the native TUI in this foreground group. Ctrl+C belongs to the TUI.
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        worker = Worker(directory, m, child, proof)
        try:
            proof['native'] = {'pid': child.pid, 'executable': binary, 'start': wire.native_process(child.pid, pid, binary)}
            case.private_write(directory, agy._record_name(m), proof)
            while child.poll() is None:
                wire.serve_one(server, worker)
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
            worker.reject('supervisor')
            print('Fleet: hold. Inspect this worker; no automatic exit.', flush=True)
            child.wait()
            return 1
    if proof.get('invalid'):
        print('Fleet: hold. ' + proof['reason'], flush=True)
        return child.returncode or 1
    return child.returncode
