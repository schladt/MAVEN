"""Offline synthetic worker/leader cases. Never open a live transcript or invoke hc/omp."""
import argparse
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import shlex
from subprocess import CompletedProcess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

from tools import team_case, team_work as work
from tools.memory.boundary import save_private
from tools.reconcile import local_write
from tools.turn_memory import LocalApplication


def uid():
    return str(uuid4())


def payload(doc):
    return (json.dumps(doc) + '\n').encode()

class _WorkerCase(unittest.TestCase):
    def setUp(self):
        base = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.root = base / 'synthetic project'
        self.home = base / 'install'
        for path in (self.root, self.home):
            path.mkdir(mode=0o700)
        self.enterContext(patch.dict(os.environ, HOME=str(base), MAVEN_HOME=str(self.home), MAVEN_ROLE='leader',
                                    AWS_EC2_METADATA_DISABLED='true'))
        project, task = uid(), uid()
        save_private(self.root, '.maven/project.json', dict(schema=2, root=str(self.root), project_id=project,
                                                           instance_id=uid(), recovery_epoch=uid()))
        with LocalApplication().local(self.root, project_id=project) as store:
            local_write(store, store.orient()['token'], 'task', {'title': 'Practice', 'state': 'in_progress',
                        'added_on': '2026-12-11'}, 'Synthetic assignment', record_id=task)
        from team_home_fixture import configure_addresses
        configure_addresses(self.home, self.root, 'demo')
        self.directory, self.m = team_case.init_case(self.root, project, task, 'work-node', 'wrk', 'fixture', occupied=[],
                                                     brief='MAVEN-Team: {"required_clis":["fixture-review"]}\nOnly synthetic test files.')
        self.session_file = base / ('2026-12-11_' + self.m['session_id'] + '.jsonl')
        self.m.update(state='launched', terminal='t4', terminal_created_at=23, fleet_launch=True)
        team_case.save_case(self.directory, self.m)
        self.obs = {'terminal': 't4', 'session_file': str(self.session_file), 'observed_name': self.m['name'],
                    'pid': 12345, 'start': 'worker process start', 'instance': uid()}
        self.observe = self.enterContext(patch('tools.team_launch.worker_observation', return_value=self.obs))
        self.bin = base / 'worker bins'
        self.bin.mkdir()
        self.commands = ('hc', 'herdr-app', 'omp', 'maven-fleet', 'fixture-review')
        for name in self.commands:
            (self.bin / name).touch(mode=0o700)
        self.enterContext(patch.dict(os.environ, MAVEN_ROLE='worker', MAVEN_TEAM_DIRECTORY=str(self.directory),
                                    HC_TERMINAL_ID='t4', PATH=str(self.bin)))
        self.run_hc = self.enterContext(patch.object(work.subprocess, 'run', side_effect=AssertionError('no live commands')))
        self.parser = argparse.ArgumentParser()
        work.register(self.parser.add_subparsers())

    def cmd(self, action, *options, directory=None):
        args = self.parser.parse_args([action, '--directory', str(directory or self.directory), *options])
        return args.run(args)

    def entries(self, *, bridge=False, receipt=False, call_id='call-1'):
        name = 'bash' if bridge else 'mcp__maven_context'
        args = {'command': 'mcp__maven_context ' + shlex.quote(str(self.root))} if bridge else {'cwd': str(self.root)}
        context = {'status': 'consulted', 'team_role': 'worker', 'active': {'root': str(self.root),
                   'project_id': self.m['project_id'], 'brief': 'private context must not be copied'}}
        if receipt:
            if bridge:
                args['command'] += ' --view receipt'
            else:
                args['view'] = 'receipt'
            context = {'status': 'partial', 'team_role': 'worker', 'project_id': self.m['project_id'],
                       'root_sha256': hashlib.sha256(str(self.root).encode()).hexdigest()}
        return [{'type': 'session', 'version': 3, 'cwd': str(self.root), 'id': self.m['session_id']},
                {'type': 'message', 'id': 'message-' + call_id, 'message': {'role': 'assistant', 'content': [{'type': 'thinking',
                 'thinking': 'not public testimony'}, {'type': 'toolCall', 'id': call_id, 'name': name, 'arguments': args}]}},
                {'type': 'message', 'id': 'result-' + call_id, 'message': {'role': 'toolResult', 'toolName': name, 'toolCallId': call_id,
                 'isError': False, 'content': [{'type': 'text', 'text': json.dumps(context)}]}}]

    def transcript(self, rows):
        self.session_file.write_bytes(b''.join(map(payload, rows)))
        self.session_file.chmod(0o600)

    def start(self):
        self.transcript(self.entries(receipt=True))
        self.assertEqual(self.cmd('hello')['status'], 'hello')
        self.release()
        self.assertEqual(self.cmd('hello', '--wait-ready')['status'], 'ready')
        self.m = team_case.load_case(self.directory)

    def release(self):
        self.m = team_case.load_case(self.directory)
        self.m.update(state='ready', session_file=str(self.session_file), observed_name=self.obs['observed_name'])
        team_case.save_case(self.directory, self.m)

class WorkerStartupTests(_WorkerCase):
    def test_start_wait_preserves_hello_on_timeout_and_observes_only_own_release(self):
        self.transcript(self.entries(receipt=True))
        with patch.object(work, 'time') as clock:
            clock.monotonic.side_effect = [0, 91]
            timed = self.cmd('hello', '--wait-ready')
        self.assertEqual(timed['status'], 'awaiting_leader')
        self.assertEqual(set(timed), {*work.IDS, 'status', 'resolved_clis', 'next_action'})
        saved = team_case.load_case(self.directory)
        self.assertEqual(saved['state'], 'launched')
        self.assertFalse(saved.get('start_acknowledged'))
        self.assertEqual(saved['native_identity'], {k: self.obs[k] for k in ('pid', 'start', 'instance')})
        self.assertEqual(team_case.private_read(self.directory, 'hello.json')['context_call_id'], 'call-1')
        self.release()
        with patch.dict(os.environ, HC_TERMINAL_ID='t9'):
            self.assertEqual(self.cmd('hello', '--wait-ready')['status'], 'blocked')
        self.assertFalse(self.cmd('checkin')['start_acknowledged'])
        self.assertFalse(team_case.load_case(self.directory).get('start_acknowledged'))
        self.assertEqual(self.cmd('hello', '--wait-ready')['status'], 'ready')
        self.assertIs(team_case.load_case(self.directory)['start_acknowledged'], True)
        repeat = self.cmd('hello', '--wait-ready')
        self.assertEqual(repeat['status'], 'blocked')
        self.assertIn('already acknowledged', repeat['next_action'])

    def test_worker_waits_for_leader_to_recover_lost_terminal_receipt(self):
        self.transcript(self.entries(receipt=True))
        intent = self.m | {'state': 'launching', 'terminal': None, 'terminal_created_at': None}
        team_case.save_case(self.directory, intent)
        with patch.object(work, 'time') as clock:
            clock.monotonic.side_effect = [0, 91]
            timeout = self.cmd('hello', '--wait-ready')
        self.assertEqual(timeout['status'], 'blocked')
        self.assertIn('terminal receipt', timeout['next_action'])
        self.observe.assert_not_called()
        self.assertEqual(team_case.load_case(self.directory), intent)
        self.assertFalse((self.directory / 'hello.json').exists())

        def recover(_):
            with team_case.case_lock(self.directory):
                if team_case.load_case(self.directory)['state'] == 'launching':
                    team_case.save_case(self.directory, self.m)
                else:
                    self.release()
        with patch.object(work, 'time') as clock:
            clock.monotonic.side_effect = [0, 1, 2, 3, 4]
            clock.sleep.side_effect = recover
            answer = self.cmd('hello', '--wait-ready')
        self.assertEqual(answer['status'], 'ready')
        self.assertIs(team_case.load_case(self.directory)['start_acknowledged'], True)

    def test_lost_receipt_wait_never_adopts_a_different_generation_or_terminal(self):
        self.transcript(self.entries(receipt=True))
        intent = self.m | {'state': 'launching', 'terminal': None, 'terminal_created_at': None}
        for change in ({'terminal': 't9'}, {'launch_id': uid()}):
            with self.subTest(change=change), patch.object(work, 'time') as clock:
                team_case.save_case(self.directory, intent)
                clock.monotonic.side_effect = [0, 1]
                clock.sleep.side_effect = lambda _: team_case.save_case(self.directory, self.m | change)
                self.assertEqual(self.cmd('hello', '--wait-ready')['status'], 'blocked')
                self.observe.assert_not_called()
                self.assertFalse((self.directory / 'hello.json').exists())

    def test_delayed_release_observed_without_holding_case_during_core_wait(self):
        self.transcript(self.entries(receipt=True))
        def observe(m):
            # The leader must be able to take this lock while the core is responding.
            with team_case.case_lock(self.directory):
                self.assertFalse(team_case.load_case(self.directory).get('start_acknowledged'))
            return self.obs
        self.observe.side_effect = observe
        with patch.object(work, 'time') as clock:
            clock.monotonic.side_effect = [0, 61, 62, 63]
            clock.sleep.side_effect = lambda _: self.release()
            answer = self.cmd('hello', '--wait-ready')
        self.assertEqual(answer['status'], 'ready')
        self.assertIs(team_case.load_case(self.directory)['start_acknowledged'], True)

    def test_deadline_during_release_verification_does_not_commit_start(self):
        self.transcript(self.entries(receipt=True))
        self.assertEqual(self.cmd('hello')['status'], 'hello')
        self.release()
        with patch.object(work, 'time') as clock:
            clock.monotonic.side_effect = [0, 89, 91]
            result = self.cmd('hello', '--wait-ready')
        self.assertEqual(result['status'], 'awaiting_leader')
        self.assertFalse(team_case.load_case(self.directory).get('start_acknowledged'))
        self.assertEqual(self.cmd('hello', '--wait-ready')['status'], 'ready')

    def test_changed_generation_cannot_publish_hello_or_acknowledge_successor(self):
        self.transcript(self.entries(receipt=True))
        def replace(m):
            team_case.save_case(self.directory, m | {'launch_id': uid()})
            return self.obs
        self.observe.side_effect = replace
        self.assertEqual(self.cmd('hello')['status'], 'blocked')
        self.assertFalse((self.directory / 'hello.json').exists())
        self.assertNotIn('native_identity', team_case.load_case(self.directory))
        self.observe.side_effect = None
        self.assertEqual(self.cmd('hello')['status'], 'hello')
        self.release()
        def swap_at_release(m):
            self.observe.side_effect = replace
            return self.obs
        self.observe.side_effect = swap_at_release
        self.assertEqual(self.cmd('hello', '--wait-ready')['status'], 'blocked')
        self.assertFalse(team_case.load_case(self.directory).get('start_acknowledged'))

    def test_release_revalidates_worker_receipt_identity_and_active_task(self):
        self.transcript(self.entries(receipt=True))
        self.assertEqual(self.cmd('hello')['status'], 'hello')
        self.release()
        for change in ({'pid': 12346}, {'start': 'later'}, {'instance': uid()}, {'terminal': 't9'},
                       {'session_file': str(self.home / 'other')}, {'observed_name': 'other-worker'}):
            with self.subTest(change=change):
                self.observe.side_effect = [self.obs, self.obs | change]
                self.assertEqual(self.cmd('hello', '--wait-ready')['status'], 'blocked')
                self.assertFalse(team_case.load_case(self.directory).get('start_acknowledged'))
        def changed_context(m):
            self.transcript(self.entries(receipt=True, call_id='replacement'))
            return self.obs
        def replace_at_release(m):
            self.observe.side_effect = changed_context
            return self.obs
        self.observe.side_effect = replace_at_release
        self.assertEqual(self.cmd('hello', '--wait-ready')['status'], 'blocked')
        self.assertFalse(team_case.load_case(self.directory).get('start_acknowledged'))
        self.observe.side_effect = None
        with LocalApplication().local(self.root, project_id=self.m['project_id']) as store:
            token = store.orient()['token']
            ident = self.m['assignment_id']
            data = store.lookup(ident, token)['record']['data']
            local_write(store, token, 'task', data | {'state': 'blocked'}, 'Paused synthetic assignment', record_id=ident)
        self.assertIn('not in progress', self.cmd('hello', '--wait-ready')['next_action'])
        self.assertFalse(team_case.load_case(self.directory).get('start_acknowledged'))

    def test_lost_acknowledgement_result_does_not_authorize_a_second_start(self):
        self.transcript(self.entries(receipt=True))
        self.assertEqual(self.cmd('hello')['status'], 'hello')
        self.release()
        save = team_case.save_case
        def interrupted(directory, m):
            save(directory, m)
            raise OSError
        with patch.object(team_case, 'save_case', side_effect=interrupted):
            uncertain = self.cmd('hello', '--wait-ready')
        self.assertIn('unconfirmed', uncertain['next_action'])
        self.assertIs(team_case.load_case(self.directory)['start_acknowledged'], True)
        self.assertIn('already acknowledged', self.cmd('hello', '--wait-ready')['next_action'])

    def test_native_only_hello_survives_grant_appearance_and_requires_its_pin(self):
        with patch.dict(self.obs, observed_name=None):
            self.start()
        saved = team_case.private_read(self.directory, 'hello.json')
        self.assertIsNone(saved['observed_name'])
        self.assertEqual(self.cmd('hello')['status'], 'hello')
        self.assertEqual(self.cmd('checkin')['hello'], saved)
        team_case.save_case(self.directory, self.m | {'native_identity': None})
        self.assertEqual(self.cmd('checkin')['status'], 'blocked')


    def test_grant_loss_preserves_hello_but_worker_replacement_is_blocked(self):
        self.start()
        saved = team_case.private_read(self.directory, 'hello.json')
        with patch.dict(self.obs, observed_name=None):
            self.assertEqual(self.cmd('hello')['status'], 'hello')
            with patch.dict(self.obs, instance=uid()):
                self.assertEqual(self.cmd('hello')['status'], 'blocked')
        self.assertEqual(self.cmd('checkin')['hello'], saved)

    def test_hello_reports_every_missing_executable_before_using_hc_and_recovers(self):
        self.transcript(self.entries())
        (self.bin / 'hc').unlink()
        (self.bin / 'fixture-review').chmod(0o600)
        resolved = {name: str(self.bin / name) for name in ('herdr-app', 'omp', 'maven-fleet')}
        self.m['omp_environment'] = {'PATH': '/not-the-worker-shell'}
        team_case.save_case(self.directory, self.m)
        blocked = self.cmd('hello')
        self.assertEqual((blocked['status'], blocked['error'], blocked['resolved_clis'], blocked['missing_clis']),
                         ('blocked', 'worker_clis_missing', resolved, ['hc', 'fixture-review']))
        self.assertIn('PATH', blocked['next_action'])
        self.assertFalse((self.directory / 'hello.json').exists())
        self.observe.assert_not_called()
        with patch.dict(os.environ, MAVEN_ROLE='leader'):
            checked = self.cmd('checkin')
            self.assertEqual({key: checked[key] for key in blocked}, blocked)
        (self.bin / 'hc').touch(mode=0o700)
        (self.bin / 'fixture-review').chmod(0o700)
        ready = self.cmd('hello')
        self.assertEqual(ready['status'], 'hello')
        paths = {name: str(self.bin / name) for name in self.commands}
        self.assertEqual(ready['resolved_clis'], paths)
        with patch.dict(os.environ, MAVEN_ROLE='leader', PATH=''):
            self.assertEqual(self.cmd('checkin')['hello']['resolved_clis'], paths)

    def test_path_loss_cannot_reopen_an_acknowledged_launch(self):
        self.start()
        with patch.dict(os.environ, PATH=''):
            for options in (('--wait-ready',), ()):
                refused = self.cmd('hello', *options)
                self.assertEqual(refused['status'], 'blocked')
                self.assertIn('already acknowledged', refused['next_action'])
        self.assertEqual(team_case.load_case(self.directory), self.m)
        self.assertIn('already acknowledged', self.cmd('hello', '--wait-ready')['next_action'])

    def test_legacy_failed_retest_blocks_stale_success_until_corrected_on_worker_path(self):
        self.start()
        for key in ('fleet_launch', 'native_identity', 'start_acknowledged'):
            self.m.pop(key)
        team_case.save_case(self.directory, self.m)
        original = (self.directory / 'hello.json').read_bytes()
        second = self.bin.with_name('next bins')
        second.mkdir()
        (self.bin / 'fixture-review').rename(second / 'fixture-review')
        blocked = self.cmd('hello')
        self.assertEqual((blocked['status'], blocked['missing_clis']), ('blocked', ['fixture-review']))
        self.assertEqual(team_case.load_case(self.directory)['state'], 'launched')
        self.assertEqual((self.directory / 'hello.json').read_bytes(), original)
        self.assertIs(team_case.load_case(self.directory)['ever_ready'], True)
        self.assertFalse(team_case.load_case(self.directory).get('start_acknowledged'))
        with patch.dict(os.environ, MAVEN_ROLE='leader'):
            checked = self.cmd('checkin')
            self.assertEqual({key: checked[key] for key in blocked}, blocked)
        # A relative search entry must still produce the actual absolute executable path.
        with patch.dict(os.environ, PATH=os.pathsep.join((str(self.bin), os.path.relpath(second)))):
            result = self.cmd('hello')
        self.assertEqual(result['status'], 'hello')
        self.assertEqual(Path(result['resolved_clis']['fixture-review']).resolve(), second / 'fixture-review')
        self.assertTrue(Path(result['resolved_clis']['fixture-review']).is_absolute())
        with patch.dict(os.environ, MAVEN_ROLE='leader'):
            checked = self.cmd('checkin')
        self.assertEqual(checked['hello']['resolved_clis'], result['resolved_clis'])

    def test_historical_hello_read_without_paths_but_legacy_retest_needs_defaults(self):
        self.start()
        # Reconstitute a pre-PATH assignment and its original testimony.
        brief = b'Historical synthetic work.'
        for key in ('required_clis', 'fleet_launch', 'native_identity', 'start_acknowledged'):
            self.m.pop(key)
        self.m['brief_sha256'] = hashlib.sha256(brief).hexdigest()
        team_case.private_write_bytes(self.directory, 'brief.md', brief)
        team_case.save_case(self.directory, self.m)
        # Older task claims did not carry the later executable-list pin either.
        with patch.dict(os.environ, MAVEN_ROLE='leader'), LocalApplication().local(
                self.root, project_id=self.m['project_id']) as store:
            ident = self.m['assignment_id']
            token = store.orient()['token']
            data = store.read([ident], token, include_history=False)[0]['record']['data']
            del data['team_assignment']['required_clis_sha256']
            local_write(store, token, 'task', data, 'Historical synthetic claim', record_id=ident)
        historical = team_case.private_read(self.directory, 'hello.json')
        del historical['resolved_clis']
        historical['brief_sha256'] = self.m['brief_sha256']
        team_case.private_write(self.directory, 'hello.json', historical)
        with patch.dict(os.environ, MAVEN_ROLE='leader', PATH=''):
            self.assertEqual(self.cmd('checkin')['hello'], historical)
        with patch.dict(os.environ, PATH=''):
            blocked = self.cmd('hello')
        self.assertEqual(blocked['missing_clis'], ['hc', 'herdr-app', 'omp', 'maven-fleet'])
        self.assertEqual(blocked['resolved_clis'], {})
        self.assertEqual(team_case.private_read(self.directory, 'hello.json'), historical)
        recovered = self.cmd('hello')
        self.assertEqual(recovered['status'], 'hello')
        self.assertEqual(set(recovered['resolved_clis']), {'hc', 'herdr-app', 'omp', 'maven-fleet'})
        archived = historical | {'resolved_clis': {k: '/bin/' + k for k in ('hc', 'herdr-app', 'omp', 'maven-team')}}
        team_case.private_write(self.directory, 'hello.json', archived)
        self.assertEqual(self.cmd('checkin')['hello'], archived)
        with patch.dict(self.obs, observed_name=None):
            self.assertEqual(self.cmd('hello')['status'], 'blocked')

    def test_resume_preserves_legacy_pins_but_checks_current_executable(self):
        self.start()
        for key in ('fleet_launch', 'native_identity', 'start_acknowledged'):
            self.m.pop(key)
        self.m['required_clis'] = ['hc', 'herdr-app', 'omp', 'maven-team', 'fixture-review']
        with patch.dict(os.environ, MAVEN_ROLE='leader'), LocalApplication().local(
                self.root, project_id=self.m['project_id']) as store:
            ident = self.m['assignment_id']
            token = store.orient()['token']
            data = store.lookup(ident, token)['record']['data']
            data['team_assignment'] = team_case._task_identity(self.directory, self.m)
            local_write(store, token, 'task', data, 'Historical CLI pin', record_id=ident)
        old = team_case.private_read(self.directory, 'hello.json')
        old['resolved_clis'] = {name: '/legacy/' + name for name in self.m['required_clis']}
        team_case.private_write(self.directory, 'hello.json', old)
        team_case.save_case(self.directory, self.m)
        self.assertEqual(self.cmd('checkin')['hello'], old)
        self.m.update(prior_launch={'hello': old, 'terminal': 't4'}, resume_boundary=work.pin_resume_boundary(self.session_file),
                      terminal='t5', launch_id=uid(), fleet_launch=True, state='launched')
        team_case.save_case(self.directory, self.m)
        self.assertIsNone(self.cmd('checkin')['hello'])
        with self.session_file.open('ab') as stream:
            stream.writelines(map(payload, self.entries(receipt=True, call_id='resumed')[1:]))
        with patch.dict(os.environ, HC_TERMINAL_ID='t5'), patch.dict(self.obs, terminal='t5', instance=uid(), observed_name=None):
            result = self.cmd('hello')
        self.assertEqual(set(result['resolved_clis']), set(self.commands))
        current = team_case.load_case(self.directory)
        self.assertEqual(current['prior_launch']['hello'], old)
        self.assertEqual(current['required_clis'], self.m['required_clis'])
        self.assertEqual(self.cmd('checkin')['hello']['context_call_id'], 'resumed')

    def test_checkin_rejects_incomplete_or_relative_resolution_for_new_assignment(self):
        self.start()
        hello = team_case.private_read(self.directory, 'hello.json')
        paths = hello.pop('resolved_clis')
        incomplete = {name: path for name, path in paths.items() if name != 'fixture-review'}
        with patch.dict(os.environ, MAVEN_ROLE='leader'):
            for receipt in (hello, hello | {'resolved_clis': incomplete},
                            hello | {'resolved_clis': paths | {'hc': 'bin/hc'}}):
                with self.subTest(receipt=receipt):
                    team_case.private_write(self.directory, 'hello.json', receipt)
                    self.assertEqual(self.cmd('checkin')['status'], 'blocked')

    def test_hello_requires_actual_paired_result_not_user_prose_or_shell_echo(self):
        rows = self.entries(bridge=True)
        for label in ('wrong-session', 'wrong-version', 'child-session', 'wrong-project', 'other-result', 'shell-echo', 'owner-paste', 'failed', 'no-role'):
            with self.subTest(label=label):
                data = deepcopy(rows)
                block = data[1]['message']['content'][1]
                result = data[2]['message']
                if label == 'wrong-session':
                    data[0]['id'] = uid()
                elif label == 'wrong-version':
                    data[0]['version'] = 2
                elif label == 'child-session':
                    data[0]['parentSession'] = uid()
                elif label == 'wrong-project':
                    result['content'][0]['text'] = result['content'][0]['text'].replace(self.m['project_id'], uid())
                elif label == 'other-result':
                    result['toolCallId'] = 'another-call'
                elif label == 'shell-echo':
                    block['arguments']['command'] += '; printf "%s" "$FAKE"'
                elif label == 'owner-paste':
                    result['role'] = 'user'
                elif label == 'failed':
                    result['isError'] = True
                else:
                    result['content'][0]['text'] = result['content'][0]['text'].replace('team_role', 'pretend_role')
                self.transcript(data)
                self.assertEqual(self.cmd('hello')['status'], 'blocked')
                self.assertFalse((self.directory / 'hello.json').exists())
        alias = self.root.parent / 'reported-cwd'
        alias.symlink_to(self.root, target_is_directory=True)
        rows[0]['cwd'] = str(alias)
        title = b'{"type":"title","v":1,"title":"Synthetic worker"}'.ljust(255) + b'\n'
        self.session_file.write_bytes(title + b''.join(map(payload, rows)))
        self.session_file.chmod(0o600)
        with patch.dict(self.obs, observed_name='wrong-002'):
            self.assertEqual(self.cmd('hello')['status'], 'blocked')
        self.assertEqual(self.cmd('hello')['status'], 'hello')
        raw = (self.directory / 'hello.json').read_bytes()
        self.assertNotIn(b'private context', raw)
        self.assertNotIn(b'not public testimony', raw)
        self.assertEqual(json.loads(raw)['context_call_id'], 'call-1')
        with self.assertRaises(ValueError):
            work.verify_context(self.m, self.session_file, 'wrong-call')

    def test_truncated_omp_display_is_not_proof_but_standalone_compact_retry_is(self):
        rows = self.entries(bridge=True)
        block = rows[-1]['message']['content'][0]
        full = json.loads(block['text'])
        full['active']['brief'] = 'x' * 98000
        line = json.dumps(full)
        # Native bash display, not the raw-output artifact. Its visible prefix includes the correct identity.
        block['text'] = (line[:765] + '…\n\n[Some lines truncated to 768 bytes. '
                         'Use local://1.log:raw:1-1 to read line 1 whole]')
        self.transcript(rows)
        failure = self.cmd('hello')
        self.assertEqual(failure['status'], 'blocked')
        self.assertIn('--view receipt', failure['next_action'])
        self.assertFalse((self.directory / 'hello.json').exists())

        retry = self.entries(bridge=True, receipt=True, call_id='fresh')[1:]
        self.transcript(rows + retry)
        self.assertEqual(self.cmd('hello')['status'], 'hello')
        self.assertEqual(team_case.private_read(self.directory, 'hello.json')['context_call_id'], 'fresh')
        work.verify_context(self.m, self.session_file, 'fresh')
        with self.assertRaises(ValueError):
            work.verify_context(self.m, self.session_file, 'call-1')

    def test_large_direct_context_and_opaque_rows_need_no_private_artifact(self):
        rows = self.entries()
        block = rows[-1]['message']['content'][0]
        full = json.loads(block['text'])
        full['active']['brief'] = 'x' * 98000
        block['text'] = json.dumps(full)
        self.transcript(rows)
        self.assertEqual(self.cmd('hello')['status'], 'hello')
        self.assertNotIn(b'xxxx', (self.directory / 'hello.json').read_bytes())

        oversized = self.entries(call_id='too-large')[1:]
        full['active']['brief'] = 'x' * work.SESSION_LINE_LIMIT
        oversized[-1]['message']['content'][0]['text'] = json.dumps(full)
        opaque = {'type': 'message', 'message': {'role': 'user', 'content': full['active']['brief']}}
        self.transcript(rows + oversized)
        self.assertEqual(self.cmd('hello')['status'], 'blocked')  # No fallback to call-1.
        retry = self.entries(receipt=True, call_id='after-opaque')[1:]
        self.transcript(rows + oversized + [opaque] + retry)
        self.assertEqual(self.cmd('hello')['status'], 'hello')
        self.assertEqual(team_case.private_read(self.directory, 'hello.json')['context_call_id'], 'after-opaque')

    def test_later_invalid_receipt_cannot_fall_back_to_earlier_context(self):
        good = self.entries()
        for label in ('status', 'role', 'project', 'root', 'cwd', 'session-id', 'id', 'duplicate', 'failed',
                      'filter', 'private', 'ambiguous-id'):
            with self.subTest(label=label):
                rows = self.entries(bridge=label in ('filter', 'ambiguous-id'), receipt=True, call_id='retry')[1:]
                call, msg = rows[0]['message']['content'][1], rows[1]['message']
                block = msg['content'][0]
                result = json.loads(block['text'])
                if label in ('status', 'role', 'project', 'root'):
                    key = {'status': 'status', 'role': 'team_role', 'project': 'project_id', 'root': 'root_sha256'}[label]
                    result[key] = 'wrong'
                    block['text'] = json.dumps(result)
                elif label == 'cwd':
                    call['arguments']['cwd'] = str(self.home)
                elif label == 'session-id':
                    call['arguments']['session_id'] = uid()
                elif label == 'id':
                    msg['toolCallId'] = 'some-other-call'
                elif label == 'duplicate':
                    block['text'] = '{"team_role":"leader",' + block['text'][1:]
                elif label == 'failed':
                    msg['isError'] = True
                elif label == 'filter':
                    call['arguments']['command'] += ' | jq -c .'
                elif label == 'ambiguous-id':
                    rows[0]['message']['content'].append({**call, 'arguments': {'command': 'echo manufactured'}})
                else:
                    block['visibility'] = 'private'
                self.transcript(good + rows)
                self.assertEqual(self.cmd('hello')['status'], 'blocked')
                self.assertFalse((self.directory / 'hello.json').exists())

    def test_resumed_hello_needs_new_call_and_result_after_the_pinned_eof(self):
        self.start()
        old_hello = team_case.private_read(self.directory, 'hello.json')
        rows = self.entries(bridge=True, receipt=True)
        call = payload(rows[1]).replace(b'call-1', b'call-2')
        result = payload(rows[2]).replace(b'call-1', b'call-2')
        with self.session_file.open('ab') as f:
            f.write(call)  # Before resume, the call existed but its result did not.
        with patch.dict(os.environ, MAVEN_ROLE='leader'):
            boundary = work.pin_resume_boundary(self.session_file)
        prefix = self.session_file.read_bytes()
        prior = {'hello': old_hello, 'terminal': 't4', 'fleet_launch': True, 'native_identity': self.m.pop('native_identity')}
        self.m.pop('start_acknowledged')
        self.m.update(prior_launch=prior, resume_boundary=boundary, terminal='t5', launch_id=uid(), state='launched')
        team_case.save_case(self.directory, self.m)
        with patch.dict(os.environ, HC_TERMINAL_ID='t5'), patch.dict(self.obs, terminal='t5', instance=uid()):
            self.assertEqual(self.cmd('hello')['status'], 'blocked')  # Old successful call is insufficient.
            with self.session_file.open('ab') as f:
                f.write(result)
            self.assertEqual(self.cmd('hello')['status'], 'blocked')  # A new result for an old call is insufficient.
            suffix = result + (call + result).replace(b'call-2', b'call-3')
            self.session_file.write_bytes(prefix.replace(b'testimony', b'altered!!') + suffix)
            self.assertEqual(self.cmd('hello')['status'], 'blocked')  # Same inode and size, rewritten prefix.
            self.session_file.write_bytes(prefix + suffix)
            team_case.private_write(self.directory, 'hello.json', old_hello | {'context_call_id': 'another-call'})
            self.assertEqual(self.cmd('hello')['status'], 'blocked')  # Existing evidence was not the pinned old hello.
            team_case.private_write(self.directory, 'hello.json', old_hello)
            self.assertEqual(self.cmd('hello')['status'], 'hello')
            self.assertEqual(self.cmd('hello')['status'], 'hello')  # Same resumed proof is idempotent.
        new = team_case.private_read(self.directory, 'hello.json')
        self.assertEqual((new['terminal'], new['context_call_id']), ('t5', 'call-3'))
        self.assertEqual(team_case.private_read(self.directory, 'manifest.json')['prior_launch']['hello'], old_hello)

    def test_resume_prefix_cannot_end_midline_or_move_to_a_replacement_file(self):
        self.start()
        with patch.dict(os.environ, MAVEN_ROLE='leader'):
            original = self.session_file.read_bytes()
            self.session_file.write_bytes(original.rstrip(b'\n'))
            with self.assertRaises(ValueError):
                work.pin_resume_boundary(self.session_file)
            self.session_file.write_bytes(original)
            boundary = work.pin_resume_boundary(self.session_file)
        self.session_file.rename(self.session_file.with_suffix('.old'))
        self.transcript(self.entries())
        with self.assertRaisesRegex(ValueError, 'identity or length'):
            work.verify_context(self.m | {'resume_boundary': boundary}, self.session_file, 'call-1')

    def test_checkin_locates_the_recorded_worker_without_observing_or_starting_it(self):
        self.transcript(self.entries(receipt=True))
        self.assertEqual(self.cmd('hello')['status'], 'hello')
        self.observe.reset_mock()
        with patch.dict(os.environ, MAVEN_ROLE='leader'):
            pending = self.cmd('checkin')
        self.assertEqual((pending['status'], pending['state'], pending['start_acknowledged']), ('checked_in', 'launched', False))
        self.assertEqual((pending['directory'], pending['terminal'], pending['session_id'], pending['session_file']),
                         (str(self.directory), self.m['terminal'], self.m['session_id'], str(self.session_file)))
        self.observe.assert_not_called()
        self.run_hc.assert_not_called()

    def test_remote_pull_anchors_machine_and_case_before_reading_hello(self):
        self.start()
        remote_root = Path('/disposable/nonlocal/project')
        remote = remote_root / '.maven' / 'team' / self.m['assignment_id'] / self.m['session_id']
        opts = ('--machine', 'work-node', '--observer', 'leader-node', '--cwd', str(self.root),
                '--assignment-id', self.m['assignment_id'], '--session-id', self.m['session_id'])
        session = str(remote_root / 'native.jsonl')
        manifest = self.m | {'cwd': str(remote_root), 'session_file': session}
        hello = team_case.private_read(self.directory, 'hello.json') | {'cwd': str(remote_root), 'session_file': session}
        files = {'manifest.json': manifest, 'hello.json': hello}
        calls = []

        def hc(argv, **unused):
            self.assertEqual(argv[:5], ['hc', 'file', 'read', '--on', 'routed-host'])
            self.assertEqual(Path(argv[-1]).parent, remote)
            name = Path(argv[-1]).name
            calls.append(name)
            return CompletedProcess(argv, 0, payload(files[name]), b'')

        self.run_hc.side_effect = hc
        route = self.enterContext(patch('tools.fleet_routes.verified_route', return_value='routed-host'))
        with patch.dict(os.environ, MAVEN_ROLE='leader'):
            route.side_effect = ValueError
            self.assertEqual(self.cmd('checkin', *opts, directory=remote)['status'], 'blocked')
            self.assertFalse(calls)
            route.assert_called_once_with('leader-node', 'work-node')
            route.side_effect = None
            files['manifest.json'] = manifest | {'session_id': uid()}
            self.assertEqual(self.cmd('checkin', *opts, directory=remote)['status'], 'blocked')
            self.assertEqual(calls, ['manifest.json'])
            files['manifest.json'] = manifest
            calls.clear()
            result = self.cmd('checkin', *opts, directory=remote)
        self.assertEqual(calls, ['manifest.json', 'hello.json'])
        self.assertEqual((result['status'], result['transport'], result['directory'], result['terminal'], result['session_file']),
                         ('checked_in', 'herdr_file_pull', str(remote), hello['terminal'], session))
        self.assertEqual(result['hello'], hello)
        self.assertIs(result['start_acknowledged'], True)
