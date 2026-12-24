"""Real local task/queue/allocator; synthetic live leader and launch boundary, no external sessions."""
import argparse
from contextlib import closing
import io
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

from tests.team_home_fixture import bind, task, register
from tools import address_local, fleet_dispatch as fleet, team_case, team_launch
from tools.maven.store import Store


def uid():
    return str(uuid4())


class FleetDispatchTests(TestCase):
    def setUp(self):
        base = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.home, self.root = base / 'install', base / 'project'
        self.home.mkdir(mode=0o700)
        self.root.mkdir(mode=0o700)
        self.enterContext(patch.dict(os.environ, HOME=str(base), MAVEN_ROOT=str(self.home), MAVEN_ROLE='leader'))
        self.project, self.leader, self.machine = uid(), uid(), 'local-core'
        binding = bind(self.home, self.root, self.project)
        register(self.home, self.machine, self.project, self.leader, self.root, binding)
        self.seat = dict(role='leader', machine_id=self.machine, project_id=self.project, session_id=self.leader, instance=uid(),
                         profile='example', nickname='mac', cwd=str(self.root), generation=0, requests=[],
                         binding=binding)
        self.enterContext(patch.object(fleet.fleet_routes, 'current_leader', return_value=self.seat))
        self.spawn = self.enterContext(patch.object(team_launch, 'spawn', side_effect=self.launch))
        self.status = self.enterContext(patch.object(team_launch, 'status', side_effect=self.observe))
        self.parser = argparse.ArgumentParser()
        fleet.register(self.parser.add_subparsers(dest='command', required=True))
        self.starts = []
        self.waiting = None
        self.route = dict(harness='omp', model='openai-codex/fixture', effort='high', executable='/fixture/omp')
        self.enterContext(patch.object(team_launch, '_core', side_effect=OSError))

    def call(self, command, *options, data=None):
        args = self.parser.parse_args([command, '--cwd', str(self.root), '--session', self.leader, *options])
        with (io.TextIOWrapper(io.BytesIO(json.dumps(data).encode())) as input,
              patch.object(sys, 'stdin', input)):
            return args.run(args)

    def launch(self, args):
        directory, m = team_case.init_case(args.cwd, args.project, args.assignment, args.machine, args.nickname,
                                           args.profile, brief=args.brief, route=args.route,
                                           worker_permissions=args.worker_permissions)
        self.starts.append(args.assignment)
        m.update(terminal=f't{len(self.starts)}', terminal_created_at=100 + len(self.starts), launch_id=uid(),
                 state='launched', fleet_launch=True, start_acknowledged=False)
        team_case.save_case(directory, m)
        return self.observe(argparse.Namespace(directory=directory))

    def observe(self, args):
        directory = Path(args.directory)
        m = team_case.load_case(directory)
        if self.waiting:
            if self.waiting == 'working':
                m['native_identity'] = dict(instance=m['launch_id'], pid=101, start='original')
                team_case.save_case(directory, m)
            return dict(status='hold', waiting_for='native_start', terminal=m['terminal'], session_id=m['session_id'],
                        terminal_state='live', terminal_status=self.waiting, terminal_turn=0)
        m.update(state='ready', start_acknowledged=True)
        m.update(state='ready', start_acknowledged=True)
        m.setdefault('native_identity', {'instance': uid()})
        team_case.save_case(directory, m)
        return dict(status='ready', start_acknowledged=True, terminal=m['terminal'], session_id=m['session_id'],
                    launch_id=m['launch_id'], terminal_state='live', terminal_status='working', terminal_turn=1)

    def mark(self, request):
        return self.call('intake','--request',request,'--configured',str(self.call('settings')['version']),
                         '--prompt-digest','b'*64)

    def plain_settings(self, *, permissions=None):
        harness = self.route['harness']
        plain = fleet.fleet_catalog.plain_route(harness, self.route['model'], self.route['effort'],
                                               self.route['executable'], self.seat['profile'])
        options = dict(options=[dict(**plain, route=plain, eligible=True)])
        self.enterContext(patch.object(fleet.fleet_catalog, 'plain_choices', return_value=options))
        self.enterContext(patch.object(fleet.fleet_catalog, '_cli', return_value={'executable': plain['executable']}))
        args = ('settings', '--harness', harness)
        revision = self.call(*args)['revision']
        self.seat['choices'] = [dict(request=fleet._SETTINGS_REQUEST, revision=revision,
                                     preset=plain['id'] + (':' + permissions if permissions else ''))]
        try:
            return self.call(*args, '--revision', str(revision), '--preset', plain['id'],
                             *(['--permissions', permissions] if permissions else []))
        finally:
            self.seat['choices'] = []

    def task_result(self, rid, *, pending=False):
        task(self.home, self.project, rid, state='completed', pending_work=pending)

    def test_plain_batch_runs_independent_workers_then_verified_dependencies_once(self):
        choice = self.plain_settings()
        self.call('configure', '--limit', '2')
        request = uid()
        self.seat['requests'] = [request]
        self.mark(request)
        workers = [
            dict(key='integrate', title='Integrate', brief='Combine the checked output', depends_on=['left', 'right']),
            dict(key='left', title='Left fixture', brief='Create left output', scope='shared'),
            dict(key='right', title='Right fixture', brief='Create right output'),
        ]
        flags = ('--origin', 'owner', '--request', request, '--configured', str(choice['version']))
        plan = self.call('dispatch', *flags, data={'workers': workers})
        left, right, after = plan['items']
        self.assertEqual([job['member'] for job in plan['items']], ['left', 'right', 'integrate'])
        self.assertEqual(self.starts, [left['assignment_id'], right['assignment_id']])
        self.assertEqual(after['depends_on'], self.starts)
        self.assertTrue(all(job['route'] == choice['current'] for job in plan['items']))
        self.assertTrue(all(c.args[0].worker_permissions == 'safe' for c in self.spawn.call_args_list))
        self.seat['instance'] = uid()
        self.assertTrue(self.call('dispatch', *flags, data={'workers': workers})['duplicate_request'])
        with self.assertRaisesRegex(team_case.TeamInputError, 'different inputs'):
            self.call('dispatch', *flags, data={'workers': workers[::-1]})
        self.task_result(left['assignment_id'])
        with patch.object(fleet.team_exit, 'supervise', return_value={'status': 'finished'}), \
                patch.object(team_launch, '_observed', return_value={'state': 'finished', 'finished_ms': 1000,
                                                                    'exit_code': 0, 'signal': None}), \
                patch.object(fleet.team_exit, '_leader', return_value=(self.leader, 0)), \
                patch.object(team_launch, '_core'):
            closed, = self.call('supervise')['closeouts']
            self.assertEqual((closed['status'], closed['finished_ms']), ('closed', 1000))
        self.task_result(right['assignment_id'], pending=True)
        self.call('recover')
        self.assertEqual(len(self.starts), 2)
        self.task_result(right['assignment_id'])
        self.call('recover')
        self.assertEqual(self.starts[-1], after['assignment_id'])
        self.assertEqual(self.call('queue', '--request', request)['items'][0]['state'], 'closed')
        self.call('recover')
        self.assertEqual(len(self.starts), 3)

    def test_plain_batch_rejects_missing_dependency_cycle_and_duplicate_without_consuming_ticket(self):
        choice = self.plain_settings()
        request = uid()
        self.seat['requests'] = [request]
        self.mark(request)
        flags = ('--origin', 'owner', '--request', request, '--configured', str(choice['version']))
        left = dict(key='left', title='Left', brief='Read left')
        right = dict(key='right', title='Right', brief='Read right')
        for workers in ([dict(left, depends_on=['right'])],
                        [dict(left, depends_on=['right']), dict(right, depends_on=['left'])],
                        [left, dict(right, key='left')]):
            with self.subTest(workers=workers), self.assertRaises(team_case.TeamInputError):
                self.call('dispatch', *flags, data={'workers': workers})
        self.assertEqual(self.call('queue', '--request', request)['status'], 'awaiting_brief')
        self.assertEqual(self.starts, [])
        self.assertEqual(self.call('dispatch', *flags, data={'workers': [left]})['items'][0]['member'], 'left')

    def test_plain_batch_pins_permission_for_waiting_workers_and_shares_next_choice_across_projects(self):
        self.route.update(harness='agy', model='native-test-high', executable='/fixture/agy')
        chosen = self.plain_settings(permissions='yolo')
        self.call('configure', '--limit', '1')
        plan = self.call('dispatch', '--request', uid(), data={'workers': [
            dict(key='a', title='First', brief='Read fixture A'),
            dict(key='b', title='Second', brief='Read fixture B'),
        ]})
        first, second = plan['items']
        self.assertEqual(self.spawn.call_args.args[0].worker_permissions, 'yolo')
        other, project = self.root.parent / 'other-workspace', uid()
        other.mkdir(mode=0o700)
        binding = bind(self.home, other, project)
        leader = uid()
        register(self.home, self.machine, project, leader, other, binding)
        with closing(Store(self.home)) as store, closing(address_local.connect(self.home)) as db:
            seat = self.seat | dict(cwd=str(other), project_id=project, session_id=leader, binding=binding)
            other_fleet = fleet._Fleet(db, store, seat)
            self.assertEqual(other_fleet._permission('agy'), 'yolo')
            self.assertEqual(self.call('permissions', '--set', 'safe')['current'], 'safe')
            self.assertEqual(other_fleet._permission('agy'), 'safe')
        self.assertNotEqual(self.call('settings')['version'], chosen['version'])
        self.task_result(first['assignment_id'])
        with patch.object(fleet.team_exit, 'supervise', return_value={'status': 'finished'}), \
                patch.object(team_launch, '_observed', return_value={'state': 'finished', 'finished_ms': 1500,
                                                                    'exit_code': 0, 'signal': None}), \
                patch.object(fleet.team_exit, '_leader', return_value=(self.leader, 0)), \
                patch.object(team_launch, '_core'):
            observed = self.call('recover')
        self.assertEqual(self.starts, [first['assignment_id'], second['assignment_id']])
        self.assertEqual(self.spawn.call_args.args[0].worker_permissions, 'yolo')
        self.assertEqual(observed['closeouts'][0]['finished_ms'], 1500)

    def test_plain_ordinary_start_is_not_reported_as_a_failed_dispatch(self):
        self.plain_settings()
        self.waiting = 'idle'
        request = uid()
        plan = self.call('dispatch', '--request', request,
                         data={'workers': [dict(key='one', title='Hydrating native UI', brief='Read input')]})
        item, = plan['items']
        self.assertEqual((plan['status'], item['status'], item['state'], item['terminal_status']),
                         ('starting', 'starting', 'awaiting_start', 'idle'))
        self.assertEqual(self.call('queue', '--request', request)['status'], 'starting')
        self.waiting = None
        recovered, = self.call('recover')['items']
        self.assertEqual((recovered['status'], recovered['terminal']), ('ready', item['terminal']))
        self.assertEqual(self.starts, [item['assignment_id']])

    def test_plain_first_working_turn_is_not_a_stale_start_or_a_completion(self):
        self.plain_settings()
        self.waiting = 'working'
        plan = self.call('dispatch', '--request', uid(),
                         data={'workers': [dict(key='one', title='One long turn', brief='Read input')]})
        item, = plan['items']
        self.assertEqual((item['state'], item['terminal_turn'], item['start_acknowledged']), ('running', 0, False))
        self.assertNotIn('startup_deadline_ms', item)
        self.waiting = None
        ended, = self.call('recover')['items']
        self.assertEqual((ended['state'], ended['terminal'], ended['start_acknowledged']), ('ready', item['terminal'], True))
        self.assertEqual(self.starts, [item['assignment_id']])
 
    def test_plain_blocked_start_recovers_the_original_terminal(self):
        self.plain_settings()
        self.waiting = 'blocked'
        plan = self.call('dispatch', '--request', uid(), data={'workers': [dict(key='one', title='One', brief='Read input')]})
        item, = plan['items']
        self.assertEqual((item['state'], item['terminal_status'], item['terminal_turn']), ('hold', 'blocked', 0))
        self.waiting = None
        recovered, = self.call('recover')['items']
        self.assertEqual((recovered['state'], recovered['terminal'], recovered['launch_id']),
                         ('ready', item['terminal'], item['launch_id']))
        self.assertEqual(self.starts, [item['assignment_id']])

    def test_interrupted_mark_durable_isolated_and_consumed_once(self):
        saved = self.plain_settings()
        request = uid()
        with self.assertRaises(team_case.TeamInputError):
            self.mark(request)
        self.seat['requests'] = [request]
        ticket = self.mark(request)
        self.assertEqual(self.mark(request), ticket)
        retry = uid()
        self.seat['requests'] = [retry]
        with self.assertRaisesRegex(team_case.TeamInputError, 'already pending'):
            self.mark(retry)
        self.seat['requests'] = [request]
        self.assertEqual(ticket['state'], 'awaiting_brief')
        self.assertEqual(self.call('recover')['items'], [])
        self.seat['instance'] = uid()
        self.assertEqual(self.call('queue')['items'], [ticket])
        with patch.dict(self.seat, profile='other'):
            self.assertEqual(self.call('queue')['items'], [])
            with self.assertRaises(team_case.TeamInputError):
                self.call('queue','--request',request)
        self.spawn.assert_not_called()
        def submit():
            return self.call('dispatch','--request',request,'--origin','owner','--configured',str(saved['version']),
                             data=dict(title='Explicit request',brief='Only the original scope.'))
        self.assertEqual(submit()['status'], 'ready')
        self.assertTrue(submit()['duplicate_request'])
        self.assertEqual([x['state'] for x in self.call('queue')['items']], ['ready'])
        with self.assertRaises(team_case.TeamInputError):
            self.mark(request)
        self.spawn.assert_called_once()

    def test_cancelled_ticket_and_followup_cannot_become_new_work(self):
        self.plain_settings()
        active, = self.call('dispatch', '--request', uid(), data=dict(title='Inspect', brief='Read fixture'))['items']
        version = str(self.call('settings')['version'])
        for action in ('cancel','followup'):
            request = uid()
            self.seat['requests'] = [request]
            ticket = self.mark(request)
            if action == 'cancel':
                revision = ticket['revision']
                self.seat['choices'] = [dict(request=request, preset=None, revision=revision)]
                self.assertEqual(self.call('cancel', '--request', request, '--revision', str(revision))['state'], 'cancelled')
            else:
                self.assertEqual(self.call('intake','--request',request,'--assignment',active['assignment_id'])['session_id'],
                                 active['session_id'])
            with self.assertRaises(team_case.TeamInputError):
                self.call('intake','--request',request,'--assignment',active['assignment_id'])
            with self.assertRaises(team_case.TeamInputError):
                self.call('dispatch','--request',request,'--origin','owner','--configured',version,
                          data=dict(title='Replay',brief='Do not dispatch'))
            with self.assertRaises(team_case.TeamInputError):
                self.call('dispatch', '--request', request, data=dict(title='Replay', brief='Do not dispatch'))
        self.spawn.assert_called_once()

