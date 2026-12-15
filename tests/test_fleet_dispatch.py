"""Real local task/queue/allocator; synthetic live leader and launch boundary, no external sessions."""
import argparse
from contextlib import closing, redirect_stdout
import io
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

from team_home_fixture import configure_addresses
from tools import address_local, fleet_dispatch as fleet, team_case, team_cli, team_launch
from tools.memory.boundary import save_private
from tools.reconcile import local_write
from tools.reconcile_records import digest
from tools.turn_memory import LocalApplication


def uid():
    return str(uuid4())


class FleetDispatchTests(TestCase):
    def setUp(self):
        base = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.home, self.root = base / 'install', base / 'project'
        self.home.mkdir(mode=0o700)
        self.root.mkdir(mode=0o700)
        self.enterContext(patch.dict(os.environ, HOME=str(base), MAVEN_HOME=str(self.home), MAVEN_ROLE='leader'))
        for key in ('MAVEN_TEAM_DIRECTORY', 'MAVEN_MCP_TEAM_DIRECTORY', 'MAVEN_SYNC_ROOTS'):
            os.environ.pop(key, None)
        self.project, self.leader, self.machine = uid(), uid(), 'local-core'
        binding = dict(schema=2, root=str(self.root), project_id=self.project, instance_id=uid(), recovery_epoch=uid())
        save_private(self.root, '.maven/project.json', binding)
        configure_addresses(self.home, self.root, 'test')
        address_local.register_leader(self.home, self.machine, self.project, self.leader)
        self.seat = dict(role='leader', machine_id=self.machine, project_id=self.project, session_id=self.leader, instance=uid(),
                         profile='example', nickname='mac', cwd=str(self.root), generation=0, requests=[],
                         binding=digest([str(self.root), binding['instance_id'], binding['recovery_epoch']]))
        self.enterContext(patch.object(fleet.fleet_routes, 'current_leader', return_value=self.seat))
        self.spawn = self.enterContext(patch.object(team_launch, 'spawn', side_effect=self.launch))
        self.status = self.enterContext(patch.object(team_launch, 'status', side_effect=self.observe))
        self.parser = argparse.ArgumentParser()
        fleet.register(self.parser.add_subparsers(dest='command', required=True))
        self.starts = []
        self.waiting = None
        self.mode = 'auto'
        self.route = dict(id='code', harness='omp', provider='openai-codex', account='test', pool='weekly',
                          model='openai-codex/fixture', effort='high', profile='example', version='1',
                          proof='a'*64, executable='/fixture/omp')
        self.policy = 'b'*64
        self.enterContext(patch.object(fleet.fleet_catalog, 'choices', side_effect=self.offer))
        self.validator = self.enterContext(patch.object(fleet.fleet_catalog, 'validate'))
        self.enterContext(patch.object(fleet.fleet_catalog, 'auto_policy', side_effect=lambda home, seat:
                                       dict(pin=self.policy, options=self.offer(home, seat, '', '')['options'])))

    def offer(self, home, seat, title, brief, *, allow_auto=None):
        auto = self.mode == 'auto' or self.mode == 'opt-in' and allow_auto == self.policy
        return dict(mode='auto' if auto else 'manual', suggest='code', auto='code' if auto else None, options=[
            dict(id='code', label='Test route', eligible=True, reason='Available', route=self.route),
            dict(id='held', label='Other profile', eligible=False, reason='Unqualified', route={})])

    def pick(self, offer, preset='code'):
        request, revision = offer['request_id'], offer['revision']
        self.seat['choices'] = [dict(request=request, revision=revision, preset=preset)]
        args = ['--request', request, '--revision', str(revision)]
        return self.call('cancel', *args) if preset is None else self.call('select', *args, '--preset', preset)

    def call(self, command, *options, data=None):
        args = self.parser.parse_args([command, '--cwd', str(self.root), '--session', self.leader, *options])
        with patch.object(sys, 'stdin', io.TextIOWrapper(io.BytesIO(json.dumps(data).encode()))):
            return args.run(args)

    def dispatch(self, request=None, *, title='Inspect local data', brief='Review the sanitized synthetic fixture',
                 origin='explicit', **options):
        return self.call('dispatch', '--request', request or uid(), '--origin', origin,
                         data=dict(title=title, brief=brief, **options))

    def launch(self, args):
        directory, m = team_case.init_case(args.cwd, args.project, args.assignment, args.machine, args.nickname,
                                           args.profile, brief=Path(args.brief_file).read_text(), occupied=(), route=args.route)
        self.starts.append(args.assignment)
        m.update(terminal=f't{len(self.starts)}', terminal_created_at=100 + len(self.starts),
                 state='launched', fleet_launch=True, start_acknowledged=False)
        team_case.save_case(directory, m)
        return self.observe(argparse.Namespace(directory=directory))

    def observe(self, args):
        directory = Path(args.directory)
        m = team_case.load_case(directory)
        if self.waiting:
            return dict(status='hold', waiting_for=self.waiting, terminal=m['terminal'], session_id=m['session_id'])
        m.update(state='ready', start_acknowledged=True)
        m.setdefault('native_identity', {'instance': uid()})
        team_case.save_case(directory, m)
        return dict(status='ready', start_acknowledged=True, terminal=m['terminal'], session_id=m['session_id'])

    def close_worker(self, item, *, corrupt=False):
        directory = Path(item['directory'])
        m = team_case.load_case(directory)
        receipt = dict(phase='closed', manifest=m | ({'terminal': 'twrong'} if corrupt else {}))
        team_case.private_write(directory.parent, m['session_id'] + '.close.json', receipt)
        address_local.worker_state(self.home, self.machine, self.project, m['assignment_id'], m['session_id'], 'closed')

    def test_deferred_request_can_pick_new_native_preset_once(self):
        self.mode = 'manual'
        request = uid()
        with patch.object(fleet.fleet_catalog, 'choices', return_value=dict(
                mode='manual', suggest=None, auto=None, options=[])):
            empty = self.dispatch(request)
        self.assertEqual(empty['state'], 'awaiting_selection')
        self.route.update(harness='agy', provider='google', pool='ultra-gemini', model='neon',
                          version='1.5.31', executable='/fixture/agy')
        self.assertTrue(self.pick(empty)['stale'])
        offer = self.call('queue', '--request', request)
        self.assertEqual(offer['assignment_id'], empty['assignment_id'])
        self.assertEqual(self.starts, [])
        chosen = self.pick(offer)
        self.assertEqual(chosen['harness'], 'agy')
        self.assertEqual(self.pick(offer)['session_id'], chosen['session_id'])
        self.assertEqual(self.starts, [empty['assignment_id']])

    def test_manual_defer_clarify_restart_and_immutable_selection(self):
        self.mode = 'manual'
        request, clarification = uid(), uid()
        self.seat['requests'] = [request, clarification]
        item = self.dispatch(request, origin='owner')
        self.assertEqual(item['state'], 'awaiting_selection')
        self.assertIsNone(item['directory'])
        self.assertNotIn('proof', json.dumps(item))
        with LocalApplication().local(self.root) as store:
            self.assertFalse(store.lookup(item['assignment_id'], store.orient()['token']))
        self.seat['instance'] = uid()
        self.assertEqual(self.call('recover')['items'][0]['revision'], item['revision'])
        self.assertTrue(self.dispatch(request, origin='owner')['duplicate_request'])
        with self.assertRaises(team_case.TeamInputError):
            self.call('select', '--request', request, '--revision', str(item['revision']), '--preset', 'code')
        with self.assertRaises(team_case.TeamInputError):
            self.pick(item, 'held')
        args = ['revise', '--request', clarification, '--assignment', item['assignment_id']]
        revised = self.call(*args, data={'brief': 'Check both cases.'})
        self.assertEqual(self.call(*args, data={'brief': 'Check both cases.'}), revised)
        self.assertNotEqual(revised['revision'], item['revision'])
        self.assertTrue(self.pick(item)['stale'])
        with self.assertRaises(team_case.TeamInputError):
            self.call(*args, data={'brief': 'Changed'})
        self.route['pool'] = 'different'
        self.assertTrue(self.pick(revised)['stale'])
        self.spawn.assert_not_called()
        fresh = self.call('queue', '--request', request)
        result = self.pick(fresh)
        self.assertEqual(result['status'], 'ready')
        self.assertEqual(self.pick(fresh)['session_id'], result['session_id'])
        self.assertTrue(self.pick(fresh)['duplicate_request'])
        with self.assertRaises(team_case.TeamInputError):
            self.pick(fresh, None)
        self.assertEqual(self.starts, [item['assignment_id']])
        directory = Path(result['directory'])
        self.assertEqual((directory/'brief.md').read_text().count('Check both cases.'), 1)
        m = team_case.load_case(directory)
        self.assertEqual(m['route'], self.route)
        m['route']['model'] = 'unapproved'
        team_case.save_case(directory, m)
        with self.assertRaises(team_case.TeamInputError):
            team_case.load_case(directory)

    def test_manual_no_slot_cancel_and_fifo_by_admission_not_dialog_time(self):
        self.mode = 'manual'
        self.call('configure', '--limit', '1')
        first, second, third, cancelled = [self.dispatch(scope='shared') for _ in range(4)]
        self.assertEqual(self.pick(cancelled, None)['status'], 'cancelled')
        self.assertEqual(self.pick(cancelled, None)['status'], 'cancelled')
        self.assertEqual(self.dispatch(cancelled['request_id'], scope='shared')['state'], 'cancelled')
        with self.assertRaises(team_case.TeamInputError):
            self.pick(cancelled)
        active = self.pick(second)
        self.assertEqual(active['state'], 'ready')
        self.assertEqual(self.pick(third)['state'], 'queued')
        self.assertEqual(self.pick(first)['state'], 'queued')
        self.close_worker(active)
        self.call('recover')
        self.assertEqual(self.starts, [second['assignment_id'], third['assignment_id']])

    def test_cancel_releases_existing_task_without_redirecting_old_requests(self):
        self.mode = 'manual'
        task, clarification = uid(), uid()
        self.seat['requests'] = [clarification]
        with LocalApplication().local(self.root) as store:
            local_write(store, store.orient()['token'], 'task', dict(title='Existing', state='open', added_on='2026-12-12'),
                        'Scope', record_id=task)
        first = self.dispatch(assignment=task)
        alias = self.dispatch(assignment=task, brief='not delivered')
        self.assertTrue(alias['followup'])
        self.assertIn('No additional brief', alias['next_action'])
        args = ['revise', '--request', clarification, '--assignment', task]
        updated = self.call(*args, data={'brief':'old clarification'})
        self.pick(updated, None)
        fresh = self.dispatch(assignment=task, brief='different work')
        self.assertEqual(fresh['state'], 'awaiting_selection')
        self.assertEqual(self.call(*args, data={'brief':'old clarification'})['state'], 'cancelled')
        self.assertEqual(self.pick(updated, None)['state'], 'cancelled')
        with self.assertRaises(team_case.TeamInputError):
            self.pick(updated)
        result = self.pick(fresh)
        self.assertEqual((Path(result['directory'])/'brief.md').read_text(), 'different work')
        self.assertEqual(self.dispatch(first['request_id'], assignment=task)['state'], 'cancelled')
        old = self.dispatch(alias['request_id'], assignment=task, brief='not delivered')
        self.assertEqual(old['original_request_id'], first['request_id'])
        self.assertIsNone(old['session_id'])
        self.assertEqual(self.starts, [task])

    def test_stale_offer_reserves_scope_but_not_slot_and_repick_preserves_order(self):
        self.mode = 'manual'
        self.call('configure', '--limit', '1')
        running = self.pick(self.dispatch())
        first = self.dispatch(scope='work')
        self.assertEqual(first['last'], 'code')
        self.assertEqual(first['options'][0]['provider'], 'openai-codex')
        self.pick(first)
        self.route = dict(self.route, id='code', proof='d'*64)
        second = self.dispatch(scope='work')
        self.assertIsNone(second['last'])
        self.pick(second)
        other = self.pick(self.dispatch(scope='other'))
        self.close_worker(running)
        def validate(home, seat, route):
            if route != self.route:
                raise ValueError('expired')
        self.validator.side_effect = validate
        self.call('recover')
        held = self.call('queue', '--request', first['request_id'])
        self.assertTrue(held['stale'])
        self.assertEqual(self.starts, [running['assignment_id'],other['assignment_id']])
        self.pick(held)
        self.close_worker(self.call('queue', '--request', other['request_id']))
        self.call('recover')
        self.assertEqual(self.starts[-1], first['assignment_id'])
        self.assertEqual(self.call('queue', '--request', second['request_id'])['state'], 'queued')

    def test_delegation_follows_project_and_machine_not_worker_preset_policy(self):
        def saved():
            return fleet.delegation(self.home, self.machine, self.project)
        # A pre-upgrade queue keeps its selected worker after changing the default.
        job = self.dispatch()
        with self.assertRaises(team_case.TeamInputError):
            self.call('mode', '--set', 'off', '--revision', '1')
        for mode in ('off', 'ask', 'always', 'auto'):
            revision = saved()['revision']
            args = ('mode', '--set', mode, '--revision', str(revision))
            self.seat['choices'] = [dict(request=fleet._MODE_REQUEST, revision=revision, preset=mode)]
            self.call(*args)
            self.seat['instance'] = uid()
            self.assertEqual(saved(), {'mode': mode, 'revision': revision + 1})
            self.assertEqual(fleet.delegation(self.home, 'other', self.project)['mode'], 'auto')
            self.assertEqual(fleet.delegation(self.home, self.machine, uid())['mode'], 'auto')
            with self.assertRaises(team_case.TeamInputError):
                self.call(*args)
            self.assertFalse(self.call('auto')['enabled'])
            self.assertEqual(self.call('queue', '--request', job['request_id'])['session_id'], job['session_id'])
        self.spawn.assert_called_once()

    def test_auto_requires_live_owner_gesture_and_pinned_unchanged_policy(self):
        self.mode = 'opt-in'
        deferred = self.dispatch()
        self.assertEqual(deferred['state'], 'awaiting_selection')
        policy = self.call('auto')
        self.assertFalse(policy['enabled'])
        args = ['auto', '--set', 'enable', '--revision', str(policy['revision'])]
        with self.assertRaises(team_case.TeamInputError):
            self.call(*args)
        self.seat['choices'] = [dict(request=fleet._AUTO_REQUEST, revision=policy['revision'], preset='enable')]
        self.assertTrue(self.call(*args)['enabled'])
        with self.assertRaises(team_case.TeamInputError):
            self.call(*args)
        self.assertEqual(self.dispatch(deferred['request_id'])['state'], 'awaiting_selection')
        self.assertEqual(self.dispatch()['state'], 'ready')
        self.policy = 'c'*64
        self.assertFalse(self.call('auto')['enabled'])
        self.assertEqual(self.dispatch()['state'], 'awaiting_selection')
        self.spawn.assert_called_once()

    def test_stale_quota_while_queued_does_not_launch_or_substitute(self):
        self.call('configure', '--limit', '1')
        first, second = self.dispatch(), self.dispatch()
        self.close_worker(first)
        self.validator.side_effect = ValueError('Unavailable')
        self.assertTrue(self.call('recover')['items'][0]['stale'])
        self.call('recover')
        self.spawn.assert_called_once()
        self.validator.side_effect = None
        self.call('recover')
        self.assertEqual(self.starts, [first['assignment_id'], second['assignment_id']])
        self.assertEqual(self.spawn.call_args.args[0].route, self.route)

    def test_abandoned_job_releases_capacity_without_replaying_or_claiming_closure(self):
        self.call('configure', '--limit', '1')
        request = uid()
        first = self.dispatch(request)
        next_job = self.dispatch()
        self.assertEqual(next_job['status'], 'queued')
        directory = Path(first['directory'])
        m = team_case.load_case(directory)
        address_local.worker_state(self.home, self.machine, self.project, m['assignment_id'], m['session_id'], 'incomplete')
        team_case.private_create(directory.parent, m['session_id']+'.close.json', dict(phase='abandoned', manifest=m))
        address_local._abandon_worker(m)
        self.call('recover')
        self.assertEqual(self.dispatch(request)['status'], 'abandoned')
        self.assertEqual(self.starts, [first['assignment_id'], next_job['assignment_id']])
        self.assertEqual([item['assignment_id'] for item in self.call('queue')['items']], [next_job['assignment_id']])

    def test_owner_challenge_and_real_seat_required_before_any_admission(self):
        request = uid()
        with self.assertRaises(team_case.TeamInputError):
            self.dispatch(request, origin='owner')
        self.seat['requests'].append(request)
        with patch.dict(os.environ, MAVEN_ROLE='worker'), self.assertRaises(team_case.TeamInputError):
            self.dispatch(request, origin='owner')
        with self.assertRaises(team_case.TeamInputError):
            self.call('configure', '--limit', '1', '--cwd', str(self.home))
        with self.assertRaises(team_case.TeamInputError):
            self.call('configure', '--limit', '1', '--session', uid())
        with self.assertRaises(team_case.TeamInputError):
            self.dispatch(request, origin='owner', brief='Bearer ' + 'x' * 20)
        self.assertFalse(self.call('queue')['pending'])
        successor = uid()
        address_local.handover(self.home, self.machine, self.project, self.leader, successor)
        address_local.handover(self.home, self.machine, self.project, successor, self.leader)
        with self.assertRaises(team_case.TeamInputError):
            self.dispatch(request, origin='owner')
        self.spawn.assert_not_called()

    def test_durable_request_conflict_and_followup_preserve_one_assignment(self):
        request, followup = uid(), uid()
        self.seat['requests'].append(request)
        first = self.dispatch(request, origin='owner')
        self.assertTrue(first['pending'])
        self.assertEqual(first['status'], 'ready')
        self.assertEqual(fleet.assignment_leader(self.machine, self.project, first['assignment_id']), (self.leader, 0))
        self.assertIsNone(fleet.assignment_leader(self.machine, self.project, uid()))
        self.seat['instance'] = uid()  # New extension process, same native session and seat.
        again = self.dispatch(request, origin='owner')
        self.assertTrue(again['duplicate_request'])
        self.assertEqual(again['session_id'], first['session_id'])
        with self.assertRaises(team_case.TeamInputError):
            self.dispatch(request, origin='owner', brief='Changed scope')
        linked = self.dispatch(followup, assignment=first['assignment_id'], brief='A distinct follow-up')
        self.assertTrue(linked['followup'])
        self.assertEqual(linked['original_request_id'], request)
        self.assertNotIn('A distinct follow-up', Path(first['directory'], 'brief.md').read_text())
        for selector, value in (('--request', followup), ('--assignment', first['assignment_id'])):
            found = self.call('queue', selector, value)
            for field in ('session_id', 'assignment_id', 'machine', 'directory', 'terminal', 'terminal_created_at', 'instance'):
                self.assertEqual(found[field], first[field])
        self.close_worker(first)
        self.assertFalse(self.call('recover')['pending'])
        self.assertEqual(self.dispatch(request, origin='owner')['status'], 'closed')
        self.assertEqual(self.starts, [first['assignment_id']])

    def test_fifo_receipted_release_and_no_queue_lock_during_launch(self):
        self.call('configure', '--limit', '1')
        nested = []

        def concurrent(args):
            nested.append(self.dispatch())  # Another process sees the durable pre-launch claim.
            return self.launch(args)

        self.spawn.side_effect = concurrent
        first = self.dispatch()
        self.spawn.side_effect = self.launch
        third = self.dispatch()
        self.assertEqual([nested[0]['status'], third['status']], ['queued', 'queued'])
        self.close_worker(first, corrupt=True)
        self.call('recover')
        self.assertEqual(self.starts, [first['assignment_id']])
        self.close_worker(first)
        self.call('recover')
        self.assertEqual(self.starts, [first['assignment_id'], nested[0]['assignment_id']])
        self.call('configure', '--limit', '2')
        self.call('recover')
        self.assertEqual(self.starts[-1], third['assignment_id'])

    def test_default_capacity_is_shared_by_profiles_but_not_another_machine(self):
        jobs = [self.dispatch() for _ in range(6)]
        self.assertEqual([job['status'] for job in jobs], ['ready'] * 5 + ['queued'])
        self.seat['profile'] = 'alternate'
        self.assertEqual(self.dispatch()['status'], 'queued')
        self.assertEqual(self.call('queue', '--request', jobs[0]['request_id'])['state'], 'handover_hold')
        self.seat['machine_id'] = 'alternate-core'
        address_local.register_leader(self.home, self.seat['machine_id'], self.project, self.leader)
        self.assertEqual(self.dispatch()['status'], 'ready')

    def test_generation_change_holds_queued_work_and_never_releases_old_workers(self):
        self.call('configure', '--limit', '1')
        self.waiting = 'hello'
        first = self.dispatch()
        queued = self.dispatch()
        self.assertEqual(queued['status'], 'queued')
        successor = uid()
        address_local.handover(self.home, self.machine, self.project, self.leader, successor)
        self.leader = successor
        self.seat.update(session_id=successor, generation=1)
        team_case.private_create(Path(first['directory']), 'hello.json', {'schema': 1})
        self.call('configure', '--limit', '2')
        retained = self.call('recover')['items']
        self.assertEqual([i['state'] for i in retained], ['handover_hold', 'handover_hold'])
        self.assertIn('next_action', retained[1])
        self.status.assert_not_called()
        self.assertEqual(self.starts, [first['assignment_id']])

    def test_scope_blocks_only_overlapping_tasks_and_preserves_existing_assignment(self):
        task = uid()
        with LocalApplication().local(self.root, project_id=self.project) as store:
            local_write(store, store.orient()['token'], 'task',
                        dict(title='Existing task', state='open', added_on='2026-12-01'), 'Test task', record_id=task)
        first = self.dispatch(assignment=task, scope='Release')
        second = self.dispatch(scope=' release ')
        other = self.dispatch(scope='Unrelated')
        self.assertEqual((first['assignment_id'], second['status'], other['status']), (task, 'queued', 'ready'))
        with LocalApplication().local(self.root, project_id=self.project) as store:
            token = store.orient()['token']
            self.assertEqual(store.lookup(task, token)['record']['data']['title'], 'Existing task')
            self.assertEqual(store.lookup(second['assignment_id'], token)['record']['data']['state'], 'open')
        self.close_worker(first)
        self.call('recover')
        self.assertEqual(self.starts, [task, other['assignment_id'], second['assignment_id']])

    def test_lost_reply_recovers_original_and_waits_for_worker_ack_without_churn(self):
        self.waiting = 'hello'

        def lost(args):
            self.launch(args)
            raise OSError('terminal.run response lost')

        self.spawn.side_effect = lost
        first = self.dispatch()
        self.assertEqual(first['status'], 'unknown')
        pending = self.call('recover')['items'][0]
        self.assertEqual((pending['status'], pending['state']), ('hold', 'awaiting_start'))
        self.call('recover')
        self.status.assert_called_once()
        team_case.private_create(Path(pending['directory']), 'hello.json', {'schema': 1})
        self.waiting = 'start_acknowledgement'
        self.assertFalse(self.call('recover')['items'][0]['start_acknowledged'])
        self.waiting = None
        directory = Path(pending['directory'])
        team_case.save_case(directory, team_case.load_case(directory) | {'state': 'ready', 'start_acknowledged': True})
        recovered = self.call('recover')['items'][0]
        self.assertEqual((recovered['status'], recovered['session_id']), ('ready', pending['session_id']))
        self.assertEqual(self.starts, [first['assignment_id']])

    def test_unobserved_launch_never_replayed_and_manual_workers_take_capacity(self):
        self.call('configure', '--limit', '2')
        external, session = uid(), uid()
        address_local.worker_number(self.home, self.machine, self.project, external, session=session, occupied=())
        self.spawn.side_effect = OSError('No confirmed result')
        request = uid()
        self.assertEqual(self.dispatch(request)['status'], 'unknown')
        self.assertEqual(self.dispatch(request)['status'], 'unknown')
        self.assertEqual(self.dispatch()['status'], 'queued')
        self.call('recover')
        self.spawn.assert_called_once()
        address_local.worker_state(self.home, self.machine, self.project, external, session, 'closed')
        self.spawn.side_effect = self.launch
        items = self.call('recover')['items']
        self.assertEqual([item['status'] for item in items], ['unknown', 'ready'])
        self.assertEqual(self.starts, [items[1]['assignment_id']])


class CompletedDispatchTests(TestCase):
    """Exercise the CLI against an existing queue, real publication and a disposable worker."""

    def setUp(self):
        import test_team_exit
        self.worker = test_team_exit.ExitTests()
        self.addCleanup(self.worker.doCleanups)
        self.worker.setUp()
        w = self.worker.w
        m = w.m
        self.leader = uid()
        self.seat = dict(role='leader', machine_id=m['machine'], project_id=m['project_id'], session_id=self.leader,
                         instance=uid(), profile=m['profile'], nickname=m['nickname'], cwd=m['cwd'], generation=0,
                         terminal='t1', requests=[], binding=digest([m['cwd'], m['binding']['instance_id'], m['binding']['recovery_epoch']]))
        address_local.register_leader(w.home, m['machine'], m['project_id'], self.leader)
        self.enterContext(patch.object(fleet.fleet_routes, 'current_leader', return_value=self.seat))
        self.enterContext(patch('tools.fleet_presence.endpoint', return_value=self.seat))
        # Recreate the pre-upgrade queue checkpoint without re-launching an
        # already running fixture worker. No approval or new event touches it.
        with closing(LocalApplication()) as app, closing(fleet._open(w.home)) as db:
            q = fleet._Fleet(db, app, self.seat)
            with patch.object(fleet, 'uuid5', return_value=m['assignment_id']):
                q.submit(argparse.Namespace(request=uid(), origin='owner'),
                         dict(title='Practice', brief=(w.directory / 'brief.md').read_text()))
            q._record(db.execute('SELECT * FROM fleet_jobs').fetchone(), 'ready', m, fleet._stamp(w.directory))
        self.worker.core.row['status']['state'] = 'done'
        self.assertEqual(w.cmd('report', w.report(open_questions=['Which options should be retained?']))['status'], 'reported')

    def run_cli(self, *words):
        out = io.StringIO()
        with patch.dict(os.environ, MAVEN_ROLE='leader', HC_TERMINAL_ID='t1'), redirect_stdout(out):
            os.environ.pop('MAVEN_TEAM_DIRECTORY', None)
            os.environ.pop('MAVEN_MCP_TEAM_DIRECTORY', None)
            code = team_cli.main([*words, '--cwd', self.seat['cwd'], '--session', self.leader])
        self.assertEqual(code, 0, out.getvalue())
        return json.loads(out.getvalue())

    def test_completion_after_approvals_recovers_exact_request_through_review(self):
        w = self.worker
        for state in ('in_progress', 'blocked', 'in_progress'):
            w.edit_task(state=state)
            self.assertEqual(self.run_cli('recover')['closeouts'], [])
            self.assertNotIn('exit_request', team_case.load_case(w.d))
        w.edit_task(state='completed', results=['Approved selections recorded; no execution.'])
        self.run_cli('recover', '--launch-only')
        self.assertNotIn('exit_request', team_case.load_case(w.d))
        notice, = self.run_cli('supervise')['closeouts']
        self.assertEqual(notice['status'], 'exit_requested', notice)
        self.assertEqual((notice['session_id'], notice['directory'], notice['terminal']),
                         (w.d.name, str(w.d), 't4'))
        request = notice['request_id']
        self.seat['instance'] = uid()
        self.assertEqual(self.run_cli('recover')['closeouts'][0]['request_id'], request)
        self.assertEqual(self.run_cli('supervise')['closeouts'][0]['request_id'], request)
        self.assertEqual(w.attest(request)['status'], 'ready_to_exit')
        ready, = self.run_cli('recover')['closeouts']
        self.assertEqual((ready['status'], ready['request_id']), ('ready_to_exit', request))
        self.assertFalse(w.core.keys)
        self.assertEqual(w.execute(request)['status'], 'incomplete')
        self.assertEqual(self.run_cli('recover')['closeouts'][0]['status'], 'verify_required')
        w.core.row['state'] = 'finished'
        self.assertEqual(self.run_cli('supervise')['closeouts'][0]['status'], 'finished')
        self.assertEqual(len(w.core.keys), 1)
        self.assertTrue((w.d / 'report.json').is_file())
        self.assertFalse((w.d.parent / (w.d.name + '.close.json')).exists())

    def test_recovery_distinguishes_reviewed_receipt_from_live_completion(self):
        w = self.worker
        w.edit_task(state='in_progress')
        team_case.private_create(w.d.parent, w.d.name + '.close.json', {'phase': 'cleanup_pending'})
        with patch.object(fleet.team_close, 'cleanup_reviewed', return_value={'status': 'cleanup_pending',
                          'next_action': 'Verify the exact native deletion.'}) as cleanup:
            self.run_cli('recover', '--launch-only')
            cleanup.assert_not_called()
            item, = self.run_cli('supervise')['closeouts']
            self.assertEqual(item['status'], 'cleanup_pending')
            self.assertEqual(cleanup.call_args.args[1]['session_id'], w.d.name)
            self.assertNotIn('exit_request', team_case.load_case(w.d))
            self.assertFalse(w.core.keys)

    def test_pending_work_retention_and_handover_do_not_initiate(self):
        w = self.worker
        for fields in (dict(pending_approvals=['review']), dict(pending_approvals=[], pending_work=True)):
            w.edit_task(state='completed', **fields)
            self.assertEqual(self.run_cli('supervise')['closeouts'][0]['status'], 'hold')
        w.edit_task(pending_work=False)
        m = w.w.m
        address_local.worker_state(w.w.home, m['machine'], m['project_id'], m['assignment_id'], m['session_id'], 'resumable')
        self.assertEqual(self.run_cli('supervise')['closeouts'], [])
        address_local.worker_state(w.w.home, m['machine'], m['project_id'], m['assignment_id'], m['session_id'], 'active')
        successor = uid()
        address_local.handover(w.w.home, m['machine'], m['project_id'], self.leader, successor)
        self.leader = successor
        self.seat.update(session_id=successor, generation=1)
        self.assertEqual(self.run_cli('recover')['closeouts'], [])
        self.assertNotIn('exit_request', team_case.load_case(w.d))
        self.assertFalse(w.core.keys)
