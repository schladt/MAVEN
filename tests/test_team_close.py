"""Close releases only the exact finished worker number; all local evidence is retained."""
import argparse
from contextlib import nullcontext
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from tools import address_local, fleet_dispatch, fleet_presence, team_case as case, team_close as close
from tools import team_launch as launch
from tools.memory.boundary import save_private
from tools.reconcile import local_write
from tools.reconcile_records import digest
from tools.turn_memory import LocalApplication


def uid():
    return str(uuid4())


class CaseFixture(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        scratch = Path(tmp).resolve()
        self.home, self.root = scratch / 'maven', scratch / 'project'
        self.home.mkdir(mode=0o700)
        self.root.mkdir(mode=0o700)
        self.enterContext(patch.dict(os.environ, MAVEN_HOME=str(self.home), MAVEN_ROLE='leader', HC_TERMINAL_ID='t1',
                                     MAVEN_TEAM_DIRECTORY='', MAVEN_MCP_TEAM_DIRECTORY=''))
        os.environ.pop('MAVEN_FLEET_INSTANCE', None)
        self.p, self.a, self.s = uid(), uid(), uid()
        binding = {'instance_id': uid(), 'recovery_epoch': uid()}
        save_private(self.root, '.maven/project.json', {'schema': 2, 'project_id': self.p, 'root': str(self.root), **binding})
        self.app = LocalApplication(home=self.home)
        self.addCleanup(self.app.close)
        self.d = case.assignment_path(self.root, self.a, self.s)
        for path in (self.d.parents[1], self.d.parent, self.d, self.d / 'sessions'):
            path.mkdir(mode=0o700)
        self.keys = ('machine', self.p, self.a, self.s)
        self.number = address_local.worker_number(self.home, *self.keys[:3], session=self.s, occupied=[])
        self.session = self.d / 'sessions' / ('time_' + self.s + '.jsonl')
        self.m = dict(schema=1, cwd=str(self.root), project_id=self.p, assignment_id=self.a, session_id=self.s,
                      home=str(self.home), binding=binding, machine='machine', nickname='mac', slug='demo',
                      number=self.number, name='demo-mac-worker-1', profile='default', state='ready',
                      fleet_launch=True, start_acknowledged=True, terminal='t123', terminal_created_at=7,
                      launch_argv=['synthetic-worker'], session_file=str(self.session), session_dir=str(self.session.parent),
                      native_identity=dict(pid=12345, start='worker process start', instance=uid()))
        case.save_case(self.d, self.m)
        case.private_write_bytes(self.session.parent, self.session.name, b'Native transcript retained\n')
        self.set_task(dict(title='Synthetic assignment', state='completed', added_on='2026-12-01',
                           results=['Deliverable verified.'], team_assignment=case._task_identity(self.d, self.m)))
        self.source = 'demo-mac-leader'
        self.seat = (self.m['machine'], self.p, uid())
        address_local.register_leader(self.home, *self.seat)
        self.caller = dict(session_id=self.seat[2], terminal='t1', cwd=self.m['cwd'], role='leader',
                           machine_id=self.seat[0], project_id=self.p, profile=self.m['profile'], can_exit=True)
        self.endpoint = self.enterContext(patch.object(fleet_presence, 'endpoint', side_effect=self.leader_endpoint))
        self.enterContext(patch.object(fleet_dispatch, 'assignment_leader', return_value=(self.seat[2], 0)))
        self.expected = {k: self.m[k] for k in ('assignment_id', 'session_id', 'terminal', 'terminal_created_at', 'binding')}
        self.expected.update(launch_id=None, native_identity={'instance': self.m['native_identity']['instance']})
        self.receipt_name = self.s + '.close.json'
        self.row = dict(address=self.m['terminal'], created_ms=self.m['terminal_created_at'], cwd=self.m['cwd'],
                        argv=self.m['launch_argv'], name=self.m['name'], labels=launch._labels(self.m), state='finished')
        self.core_call = Mock(wraps=self.rpc, methods={'terminal.get', 'terminal.keys'})
        self.enterContext(patch.object(launch, '_core', return_value=nullcontext(self.core_call)))
        self.on_get = None
        self.sent = []

    def leader_endpoint(self, *args, **kwargs):
        return {**self.caller, 'generation': address_local.leader_generation(self.home, *self.seat)}

    def rpc(self, method, **params):
        self.assertEqual(params['terminal'], self.m['terminal'])
        self.assertEqual(method, 'terminal.get')  # No delete, interrupt, purge or delivery on close.
        if self.on_get is not None:
            self.on_get()
        return self.row.copy()

    def held(self):
        return address_local.worker_hold(self.home, *self.keys, self.number)

    def mark_plain(self, *, pinned=True, harness='omp'):
        executable = '/synthetic/' + harness
        launch_id = uid()
        self.m.update(plain_worker=True, worker_permissions='safe', launch_id=launch_id,
                      brief_sha256='c' * 64, launch_argv=[executable],
                      route={'harness': harness, 'id': 'test', 'model': 'synthetic/model', 'effort': 'medium',
                             'profile': 'default', 'executable': executable})
        self.m['worker_' + harness] = executable
        self.m.pop('start_acknowledged')
        self.m.pop('session_file')
        if pinned:
            self.m['native_identity']['instance'] = launch_id
            self.expected['native_identity'] = {'instance': launch_id}
        else:
            self.m.pop('native_identity')
            self.expected.pop('native_identity')
        self.expected['launch_id'] = launch_id
        self.row.update(labels=launch._labels(self.m), argv=self.m['launch_argv'])
        case.save_case(self.d, self.m)
        self.edit_task(team_assignment=case._task_identity(self.d, self.m))

    def add_stale_exit_hold(self):
        case.private_create(self.d.parent, self.s + '.exit-holds.json',
                            dict(assignment_id=self.a, session_id=self.s, revision=1, sources=[self.source]))

    def set_task(self, data):
        with self.app.local(self.root, project_id=self.p) as store:
            local_write(store, store.orient()['token'], 'task', data, 'Synthetic fixture', record_id=self.a)

    def get_task(self):
        with self.app.local(self.root, project_id=self.p) as store:
            return store.lookup(self.a, store.orient()['token'])['record']

    def edit_task(self, **fields):
        self.set_task(self.get_task()['data'] | fields)

    def task_pin(self):
        return digest(self.get_task())

    def command(self, register, verb, *flags):
        parser = argparse.ArgumentParser()
        register(parser.add_subparsers())
        args = parser.parse_args([verb, '--directory', str(self.d), *flags])
        return args.run(args)


class CloseTests(CaseFixture):
    def invoke(self, *flags):
        return self.command(close.register, 'close', *flags)

    def snapshot(self):
        return {p: p.read_bytes() for p in self.d.parent.rglob('*') if p.is_file()}

    def test_legacy_review_pending_close_preserves_case_and_task_and_reuses_number(self):
        address_local.worker_state(self.home, *self.keys, 'incomplete')
        case.save_case(self.d, self.m | {'state': 'incomplete'})
        case.private_create(self.d.parent, self.receipt_name, {'phase': 'purging', 'manifest': self.m, 'review_pending': True})
        for name in ('report.json', 'journal.jsonl', 'close-evidence.json'):
            case.private_write_bytes(self.d, name, b'Legacy contents are retained, not parsed\n')
        self.edit_task(state='blocked')
        original, task = self.snapshot(), self.get_task()
        result = self.invoke()
        self.assertEqual((result['status'], result['task_state']), ('closed', 'blocked'))
        self.assertEqual(self.held(), 'closed')
        self.assertEqual(address_local.worker_number(self.home, *self.keys[:2], uid(), session=uid(), occupied=[]), self.number)
        self.assertEqual(self.invoke()['status'], 'closed')
        self.assertEqual(self.snapshot(), original)
        self.assertEqual(self.get_task(), task)

    def test_unclaimed_legacy_manual_worker_can_close_without_registering_a_leader(self):
        m = self.m | {'fleet_launch': False, 'state': 'incomplete'}
        case.save_case(self.d, m)
        with address_local._transaction(self.home) as db:
            db.execute('DELETE FROM leaders WHERE machine=? AND project=?', self.seat[:2])
        self.assertEqual(self.invoke()['status'], 'closed')
        self.endpoint.assert_not_called()
        self.assertEqual(self.held(), 'closed')

    def test_automatic_close_requires_original_finished_terminal_and_launch(self):
        for changed in ({'created_ms': 99}, {'labels': {}}, {'state': 'live'}):
            with self.subTest(changed=changed), patch.dict(self.row, changed):
                self.assertEqual(close.close_finished(self.d, self.expected)['status'], 'incomplete')
        with patch.object(launch, '_observed', return_value=None):
            self.assertEqual(close.close_finished(self.d, self.expected)['status'], 'incomplete')
        self.assertEqual(close.close_finished(self.d, self.expected | {'launch_id': uid()})['status'], 'incomplete')
        self.assertEqual(self.held(), 'active')
        before = self.snapshot()
        self.assertEqual(close.close_finished(self.d, self.expected)['status'], 'closed')
        self.assertEqual(self.snapshot(), before)

    def test_plain_exact_finished_outcome_closes_over_hold_and_survives_terminal_removal(self):
        self.mark_plain(pinned=False)
        self.add_stale_exit_hold()
        self.row.update(finished_ms=1234567, signal=15)
        before, task = self.snapshot(), self.get_task()
        with patch.object(close.time, 'time_ns', return_value=9823456000000):
            result = close.close_finished(self.d, self.expected)
        self.assertEqual(self.held(), 'closed')
        receipt = {'status': 'closed', 'finished_ms': 1234567, 'exit_code': None, 'signal': 15, 'closed_ms': 9823456}
        self.assertEqual({key: result[key] for key in receipt}, receipt)
        # A closed receipt outlives an unavailable, changed or removed Herdr row.
        with patch.object(launch, '_core', side_effect=OSError('old core unavailable')):
            self.assertEqual(close.read_disposition(self.m), receipt)
            self.assertEqual(self.invoke(), result)
        self.assertIsNone(close.read_disposition(self.m | {'terminal_created_at': 99}))
        self.assertIsNone(close.read_disposition(self.m | {'launch_id': uid()}))
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.get_task(), task)

    def test_plain_requires_herdr_finish_timestamp_and_exact_row(self):
        self.mark_plain()
        self.add_stale_exit_hold()
        for changes in ({}, {'finished_ms': None}, {'finished_ms': False},
                        {'finished_ms': 23, 'exit_code': '0'}, {'finished_ms': 23, 'state': 'live'},
                        {'finished_ms': 23, 'labels': {}}, {'finished_ms': 23, 'created_ms': 99}):
            with self.subTest(changes=changes), patch.dict(self.row, changes):
                self.assertEqual(self.invoke()['status'], 'incomplete')
        self.assertEqual(self.held(), 'active')
        self.assertIsNone(close.read_disposition(self.m))

    def test_probe_holds_no_case_or_task_reservation_and_a_task_race_stops_close(self):
        def change():
            with case.case_lock(self.d.parent, timeout=0), case.case_lock(self.d, timeout=0):
                self.edit_task(results=['A newly reviewed deliverable.'])
        self.on_get = change
        self.assertEqual(self.invoke()['status'], 'incomplete')
        self.assertEqual(self.held(), 'active')
        self.assertEqual(self.get_task()['data']['results'], ['A newly reviewed deliverable.'])

    def test_hold_during_observation_stops_close(self):
        def hold():
            with case.case_lock(self.d.parent, timeout=0):
                case.private_create(self.d.parent, self.s + '.exit-holds.json',
                                    dict(assignment_id=self.a, session_id=self.s, revision=1, sources=[self.source]))
        self.on_get = hold
        self.assertEqual(self.invoke()['status'], 'hold')
        self.assertEqual(self.held(), 'active')

    def test_seat_change_after_automatic_leader_challenge_stops_close(self):
        def transfer(*args, **kwargs):
            result = self.leader_endpoint(*args, **kwargs)
            address_local.handover(self.home, *self.seat, uid())
            return result
        self.endpoint.side_effect = transfer
        self.assertEqual(close.close_finished(self.d, self.expected)['status'], 'incomplete')
        self.assertEqual(self.held(), 'active')

    def test_unbound_manifest_and_nonleader_caller_cannot_close(self):
        with patch.dict(os.environ, HC_TERMINAL_ID=self.m['terminal']):
            self.assertEqual(self.invoke()['status'], 'incomplete')
        with patch.dict(self.caller, project_id=uid()):
            self.assertEqual(self.invoke()['status'], 'incomplete')
        case.save_case(self.d, self.m | {'profile': 'different-profile'})
        self.assertEqual(self.invoke()['status'], 'incomplete')
        self.assertEqual(self.held(), 'active')

    def test_explicit_resume_retains_number_and_does_not_change_task_or_native_files(self):
        def stopped(directory, m):
            with case.case_lock(directory.parent, timeout=0), case.case_lock(directory, timeout=0):
                self.assertEqual(m['session_file'], str(self.session))
        case.private_create(self.d, 'report.json', {'legacy': True})
        with patch.object(launch, 'verify_stopped_session', side_effect=stopped):
            self.assertEqual(self.invoke('--resumable', '--reason', 'Awaiting review')['status'], 'incomplete')
            flags = '--resumable', '--reason', 'Awaiting review', '--next-step', 'Check deliverable'
            self.assertEqual(self.invoke(*flags)['status'], 'incomplete')
            self.edit_task(state='in_progress')
            before = self.get_task(), self.session.read_bytes(), (self.d / 'report.json').read_bytes()
            result = self.invoke(*flags)
            self.assertEqual(result['status'], 'resumable')
            self.assertIn('maven-fleet resume --directory', result['next_action'])
            self.assertEqual(self.held(), 'resumable')
            self.assertEqual(self.invoke()['status'], 'incomplete')
            self.assertEqual((self.get_task(), self.session.read_bytes(), (self.d / 'report.json').read_bytes()), before)
