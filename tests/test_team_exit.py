"""Exercise the leader exit against a real bound task and a disposable Herdr endpoint."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, local
from unittest.mock import patch

import test_team_close as fixture
from tools import address_local, team_case as case, team_exit, team_launch as launch


class ExitTests(fixture.CaseFixture):
    def setUp(self):
        super().setUp()
        self.m['omp_environment'] = {'HOME': str(self.home)}
        case.save_case(self.d, self.m)
        native = self.m['native_identity']
        self.row.update(state='live', pid=native['pid'], foreground={'pid': native['pid']}, turn=7,
                        status={'state': 'idle'})
        self.native = {**native, 'terminal': self.m['terminal'], 'profile': self.m['profile'], 'session_id': self.s,
                       'session_file': str(self.session), 'cwd': self.m['cwd'], 'role': 'worker'}
        self.enterContext(patch('tools.fleet_identity.observe', return_value=self.native))
        self.enterContext(patch.object(launch, '_process_start', return_value=native['start']))
        self.enterContext(patch.object(launch, '_session_file', return_value=str(self.session)))
        self.enterContext(patch.object(launch, '_worker_grant', return_value=self.m['name']))
        self.on_keys = None
        self.receipt = {'turn': 7}
        self.finish_on_keys = False
        self.visible = ''
        self.on_read = None

    def rpc(self, method, **params):
        if method == 'terminal.read':
            self.assertEqual(params, {'terminal': self.m['terminal'], 'lines': 0})
            if self.on_read:
                self.on_read()
            return {'how': 'screen', 'complete': True, 'text': self.visible}
        if method != 'terminal.keys':
            return super().rpc(method, **params)
        self.assertEqual(params['terminal'], self.m['terminal'])
        # A remote call may re-enter the local state while the input is in flight.
        with case.case_lock(self.d.parent, timeout=0), case.case_lock(self.d, timeout=0):
            attempt = case.private_read(self.d, 'manifest.json')['exit_attempt']
            self.assertEqual((attempt['terminal'], attempt['native_identity']), (self.m['terminal'], self.m['native_identity']))
        self.sent.append(params['keys'])
        if self.on_keys:
            self.on_keys()
        if self.finish_on_keys:
            self.row.update(state='finished', finished_ms=123, exit_code=0)
        return self.receipt

    def invoke(self, *flags):
        return self.command(team_exit.register, 'exit', *flags)

    def supervise(self, *, send=False, pin=None, **changes):
        return team_exit.supervise(self.d, self.expected | changes, self.task_pin() if pin is None else pin, send=send)

    def test_automatic_omp_exit_requires_opted_in_idle_leader_and_verifies_finished(self):
        self.assertEqual(self.supervise()['status'], 'ready_to_exit')
        with patch.dict(self.caller, can_exit=False):
            self.assertEqual(self.supervise(send=True)['status'], 'blocked')
        self.assertFalse(self.sent)
        self.finish_on_keys = True
        self.assertEqual(self.supervise(send=True)['status'], 'finished')
        self.assertEqual(self.sent, [['super+a', 'backspace', '/', 'e', 'x', 'i', 't', 'enter']])
        self.assertTrue(self.session.is_file())
        self.assertEqual(self.invoke('--verify')['status'], 'finished')
        self.assertEqual(self.held(), 'active')  # Exit and allocator close are distinct.

    def test_automatic_agy_exit_types_only_literal_command_at_native_foreground(self):
        live = {**self.native, 'native_pid': 56789, 'foreground_pid': 56789, 'active_child': False,
                'status': 'idle', 'turn': 4}
        self.row['foreground']['pid'] = live['native_pid']
        with patch.object(launch, 'is_agy', return_value=True), patch.object(launch, '_live_identity', return_value=live):
            for changed in (dict(active_child=True), dict(status='permission'), dict(foreground_pid=self.row['pid'])):
                with self.subTest(changed=changed), patch.dict(live, changed):
                    self.assertEqual(self.supervise(send=True)['status'], 'blocked')
            self.assertFalse(self.sent)
            self.finish_on_keys = True
            self.assertEqual(self.supervise(send=True)['status'], 'finished')
        self.assertEqual(self.sent, [['/', 'e', 'x', 'i', 't', 'enter']])

    def test_automatic_agy_exit_accepts_verified_supervisor_in_foreground(self):
        self.row['status'] = {'app': 'antigravity', 'state': 'done'}
        live = {**self.native, 'native_pid': 56789, 'foreground_pid': self.row['pid'],
                'active_child': False, 'status': 'idle', 'turn': 4}
        self.finish_on_keys = True
        with patch.object(launch, 'is_agy', return_value=True), patch.object(launch, '_live_identity', return_value=live):
            self.assertEqual(self.supervise(send=True)['status'], 'finished')
        self.assertEqual(self.sent, [['/', 'e', 'x', 'i', 't', 'enter']])

    def test_verify_and_status_never_send_and_manual_leader_can_send(self):
        self.assertEqual(self.invoke('--verify')['status'], 'incomplete')
        self.assertEqual(self.invoke('--status')['status'], 'ready_to_exit')
        self.assertFalse(self.sent)
        with patch.dict(self.caller, can_exit=False):
            self.assertEqual(self.invoke('--confirm-no-dialog')['status'], 'verify_required')
        self.assertEqual(len(self.sent), 1)

    def test_busy_modal_wrong_foreground_and_missing_keys_do_not_reserve(self):
        for change in ({'status': {'state': 'working'}}, {'status': {'state': 'blocked'}},
                       {'status': {'state': 'idle', 'kind': 'question'}}, {'foreground': {'pid': 555}},
                       {'created_ms': 88}, {'labels': {}}):
            with self.subTest(change=change), patch.dict(self.row, change):
                self.assertEqual(self.supervise(send=True)['status'], 'blocked')
        with patch.object(self.core_call, 'methods', {'terminal.get'}):
            self.assertEqual(self.supervise(send=True)['status'], 'blocked')
        with patch.dict(self.native, instance=fixture.uid()):
            self.assertEqual(self.supervise(send=True)['status'], 'blocked')
        self.assertNotIn('exit_attempt', case.load_case(self.d))
        self.assertFalse(self.sent)

    def test_task_gates_reject_incomplete_pending_or_stale_task(self):
        original = self.task_pin()
        for data in (dict(state='in_progress'), dict(state='completed', pending_work=['Write output']),
                     dict(pending_work=[], pending_approvals=['Check permissions'])):
            self.edit_task(**data)
            self.assertEqual(self.supervise(send=True)['status'], 'blocked')
        self.edit_task(pending_approvals=[])
        self.assertEqual(self.supervise(send=True, pin=original)['status'], 'blocked')
        self.assertEqual(self.supervise(send=True, native_identity={'instance': fixture.uid()})['status'], 'blocked')
        self.assertFalse(self.sent)

    def at_second_get(self, fn):
        seen = 0
        def change():
            nonlocal seen
            seen += 1
            if seen == 2:
                fn()
        self.on_get = change

    def test_task_and_native_turn_cas_immediately_before_reservation(self):
        self.at_second_get(lambda: self.edit_task(results=['Revised result.']))
        self.assertEqual(self.supervise(send=True)['status'], 'blocked')
        self.at_second_get(lambda: self.row.update(turn=8))
        self.assertEqual(self.supervise(send=True)['status'], 'blocked')
        self.assertFalse(self.sent)

    def test_handover_back_after_challenge_cannot_reserve_keys(self):
        def after_challenge(*args, **kwargs):
            result = self.leader_endpoint(*args, **kwargs)
            successor = fixture.uid()
            address_local.handover(self.home, *self.seat, successor)
            address_local.handover(self.home, *self.seat[:2], successor, self.seat[2])
            return result
        self.endpoint.side_effect = after_challenge
        self.assertEqual(self.supervise(send=True)['status'], 'blocked')
        self.assertFalse(self.sent)

    def test_hold_issuer_must_explicitly_release_even_after_handover_back(self):
        hold = self.invoke('--hold')
        issuer = hold['issuers'][self.source]
        self.assertEqual(self.supervise(send=True)['status'], 'hold')
        self.assertEqual(self.invoke('--verify')['status'], 'hold')
        successor = fixture.uid()
        address_local.handover(self.home, *self.seat, successor)
        self.assertEqual(self.invoke('--release-hold', self.source)['status'], 'blocked')
        address_local.handover(self.home, *self.seat[:2], successor, self.seat[2])
        self.assertEqual(self.invoke('--release-hold', self.source)['status'], 'blocked')
        self.assertEqual(self.invoke('--release-hold', self.source, '--issued-generation', '0')['status'], 'released')
        doc = case.private_read(self.d.parent, self.s + '.exit-holds.json')
        self.assertEqual(doc['returned_releases'][0]['issued'], issuer)
        self.assertEqual(doc['returned_releases'][0]['released_by']['generation'], 2)
        self.assertEqual(self.supervise(send=True)['status'], 'blocked')  # Handover cannot adopt old dispatch.
        self.assertFalse(self.sent)

    def test_hold_then_release_during_probe_requires_new_observation(self):
        def roundtrip():
            with case.case_lock(self.d.parent, timeout=0):
                case.private_create(self.d.parent, self.s + '.exit-holds.json',
                                    dict(assignment_id=self.a, session_id=self.s, revision=2, sources=[], issuers={}))
        self.at_second_get(roundtrip)
        self.assertEqual(self.supervise(send=True)['status'], 'blocked')
        self.assertFalse(self.sent)

    def test_duplicate_race_and_lost_response_never_replay_keys(self):
        barrier = Barrier(2, timeout=3)
        thread = local()
        def rendezvous():
            if not getattr(thread, 'observed', False):
                thread.observed = True
                barrier.wait()
        def lost():
            raise OSError('The connection was lost after delivering keys')
        self.on_get, self.on_keys = rendezvous, lost
        pin = self.task_pin()
        with ThreadPoolExecutor(2) as pool:
            calls = [pool.submit(self.supervise, pin=pin, send=True) for _ in range(2)]
            results = [future.result(timeout=5)['status'] for future in calls]
        self.assertIn('verify_required', results)
        self.assertEqual(len(self.sent), 1)
        self.on_get = None
        self.assertEqual(self.supervise(send=True)['status'], 'verify_required')
        self.assertEqual(self.invoke('--confirm-no-dialog')['status'], 'verify_required')
        self.row['state'] = 'finished'
        self.assertEqual(self.invoke('--verify')['status'], 'finished')
        self.assertEqual(len(self.sent), 1)

    def test_only_exact_legacy_attempt_blocks_a_new_send(self):
        fields = ('assignment_id', 'session_id', 'project_id', 'machine', 'profile', 'name', 'terminal',
                  'terminal_created_at', 'session_file')
        target = {k: self.m[k] for k in fields} | {'launch_id': None, 'pid': self.row['pid'], 'start': self.native['start']}
        legacy = {'phase': 'attempted', 'target': target}
        case.save_case(self.d, self.m | {'exit_request': legacy})
        self.assertEqual(self.supervise(send=True)['status'], 'verify_required')
        self.assertFalse(self.sent)
        target['launch_id'] = fixture.uid()
        case.save_case(self.d, self.m | {'exit_request': legacy})
        self.finish_on_keys = True
        self.assertEqual(self.supervise(send=True)['status'], 'finished')
        self.assertEqual(len(self.sent), 1)

    def plain_worker(self, harness='omp'):
        self.mark_plain(harness=harness)
        self.enterContext(patch('tools.fleet_plain.process_executable', return_value=self.m['worker_' + harness]))
        self.row.update(screen='exact', cols=30)
        self.core_call.methods |= {'terminal.read'}

    def agy_editor(self, contents='>'):
        return 'A finished answer\n' + '\n'.join(('─' * 30, contents, '─' * 30,
                                                 '? for shortcuts         Gemini 4 Carbon · medium'))

    def test_plain_uncertain_screen_only_offers_manual_exit_without_sending(self):
        self.plain_worker()
        self.assertEqual(self.supervise(send=True)['status'], 'manual_exit_required')
        self.assertNotIn('exit_attempt', case.load_case(self.d))
        self.assertEqual(self.invoke('--confirm-no-dialog')['status'], 'manual_exit_reserved')
        self.assertEqual(self.invoke('--confirm-no-dialog')['status'], 'verify_required')
        self.assertEqual(self.supervise(send=True)['status'], 'verify_required')
        self.row.update(state='finished', finished_ms=555123, exit_code=0)
        result = self.invoke('--verify')
        self.assertEqual((result['status'], result['finished_ms'], result['exit_code']), ('finished', 555123, 0))
        self.assertFalse(self.sent)

    def test_plain_automatic_exit_types_only_literal_command_in_empty_editor(self):
        self.plain_worker('agy')
        self.row['status'] = {'app': 'antigravity', 'state': 'done'}
        self.visible = self.agy_editor()
        self.finish_on_keys = True
        result = self.supervise(send=True)
        self.assertEqual((result['status'], result['finished_ms'], result['exit_code']), ('finished', 123, 0))
        self.assertEqual(self.sent, [['/', 'e', 'x', 'i', 't', 'enter']])

    def test_plain_narrow_agy_auto_exit_requires_exact_mode_hint_and_live_terminal(self):
        self.plain_worker('agy')
        self.row.update(cols=58, status={'app': 'antigravity', 'state': 'done'})
        border = '─' * self.row['cols']
        hint = '> Auto mode: edits & safe commands auto-approved (shi...'
        footer = '? for shortcuts                 auto · Gemini Neon · high'
        empty = '\n'.join((border, hint, border, footer))
        for screen in (empty.replace(' (shi...', ' (sh...'), empty.replace(' (shi...', ' draft...'),
                       empty.replace('auto · ', ''), empty + '\nApprove this action?'):
            with self.subTest(screen=screen):
                self.visible = screen
                self.assertEqual(self.supervise(send=True)['status'], 'manual_exit_required')
        self.visible = empty
        for change in ({'status': {'state': 'done', 'kind': 'permission'}}, {'created_ms': 999}, {'cols': 57}):
            with self.subTest(change=change), patch.dict(self.row, change):
                result = self.supervise(send=True)
                self.assertIn(result['status'], ('blocked', 'manual_exit_required'))
        self.assertFalse(self.sent)
        self.assertNotIn('exit_attempt', case.load_case(self.d))
        self.finish_on_keys = True
        self.assertEqual(self.supervise(send=True)['status'], 'finished')
        self.assertEqual(self.sent, [[*'/exit', 'enter']])

    def test_plain_omp_automatic_exit_requires_empty_status_band_editor(self):
        self.plain_worker()
        editor = 'Finished answer\n\n π > ◔ GPT-6.2 Sol > Folder > S0.01 ▶─0.8%──╎──┃──500K─\n╰─'
        for text in (editor + ' unfinished', editor + '\n continuation', 'old answer\n╰─'):
            self.visible = text
            self.assertEqual(self.supervise(send=True)['status'], 'manual_exit_required')
        self.assertNotIn('exit_attempt', case.load_case(self.d))
        self.visible = editor
        self.finish_on_keys = True
        self.assertEqual(self.supervise(send=True)['status'], 'finished')
        self.assertEqual(self.sent, [['/', 'e', 'x', 'i', 't', 'enter']])

    def test_plain_done_worker_can_exit_during_the_leaders_turn(self):
        self.plain_worker()
        self.caller['can_exit'] = False
        self.row['status'] = {'app': 'omp', 'state': 'done'}
        self.visible = 'Finished\n\n π > ◒ GPT-6.3 Astra > Folder > S0.07 ▶──3%────╎──┃──272K─\n╰─'
        self.assertEqual(self.invoke('--status')['status'], 'ready_to_exit')
        self.assertEqual(self.supervise()['status'], 'ready_to_exit')
        self.assertEqual(self.supervise(send=True)['status'], 'blocked')
        self.assertFalse(self.sent)
        self.assertNotIn('exit_attempt', case.load_case(self.d))
        self.assertEqual(self.invoke('--confirm-no-dialog')['status'], 'verify_required')
        self.assertEqual(self.invoke('--confirm-no-dialog')['status'], 'verify_required')
        self.assertEqual(self.sent, [[*'/exit', 'enter']])

    def test_plain_automatic_exit_refuses_draft_or_modal_and_does_not_reserve(self):
        self.plain_worker('agy')
        for screen in (self.agy_editor('> a draft'), self.agy_editor('> draft\n>'),
                       self.agy_editor() + '\nApprove this action?'):
            with self.subTest(screen=screen):
                self.visible = screen
                self.assertEqual(self.supervise(send=True)['status'], 'manual_exit_required')
        self.assertNotIn('exit_attempt', case.load_case(self.d))
        self.assertFalse(self.sent)

    def test_plain_automatic_exit_rechecks_editor_after_reserving_and_never_replays(self):
        self.plain_worker('agy')
        self.visible = self.agy_editor()
        def draft_after_reservation():
            if 'exit_attempt' in case.load_case(self.d):
                self.visible = self.agy_editor('> draft just typed')
        self.on_read = draft_after_reservation
        self.assertEqual(self.supervise(send=True)['status'], 'verify_required')
        self.on_read = None
        self.visible = self.agy_editor()
        self.assertEqual(self.supervise(send=True)['status'], 'verify_required')
        self.assertFalse(self.sent)

    def test_plain_manual_reservation_checks_idle_process_hold_and_task_again(self):
        self.plain_worker()
        for changes in ({'foreground': {'pid': 555}}, {'status': {'state': 'idle', 'kind': 'question'}},
                        {'pid': 555}, {'created_ms': 85}):
            with self.subTest(changes=changes), patch.dict(self.row, changes):
                self.assertEqual(self.invoke('--confirm-no-dialog')['status'], 'blocked')
        self.at_second_get(lambda: self.edit_task(pending_approvals=['Review approval']))
        self.assertEqual(self.invoke('--confirm-no-dialog')['status'], 'blocked')
        self.on_get = None
        self.edit_task(pending_approvals=[])
        self.add_stale_exit_hold()
        self.assertEqual(self.invoke('--confirm-no-dialog')['status'], 'hold')
        self.assertNotIn('exit_attempt', case.load_case(self.d))
        self.assertFalse(self.sent)

    def test_finished_worker_with_legacy_cleanup_receipt_never_receives_exit(self):
        legacy = {'phase': 'cleanup', 'review_pending': True}
        case.private_create(self.d.parent, self.receipt_name, legacy)
        self.row['state'] = 'finished'
        self.assertEqual(self.supervise(send=True)['status'], 'finished')
        self.assertFalse(self.sent)
        self.assertEqual(case.private_read(self.d.parent, self.receipt_name), legacy)
