"""Full local Fleet lifecycle with disposable native frames and an in-process Herdr core."""
import argparse
from contextlib import nullcontext
from copy import deepcopy
import io
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

from team_home_fixture import configure_addresses
from tools import address_local, fleet_agy_leader, fleet_catalog, fleet_dispatch, fleet_identity, fleet_plain
from tools import fleet_intent, fleet_presence, fleet_routes, fleet_watch, harness, team_launch, team_placement, team_revival
from tools.address_registry import enroll_machine
from tools.memory.boundary import save_private
from tools.reconcile import local_write
from tools.turn_memory import LocalApplication


class SyntheticCore:
    methods = {'doc.get', 'doc.set', 'terminal.get', 'terminal.list', 'terminal.run', 'terminal.read',
               'terminal.keys', 'terminal.send'}

    def __init__(self, root):
        self.root = str(root)
        self.rows, self.processes, self.screens = {}, {}, {}
        self.launches, self.keys, self.sends = [], [], []
        pane = dict(id='leader-pane', type='block', content={'terminal': 't1'})
        tab = dict(id='leader-tab', name='leader', root=dict(id='leader-tab', type='row', children=[pane]))
        self.doc = {'spaces': [dict(id='project-space', name='project', folder=self.root, tabs=[tab])]}
        self.version = 1
        self.pid = 100

    def native(self, terminal, executable):
        self.pid += 1
        self.processes[self.pid] = (str(executable), f'process-{self.pid}')
        harness = executable.name
        self.screens[terminal] = ('────────────────────\n>\n────────────────────\n? for shortcuts  Fixture · high'
                                  if harness == 'agy' else 'output\n\n π > fixture > code > high────\n╰─')
        return dict(address=terminal, cwd=self.root, pid=self.pid, foreground=dict(cwd=self.root, pid=self.pid),
                    created_ms=1000 + self.pid, state='live', cols=20, screen='exact', turn=0,
                    status=dict(app='antigravity' if harness == 'agy' else 'omp', state='idle'))

    def __call__(self, op, **args):
        if op == 'server.status':
            return {'core': {'id': 'fixture-core'}}
        if op == 'terminal.get':
            if args['terminal'] not in self.rows:
                raise team_launch.CoreError('not_found')
            return deepcopy(self.rows[args['terminal']])
        if op == 'terminal.list':
            labels = args.get('labels', {})
            return {'terminals': deepcopy([r for r in self.rows.values() if labels.items() <= r.get('labels', {}).items()])}
        if op == 'terminal.run':
            terminal = 't' + str(2 + len(self.launches))
            row = self.native(terminal, Path(args['argv'][4])) | {k: deepcopy(args[k]) for k in ('name', 'argv', 'labels')}
            self.rows[terminal] = row
            self.launches.append(args)
            return deepcopy(row)
        if op == 'terminal.read':
            assert args['lines'] == 0
            return dict(how='screen', complete=True, text=self.screens[args['terminal']])
        if op == 'terminal.keys':
            self.keys.append(args)
            # The terminal is still live and the reply is lost. Never retry the keys.
            raise OSError('synthetic lost exit reply')
        if op == 'terminal.send':
            self.sends.append(args)
            return {'turn': 8}
        if op == 'doc.get':
            return dict(version=self.version, value=deepcopy(self.doc))
        if op == 'doc.set':
            assert args['version'] == self.version
            self.doc = deepcopy(args['value'])
            self.version += 1
            return {'version': self.version}
        raise AssertionError(f'unexpected synthetic Herdr call: {op}')


class FleetPairingTests(TestCase):
    machine = 'fixture-core'

    def setUp(self):
        self.base = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.home, self.root = self.base / 'install', self.base / 'project'
        self.home.mkdir(mode=0o700)
        self.root.mkdir(mode=0o700)
        self.project = str(uuid4())
        self.binding = dict(schema=2, root=str(self.root), project_id=self.project,
                            instance_id=str(uuid4()), recovery_epoch=str(uuid4()))
        save_private(self.root, '.maven/project.json', self.binding)
        self.bin = self.base / 'bin'
        self.bin.mkdir(mode=0o700)
        for name in ('omp', 'agy'):
            executable = self.bin / name
            executable.touch(mode=0o700)  # Deliberately not an executable program.
        self.enterContext(patch.dict(os.environ, HOME=str(self.base), MAVEN_HOME=str(self.home),
                                     MAVEN_ROLE='leader', HC_TERMINAL_ID='t1', PATH=str(self.bin), clear=True))
        configure_addresses(self.home, self.root, 'Pairing fixture')
        save_private(self.base, '.gemini/config/mcp_config.json', {'mcpServers': {'maven': harness.agy_server(self.home)}})
        save_private(self.base, harness.AGY_HOOKS, harness.agy_hooks(self.home))
        (self.base / '.gemini/antigravity-cli').mkdir(mode=0o700)
        enroll_machine(self.home, self.machine, 'test')
        self.core = SyntheticCore(self.root)
        self.omp = None
        self.caller = None
        self.enterContext(patch.object(team_launch, '_core', lambda expected=None: nullcontext(self.core)))
        self.enterContext(patch.object(team_launch, 'worker_path', return_value=str(self.bin)))
        self.enterContext(patch.object(fleet_catalog, 'worker_path', return_value=str(self.bin)))
        self.enterContext(patch.object(fleet_catalog, 'plain_choices', side_effect=self.choices))
        self.enterContext(patch.object(team_placement, '_rename_app', return_value=False))
        self.enterContext(patch.object(team_launch, '_process_start', self.process_start))
        self.enterContext(patch.object(fleet_presence, '_native_process', self.executable))
        self.enterContext(patch.object(fleet_plain, 'process_executable', self.executable))
        self.enterContext(patch.object(fleet_presence, '_caller_pid', lambda pid: pid == self.caller))
        self.enterContext(patch.object(team_revival, '_caller_pid', lambda pid: pid == self.caller))
        self.enterContext(patch.object(fleet_identity, 'observe', side_effect=self.omp_frame))
        self.enterContext(patch.object(fleet_agy_leader, '_caller_pid', lambda pid: pid == self.caller))
        self.enterContext(patch.object(fleet_agy_leader, '_hook_parent', lambda pid: pid == self.caller))
        self.enterContext(patch.object(fleet_agy_leader, '_process_cwd', lambda pid: str(self.root)))
        self.enterContext(patch.object(fleet_agy_leader, 'process_birth', self.process_start))
        self.enterContext(patch.object(fleet_agy_leader.wire, 'executable', self.executable))
        self.enterContext(patch.object(fleet_agy_leader.wire, '_fields', self.agy_process_fields))
        parser = argparse.ArgumentParser()
        commands = parser.add_subparsers(dest='command', required=True)
        fleet_dispatch.register(commands)
        fleet_intent.register(commands)
        fleet_watch.register(commands)
        self.parser = parser

    def choices(self, home, seat, harness):
        route = fleet_catalog.plain_route(harness, f'fixture/{harness}', 'high', str(self.bin / harness), seat['profile'])
        return {'options': [route | dict(route=route, eligible=True)]}

    def executable(self, pid):
        return self.core.processes.get(pid, (None, None))[0]

    def process_start(self, pid):
        return self.core.processes.get(pid, (None, None))[1]

    def agy_process_fields(self, pid, fields):
        self.assertEqual(fields, 'tty=,uid=,pgid=,tpgid=,lstart=')
        return f'ttys001 {os.getuid()} {pid} {pid} {self.process_start(pid)}'

    def omp_frame(self, pid, **_):
        if self.omp and self.omp['pid'] == pid:
            return self.omp
        raise ValueError('No OMP native proof')

    def native_leader(self, harness, *, restart=False):
        if restart:
            del self.core.processes[self.core.rows['t1']['pid']]
            created = self.core.rows['t1']['created_ms']
        else:
            self.session = str(uuid4())
        row = self.core.native('t1', self.bin / harness)
        if restart:
            row['created_ms'] = created
        self.core.rows['t1'] = row
        self.caller = row['pid']
        if harness == 'omp':
            self.omp = dict(pid=self.caller, instance=str(uuid4()), profile='default', session_id=self.session,
                            role='leader', terminal='t1', cwd=str(self.root), can_exit=True, requests=[], choices=[])
        else:
            self.omp = None
            transcript = self.base / '.gemini/antigravity-cli/brain' / self.session / '.system_generated/logs/transcript.jsonl'
            transcript.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            transcript.touch(mode=0o600)
            fleet_agy_leader.hook(dict(hookEventName='SessionStart', conversationId=self.session,
                                       rootConversationId=self.session, cwd=str(self.root),
                                       workspacePaths=[str(self.root)], transcriptPath=str(transcript)))

    def register_leader(self, *, previous=None):
        proof, _ = fleet_presence.registration_proof(self.core, self.machine, str(self.root), self.project, self.session)
        if previous:
            address_local.handover(self.home, self.machine, self.project, previous, self.session, proof=proof)
        else:
            address_local.register_leader(self.home, self.machine, self.project, self.session, proof=proof)
        return fleet_routes.current_leader()

    def cli(self, command, *options, data=None):
        args = self.parser.parse_args([command, '--cwd', str(self.root), '--session', self.session, *options])
        with io.TextIOWrapper(io.BytesIO(json.dumps(data).encode())) as stream, patch('sys.stdin', stream):
            return args.run(args)

    def save_choice(self, harness):
        flags = ('--plain', '--harness', harness)
        offer = self.cli('settings', *flags)
        preset = offer['options'][0]['id']
        self.omp['choices'] = [dict(request=fleet_dispatch._SETTINGS_REQUEST, revision=offer['revision'], preset=preset)]
        result = self.cli('settings', *flags, '--revision', str(offer['revision']), '--preset', preset)
        self.omp['choices'] = []
        return result

    def complete(self, item):
        with LocalApplication().local(self.root, project_id=self.project) as store:
            token = store.context_view(active=False, nexus=False)['token']
            task = store.lookup(item['assignment_id'], token)['record']['data']
            local_write(store, token, 'task', task | {'state': 'completed', 'results': ['Verified fixture output']},
                        'Verify the disposable pairing task', record_id=item['assignment_id'])

    def watch(self, *steps):
        def messages(_stream, _deadline):
            yield {'seq': 1, 'terminals': []}
            for seq, (terminal, event, change) in enumerate(steps, 2):
                change()
                yield dict(jsonrpc='2.0', method='event', params=dict(seq=seq, type=event, terminal=terminal))
        with patch.object(fleet_watch, '_events', return_value=nullcontext(None)), \
                patch.object(fleet_watch, '_messages', side_effect=messages):
            return self.cli('watch')['status']

    def lifecycle(self, seat, saved):
        self.assertEqual(self.cli('settings'), saved)
        launches, keys, sends = len(self.core.launches), len(self.core.keys), len(self.core.sends)
        request = ('--request', str(uuid4()))
        data = {'workers': [dict(key='one', title='Inspect fixture', brief='Check one sanitized local fixture.')]}
        if self.omp:
            self.omp['requests'] = [request[1]]
            version = ('--configured', str(saved['version']))
            self.cli('intake', *request, *version, '--prompt-digest', 'a' * 64)
            plan = self.cli('dispatch', *request, *version, '--origin', 'owner', data=data)
        else:
            staged = self.cli('stage-plan', *request, data=data)
            self.assertEqual(staged['status'], 'awaiting_owner')
            self.assertEqual(len(self.core.launches), launches)
            approve = self.parser.parse_args(['plan-approve', *request, '--digest', staged['digest']])
            # Only OS ancestry for the external owner terminal is synthetic.
            with patch.object(fleet_intent.os, 'getppid', return_value=99), \
                    patch.object(fleet_intent.fleet_agy_runtime, 'executable',
                                 side_effect=lambda pid: '/fixture/owner-shell' if pid == 99 else self.executable(pid)), \
                    patch.object(fleet_intent.fleet_agy_runtime, 'parent', return_value=1):
                self.assertEqual(approve.run(approve)['status'], 'approved')
            plan = self.cli('dispatch', *request, '--approved-plan')
        item, = plan['items']
        directory, terminal = Path(item['directory']), item['terminal']
        self.assertEqual(item['route'], saved['current'])
        self.assertEqual((item['status'], item['terminal_status'], item['start_acknowledged']), ('starting', 'idle', False))
        self.assertEqual(len(self.core.launches), launches + 1)
        self.assertEqual(self.core.launches[-1]['parent'], 't1')
        self.assertEqual(self.core.launches[-1]['env']['MAVEN_ROLE'], 'worker')
        self.assertNotIn('MAVEN_TEAM_DIRECTORY', self.core.launches[-1]['env'])
        row = self.core.rows[terminal]

        def status(word, turn, **extra):
            row['status'].update(state=word, **extra)
            if 'kind' not in extra:
                row['status'].pop('kind', None)
            row['turn'] = turn

        def check(expected, acknowledged):
            current = self.cli('queue', '--assignment', item['assignment_id'])
            self.assertEqual((current['terminal_status'], current['start_acknowledged']), (expected, acknowledged))
            self.assertEqual((current['terminal'], current['launch_id']), (terminal, item['launch_id']))

        def start():
            status('blocked', 0, kind='permission')

        def work():
            check('blocked', False)
            status('working', 1)

        def stopped():
            check('working', True)
            status('done', 1)

        def restart():
            check('done', True)
            notices = self.core.sends[sends:]
            self.assertTrue(any(msg['terminal'] == 't1' and f'{item["assignment_id"]}: blocked' in msg['text']
                                for msg in notices))
            self.assertTrue(any(msg['terminal'] == 't1' and f'{item["assignment_id"]}: done' in msg['text']
                                for msg in notices))
            self.assertEqual(len(self.core.keys), keys)  # Done alone didn't complete the task.

        self.assertEqual(self.watch((terminal, 'status', start), (terminal, 'status', work),
                                    (terminal, 'status', stopped), ('t1', 'restarted', restart)), 'leader_stopped')
        for message in self.core.sends:
            self.assertEqual((message['force'], message['if']), (False, 'idle'))
        self.native_leader(seat['harness'], restart=True)
        fresh = fleet_routes.current_leader()
        self.assertNotEqual(fresh['pid'], seat['pid'])
        self.assertEqual((fresh['session_id'], fresh['generation'], fresh['binding']),
                         (seat['session_id'], seat['generation'], seat['binding']))
        self.assertEqual(self.cli('settings'), saved)
        check('done', True)
        delivered = len(self.core.sends)
        self.assertEqual(self.watch(('t1', 'restarted', lambda: None)), 'leader_stopped')
        self.assertEqual(len(self.core.sends), delivered)  # The restarted watcher did not repeat a delivered notice.
        self.complete(item)
        clean, self.core.screens[terminal] = self.core.screens[terminal], 'A nonempty native composer'

        def dialog():
            self.assertEqual(len(self.core.keys), keys)
            self.core.screens[terminal] = clean
            status('done', 2, kind='permission')

        def quiet():
            self.assertEqual(len(self.core.keys), keys)
            status('done', 3)

        def recycled_terminal():
            self.assertEqual(self.core.keys[keys:], [dict(terminal=terminal, keys=[*'/exit', 'enter'])])
            self.assertEqual(self.cli('recover', '--exit-idle')['closeouts'][0]['status'], 'verify_required')
            row.update(state='finished', finished_ms=2048, exit_code=0, signal=None,
                       created_ms=item['terminal_created_at'] + 100)

        def original_terminal():
            held = self.cli('queue', '--assignment', item['assignment_id'])
            self.assertNotEqual(held['state'], 'closed')
            self.assertEqual(len(self.core.keys), keys + 1)
            row['created_ms'] = item['terminal_created_at']

        self.assertEqual(self.watch((terminal, 'status', dialog), (terminal, 'status', quiet),
                                    (terminal, 'finished', recycled_terminal),
                                    (terminal, 'finished', original_terminal)), 'empty')
        closed = self.cli('queue', '--assignment', item['assignment_id'])
        self.assertEqual((closed['state'], closed['finished_ms']), ('closed', 2048))
        self.assertEqual(len(self.core.keys), keys + 1)
        self.assertEqual(len(self.core.launches), launches + 1)
        self.assertTrue((directory / 'manifest.json').is_file())

    def check_pairings(self, harness):
        self.native_leader('omp')
        omp = self.register_leader()
        self.assertEqual(omp['harness'], 'omp')
        saved = self.save_choice(harness)
        self.lifecycle(omp, saved)
        previous = self.session
        self.native_leader('agy')
        agy = self.register_leader(previous=previous)
        self.assertEqual(agy['harness'], 'agy')
        self.assertEqual(agy['binding'], omp['binding'])
        self.lifecycle(agy, saved)
        first, second = self.core.launches
        self.assertEqual(first['name'], second['name'])  # Proven close freed the worker number.
        self.assertNotEqual(first['labels']['maven_launch'], second['labels']['maven_launch'])

    def test_registered_omp_and_agy_leaders_with_omp_worker(self):
        self.check_pairings('omp')

    def test_registered_omp_and_agy_leaders_with_agy_worker(self):
        self.check_pairings('agy')
