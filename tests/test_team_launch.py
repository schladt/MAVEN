"""No live lookups: synthetic Herdr connection, collective claims and local transcript files."""
from contextlib import nullcontext
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import json
import os
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from threading import Barrier
from unittest import TestCase
from unittest.mock import Mock, patch
from uuid import uuid4

from team_home_fixture import configure_addresses
from tools import team_launch as launch
from tools import team_case as case
from tools import address_local, fleet_identity, team_work
from tools.memory.boundary import save_private
from tools.reconcile import local_write
from tools.turn_memory import LocalApplication


class LaunchTests(TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.project, self.task = str(uuid4()), str(uuid4())
        self.cwd = self.base / 'cwd'
        self.cwd.mkdir(mode=0o700)
        home = self.base / 'install'
        home.mkdir(mode=0o700)
        self.enterContext(patch.dict(os.environ, {'HOME': str(self.base), 'MAVEN_HOME': str(home),
                                                 'MAVEN_ROLE': 'leader'}, clear=True))
        save_private(self.cwd, '.maven/project.json', dict(root=str(self.cwd), project_id=self.project,
                     schema=2, instance_id=str(uuid4()), recovery_epoch=str(uuid4())))
        configure_addresses(home, self.cwd, 'test')
        with LocalApplication().local(self.cwd, project_id=self.project) as store:
            local_write(store, store.orient()['token'], 'task', dict(title='Practice', state='open', added_on='2026-12-11'),
                        'Fixture scope', record_id=self.task)
        brief = self.base / 'brief'
        brief.write_text('Review synthetic shape')
        self.args = SimpleNamespace(cwd=str(self.cwd), project=self.project, assignment=self.task, machine='fake-core',
                                    nickname='mac', slug=None, profile='sample', brief_file=str(brief), wait_seconds=0)
        self.layout = {'spaces': [{'id':'sp1', 'folder':str(self.cwd), 'tabs':[
            {'id':'tab1', 'name':'leader', 'root':{'id':'tab1', 'type':'row', 'children':[
                {'id':'p1', 'type':'block', 'content':{'terminal':'t0'}}]}}]}]}
        self.version = 1
        self.owner_bin = self.base / '.local/bin'
        self.maven_bin = home / 'venv/bin'
        for directory in (self.owner_bin, self.maven_bin):
            directory.mkdir(parents=True)
        for name in launch.REQUIRED_CLIS:
            command = (self.maven_bin if name in ('omp', 'maven-fleet') else self.owner_bin) / name
            # Only the native lease probe may run; the Herdr connection is a protocol fixture.
            command.write_text('#!/bin/sh\n' + ('[ "$1 $2" = "session lease" ] || exit 1\n'
                               'echo \'{"held":[],"unknown":[]}\'\n' if name == 'omp' else 'exit 1\n'))
            command.chmod(0o700)
        self.enterContext(patch.dict(os.environ, PATH=':relative:.:'))
        self.connect = launch._core
        self.calls = Mock(side_effect=self.reply)
        self.enterContext(patch.object(launch, '_core', lambda expected: nullcontext(self.calls)))
        self.launched = 0
        self.prior_rows = {}
        self.row = None
        self.lose_reply = True

    def reply(self, op, **params):
        if op == 'doc.get':
            return {'version':self.version, 'value':deepcopy(self.layout)}
        if op == 'doc.set':
            if params['version'] != self.version:
                raise launch.CoreError('conflict')
            self.version += 1
            self.layout = deepcopy(params['value'])
            return {'version':self.version}
        if op == 'terminal.run':
            self.launched += 1
            if self.row:
                self.prior_rows[self.row['address']] = self.row
            self.row = {k:params[k] for k in ('argv','labels','cwd','name')} | {
                'created_ms':99 + self.launched, 'address':f't{self.launched}', 'state':'live', 'pid':101}
            if self.lose_reply:
                raise OSError('launch reply lost')
            return self.row
        if op == 'terminal.list':
            rows = [*self.prior_rows.values(), *([self.row] if self.row else [])]
            return {'terminals':[r for r in rows if params['labels'].items() <= r['labels'].items()]}
        if op == 'terminal.get':
            if self.row and self.row['address'] == params['terminal']:
                return self.row
            if params['terminal'] in self.prior_rows:
                return self.prior_rows[params['terminal']]
            raise launch.CoreError('not_found')
        if op == 'terminal.rm':
            if self.row and self.row['address'] == params['terminal']:
                self.row = None
            else:
                self.prior_rows.pop(params['terminal'])
            return {}
        self.fail(f'Unexpected Herdr operation {op}')

    def assert_launch_path(self, directory, selector, target):
        request = next(c for c in reversed(self.calls.call_args_list) if c.args == ('terminal.run',)).kwargs
        path = request['env']['PATH']
        entries = path.split(os.pathsep)
        self.assertTrue(all(os.path.isabs(entry) for entry in entries))
        self.assertEqual(len(entries), len(set(entries)))
        self.assertTrue({'/usr/bin', '/bin'} <= set(entries))
        for name in launch.REQUIRED_CLIS:
            expected = (self.maven_bin if name in ('omp', 'maven-fleet') else self.owner_bin) / name
            self.assertEqual(shutil.which(name, path=path), str(expected))
        argv = request['argv']
        self.assertEqual(argv[:10], ['/bin/sh', '-c', 'umask 077; exec "$@"', 'maven-worker', str(self.maven_bin/'omp'),
                                     '--session-dir', str(directory / 'sessions'), selector, target, '--no-title'])
        return entries

    def registered(self, *, managed=False):
        self.args.managed = managed
        leader = dict(cwd=str(self.cwd), session_id=str(uuid4()), profile=self.args.profile, role='leader',
                      instance=str(uuid4()), terminal='t0', pid=51, requests=[])
        address_local.register_leader(self.base/'install', self.args.machine, self.project, leader['session_id'])
        self.prior_rows['t0'] = dict(address='t0', pid=50, created_ms=5, cwd=str(self.base), state='live',
                                     foreground=dict(pid=51, cwd=str(self.cwd)), labels={})
        self.enterContext(patch.dict(os.environ, HC_TERMINAL_ID='t0', OMP_PROFILE=self.args.profile))
        self.enterContext(patch('tools.fleet_presence._caller_pid', side_effect=lambda pid: pid == 51))
        self.enterContext(patch('tools.team_revival._caller_pid', side_effect=lambda pid: pid in (50, 51)))
        self.enterContext(patch.object(launch, '_process_start', return_value='now'))
        self.enterContext(patch.object(fleet_identity, 'observe', side_effect=lambda pid, **kw: leader if pid == 51 else None))
        if managed:
            self.enterContext(patch('tools.fleet_dispatch.assignment_leader', return_value=(leader['session_id'], 0)))
        return leader

    def test_registered_foreground_leader_without_collective_can_release_its_project_worker(self):
        self.args.machine, self.args.nickname = 'Compute-42', 'lab42'
        leader = self.registered()
        home = self.base/'install'
        # Same session registered elsewhere must neither block this core nor confer its authority here.
        address_local.register_leader(home, 'other-core', self.project, leader['session_id'])
        successor = str(uuid4())
        address_local.handover(home, self.args.machine, self.project, leader['session_id'], successor)
        address_local.handover(home, self.args.machine, self.project, successor, leader['session_id'])
        directory = Path(launch.spawn(self.args)['directory'])
        m = case.load_case(directory)
        self.assertEqual(m['revival_scope']['leader']['generation'], 2)
        self.assertEqual(m['machine'], 'Compute-42')
        proof = self.proof(m, self.native_session(m))
        with patch.object(fleet_identity, 'observe', side_effect=lambda pid, **kw: {51: leader, 101: proof}[pid]):
            self.assertEqual(self.worker_hello(directory)['status'], 'hello')
            self.assertEqual(launch.status(SimpleNamespace(directory=directory))['waiting_for'], 'start_acknowledgement')
            self.assertEqual(self.worker_hello(directory, wait=True)['status'], 'ready')
        self.assertEqual(self.launched, 1)

    def test_unrelated_seats_do_not_claim_a_manual_project(self):
        home = self.base/'install'
        address_local.register_leader(home, self.args.machine, str(uuid4()), str(uuid4()))
        address_local.register_leader(home, 'other-core', self.project, str(uuid4()))
        self.assertEqual(launch.spawn(self.args)['terminal'], 't1')
        self.assertEqual(self.launched, 1)

    def test_registered_seat_blocks_unrelated_manual_claim_before_staging(self):
        address_local.register_leader(self.base/'install', self.args.machine, self.project, str(uuid4()))
        with self.assertRaises(case.TeamInputError):
            launch.spawn(self.args)
        self.assertFalse((self.cwd/'.maven/team').exists())
        self.assertEqual(self.launched, 0)

    def test_managed_handover_during_placement_never_runs_or_places_a_worker(self):
        leader = self.registered(managed=True)
        plan = launch.team_placement.plan
        def transfer(*a):
            result = plan(*a)
            original, successor = leader['session_id'], str(uuid4())
            for before, after in [(original, successor), (successor, original)]:
                address_local.handover(self.base/'install', self.args.machine, self.project, before, after)
            return result
        with patch.object(launch.team_placement, 'plan', side_effect=transfer):
            held = launch.spawn(self.args)
        self.assertEqual((held['state'], self.launched, self.version), ('prepared', 0, 1))
        self.assertIn('seat generation', held['reason'])

    def test_linux_user_tool_paths_and_herdr_endpoint_survive_a_minimal_environment(self):
        for folder in ('.bun/bin', '.cargo/bin'):
            (self.base/folder).mkdir(parents=True)
        with patch.object(launch.sys, 'platform', 'linux'), patch.dict(os.environ, HC_SESSION='alternate', HC_SOCKET='/tmp/core.sock'):
            launch.spawn(self.args)
        env = next(c.kwargs['env'] for c in self.calls.call_args_list if c.args == ('terminal.run',))
        paths = env['PATH'].split(os.pathsep)
        self.assertNotIn('/opt/homebrew/bin', paths)
        for folder in ('.bun/bin', '.cargo/bin'):
            self.assertIn(str(self.base/folder), paths)
        self.assertEqual((env['HC_SESSION'], env['HC_SOCKET']), ('alternate', '/tmp/core.sock'))

    def test_selected_omp_pins_model_effort_and_refuses_changed_live_identity(self):
        self.registered(managed=True)
        self.args.route = dict(id='fixture', harness='omp', provider='example', model='example/alpha',
                               effort='high', profile='sample', executable=str(self.maven_bin/'omp'))
        directory = Path(launch.spawn(self.args)['directory'])
        m = case.load_case(directory)
        argv = self.row['argv']
        self.assertEqual(argv[10:15], ['--model', 'example/alpha', '--thinking', 'high', '--'])
        path = self.native_session(m)
        proof = self.proof(m, path)
        proof['model'] = dict(provider='example', id='alpha', effort='high')
        with patch('tools.fleet_catalog.verify_omp_identity'), patch.object(launch, '_process_start', return_value='now'), \
                patch.object(fleet_identity, 'observe', return_value=proof), patch.object(launch, '_peer', return_value=m['name']):
            self.assertEqual(launch._live_identity(m, self.row)['session_file'], str(path))
            for key in ('provider', 'id', 'effort'):
                with patch.dict(proof['model'], {key: 'other'}), self.assertRaises(case.TeamInputError):
                    launch._live_identity(m, self.row)
            fixed = dict(m, route=dict(m['route'], effort=None))
            with self.assertRaises(case.TeamInputError):
                launch._live_identity(fixed, self.row)
            del proof['model']['effort']
            with self.assertRaises(case.TeamInputError):
                launch._live_identity(fixed, self.row)
            proof['model']['effort'] = None
            self.assertEqual(launch._live_identity(fixed, self.row)['session_file'], str(path))
        with self.assertRaisesRegex(ValueError, 'different inputs'):
            launch.spawn(SimpleNamespace(**vars(self.args) | {'route': dict(self.args.route, effort='low')}))
        self.assertEqual(self.launched, 1)

    def test_native_agy_defaults_and_original_conversation_required(self):
        from tools import fleet_agy
        _, m = case.init_case(self.cwd, self.project, self.task, 'fake-core', 'mac', 'sample',
                              brief='MAVEN-Team: {"required_clis":["jq"]}', occupied=(), route={'harness':'agy'})
        self.assertEqual(launch.required_clis(m), ['hc', 'herdr-app', 'agy', 'maven-fleet', 'jq'])
        m.update(conversation_id=str(uuid4()), session_file='/fixture/history')
        live = dict(pid=12, instance=str(uuid4()), start='now', conversation_id=m['conversation_id'],
                    session_file=m['session_file'], observed_name=None)
        with patch.object(fleet_agy, 'live', return_value=live):
            self.assertEqual(launch._live_identity(m, {'state':'live'}), live)
            live['conversation_id'] = str(uuid4())
            with self.assertRaises(case.TeamInputError):
                launch._live_identity(m, {'state':'live'})

    def test_interactive_agy_lost_launch_reply_pinned_hello_permission_hold_and_ack(self):
        self.registered(managed=True)
        from tools import fleet_agy, fleet_agy_history
        home = self.maven_bin.parent.parent
        for path in (self.maven_bin/'python', self.owner_bin/'agy'):
            path.write_text('#!/bin/sh\nexit 1\n')
            path.chmod(0o700)
        profile = self.base
        config = profile/'.gemini/config'
        config.mkdir(mode=0o700, parents=True)
        (profile/'.gemini/antigravity-cli').mkdir(mode=0o700)
        for filename, value in fleet_agy.configuration(home).items():
            case.private_create(config, filename, value)
        self.args.route = dict(id='native', harness='agy', profile='sample', version='1.5.22', model='neon',
                               effort='high', executable=str(self.owner_bin/'agy'))
        item = launch.spawn(self.args)
        self.assertEqual(item.get('waiting_for'), 'hello', item)
        directory = Path(item['directory'])
        m = case.load_case(directory)
        self.assertEqual(m['launch_id'], self.row['labels']['maven_launch'])
        self.assertIn('--prompt-interactive', self.row['argv'])
        conversation = str(uuid4())
        path = fleet_agy._transcript(m, conversation)
        path.parent.mkdir(parents=True)
        path.write_text('{"opaque":"synthetic native data"}\n')
        path.chmod(0o600)
        hook = dict(cwd=m['cwd'], rootConversationId=conversation, conversationId=conversation, transcriptPath=str(path))
        fleet_agy_history.record(directory, m, {**hook, 'hookEventName':'SessionStart'})
        hook.update(stepIdx=1, toolCall=dict(id='context', name='mcp_maven_maven_context', args=dict(cwd=m['cwd'])))
        fleet_agy_history.record(directory, m, {**hook, 'hookEventName':'PreToolUse'})
        context = dict(status='consulted', team_role='worker', active=dict(root=m['cwd'], project_id=m['project_id']))
        fleet_agy_history.record(directory, m, {**hook, 'hookEventName':'PostToolUse', 'result': json.dumps(context)})
        evidence = dict(pid=101, start='now', instance=str(uuid4()), conversation_id=conversation, session_file=str(path),
                        observed_name=None, terminal=m['terminal'], status='working', turn=0)
        with patch.object(fleet_agy, 'live', return_value=evidence):
            self.assertEqual(self.worker_hello(directory)['status'], 'hello')
            self.assertEqual(case.private_read(directory, 'hello.json')['conversation_id'], conversation)
            with patch.dict(evidence, status='blocked'):
                self.assertEqual(launch.status(SimpleNamespace(directory=directory))['status'], 'hold')
                self.assertEqual(case.load_case(directory)['state'], 'launched')
            released = launch.status(SimpleNamespace(directory=directory))
            self.assertEqual(released.get('waiting_for'), 'start_acknowledgement', released)
            self.assertEqual(self.worker_hello(directory, wait=True)['status'], 'ready')
            self.assertEqual(launch.status(SimpleNamespace(directory=directory))['status'], 'ready')
            self.assertEqual(self.launched, 1)

    def test_minimal_path_reaches_owner_hc_without_opening_any_terminal(self):
        with patch.object(launch.subprocess, 'Popen', side_effect=OSError('fixture boundary')) as popen:
            with self.assertRaisesRegex(OSError, 'fixture boundary'), self.connect('fake-core'):
                self.fail('Must stop before opening a connection')
        argv = popen.call_args.args[0]
        self.assertEqual(argv[1:], ['connect'])
        self.assertEqual(shutil.which(argv[0], path=popen.call_args.kwargs['env']['PATH']), str(self.owner_bin / 'hc'))

    def test_legacy_resume_refreshes_path_not_storage_or_profile(self):
        # Simulate the pre-S4.2 staging format: no required_clis on its manifest or hello.
        with patch('tools.team_revival.stage', return_value=None):
            directory, old = self.resumable_case(legacy=True)
        self.assert_launch_path(directory, '--session-id', old['session_id'])
        caller_bin = self.base / 'login bin'
        caller_bin.mkdir()
        args = SimpleNamespace(directory=directory, wait_seconds=0)
        with patch.dict(os.environ, PI_CODING_AGENT_DIR=str(self.base/'unrelated')):
            self.assertIn('original OMP profile and storage', launch.resume(args)['reason'])
        with patch.dict(os.environ, PATH=f':relative:{caller_bin}:.:{caller_bin}'):
            result = launch.resume(args)
        self.assertEqual(result['terminal'], 't2')
        self.assertEqual(self.assert_launch_path(directory, '--resume', old['session_file'])[0], str(caller_bin))
        new = case.load_case(directory)
        self.assertEqual((new['omp_environment'], new['session_id']), (old['omp_environment'], old['session_id']))

    def test_old_cli_hello_resumes_without_mutating_the_task_claim_or_requiring_an_old_executable(self):
        def legacy_stage(_core, manifest, _brief):
            manifest['required_clis'] = ['hc', 'herdr-app', 'omp', 'maven-team', 'jq']
        with patch('tools.team_revival.stage', side_effect=legacy_stage):
            directory, old = self.resumable_case(legacy=True)
        prior = case.private_read(directory, 'hello.json')
        self.assertIn('maven-team', prior['resolved_clis'])
        self.assertIsNone(shutil.which('maven-team', path=launch.worker_path()))
        result = launch.resume(SimpleNamespace(directory=directory, wait_seconds=0))
        self.assertEqual(result['terminal'], 't2', result)
        current = case.load_case(directory)
        self.assertEqual(current['prior_launch']['hello'], prior)
        self.assertEqual(current['required_clis'], old['required_clis'])
        self.assertEqual(launch.required_clis(current), [*launch.REQUIRED_CLIS, 'jq'])
        self.assertFalse(current['start_acknowledged'])
        self.assertIn('maven-fleet hello', current['launch_argv'][-1])

    def test_first_spawn_claims_slug_from_binding_then_keeps_it_after_rename(self):
        from tools.project import load_project, save_project_name
        from tools.address_registry import SLUG_MAP, registry_id
        from tools.home import load_home
        binding = load_project(self.cwd)
        save_project_name(self.cwd, binding, 'pairsoft')
        self.args.slug = 'pairsoft'  # Previous launch scripts may pass the label unabridged.
        first = case.load_case(Path(launch.spawn(self.args)['directory']))
        self.assertEqual(first['name'], 'prsft-mac-worker-1')
        home = self.base / 'install'
        with LocalApplication(home=home).local(home, use_home=True) as store:
            record = store.lookup(registry_id(load_home(home)['project_id'], SLUG_MAP), store.inventory()['token'])
            self.assertEqual(record['record']['data']['projects'][self.project], 'prsft')
        save_project_name(self.cwd, binding, 'renamed')
        self.args.assignment = str(uuid4())
        self.args.slug = None
        with LocalApplication(home=home).local(self.cwd, project_id=self.project) as store:
            local_write(store, store.orient()['token'], 'task', dict(title='Second fixture', state='open',
                        added_on='2026-12-11'), 'Fixture scope', record_id=self.args.assignment)
        second = case.load_case(Path(launch.spawn(self.args)['directory']))
        self.assertEqual(second['name'], 'prsft-mac-worker-2')

    @patch.dict(os.environ, MAVEN_ROLE='worker')
    def test_lost_response_recovers_without_replaying_launch_or_guessing_a_name(self):
        first = launch.spawn(self.args)
        self.assertEqual((first['status'], first['state'], first['terminal']), ('hold', 'launched', 't1'))
        second = launch.spawn(self.args)
        self.assertEqual((second['status'], second['state'], second['terminal'], second['observed_name']),
                         ('hold','launched','t1',None))
        self.assertEqual((self.launched,first['session_id']), (1,second['session_id']))
        self.row = None
        self.assertEqual(launch.spawn(self.args)['status'], 'hold')
        self.assertEqual(self.launched, 1)

    def test_lost_run_with_no_unique_receipt_does_not_retry_even_after_restart(self):
        def uncertain(op, **kw):
            if op == 'terminal.list':
                return {'terminals': []}
            return self.reply(op, **kw)
        self.calls.side_effect = uncertain
        first = launch.spawn(self.args)
        self.assertEqual((first['state'], first['terminal']), ('launching', None))
        again = launch.spawn(self.args)
        self.assertEqual((again['status'], again['terminal'], self.launched), ('hold', None, 1))
        self.calls.side_effect = self.reply
        recovered = launch.status(SimpleNamespace(directory=again['directory']))
        self.assertEqual((recovered['session_id'], recovered['terminal'], self.launched), (first['session_id'], 't1', 1))

    def test_cancel_after_hello_does_not_release_or_start(self):
        directory = Path(launch.spawn(self.args)['directory'])
        m = case.load_case(directory)
        proof = self.proof(m, self.native_session(m))
        with patch.object(launch, '_process_start', return_value='now'), \
                patch.object(fleet_identity, 'observe', return_value=proof):
            self.assertEqual(self.worker_hello(directory)['status'], 'hello')
            with LocalApplication().local(self.cwd, project_id=self.project) as store:
                token = store.orient()['token']
                data = store.lookup(self.task, token)['record']['data']
                local_write(store, token, 'task', dict(data, state='cancelled'), 'Stop assignment', record_id=self.task)
            result = launch.status(SimpleNamespace(directory=directory))
            self.assertEqual((result['status'], result['state'], result['start_acknowledged']), ('hold', 'launched', False))
            self.assertFalse(case.load_case(directory).get('ever_ready'))

    def test_missing_layout_blocks_spawn_and_uncertain_pane_commit_recovers_without_relaunch(self):
        self.lose_reply = False
        layout = self.layout
        self.layout = None
        held = launch.spawn(self.args)
        self.assertEqual((held['state'], self.launched), ('prepared', 0))
        self.assertIn('Open the project root', held['reason'])
        self.layout = layout
        def lost_commit(op, **params):
            result = self.reply(op, **params)
            if op == 'doc.set':
                raise OSError('lost pane acknowledgement')
            return result
        self.calls.side_effect = lost_commit
        held = launch.spawn(self.args)
        self.assertEqual((held['status'], held['terminal'], held['placement']), ('hold', 't1', None))
        self.assertIn('rerun maven-fleet status', held['next_action'])
        recovered = launch.status(SimpleNamespace(directory=held['directory']))
        self.assertEqual(recovered['placement']['tab'], self.layout['spaces'][0]['tabs'][1]['id'])
        self.assertEqual((self.launched, self.version), (1, 2))

    def test_visible_worker_accepts_location_metadata_but_requires_exact_maven_generation(self):
        self.lose_reply = False
        manifest = case.load_case(Path(launch.spawn(self.args)['directory']))
        metadata = {'herdr.seen':'3', 'herdr.space':'sp1', 'herdr.tab':'tb1', 'where':'project'}
        original = self.row['labels'] | metadata
        self.row['labels'] = original
        self.assertEqual(launch.observe_terminal(manifest), 'live')
        for key in ('maven_project', 'maven_session', 'maven_assignment'):
            for labels in ({k:v for k,v in original.items() if k != key}, original | {key:str(uuid4())}):
                with self.subTest(key=key), self.assertRaisesRegex(ValueError, 'identity changed'):
                    self.row['labels'] = labels
                    launch.observe_terminal(manifest)
        for extra in ('maven_launch', 'maven_other'):
            self.row['labels'] = original | {extra:str(uuid4())}
            with self.assertRaisesRegex(ValueError, 'identity changed'):
                launch.observe_terminal(manifest)
        generation = str(uuid4())
        self.row['labels'] = original | {'maven_launch': generation}
        self.assertEqual(launch.observe_terminal(manifest | {'launch_id': generation}), 'live')
        with self.assertRaisesRegex(ValueError, 'identity changed'):
            launch.observe_terminal(manifest | {'launch_id': str(uuid4())})

    def test_reused_terminal_must_not_be_observed_or_removed(self):
        self.lose_reply = False
        m = case.load_case(Path(launch.spawn(self.args)['directory']))
        self.row['state'] = 'finished'
        original = self.row.copy()
        for key, value in [('created_ms',101),('labels',{}),('argv',['other']),('cwd','/other'),('name','other')]:
            with self.subTest(key=key):
                self.row = original | {key:value}
                with self.assertRaisesRegex(ValueError, 'identity changed'):
                    launch.remove_terminal(m)
        self.assertNotIn('terminal.rm', [c.args[0] for c in self.calls.call_args_list])
        self.row = original
        launch.remove_terminal(m)
        self.assertEqual(launch.observe_terminal(m), 'absent')

    def test_expired_reservation_is_free_but_cross_profile_claims_hold_numbers(self):
        def claim(profile, n, age, pid, left):
            root = self.base / '.agent-collective' / profile / 'names'
            root.mkdir(parents=True, exist_ok=True)
            p = root / f'test-mac-worker-{n}'
            p.write_text(json.dumps({'pid':pid,'left':left,'start':'start','sessionId':str(uuid4())}))
            os.utime(p,(age,age))
        with patch.object(launch.time,'time',return_value=1000000), patch.object(launch,'_process_start',return_value='start'):
            claim('other',1,1000000,101,True)
            claim('sample',2,0,102,True)
            claim('sample',3,0,103,False)
            self.assertEqual(launch._occupied(self.base,'test','mac'), {1,3})

    def proof(self, m, path):
        return {'pid': 101, 'instance': str(uuid4()), 'role': 'worker', 'session_id': m['session_id'],
                'session_file': str(path), 'terminal': m['terminal'], 'profile': m['profile'], 'cwd': m['cwd']}

    def worker_hello(self, directory, wait=False):
        m = case.load_case(directory)
        args = SimpleNamespace(directory=str(directory), work_action='hello', wait_ready=wait)
        with patch.dict(os.environ, MAVEN_ROLE='worker', MAVEN_TEAM_DIRECTORY=str(directory),
                        HC_TERMINAL_ID=m['terminal'], PATH=launch.worker_path()), \
                patch('tools.team_revival._caller_pid', return_value=True):
            return team_work._run(args)

    def test_new_worker_needs_active_session_proof_not_a_header_or_stale_incarnation(self):
        self.lose_reply = False
        initial = launch.spawn(self.args)
        directory = Path(initial['directory'])
        m = case.load_case(directory)
        path = self.native_session(m)
        proof = self.proof(m, path)
        self.assertEqual(initial['waiting_for'], 'hello')
        with patch.object(launch, '_process_start', return_value='now'), \
                patch.object(fleet_identity, 'observe') as native:
            for other in (None, proof | {'pid': 102}, proof | {'role': 'leader'},
                          proof | {'session_id': str(uuid4())}, proof | {'profile': 'other'},
                          proof | {'terminal': 't2'}, proof | {'session_file': str(self.args.brief_file)}):
                with self.subTest(proof=other):
                    native.return_value = other
                    self.assertEqual(self.worker_hello(directory)['status'], 'blocked')
                    self.assertFalse((directory/'hello.json').exists())
            native.return_value = proof
            with patch('tools.team_revival._caller_pid', return_value=False), self.assertRaises(ValueError):
                launch.worker_observation(m)
            self.assertEqual(self.worker_hello(directory)['status'], 'hello')
            native.return_value = proof | {'instance': str(uuid4())}
            self.assertEqual(launch.status(SimpleNamespace(directory=directory))['status'], 'hold')
            self.assertEqual(case.load_case(directory)['state'], 'launched')
            native.return_value = proof
            with patch.dict(os.environ, MAVEN_ROLE='worker'):
                self.assertIn('leader', launch.status(SimpleNamespace(directory=directory))['reason'])
            self.assertEqual(launch.status(SimpleNamespace(directory=directory))['waiting_for'], 'start_acknowledgement')
            self.assertEqual(self.worker_hello(directory, wait=True)['status'], 'ready')
            final = launch.spawn(self.args)
            self.assertTrue(final['start_acknowledged'])
            self.assertFalse(final['collective_available'])
            self.assertEqual((final['status'], final['session_id'], self.launched), ('ready', initial['session_id'], 1))
            native.return_value = None
            self.assertEqual(launch.status(SimpleNamespace(directory=directory))['status'], 'hold')
            self.assertEqual(case.load_case(directory)['state'], 'ready')

    def test_delayed_hello_lost_run_reply_and_leader_restart_recover_one_accepted_launch(self):
        self.args.wait_seconds = 5
        observed = []
        def transit(_delay):
            directory = next((self.cwd/'.maven/team'/self.task).iterdir())
            with case.case_lock(directory, timeout=0):
                m = case.load_case(directory)
            if m['state'] == 'launched':
                native.return_value = self.proof(m, self.native_session(m))
                observed.append(self.worker_hello(directory)['status'])
            elif m['state'] == 'ready':
                observed.append(self.worker_hello(directory, wait=True)['status'])
            else:
                self.fail('Unexpected generation before worker startup')
        with patch.object(launch, '_process_start', return_value='start'), \
                patch.object(fleet_identity, 'observe') as native, patch.object(launch.time, 'sleep', side_effect=transit):
            ready = launch.spawn(self.args)
            again = launch.spawn(self.args)
        self.assertEqual(observed, ['hello', 'ready'])
        self.assertEqual((ready['status'], again, self.launched), ('ready', ready, 1))
        self.assertEqual((ready['placement']['mode'], len(self.layout['spaces'][0]['tabs'])), ('tab', 2))
        self.assertTrue(ready['start_acknowledged'])
        self.assertFalse(any(c.args[0] == 'terminal.keys' for c in self.calls.call_args_list))

    def test_concurrent_dispatchers_reserve_once_and_never_hold_a_case_lock_over_launch(self):
        self.lose_reply = False
        rendezvous = Barrier(2)
        original = launch.team_placement.plan
        def simultaneous(*args):
            plan = original(*args)
            rendezvous.wait(timeout=5)
            return plan
        def reply(op, **kw):
            if op == 'terminal.run':
                d = Path(kw['env']['MAVEN_TEAM_DIRECTORY'])
                with case.case_lock(d):
                    self.assertEqual(case.load_case(d)['state'], 'launching')
            return self.reply(op, **kw)
        self.calls.side_effect = reply
        with patch.object(launch.team_placement, 'plan', side_effect=simultaneous), ThreadPoolExecutor(2) as pool:
            results = list(pool.map(launch.spawn, (self.args, self.args)))
        self.assertEqual(self.launched, 1)
        self.assertEqual(results[0]['session_id'], results[1]['session_id'])
        receipt = launch.spawn(self.args)
        self.assertEqual((receipt['terminal'], len(self.layout['spaces'][0]['tabs'])), ('t1', 2))

    def test_missing_collective_is_distinct_from_a_conflicting_identity(self):
        self.lose_reply = False
        directory = Path(launch.spawn(self.args)['directory'])
        m = case.load_case(directory)
        proof = self.proof(m, self.native_session(m))
        scope = self.base / '.agent-collective' / 'sample'
        names = scope / 'names'
        names.mkdir(parents=True)
        claim = {'pid':101,'via':'omp','sessionId':m['session_id'],'start':'now','cwd':str(self.cwd)}
        row = claim | {'v':2, 'where':{'herdr':{'terminal':m['terminal']}}}
        def presence(name, **changes):
            (scope/'101.json').write_text(json.dumps(row | {'callsign':name} | changes))
        with patch.object(launch, '_process_start', return_value='now'), \
                patch.object(fleet_identity, 'observe', return_value=proof):
            other = 'abcdefghijklmnopqrstuvwx-002'
            presence(other)
            (names/other).write_text(json.dumps(claim))
            self.assertEqual(self.worker_hello(directory)['error'], 'collective_grant_mismatch')
            presence(m['name'], sessionId=str(uuid4()))
            self.assertEqual(self.worker_hello(directory)['error'], 'collective_identity_conflict')
            presence(m['name'])
            (names/m['name']).write_text(json.dumps(claim))
            self.assertEqual(self.worker_hello(directory)['status'], 'hello')
            (scope/'101.json').unlink()
            args = SimpleNamespace(directory=directory)
            self.assertEqual(launch.status(args)['waiting_for'], 'start_acknowledgement')
            self.assertEqual(self.worker_hello(directory, wait=True)['status'], 'ready')
            ready = launch.status(args)
            self.assertEqual((ready['status'], ready['observed_name'], ready['collective_available']),
                             ('ready', m['name'], False))
            self.assertEqual(case.load_case(directory)['observed_name'], m['name'])

    def test_transcript_must_bind_header_not_filename_or_user_text(self):
        self.lose_reply = False
        m = case.load_case(Path(launch.spawn(self.args)['directory']))
        path = Path(m['session_dir']) / ('fixture_' + m['session_id'] + '.jsonl')
        path.write_text(json.dumps({'type':'message','role':'user','id':m['session_id'],'cwd':m['cwd']}) + '\n')
        path.chmod(0o600)
        with self.assertRaisesRegex(ValueError,'header'):
            launch._session_file(m)

    def test_canonical_live_worker_and_plausible_hello_still_need_actual_mcp_receipt(self):
        self.lose_reply = False
        directory = Path(launch.spawn(self.args)['directory'])
        m = case.load_case(directory)
        path = Path(m['session_dir']) / ('fixture_' + m['session_id'] + '.jsonl')
        payload = {'status':'consulted','active':{'project_id':m['project_id'],'root':m['cwd']},'team_role':'worker'}
        header = {'type':'session','id':m['session_id'],'cwd':m['cwd']}
        pasted = {'type':'message','message':{'role':'user','content':json.dumps(payload)}}
        path.write_text(json.dumps(header) + '\n' + json.dumps(pasted) + '\n')
        path.chmod(0o600)
        hello = {key:m[key] for key in ('project_id','assignment_id','session_id','machine','profile','cwd',
                                        'brief_sha256','terminal')}
        case.private_create(directory,'hello.json',hello | {'schema':1,'role':'worker','observed_name':m['name'],
                                                            'session_file':str(path),'context_call_id':'from-chat',
                                                            'resolved_clis':{n:'/fixture/'+n for n in m['required_clis']}})
        proof = self.proof(m, path)
        m['native_identity'] = {'pid': 101, 'start': 'now', 'instance': proof['instance']}
        case.save_case(directory, m)
        with patch.object(launch,'_peer',return_value=m['name']), patch.object(launch, '_process_start', return_value='now'), \
                patch.object(fleet_identity, 'observe', return_value=proof):
            result = launch.status(SimpleNamespace(directory=directory))
        self.assertEqual(result['status'],'hold')
        self.assertIn('maven_context',result['reason'])

    def native_session(self, m):
        path = Path(m['session_dir']) / ('fixture_' + m['session_id'] + '.jsonl')
        rows = [
            {'type':'session','version':3,'id':m['session_id'],'cwd':m['cwd']},
            {'type':'message','id':'call','message':{'role':'assistant','content':[{'type':'toolCall','id':'old-context',
                'name':'maven_context','arguments':{'cwd':m['cwd']}}]}},
            {'type':'message','id':'response','message':{'role':'toolResult','toolName':'maven_context',
                'toolCallId':'old-context','isError':False,'content':[{'type':'text','text':json.dumps(
                    {'status':'consulted','team_role':'worker','active':{'root':m['cwd'],'project_id':m['project_id']}})}]}}]
        path.write_text(''.join(json.dumps(row)+'\n' for row in rows))
        path.chmod(0o600)
        return path

    def resumable_case(self, *, legacy=False):
        self.lose_reply = False
        directory = Path(launch.spawn(self.args)['directory'])
        m = case.load_case(directory)
        path = self.native_session(m)
        m.update(state='resumable',reason='Paused',next_step='Review results',observed_name=m['name'],session_file=str(path))
        if legacy:
            del m['fleet_launch'], m['start_acknowledged']
            m['launch_argv'][-1] = m['launch_argv'][-1].replace('maven-fleet', 'maven-team')
            self.row['argv'] = list(m['launch_argv'])
        else:
            m['native_identity'] = {'pid': 101, 'start': 'then', 'instance': str(uuid4())}
            m['start_acknowledged'] = True
        case.save_case(directory,m)
        hello = {key:m[key] for key in ('schema','project_id','assignment_id','session_id','machine','profile','cwd',
                                        'brief_sha256','terminal','observed_name','session_file')}
        if 'required_clis' in m:
            hello['resolved_clis'] = {n:'/fixture/'+n for n in m['required_clis']}
        case.private_create(directory,'hello.json',hello | {'role':'worker','context_call_id':'old-context'})
        case.private_write_bytes(directory,'journal.jsonl',b'')
        self.row['state'] = 'finished'
        return directory,m

    def test_resumed_uncertain_launch_recovers_only_new_generation_and_preserves_old_evidence(self):
        directory, old = self.resumable_case()
        hello = (directory/'hello.json').read_bytes()
        self.lose_reply = True
        args = SimpleNamespace(directory=directory, wait_seconds=0)
        with patch('tools.team_close._lease') as lease, patch.object(launch,'_peer',return_value=old['name']):
            first = launch.resume(args)
            second = launch.resume(args)
        self.assertTrue(lease.called)
        self.assertEqual((first['status'],first['terminal'],second['status'],second['terminal']),('hold','t2','hold','t2'))
        self.assertEqual(self.launched,2)
        new = case.load_case(directory)
        self.assertEqual((old['session_id'],old['assignment_id'],old['number']),
                         (new['session_id'],new['assignment_id'],new['number']))
        self.assertEqual(new['placement_receipt'], old['placement_receipt'])
        self.assertEqual(self.layout['spaces'][0]['tabs'][1]['root']['children'][0]['content']['terminal'], 't2')
        index = new['launch_argv'].index('--resume')
        self.assertEqual(new['launch_argv'][index + 1],old['session_file'])
        self.assertNotIn('--session-id',new['launch_argv'])
        self.assertEqual((directory/'hello.json').read_bytes(),hello)
        self.assertEqual(launch.observe_terminal(launch._predecessor(new)), 'finished')
        self.row = None
        self.assertFalse(launch.all_terminals_absent(new))
        self.prior_rows['t1']['created_ms'] += 1
        with self.assertRaisesRegex(ValueError,'identity changed'):
            launch.remove_terminal(new)
        self.assertIn('t1',self.prior_rows)

    def test_resume_does_not_hold_case_locks_across_native_probes_or_adopt_changed_evidence(self):
        directory, m = self.resumable_case()
        def inspect(*_):
            with case.case_lock(directory.parent, timeout=0), case.case_lock(directory, timeout=0):
                case.save_case(directory, m | {'state': 'incomplete'})
        with patch('tools.team_close.verify_stopped_session', side_effect=inspect):
            outcome = launch.resume(SimpleNamespace(directory=directory, wait_seconds=0))
        self.assertEqual(outcome['status'], 'hold')
        self.assertIn('changed', outcome['reason'])
        self.assertEqual((self.launched, case.load_case(directory)['state']), (1, 'incomplete'))

    def test_never_resume_frozen_report_active_lease_or_unverified_previous_terminal(self):
        directory,m = self.resumable_case()
        args = SimpleNamespace(directory=directory, wait_seconds=0)
        case.private_create(directory,'report.json',{'frozen':True})
        self.assertIn('final report',launch.resume(args)['reason'])
        self.assertTrue((directory/'report.json').is_file())
        (directory/'report.json').unlink()  # separate synthetic precondition
        with patch('tools.team_close._lease',side_effect=ValueError('active lease')):
            self.assertEqual(launch.resume(args)['status'],'hold')
        self.row['state'] = 'live'
        self.assertIn('previous finished',launch.resume(args)['reason'])
        self.assertEqual(self.launched,1)
        self.assertEqual(case.load_case(directory),m)
