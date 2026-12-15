"""One Herdr root, one native foreground TUI. Only this process writes launch proof."""
import hashlib
import os
from pathlib import Path
import signal
import stat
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
        self.observed = self.turn = 0
        self.started = self.invoked = self.idle = self.active_child = False
        self.status_conversation = None
        self.empty_status = self.bridge = None
        self.hook_parents = {}
        self.denied = set()
        self.incomplete_stop = False

    def invalidate(self):
        if not self.proof.get('invalid'):
            self.proof['invalid'] = True
            case.private_write(self.directory, agy._record_name(self.m), self.proof)

    def _bind(self, conversation):
        require(record_uuid(conversation) and (not self.conversation or self.conversation == conversation))
        self.conversation = conversation

    def _status(self, data):
        m, route = self.m, self.m['route']
        require(data['product'] == 'antigravity' and data['version'].removeprefix('v') == route['version'].removeprefix('v')
                and all(launch.same_cwd(path, m['cwd']) for path in (data['cwd'], data['workspace']['current_dir'],
                                                                    data['workspace']['project_dir']))
                and data['session_id'] == data['conversation_id'] and not data.get('cycle_mode') and not data.get('agent'))
        status = _state(data)
        require(data['sandbox']['enabled'] is False)
        conversation = data['conversation_id']
        if not conversation:
            require(conversation == '' and not self.status_conversation and not self.invoked)
            self.empty_status = None
            if (not self.conversation and not data.get('transcript_path') and not data.get('subagents')
                    and not data.get('pending_input_count') and not data.get('task_count')
                    and data['agent_state'] in ('idle', 'authenticating', 'initializing')):
                self.empty_status = data['agent_state']
                self.observed = time.monotonic()
            self.status = status
            return 'Fleet: waiting for conversation'
        self._bind(conversation)
        require(data['transcript_path'] == str(agy._transcript(m, conversation)))
        if data['agent_state'] in ('initializing', 'authenticating') and not self.invoked:
            self.status = status
            return 'Fleet: waiting for native identity'
        model = data['model']
        if self.status_model is None:
            from .fleet_catalog import agy_status_model
            self.status_model = agy_status_model(Path(m['home']), m)
        require(isinstance(model, dict) and model['id'] == self.status_model and model.get('effort') == route['effort'])
        account = _account(data)
        require(not self.account or self.account == account)
        if not self.account:
            agy._verify_account(m, *account)
        self.account = account
        self.status_conversation, self.observed = conversation, time.monotonic()
        self.active_child = any(s['status'] == 'running' for s in data.get('subagents', []))
        self.status = status
        return 'Fleet: ' + status

    def _fresh(self):
        return (self.status_conversation and self.status_conversation == self.conversation and self.account
                and 0 <= time.monotonic() - self.observed <= agy.MAX_AGE)

    def authorize(self, op, peer):
        """Only the TUI can report status. A hook/MCP bridge must itself be the pinned native build."""
        parent = wire.parent(peer)
        if parent != self.child.pid:
            require(op in (*agy.EVENTS, 'mcp') and wire.parent(parent) == self.child.pid
                    and wire.executable(parent) == self.m['worker_agy']
                    and agy._binary(self.m) == (self.m['worker_agy'], self.m['agy_binary']))
            start = launch._process_start(parent)
            require(start and (self.bridge is None or self.bridge == (parent, start)))
            self.bridge = parent, start
        require(self.hook_parents.setdefault(op, parent) == parent)
        return parent

    def _server(self):
        require(self.mcp and self.authorize('mcp', self.mcp['pid']) == self.mcp['parent']
                and launch._process_start(self.mcp['pid']) == self.mcp['start'])

    def _hook(self, op, data):
        m = self.m
        require(data['hookEventName'] == op and launch.same_cwd(data['cwd'], m['cwd'])
                and isinstance(data['workspacePaths'], list) and len(data['workspacePaths']) == 1
                and launch.same_cwd(data['workspacePaths'][0], m['cwd']))
        self._bind(data['rootConversationId'])
        root = self.conversation == data['conversationId']
        require(data['transcriptPath'] == str(agy._transcript(m, data['conversationId'])))
        if op == 'SessionStart' and root:
            require(not self.started and not self.invoked)
            self.started = True
        if op == 'PreInvocation':
            # Native hooks may arrive before the first statusLine or MCP handshake.
            # Terminate rather than run a prompt on an unverified account.
            if not self._fresh() or not self.mcp or self.status in ('error', 'blocked'):
                return {'waiting': True}
            self._server()
            require((self.started or m.get('prior_launch')) and str(agy._wiring(m)) == m['session_dir']
                    and agy._binary(m) == (m['worker_agy'], m['agy_binary'])
                    and wire.native_process(self.child.pid, self.proof['identity']['pid'], m['worker_agy'])
                    == self.proof['native']['start'])
            if not self.invoked:
                require(root and data.get('lastUserInput') == agy._prompt(m))
            if root:
                self.idle = False
            self.invoked = True
            return {}
        if op in ('PreToolUse', 'PostToolUse'):
            call_id = data['toolCall']['id']
            require(self.invoked and isinstance(call_id, str) and call_id)
            if op == 'PreToolUse':
                if call_id in self.denied or not self._fresh() or self.status in ('blocked', 'error'):
                    # Never confuse a late result for a denied ID with a later approved action.
                    self.denied.add(call_id)
                    return {'decision': 'deny', 'reason': 'Wait for fresh, unblocked native Fleet status; no tool was authorized.'}
                self._server()
                require(str(agy._wiring(m)) == m['session_dir'])
            else:
                require(call_id not in self.denied)
        from .fleet_agy_history import record
        record(self.directory, m, data)
        if op == 'Stop' and not data['fullyIdle']:
            self.incomplete_stop = True
        if op == 'Stop' and root:
            # Herdr settles a turn on departure from working, not at its start.
            if data['fullyIdle'] and not self.idle:
                self.turn += 1
            self.idle = data['fullyIdle'] is True
        return {}

    def callback(self, op, peer, data):
        m = self.m
        require(not self.proof.get('invalid') and self.child.poll() is None and data['terminal'] == m['terminal']
                and data['role'] == 'worker' and data['directory'] == str(self.directory)
                and data['installation'] == m['home'] and data['home'] == m['agy_environment']['HOME'])
        if op == 'mcp':
            require(not self.mcp)
            self.mcp = {'pid': peer, 'parent': self.hook_parents['mcp'], 'start': launch._process_start(peer)}
            require(self.mcp['start'])
            return {}
        require(isinstance(data['payload'], dict))
        if op == 'status':
            return self._status(data['payload'])
        require(op in agy.EVENTS)
        return self._hook(op, data['payload'])

    def observe(self):
        m = self.m
        require(not self.proof.get('invalid') and self.invoked and self._fresh() and self.child.poll() is None)
        self._server()
        path = agy._transcript(m, self.conversation)
        st = path.lstat()
        require(path.resolve(strict=True) == path and stat.S_ISREG(st.st_mode) and st.st_uid == os.getuid()
                and st.st_nlink == 1 and not st.st_mode & 0o077)
        identity = [st.st_dev, st.st_ino]
        if self.file_id and self.file_id != identity:
            self.invalidate()
            raise ValueError('Native transcript was replaced.')
        self.file_id = identity
        status = self.status if self.status != 'idle' or self.idle else 'working'
        return {'identity': self.proof['identity'], 'terminal': m['terminal'], 'role': 'worker', 'route': m['route'],
                'cwd': m['cwd'], 'native': self.proof['native'], 'conversation_id': self.conversation,
                'session_file': str(path), 'file_id': identity, 'account_sha256': self.account[0],
                'plan_tier': self.account[1], 'observed': self.observed, 'status': status, 'turn': self.turn,
                'active_child': self.active_child}

    def finish(self):
        stopped = time.monotonic()
        if (not self.proof.get('invalid') and self.child.returncode == 0 and not self.invoked and not self.mcp
                and not self.incomplete_stop and not self.m.get('prior_launch') and 0 <= stopped - self.observed <= agy.MAX_AGE
                and ((not self.conversation and self.empty_status and not self.started)
                     or (self.started and self._fresh() and self.status == 'idle'))):
            if self.conversation:
                history = case.private_bytes(self.directory, 'agy-history.json', wire.LIMIT)
                self.proof['history_sha256'] = hashlib.sha256(history).hexdigest()
            self.proof.update(conversation_id=self.conversation,
                              uninvoked={'returncode': self.child.returncode, 'invoked': self.invoked, 'mcp': bool(self.mcp),
                                         'observed': self.observed, 'stopped': stopped,
                                         'status': self.status if self.conversation else self.empty_status})
            case.private_write(self.directory, agy._record_name(self.m), self.proof)
            return
        if (self.proof.get('invalid') or self.child.returncode != 0 or not self.invoked or not self.idle
                or self.status != 'idle' or self.status_conversation != self.conversation):
            self.invalidate()
            return
        history = case.private_bytes(self.directory, 'agy-history.json', wire.LIMIT)
        self.proof.update(closed=True, conversation_id=self.conversation, history_sha256=hashlib.sha256(history).hexdigest())
        case.private_write(self.directory, agy._record_name(self.m), self.proof)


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
    require(str(agy._wiring(m)) == m['session_dir'] and agy._binary(m) == (m['worker_agy'], m['agy_binary']))
    return directory, m


def run(args):
    os.umask(0o077)
    directory, m = _intent(args)
    pid = os.getpid()
    identity = {'pid': pid, 'instance': str(uuid4()), 'start': launch._process_start(pid)}
    require(identity['start'])
    proof = {'identity': identity, 'session_id': m['session_id'], 'launch_id': m['launch_id'], 'terminal': m['terminal'],
             'terminal_created_at': m['terminal_created_at'],
             'token_sha256': hashlib.sha256(m['agy_token'].encode()).hexdigest(), 'binary_sha256': agy._digest(m['worker_agy'])}
    case.private_create(directory, agy._record_name(m), proof)
    env = agy.environment(directory, m, os.environ['PATH'])
    env.update(MAVEN_AGY_SUPERVISOR=str(pid))
    for key in ('HC_TERMINAL_ID', 'HC_SESSION', 'HC_SOCKET', 'TERM', 'TERM_PROGRAM', 'COLORTERM', 'LANG', 'LC_CTYPE',
                'TMPDIR', 'XDG_RUNTIME_DIR'):
        if key in os.environ:
            env[key] = os.environ[key]
    with wire.listener(m['launch_id']) as server:
        require(agy._binary(m) == (m['worker_agy'], m['agy_binary']))
        child = subprocess.Popen(args[1:], env=env)
        # Keep the native TUI in this foreground group. Ctrl+C belongs to the TUI.
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        worker = Worker(directory, m, child, proof)
        try:
            proof['native'] = {'pid': child.pid, 'start': wire.native_process(child.pid, pid, m['worker_agy'])}
            case.private_write(directory, agy._record_name(m), proof)
            while child.poll() is None:
                wire.serve_one(server, worker)
            worker.finish()
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
            worker.invalidate()
            print('Fleet: hold. Inspect this worker; no automatic exit.', flush=True)
            child.wait()
            return 1
    return child.returncode
