"""One Herdr root, one native foreground TUI. Only this process writes launch proof."""
import hashlib
import os
from pathlib import Path
import re
import signal
import stat
import subprocess
import time
from uuid import uuid4

from . import fleet_agy as agy, fleet_agy_runtime as wire, team_case as case, team_launch as launch
from .fleet_agy_runtime import require
from .reconcile_records import digest, record_uuid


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
        self.started = self.invoked = self.active_child = False
        self.idle_pin = None
        self.input_pin = self.handback = None
        self.routine_inputs = True
        self.status_conversation = None
        self.empty_status = self.bridge = None
        self.hook_parents = {}
        self.denied = set()
        self.incomplete_stop = False
        self.startup_deadline = time.monotonic() + 12
        self.check = 'native foreground process'

    def invalidate(self, reason):
        if not self.proof.get('invalid'):
            self.proof.update(invalid=True, reason=reason)
            case.private_write(self.directory, agy._record_name(self.m), self.proof)

    def reject(self, op):
        # Only fixed check names, never an exception, path or native payload.
        stage = op if op in ('status', 'mcp', 'supervisor', *agy.EVENTS) else 'callback'
        self.invalidate(f'Check agy {stage}: failed {self.check} verification. Inspect the original terminal.')

    def _waiting(self, field):
        self.check = field + ' continuity'
        require(not self.account and not self.invoked)
        self.check = field + ' startup deadline'
        require(time.monotonic() <= self.startup_deadline)
        self.status = 'blocked'
        return 'Fleet: waiting for ' + field

    def _bind(self, conversation):
        self.check = 'root conversation'
        require(record_uuid(conversation) and (not self.conversation or self.conversation == conversation))
        self.conversation = conversation

    def _transcript(self, conversation, reported, *, hook=False):
        # Never read a hint. Only the canonical, public transcript is evidence.
        self.check = 'transcript path'
        path = agy._transcript(self.m, conversation)
        if reported == str(path):
            return reported
        if hook:
            # Native hooks may identify the private full log, which can be
            # created after SessionStart. It is not the status-line alias.
            full = path.with_name('transcript_full.jsonl')
            if reported == str(full):
                self.check = 'private full transcript path'
                require(full.resolve() == full)
                if os.path.lexists(full):
                    case._regular(full.lstat())
                return str(path)
        brain = Path(self.m['session_dir'])
        alias = brain.parent.with_name('antigravity') / 'brain' / path.relative_to(brain)
        require(reported == str(alias))
        self.check = 'display transcript alias isolation'
        require(not os.path.lexists(alias) and alias.resolve() == alias)
        return str(path)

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
            require(conversation == '' and not self.status_conversation and not self.invoked)
            self.empty_status = None
            if (not self.conversation and not data.get('transcript_path') and not data.get('subagents')
                    and not data.get('pending_input_count') and not data.get('task_count')
                    and data['agent_state'] in ('idle', 'authenticating', 'initializing')):
                self.empty_status = data['agent_state']
                self.observed = time.monotonic()
                self.status = status
                return 'Fleet: waiting for conversation'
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
        self.status_conversation, self.observed = conversation, time.monotonic()
        self.active_child = any(s['status'] == 'running' for s in data.get('subagents', []))
        if self.idle_pin and status == 'idle' and self.status != 'idle':
            # Stop can precede the final status callback. Wake a cached hold
            # once on that transition, never on a timer or an observation.
            self.proof['idle_turn'] = self.turn
            case.private_write(self.directory, agy._record_name(m), self.proof)
        self.status = status
        return 'Fleet: ' + status

    def _fresh(self):
        return (self.status_conversation and self.status_conversation == self.conversation and self.account
                and 0 <= time.monotonic() - self.observed <= agy.MAX_AGE)

    def authorize(self, op, peer):
        """Only the TUI reports status. Its one hook/MCP bridge must run the same native executable."""
        parent = wire.parent(peer)
        if parent != self.child.pid:
            require(op in (*agy.EVENTS, 'mcp') and wire.parent(parent) == self.child.pid
                    and wire.executable(parent) == self.proof['native']['executable'])
            start = launch._process_start(parent)
            require(start and (self.bridge is None or self.bridge == (parent, start)))
            self.bridge = parent, start
        require(self.hook_parents.setdefault(op, parent) == parent)
        return parent

    def _server(self):
        self.check = 'worker MCP process'
        require(self.mcp and self.authorize('mcp', self.mcp['pid']) == self.mcp['parent']
                and launch._process_start(self.mcp['pid']) == self.mcp['start'])

    def _received(self, text):
        """Only a verified root invocation can corroborate the exact Herdr paste."""
        if not isinstance(text, str):
            return
        if text.startswith('<hc ') and text.endswith('</hc>'):
            text = text.partition('>')[2][:-5]
        match = re.match(r'\[agent via Herdr: request=([0-9a-f-]{36}) ', text)
        if not match:
            return
        root = Path(self.m['home']) / 'runtime' / 'fleet-messages'
        try:
            name = record_uuid(match[1]) + '.json'
            receipt = case.private_read(root, name)
            proof = {'instance': self.proof['identity']['instance'], 'conversation': self.conversation,
                     'turn': self.turn, 'prompt': digest(text)}
            if (receipt.get('agy') == proof and receipt.get('directory') == str(self.directory)
                    and receipt['result']['status'] in ('sent', 'unknown')):
                case.private_create(root, 'received-' + name, proof)
                if re.fullmatch('[0-9a-f]{64}', receipt['intent']):
                    return {'request_id': match[1], 'intent': receipt['intent']}
        except (OSError, ValueError, KeyError, TypeError):
            # Missing or duplicate evidence must never acknowledge a different
            # request or invalidate an otherwise healthy native conversation.
            return

    def _hook(self, op, data):
        m = self.m
        self.check = 'hook event name'
        require(data['hookEventName'] == op)
        self.check = 'working directory'
        require(launch.same_cwd(data['cwd'], m['cwd']))
        # Herdr and native callbacks may use different spellings of the
        # same macOS directory. Project only the verified canonical root.
        data['cwd'] = m['cwd']
        self.check = 'workspace paths'
        require(isinstance(data['workspacePaths'], list) and len(data['workspacePaths']) == 1
                and launch.same_cwd(data['workspacePaths'][0], m['cwd']))
        self._bind(data.get('rootConversationId'))
        self.check = 'hook conversation'
        root = self.conversation == record_uuid(data['conversationId'])
        data['transcriptPath'] = self._transcript(data['conversationId'], data.get('transcriptPath'), hook=True)
        if op == 'SessionStart' and root:
            self.check = 'session start order'
            require(not self.started and not self.invoked)
            self.started = True
        if op == 'PreInvocation':
            # Native hooks may arrive before the first statusLine or MCP handshake.
            # Terminate rather than run a prompt on an unverified account.
            if not self._fresh() or not self.mcp or self.status in ('error', 'blocked'):
                return {'waiting': True}
            self._server()
            self.check = 'session start order'
            require(self.started or m.get('prior_launch'))
            self.check = 'shared bridge configuration'
            require(str(agy._wiring(m)) == m['session_dir'])
            self.check = 'native executable'
            agy._binary(m)
            self.check = 'foreground process'
            native = self.proof['native']
            require(wire.native_process(self.child.pid, self.proof['identity']['pid'], native['executable']) == native['start'])
            text = data.get('lastUserInput')
            if not self.invoked:
                self.check = 'root bootstrap prompt'
                require(root and text == agy._prompt(m))
            # PreInvocation can repeat for one prompt. An unobserved change or
            # another turn is never evidence of routine work or owner authority.
            if root:
                pin = digest(text) if isinstance(text, str) else None
                if self.idle_pin:
                    self.handback = self._received(text)
                    self.routine_inputs &= self.turn == 1 and self.handback is not None
                elif self.invoked and (not pin or pin != self.input_pin):
                    self.routine_inputs = False
                self.input_pin = pin
            self.idle_pin = None
            self.invoked = True
            return {}
        if op in ('PreToolUse', 'PostToolUse'):
            self.check = 'tool call and invocation order'
            call_id = data['toolCall']['id']
            require(self.invoked and isinstance(call_id, str) and call_id)
            if op == 'PreToolUse':
                if call_id in self.denied or not self._fresh() or self.status in ('blocked', 'error'):
                    # Never confuse a late result for a denied ID with a later approved action.
                    self.denied.add(call_id)
                    return {'decision': 'deny', 'reason': 'Wait for fresh, unblocked native Fleet status; no tool was authorized.'}
                self._server()
                self.check = 'shared bridge configuration'
                require(str(agy._wiring(m)) == m['session_dir'])
            else:
                self.check = 'tool authorization'
                require(call_id not in self.denied)
        from .fleet_agy_history import record
        self.check = 'private transcript and history checkpoint'
        pin = record(self.directory, m, data)
        if op == 'Stop' and not data['fullyIdle']:
            self.incomplete_stop = True
        # Herdr settles a turn on departure from working, not at its start.
        if pin and not self.idle_pin:
            self.turn += 1
        self.idle_pin = pin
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
            self.mcp = {'pid': peer, 'parent': self.hook_parents['mcp'], 'start': launch._process_start(peer)}
            require(self.mcp['start'])
            return {}
        self.check = 'callback payload format'
        require(isinstance(data['payload'], dict))
        if op == 'status':
            return self._status(data['payload'])
        require(op in agy.EVENTS)
        return self._hook(op, data['payload'])

    def observe(self):
        m = self.m
        require(not self.proof.get('invalid') and self.invoked and self.child.poll() is None)
        # statusLine is event-driven. A live challenge may corroborate a
        # settled turn, but it must never renew the timestamp for new work.
        settled = self.status == 'idle' and self.idle_pin is not None
        require(self._fresh() or (settled and self.status_conversation == self.conversation and self.account))
        self._server()
        path = agy._transcript(m, self.conversation)
        st = path.lstat()
        require(path.resolve(strict=True) == path and stat.S_ISREG(st.st_mode) and st.st_uid == os.getuid()
                and st.st_nlink == 1 and not st.st_mode & 0o077)
        identity = [st.st_dev, st.st_ino]
        if self.file_id and self.file_id != identity:
            self.invalidate('Native agy transcript was replaced. Preserve the original case.')
            raise ValueError('Native transcript was replaced.')
        self.file_id = identity
        if settled:
            require(os.path.samestat(self.idle_pin, st) and self.idle_pin.st_ctime_ns == st.st_ctime_ns
                    and self.idle_pin.st_size == st.st_size)
        status = self.status if self.status != 'idle' or settled else 'working'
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
        if self.proof.get('invalid'):
            return
        if self.child.returncode != 0:
            self.invalidate('Native agy exited with an error. Inspect the original terminal.')
            return
        if not self.invoked:
            self.invalidate('No verified agy invocation. Check native status, worker MCP and startup hooks.')
            return
        if not self.idle_pin or self.status != 'idle' or self.status_conversation != self.conversation:
            self.invalidate('No matching idle agy status and Stop hook. Preserve the original case.')
            return
        history = case.private_bytes(self.directory, 'agy-history.json', wire.LIMIT)
        self.proof.update(closed=True, conversation_id=self.conversation, history_sha256=hashlib.sha256(history).hexdigest())
        if self.routine_inputs and self.handback and self.turn == 2 and not self.denied and not self.incomplete_stop:
            self.proof['routine_handback'] = {**self.handback, 'settled_turn': self.turn}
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
            worker.check = 'final history checkpoint'
            worker.finish()
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
            worker.reject('supervisor')
            print('Fleet: hold. Inspect this worker; no automatic exit.', flush=True)
            child.wait()
            return 1
    if proof.get('invalid'):
        print('Fleet: hold. ' + proof['reason'], flush=True)
        return child.returncode or 1
    return child.returncode
