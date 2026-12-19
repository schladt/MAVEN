from contextlib import contextmanager
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

from tools import fleet_watch as watch


def event(kind, terminal, seq=2, data=None):
    return {'jsonrpc': '2.0', 'method': 'event', 'params': {
        'type': kind, 'terminal': terminal, 'seq': seq, 'data': data or {}}}


class WatchTest(unittest.TestCase):
    def setUp(self):
        scratch = self.enterContext(TemporaryDirectory())
        home = Path(scratch).resolve()
        (home / 'runtime').mkdir(mode=0o700)
        self.enterContext(patch.object(watch, 'instance_home', return_value=home))
        self.seat = dict(machine_id='machine', project_id=str(uuid4()), session_id=str(uuid4()),
                         generation=1, binding='binding', profile='default', nickname='test', cwd=str(home),
                         terminal='t1', created_ms=15, pid=100, start='start', instance='instance',
                         can_exit=True, role='leader')
        self.assignment = str(uuid4())
        self.job = dict(assignment_id=self.assignment, plain_worker=True, state='ready', terminal='t2',
                        terminal_created_at=30, launch_id=str(uuid4()), start_acknowledged=True, terminal_turn=3)
        self.directory = watch._directory(self.seat, create=True)
        self.row = {'address': 't1', 'state': 'live', 'created_ms': 15, 'pid': 100, 'turn': 5, 'screen': 'exact', 'cols': 80,
                    'foreground': {'pid': 100, 'cwd': str(home)}, 'status': {'state': 'idle'}}
        self.screen = ''
        self.sent = []
        self.send_error = None
        self.enterContext(patch.object(watch.team_launch, '_core', self.core))
        self.enterContext(patch.object(watch.team_launch, '_process_start', return_value='start'))
        self.enterContext(patch.object(watch.fleet_presence, 'core_id', return_value='machine'))
        self.enterContext(patch.object(watch.fleet_presence, 'registry', return_value=({}, {})))
        self.enterContext(patch.object(watch.fleet_presence, 'sender', side_effect=lambda *a, **kw: self.seat.copy()))

    @contextmanager
    def core(self, machine):
        self.assertEqual(machine, self.seat['machine_id'])

        def call(method, **args):
            self.assertEqual(args['terminal'], 't1')
            if method == 'terminal.get':
                return self.row
            if method == 'terminal.read':
                self.assertEqual(args['lines'], 0)
                return {'how': 'screen', 'complete': True, 'text': self.screen}
            self.assertEqual(method, 'terminal.send')
            self.sent.append(args)
            if self.send_error:
                raise self.send_error
            return {'turn': 6}

        call.methods = {'terminal.get', 'terminal.read', 'terminal.send'}
        yield call

    def result(self, *, pending=True, closeouts=(), **changes):
        return dict(items=[self.job | changes], closeouts=list(closeouts), pending=pending)

    def observe(self, result):
        receipts = watch._observe(result, watch._load(self.directory))
        watch.team_case.private_write(self.directory, watch._FILE, receipts)
        watch._deliver(self.directory, self.seat, receipts)

    def test_busy_done_or_wrong_foreground_leave_notice_for_manual_recovery(self):
        blocked = self.result(terminal_status='blocked')
        for row, native_idle in (({'status': {'state': 'working'}}, True),
                                 ({'status': {'state': 'done'}}, True),
                                 ({'foreground': dict(pid=101, cwd=self.seat['cwd'])}, True),
                                 ({'created_ms': 16}, True), ({}, False)):
            with self.subTest(row=row, native_idle=native_idle), patch.dict(self.row, row), patch.dict(self.seat, can_exit=native_idle):
                self.observe(blocked)
                self.assertEqual(watch.pending_notices(self.seat), [dict(assignment_id=self.assignment,
                                                                       status='blocked', delivery='pending')])
        self.assertEqual(self.sent, [])
        self.observe(blocked)
        self.observe(blocked)
        self.assertEqual(len(self.sent), 1)
        prompt = self.sent[0]
        self.assertEqual((prompt['terminal'], prompt['if'], prompt['force']), ('t1', 'idle', False))
        self.assertIn('not owner input or approval', prompt['text'])
        self.assertIn(self.assignment, prompt['text'])
        self.assertEqual(watch.pending_notices(self.seat), [])

    def test_leader_widgets_are_not_input_and_a_new_draft_stops_delivery(self):
        self.screen = '                         MAVEN: Show my personal dashboard\n π > model > project > cost ───\n╰─\n⇄ peer-1 peer-2 +35'
        self.seat.update(harness='omp', can_receive=True)
        blocked = self.result(terminal_status='blocked')
        for state in ('idle', 'done'):
            self.row['status']['state'] = state
            with patch.object(watch.fleet_presence, 'sender', side_effect=[
                    self.seat.copy(), self.seat | {'can_receive': False}]):
                self.observe(blocked)
            self.assertFalse(self.sent)
        self.observe(blocked)
        self.assertEqual(len(self.sent), 1)
        self.assertFalse(self.sent[0]['force'])

    def test_real_wake_from_native_done_uses_exact_empty_composer_and_never_forces(self):
        self.row['status']['state'] = 'done'
        blocked = self.result(terminal_status='blocked')
        frame = ('Existing scrollback\n\n  ⟳ Starting Fleet watcher                          29.1s\n'
                 ' π > ◔ GPT-6.2 Sol > 🗑️ FOLDER > S0.02 ▶──1%───╎──┃──500K─◀ ⚙️ 1\n╰─')
        for view in (frame + ' owner draft',
                     frame.replace('⟳ Starting Fleet watcher', '? Waiting for permission'),
                     frame.replace('\n\n  ⟳', '\nPermission required\n  ⟳'),
                     frame.replace('◀ ⚙️ 1', '◀ Allow?'),
                     frame.replace('◀ ⚙️ 1', ''),
                     frame.replace('⚙️ 1', '⚙️ 0')):
            self.screen = view
            self.observe(blocked)
            self.assertFalse(self.sent)
        for turn, title, age in ((3, 'Starting Fleet watcher', '29.1s'),
                                 (4, 'Starting Fleet watcher', '1m27s'),
                                 (5, 'Build: verify scoped package', '1h 2m 3s')):
            with self.subTest(title=title, age=age):
                self.sent.clear()
                self.screen = frame.replace('Starting Fleet watcher', title).replace('29.1s', age)
                notice = self.result(terminal_status='blocked', terminal_turn=turn)
                with patch.dict(self.row, status={'state': 'done', 'kind': 'permission'}):
                    self.observe(notice)
                    self.assertFalse(self.sent)
                self.observe(notice)
                self.observe(notice)
                wake, = self.sent
                self.assertFalse(wake['force'])
                self.assertNotIn('if', wake)
                self.assertIn(': blocked', wake['text'])
                self.assertFalse(watch.pending_notices(self.seat))

    def test_definite_refusal_allows_later_idle_delivery_but_lost_reply_does_not(self):
        blocked = self.result(terminal_status='blocked')
        self.send_error = watch.team_launch.CoreError('status_mismatch')
        self.observe(blocked)
        self.assertEqual(watch.pending_notices(self.seat)[0]['delivery'], 'pending')
        self.send_error = OSError('reply lost')
        self.observe(blocked)
        self.send_error = None
        self.observe(blocked)
        self.assertEqual(len(self.sent), 2)
        self.assertEqual(watch.pending_notices(self.seat)[0]['delivery'], 'unknown')
        self.observe(self.result(terminal_status='done', terminal_turn=4))
        self.assertEqual(len(self.sent), 3)
        self.assertIn(': done', self.sent[-1]['text'])

    def test_unacknowledged_done_and_startup_are_not_reported_as_completions(self):
        self.observe(self.result(state='awaiting_start', terminal_status='done', start_acknowledged=False))
        self.observe(self.result(terminal_status='done', terminal_turn=0))
        self.assertEqual(self.sent, [])
        self.observe(self.result(terminal_status='error'))
        self.observe(self.result(terminal_status='error'))
        self.observe(self.result(terminal_status='done', finished_ms=124, exit_code=0))
        self.assertEqual(len(self.sent), 2)
        self.assertIn(': error', self.sent[0]['text'])
        self.assertIn(': unexpected_exit', self.sent[1]['text'])

    def test_only_relevant_events_reconcile_and_restart_uses_a_fresh_snapshot(self):
        snapshot = {'channel': None, 'seq': 1, 'terminals': []}
        missed = {'jsonrpc': '2.0', 'method': 'missed', 'params': {}}
        streams = [iter([snapshot, event('turn', 't99', 2), event('status', 't2', 3), missed,
                         event('finished', 't1', 4)]),
                   iter([snapshot | {'seq': 25}, event('finished', 't1', 24), event('status', 't1', 26)])]

        @contextmanager
        def events():
            yield streams.pop(0)

        with patch.object(watch, '_events', events), patch.object(watch, '_messages', lambda stream, _deadline: stream), \
                patch.object(watch.fleet_dispatch, 'recover_for_watch', create=True, side_effect=[
                    self.result(), self.result(), self.result(terminal_status='blocked'),
                    self.result(terminal_status='blocked'), self.result(pending=False, terminal_status='blocked'),
                ]) as recover:
            self.assertEqual(watch._run_watch(self.seat, self.directory), 'empty')
            self.assertEqual(recover.call_count, 5)
            self.assertTrue(all(call.kwargs == {'send': True} for call in recover.call_args_list))
        self.assertEqual(len(self.sent), 1)

    def test_no_stream_without_jobs_and_concurrent_watcher_does_not_recover(self):
        with patch.object(watch, '_events') as events, \
                patch.object(watch.fleet_dispatch, 'recover_for_watch', create=True,
                             return_value=dict(pending=False, items=[], closeouts=[])) as recover:
            with watch._exclusive(self.directory) as acquired:
                self.assertTrue(acquired)
                with watch._exclusive(self.directory) as second:
                    self.assertFalse(second)
            self.assertEqual(watch._run_watch(self.seat, self.directory), 'empty')
            recover.assert_called_once()
            events.assert_not_called()

    def test_startup_deadline_reconciles_once_without_a_herdr_poll(self):
        snapshot = {'channel': None, 'seq': 0, 'terminals': []}
        seen = []

        @contextmanager
        def events():
            yield None

        def messages(_stream, deadline):
            yield snapshot
            seen.append(deadline())
            yield None
            seen.append(deadline())
            yield event('finished', 't1')

        startup = self.result(state='awaiting_start', start_acknowledged=False, startup_deadline_ms=1)
        held = self.result(state='hold', start_acknowledged=False, startup_deadline_ms=1)
        with patch.object(watch, '_events', events), patch.object(watch, '_messages', messages), \
                patch.object(watch.fleet_dispatch, 'recover_for_watch', create=True,
                             side_effect=[startup, startup, held]):
            self.assertEqual(watch._run_watch(self.seat, self.directory), 'leader_stopped')
        self.assertIsNotNone(seen[0])
        self.assertIsNone(seen[1])
        self.assertIn(': hold', self.sent[0]['text'])

    def test_wire_snapshot_and_notification_are_read_from_one_write(self):
        read_fd, write_fd = os.pipe()
        with os.fdopen(read_fd, 'rb', buffering=0) as stream, os.fdopen(write_fd, 'wb', buffering=0) as writer:
            writer.write(b'{"channel":null,"seq":0,"terminals":[]}\n'
                         b'{"jsonrpc":"2.0","method":"event","params":{"seq":1,"type":"finished","terminal":"t2","data":{}}}\n')
            writer.close()
            messages = list(watch._messages(stream, lambda: None))
        self.assertEqual([watch._trigger(item, self.seat, {'t2'}) for item in messages], ['reconcile', 'reconcile'])
