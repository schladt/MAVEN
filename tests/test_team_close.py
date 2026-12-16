"""Offline team close-out: disposable bindings, session trees and immutable terminal observations."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shlex
from contextlib import closing
from datetime import date, timedelta
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

from tools import fleet_presence, team_case as case, team_close as close, team_exit, team_proposals
from tools.address_local import register_leader, worker_number
from tools.memory.boundary import save_private
from tools.reconcile import local_write
from tools.reconcile_records import digest
from tools.turn_memory import LocalApplication, consult
from tools.uninstall.common import read_private, save_private as write_json


def uid():
    return str(uuid4())


def message(entry, role, content, **kw):
    return {'type': 'message', 'id': entry, 'message': {'role': role, 'content': content, **kw}}


def call(entry, name, /, **arguments):
    return message(entry + '-entry', 'assistant', [{'type': 'toolCall', 'id': entry, 'name': name, 'arguments': arguments}])


def result(entry, name, text, **kw):
    return message(entry + '-result', 'toolResult', [{'type': 'text', 'text': text}], toolCallId=entry,
                   toolName=name, isError=False, **kw)


def lines(path, rows):
    # OMP v1 reserves exactly 256 bytes (including newline) for its mutable title.
    path.write_bytes(b''.join(json.dumps(row).encode().ljust(255 if row.get('type') == 'title' else 0)
                              + b'\n' for row in rows))
    path.chmod(0o600)


class CloseCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.scratch = Path(tmp.name).resolve()
        self.home = self.scratch / 'maven'
        self.root = self.scratch / 'project'
        self.home.mkdir(mode=0o700)
        self.root.mkdir(mode=0o700)
        self.p = uid()
        self.env = patch.dict(os.environ, {'MAVEN_HOME': str(self.home), 'MAVEN_ROLE': 'leader', 'HC_TERMINAL_ID': 'tlead'})
        self.env.start()
        self.addCleanup(self.env.stop)
        binding = {'instance_id': uid(), 'recovery_epoch': uid()}
        save_private(self.root, '.maven/project.json', {'schema': 2, 'project_id': self.p, 'root': str(self.root), **binding})
        self.app = LocalApplication(home=self.home)
        self.addCleanup(self.app.close)
        self.new_assignment(binding)
        self.observed = patch.object(close.team_launch,'observe_terminal',side_effect=lambda m:self.terminal).start()
        self.removed = patch.object(close.team_launch,'remove_terminal',side_effect=self.forget_terminal).start()
        self.leases = patch.object(close,'_lease').start()
        self.addCleanup(patch.stopall)

    def new_assignment(self, binding):
        self.a, self.s, self.child = (uid() for _ in range(3))
        self.d = case.assignment_path(self.root, self.a, self.s)
        os.environ['MAVEN_PROPOSAL_DIR'] = str(self.d)
        self.d.parents[1].mkdir(mode=0o700, exist_ok=True)
        for path in (self.d.parent, self.d, self.d / 'sessions'):
            path.mkdir(mode=0o700)
        self.session = self.d / 'sessions' / ('time_' + self.s + '.jsonl')
        self.publish_gate = self.session.with_name('.' + self.session.name + '.lock.os')
        self.publish_gate.touch(mode=0o600)
        self.artifacts = self.session.with_suffix('')
        self.artifacts.mkdir(mode=0o700)
        self.child_file = self.artifacts / 'Child.jsonl'
        self.role_number = worker_number(self.home, 'machine', self.p, self.a, session=self.s, occupied=[])
        case.private_write_bytes(self.d, 'brief.md', b'Synthetic brief')
        self.m = dict(schema=1, cwd=str(self.root), project_id=self.p, assignment_id=self.a, session_id=self.s,
                      home=str(self.home), binding=binding, machine='machine', nickname='mac', slug='demo',
                      number=self.role_number, name='demo-mac-worker-1', observed_name='demo-mac-worker-1', profile='default',
                      terminal='t123', terminal_created_at=7, state='ready', session_file=str(self.session),
                      session_dir=str(self.session.parent), brief_sha256=hashlib.sha256(b'Synthetic brief').hexdigest())
        case.save_case(self.d, self.m)
        assignment = {k:self.m[k] for k in ('assignment_id','session_id','project_id','machine','nickname','profile','number','name','cwd')}
        self.write_record('task', self.a, {'title': 'Synthetic assignment', 'state':'in_progress','added_on':'2026-12-01',
                                           'team_assignment': {**assignment, 'directory': str(self.d)}})
        ids = dict(schema=1, project_id=self.p, assignment_id=self.a, session_id=self.s)
        hello = {**ids, **{k:self.m[k] for k in ('machine','profile','cwd','terminal','observed_name','session_file','brief_sha256')},
                 'role':'worker', 'context_call_id':'context'}
        case.private_create(self.d, 'hello.json', hello)
        context = json.dumps({'team_role':'worker', 'status':'consulted','active':{'project_id':self.p,'root':str(self.root)}})
        self.rows = [{'type':'title','v':1}, {'type':'session','version':3,'id':self.s,'cwd':str(self.root)},
                     call('context','maven_context',cwd=str(self.root)),result('context','maven_context',context),
                     message('owner','user','Use the local artifact.'), call('delegation','task',name='Child'),
                     result('delegation','task','Child finished', details={'results':[{'id':'Child'}]}),
                     message('final','assistant',[{'type':'thinking','thinking':'omitted-synthetic-marker'},
                             {'type':'text','text':'Synthetic work complete.'}])]
        lines(self.session, self.rows)
        self.child_rows = [{'type':'session','version':3,'id':self.child,'cwd':str(self.root),
                            'parentSession':str(self.session),'forkTrigger':'task'}, call('produce','write',path='deliverable'),
                           result('produce','write','Created the deliverable.')]
        lines(self.child_file,self.child_rows)
        self.output = self.root / 'deliverable'
        self.output.write_bytes(b'delivered')
        out = {'path':'deliverable','sha256':hashlib.sha256(b'delivered').hexdigest()}
        self.event = {**ids, 'event_id':uid(),'scope':self.a,'kind':'action','actor':'worker','operation':'Produce deliverable',
                      'operation_id':'produce','status':'confirmed','outputs':[out],'proposals':[]}
        lines(self.d/'journal.jsonl',[self.event])
        self.report = {**ids,'verdict':'complete','summary':'Deliverable produced.','sources':[],'observations':[],
                       'inferences':[],'open_questions':[],'owner_workflows':[],'outputs':[out],'actions':[self.event['event_id']],
                       'proposals':[],'decisions':[]}
        case.private_create(self.d,'report.json',self.report)
        self.terminal = 'finished'
        self.review = self.scratch/'review.json'
        self.receipt = self.d.parent/(self.s+'.close.json')

    def forget_terminal(self,m):
        self.assertEqual((m['terminal'],m['terminal_created_at']),('t123',7))
        self.assertEqual(self.terminal,'finished')
        self.terminal = 'absent'

    def write_record(self,kind,ident,data):
        with self.app.local(self.root,project_id=self.p) as store:
            local_write(store,store.inventory()['token'],kind,data,'Synthetic fixture',record_id=ident)

    def task_data(self):
        with self.app.local(self.root,project_id=self.p) as store:
            return store.lookup(self.a,store.inventory()['token'])['record']['data']

    def invoke(self,*args):
        parser = argparse.ArgumentParser()
        close.register(parser.add_subparsers())
        ns = parser.parse_args(['close','--directory',str(self.d),*args])
        return ns.run(ns)

    def review_doc(self):
        response = self.invoke()
        self.assertEqual(response['status'],'incomplete',response)
        self.assertIn('evidence_file',response)
        review = read_private(Path(response['evidence_file']))['review_template']
        if 'report_disposition' in review:
            review['report_disposition'] = 'accept_as_testimony'  # Most fixtures stage report bytes without publishing.
        for item in review['entries'].values():
            item['disposition'] = 'nonmaterial'
        review['entries'][self.child+':call:produce'].update(disposition='reported', events=[self.event['event_id']])
        return review

    def prepare(self):
        write_json(self.review,self.review_doc())
        response = self.invoke('--review',str(self.review))
        self.assertEqual(response['status'],'cleanup_pending',response)

    def native_delete(self):
        self.child_file.unlink()
        self.artifacts.rmdir()
        self.session.unlink()

    def lost_history(self):
        sha = hashlib.sha256((self.d / 'report.json').read_bytes()).hexdigest()
        case.private_create(self.d, 'report.receipt.json', close.team_work._receipt(self.m, sha))
        target = {k: self.m[k] for k in (*close.team_work.IDS, 'terminal', 'terminal_created_at', 'machine',
                                         'profile', 'session_file', 'name')}
        target.update(report_sha256=sha, context_call_id='context', launch_id=None)
        self.m['exit_request'] = dict(phase='attempted', nothing_pending=True, target=target)
        case.save_case(self.d, self.m)
        self.review_doc()
        self.native_delete()
        self.publish_gate.unlink()
        self.terminal = 'absent'
        launcher = self.home/'venv/bin/maven-team'
        launcher.parent.mkdir(parents=True)
        launcher.touch()

    def abandon(self, reason='Original session lost before cleanup'):
        parser = argparse.ArgumentParser()
        close.register(parser.add_subparsers())
        ns = parser.parse_args(['abandon', '--directory', str(self.d), '--reason', reason])
        return ns.run(ns)

    def test_upgrade_preserves_lost_history_and_retirement_releases_only_the_number(self):
        from tools.address_local import worker_state
        from tools.fleet_cutover import legacy_case_review
        self.lost_history()
        before = self.task_data()
        def pins():
            return {p: p.read_bytes() for p in self.d.iterdir() if p.is_file()}
        original = pins()
        with legacy_case_review(self.home, [self.d]) as review:
            self.assertIn(self.child, review[0])
            self.assertIn('still incomplete', review[0])
        self.assertEqual(self.held(), 'incomplete')
        self.assertFalse(self.receipt.exists())
        self.assertEqual(pins(), original)
        # An existing installation has the original partial unique index.
        with closing(sqlite3.connect(self.home/'runtime/addressing.sqlite3')) as db:
            db.execute('DROP INDEX held_number')
            db.execute("CREATE UNIQUE INDEX held_number ON workers(machine,project,number) WHERE state != 'closed'")
        result = self.abandon()
        self.assertEqual(set(self.leases.call_args.args[1]), {self.s, self.child})
        self.assertEqual(self.held(), 'abandoned')
        self.assertFalse(result['reconciled'])
        self.assertEqual(read_private(self.receipt)['reason'], 'Original session lost before cleanup')
        self.assertEqual(self.invoke()['status'], 'incomplete')
        self.assertEqual(self.task_data(), before)
        self.assertEqual(pins(), original)
        self.removed.assert_not_called()
        with legacy_case_review(self.home, []) as review:
            self.assertEqual(review, [])
        self.assertEqual(worker_number(self.home, 'machine', self.p, uid(), occupied=[1]), 2)
        self.assertEqual(worker_number(self.home, 'machine', self.p, uid(), occupied=[]), 1)
        self.assertEqual(self.abandon(), result)
        self.assertEqual(worker_number(self.home, 'machine', self.p, uid(), occupied=[]), 3)
        for state in ('active','closed'):
            with self.assertRaises(ValueError):
                worker_state(self.home, 'machine', self.p, self.a, self.s, state)

    def test_stop_proof_refuses_live_unverified_or_partial_history(self):
        from tools.fleet_cutover import legacy_case_review
        self.lost_history()
        def refused():
            with self.assertRaisesRegex(ValueError, 'not verified'), legacy_case_review(self.home, [self.d]):
                self.fail('unsafe upgrade')
            with self.assertRaises(ValueError):
                self.abandon()
            self.assertEqual(self.held(), 'incomplete')
            self.assertFalse(self.receipt.exists())
        self.terminal = 'live'
        refused()
        self.terminal = 'finished'
        self.leases.side_effect = close.Incomplete('child held')
        refused()
        self.leases.side_effect = None
        self.artifacts.mkdir()
        refused()
        self.artifacts.rmdir()
        with patch('tools.team_exit.active_holds', return_value=('issuer',)):
            refused()
        file = self.d / 'close-evidence.json'
        snapshot = read_private(file)
        old = snapshot['untrusted_evidence']['transcript']
        snapshot['untrusted_evidence']['transcript'] = {k:v for k,v in old.items() if k.startswith(self.s)}
        snapshot['review_template']['evidence_sha256'] = digest(snapshot['untrusted_evidence'])
        write_json(file, snapshot)
        refused()
        snapshot['untrusted_evidence']['transcript'] = old
        write_json(file, snapshot)
        refused()
        snapshot['review_template']['evidence_sha256'] = digest(snapshot['untrusted_evidence'])
        write_json(file, snapshot)
        (self.d/'journal.jsonl').write_bytes((self.d/'journal.jsonl').read_bytes() + b' ')
        refused()

    def test_abandon_recovers_receipt_before_release_without_cleanup_or_overwrite(self):
        self.lost_history()
        with patch('tools.address_local._abandon_worker', side_effect=sqlite3.OperationalError), self.assertRaises(sqlite3.OperationalError):
            self.abandon()
        receipt = self.receipt.read_bytes()
        self.assertEqual(self.held(), 'incomplete')
        with self.assertRaises(ValueError):
            self.abandon('Replacement reason')
        self.leases.side_effect = close.Incomplete('unverified')
        with self.assertRaises(ValueError):
            self.abandon()
        self.assertEqual(self.held(), 'incomplete')
        self.leases.side_effect = None
        self.assertEqual(self.abandon()['status'], 'abandoned')
        self.assertEqual(receipt, self.receipt.read_bytes())

    def held(self):
        with closing(sqlite3.connect(self.home/'runtime'/'addressing.sqlite3')) as db:
            return db.execute('select state from workers where session=?',(self.s,)).fetchone()[0]

    def routine(self, *, shortcut=False, read_only=False, bootstrap=False):
        self.child_file.unlink()
        work = close.team_work
        if read_only:
            self.report.update(outputs=[], actions=[], summary='Inspected the deliverable.')
            case.private_write(self.d, 'report.json', self.report)
            lines(self.d/'journal.jsonl', [])
        if bootstrap:
            self.m['worker_omp'] = '/fixture/bin/omp'
            close.team_launch._launch_intent(self.d, self.m, ['--session-id', self.s])
        self.m.update(state='ready', fleet_launch=True, start_acknowledged=True,
                      native_identity={'pid': 123, 'start': 'generation', 'instance': uid()})
        hello = case.private_read(self.d, 'hello.json')
        hello['resolved_clis'] = {v: '/bin/' + v for v in work.required_clis(self.m)}
        case.private_write(self.d, 'hello.json', hello)
        sha = hashlib.sha256((self.d / 'report.json').read_bytes()).hexdigest()
        case.private_create(self.d, work.REPORT_RECEIPT, work._receipt(self.m, sha))
        with case.exit_case(self.d) as (_, task_pin, _):
            target = {key: self.m[key] for key in (*work.IDS, 'machine', 'profile', 'terminal',
                                                   'terminal_created_at', 'session_file', 'name')}
        target.update(pid=123, start='generation', launch_id=None, report_sha256=sha, context_call_id='context')
        request = dict(id=uid(), target=target, task_sha256=task_pin, phase='attempted', hold_revision=0,
                       nothing_pending=True, settled_turn=3)
        self.m.update(exit_request=request)
        case.save_case(self.d, self.m)
        suffix = ' --directory ' + ('"$MAVEN_TEAM_DIRECTORY"' if bootstrap else shlex.quote(str(self.d)))
        self.rows = self.rows[:4]
        if bootstrap:
            proof = {'status': 'consulted', 'team_role': 'worker', 'project_id': self.p,
                     'root_sha256': hashlib.sha256(str(self.root).encode()).hexdigest()}
            self.rows[2:] = [message('callsign', 'user', self.m['launch_argv'][-2]),
                             message('bootstrap', 'user', "<system-reminder>\nToday: 2026-12-16; current working directory: '"
                                     + str(self.root) + "'. Do not repeat this information in your reply.\n</system-reminder>\n"
                                     + self.m['launch_argv'][-1]),
                             {'type':'credential_pin', 'provider':'offline-fixture', 'hash':'e' * 64},
                             call('context', 'bash', command='mcp__maven_context ' + shlex.quote(str(self.root)) + ' --view receipt'),
                             {'type':'custom', 'customType':'tool_execution_start',
                              'data':{'toolCallId':'context', 'toolName':'bash'}},
                             result('context', 'bash', json.dumps(proof))]
        def command(key, args, reply):
            self.rows.extend([call(key, 'bash', command='maven-fleet ' + args), result(key, 'bash', json.dumps(reply))])
        command('hello', 'hello --wait-ready' + suffix, {'status': 'ready', **{k: hello[k] for k in (*work.IDS, 'resolved_clis')}})
        if bootstrap:
            self.rows[-1]['message']['content'][0]['text'] += '\n\n[took 4.52s]'
            self.rows += [call('brief', 'read', path=str(self.d/'brief.md')), result('brief', 'read', 'Synthetic brief')]
        if read_only:
            self.rows += [call('inspect', 'read', path='deliverable'), result('inspect', 'read', 'delivered')]
        else:
            self.rows += [call('produce', 'write', path='deliverable', content='delivered'), self.child_rows[-1]]
        if shortcut:
            submission = ' --summary ' + shlex.quote(self.report['summary']) + ('' if read_only else ' --output deliverable')
        else:
            if not read_only:
                command('journal', 'journal' + suffix + " <<'JSON'\n" + json.dumps(self.event) + '\nJSON',
                        {'status': 'journaled', 'event_id': self.event['event_id']})
            submission = " <<'JSON'\n" + json.dumps(self.report) + '\nJSON'
        command('report', 'report' + suffix + submission, {'status': 'reported', 'verdict': 'complete'})
        if bootstrap:
            self.rows += [message('reported', 'assistant', self.report['summary'] + f'\n\nMAVEN · {self.p}: no local change.'),
                          message('request', 'user', f'[collective] message from peer `demo-mac-leader` to you (`{self.m["name"]}`):\n\n'
                                  f'Confirm exit request {request["id"]}.\n\nReply with the `peer_send` tool addressed to '
                                  '`demo-mac-leader` if a response is useful. 3 relay hops remain in this chain.')]
        command('settled', 'ready-to-exit' + suffix + ' --request-id ' + request['id'] + ' --nothing-pending',
                {'status': 'ready_to_exit', 'terminal': self.m['terminal'], 'request_id': request['id'], 'report_sha256': sha})
        if bootstrap:
            self.rows.append(message('idle', 'assistant', 'Ready to exit.'))
        lines(self.session, self.rows)

    def dispatch(self, **changes):
        expected = {k: self.m[k] for k in ('assignment_id', 'session_id', 'terminal', 'terminal_created_at', 'binding')}
        expected.update(launch_id=self.m.get('launch_id'), native_identity={'instance': self.m['native_identity']['instance']})
        return close.close_finished(self.d, expected | changes)

    def test_shadow_before_exit_is_provisional_and_does_not_change_worker_state(self):
        self.terminal = 'live'
        before = (self.d / 'manifest.json').read_bytes()
        self.output.unlink()
        shadow = self.invoke('--shadow')
        self.assertEqual(shadow['status'], 'shadow', shadow)
        self.assertEqual(shadow['phase'], 'before_exit')
        self.assertFalse(shadow['automatic_eligible'])
        self.assertTrue({'unpublished_report', 'changed_or_missing_output', 'owner_or_agent_interaction',
                         'child_session', 'exit_readiness'} <= set(shadow['exceptions']))
        self.assertNotIn('evidence_file', shadow)
        self.assertFalse((self.d/'close-evidence.json').exists())
        self.assertNotIn('Synthetic work', json.dumps(shadow))
        self.assertEqual((self.d / 'manifest.json').read_bytes(), before)
        self.assertEqual(self.held(), 'active')
        self.assertFalse(self.receipt.exists())
        self.leases.assert_not_called()
        self.removed.assert_not_called()
        self.terminal = 'finished'
        self.leases.side_effect = close.Incomplete('Lease held')
        self.assertEqual(self.invoke('--shadow')['status'], 'incomplete')
        self.assertEqual(self.held(), 'active')
        self.assertFalse((self.d/'close-evidence.json').exists())
        self.leases.side_effect = None
        stopped = self.invoke('--shadow')
        self.assertEqual(stopped['phase'], 'after_exit')
        review = read_private(Path(stopped['evidence_file']))['review_template']
        self.assertEqual(review['entries'][self.child + ':call:produce']['events'], [self.event['event_id']])
        self.assertEqual(review['entries'][self.s + ':message:owner']['disposition'], '')
        self.assertEqual(review['report_disposition'], '')
        self.assertEqual(review['output_disposition']['deliverable']['disposition'], '')

    def test_live_shadow_does_not_trust_readiness_from_a_previous_turn(self):
        self.routine()
        self.terminal = 'live'
        self.m['exit_request']['phase'] = 'ready'
        case.save_case(self.d, self.m)
        row = {'state': 'live', 'status': {'state': 'idle'}, 'turn': 3, 'foreground': {'pid': 123}}
        identity = dict(self.m['native_identity'], session_file=str(self.session))
        with (patch.object(close.team_launch, '_core'), patch.object(close.team_launch, '_observed', return_value=row),
              patch.object(close.team_launch, '_live_identity', return_value=identity)):
            preview = self.invoke('--shadow')
            self.assertEqual(preview['exceptions'], [], preview)
            self.assertFalse(preview['automatic_eligible'])
            row['turn'] += 1
            self.assertIn('exit_readiness', self.invoke('--shadow')['exceptions'])
        self.assertEqual(case.load_case(self.d)['exit_request'], self.m['exit_request'])
        self.assertFalse(self.receipt.exists())
        self.assertFalse((self.d/'close-evidence.json').exists())

    def test_orphan_tool_start_cannot_pass_as_session_metadata(self):
        self.routine(shortcut=True, bootstrap=True)
        lines(self.session, self.rows + [
            {'type':'custom', 'customType':'tool_execution_start',
             'data':{'toolCallId':'unobserved', 'toolName':'write'}},
            {'type':'custom', 'customType':'session_exit'}])
        review = self.invoke()
        self.assertIn('opaque_history', review['exceptions'])
        self.assertFalse(self.receipt.exists())

    def test_first_routine_close_generates_review_without_history(self):
        self.routine(shortcut=True, bootstrap=True)
        preview = self.invoke('--shadow')
        self.assertTrue(preview['automatic_eligible'], preview)
        self.assertFalse(self.receipt.exists())
        with patch.dict(os.environ, MAVEN_ROLE='worker'):
            self.assertFalse(self.invoke('--shadow')['automatic_eligible'])
            self.assertEqual(self.invoke()['status'], 'incomplete')
        pending = self.invoke()
        self.assertEqual(pending['status'], 'cleanup_pending', pending)
        self.assertEqual(pending['reviewer'], 'automatic')
        snapshot = read_private(Path(preview['evidence_file']))
        self.assertNotIn('offline-fixture', json.dumps(snapshot))
        review = snapshot['review_template']
        self.assertEqual(review['entries'][self.s + ':call:produce'],
                         {'disposition':'reported', 'events':[self.event['event_id']], 'decisions':[]})
        self.assertEqual(read_private(self.receipt)['review_sha256'], digest(review))
        self.assertTrue(self.session.exists())
        self.assertEqual(self.task_data()['state'], 'in_progress')
        self.assertNotEqual(self.held(), 'closed')
        self.artifacts.rmdir()
        self.session.unlink()
        self.assertEqual(self.invoke()['status'], 'closed')
        self.assertEqual(self.held(), 'closed')
        self.assertEqual(self.task_data()['team_close']['reviewer'], 'automatic')

    def test_explicit_review_remains_available_for_routine_json_publication(self):
        self.routine()
        preview = self.invoke('--shadow')
        self.assertTrue(preview['automatic_eligible'], preview)
        doc = read_private(Path(preview['evidence_file']))['review_template']
        write_json(self.review, doc)
        result = self.invoke('--review', str(self.review))
        self.assertEqual((result['status'], result['reviewer']), ('cleanup_pending', 'leader'))
        self.assertEqual(self.invoke('--shadow')['status'], 'incomplete')

    def test_close_finished_requires_exact_stopped_dispatch(self):
        self.routine(shortcut=True, read_only=True, bootstrap=True)
        before = (self.d/'manifest.json').read_bytes()
        self.terminal = 'live'
        self.assertIsNone(self.dispatch())
        self.terminal = 'absent'
        self.assertEqual(self.dispatch()['status'], 'incomplete')
        self.terminal = 'finished'
        for change in ({'native_identity': {'instance': uid()}}, {'terminal_created_at': 8}, {'binding': {}},
                       {'session_id': uid()}, {'launch_id': uid()}, {'terminal': 't2'}):
            self.assertEqual(self.dispatch(**change)['status'], 'incomplete')
        with patch.object(team_exit, 'active_holds', return_value=('issuer',)):
            self.assertIn('on hold', self.dispatch()['next_action'])
        self.assertFalse(self.receipt.exists())
        self.assertFalse((self.d/'close-evidence.json').exists())
        self.assertEqual((self.d/'manifest.json').read_bytes(), before)
        self.assertEqual(self.held(), 'active')
        self.leases.assert_not_called()
        result = self.dispatch()
        self.assertEqual(result['status'], 'cleanup_pending', result)
        self.assertEqual(result['reviewer'], 'automatic')
        self.assertEqual(read_private(self.receipt)['resolutions'], {})
        with patch.object(close, '_finish', side_effect=AssertionError('Cannot retry cleanup via first close')):
            self.assertIsNone(self.dispatch())
        self.removed.assert_not_called()

    def test_exception_review_prefills_only_corroborated_rows_and_rechecks_outputs(self):
        self.routine(shortcut=True)
        for extra in ([message('late', 'user', 'Please do one more thing.')],
                      [call('external', 'bash', command='unclassified'), result('external', 'bash', 'Success')],
                      [call('uncertain', 'read', path='deliverable')],
                      [call('other', 'read', path='deliverable'), result('other', 'read', 'delivered')]):
            lines(self.session, self.rows + extra)
            check = self.invoke('--shadow')
            self.assertFalse(check['automatic_eligible'], check)
            self.assertIn('activity_after_report', check['exceptions'])
        lines(self.session, self.rows + [message('late', 'user', 'I approve.')])
        self.output.write_bytes(b'unreviewed replacement')
        response = self.dispatch()
        self.assertEqual(response['status'], 'incomplete', response)
        self.assertIn('interaction_after_report', response['exceptions'])
        self.assertIn('changed_or_missing_output', response['exceptions'])
        self.assertIn('--review FILE', response['next_action'])
        evidence = read_private(Path(response['evidence_file']))
        doc = evidence['review_template']
        self.assertEqual(doc['entries'][self.s + ':message:late']['disposition'], '')
        self.assertEqual(doc['entries'][self.s + ':call:hello']['disposition'], 'nonmaterial')
        self.assertEqual(doc['output_disposition']['deliverable']['disposition'], '')
        self.assertEqual(self.held(), 'incomplete')
        self.assertFalse(self.receipt.exists())
        self.removed.assert_not_called()

    def test_report_shortcut_requires_literal_bound_submission_and_exact_written_bytes(self):
        self.routine(shortcut=True)
        command = self.rows[8]['message']['content'][0]['arguments']['command']
        for altered in (command.replace('Deliverable produced.', 'Not this summary.'),
                        command.replace('--output deliverable', '--output another'), command + '; true',
                        command.replace('--summary ', '--summary "$(other)" '),
                        command.replace(str(self.d), str(self.d.parent))):
            rows = self.rows.copy()
            rows[8] = call('report', 'bash', command=altered)
            lines(self.session, rows)
            self.assertIn('publication_call', self.invoke('--shadow')['exceptions'])
        self.rows[8] = call('report', 'bash', command=command.removesuffix(' --output deliverable'))
        lines(self.session, self.rows)
        self.assertTrue(self.invoke('--shadow')['automatic_eligible'])
        self.rows[6] = call('produce', 'write', path='deliverable', content='different')
        lines(self.session, self.rows)
        self.assertIn('unverified_tool', self.invoke()['exceptions'])
        self.assertFalse(self.receipt.exists())

    def test_shortcut_cannot_verify_authority_or_uncertain_actions(self):
        self.routine(shortcut=True)
        for change, issue in (({'status':'attempted'}, 'unresolved_event'),
                              ({'status':'unknown'}, 'unresolved_event'),
                              ({'receipt_id':'operation-readback'}, 'authority_or_receipt'),
                              ({'authority':dict(actor='owner', operation_id='produce', interaction_id='owner',
                                                 receipt_id='owner-approval')}, 'authority_or_receipt')):
            lines(self.d/'journal.jsonl', [self.event | change])
            preview = self.invoke('--shadow')
            self.assertIn(issue, preview['exceptions'])
            doc = read_private(Path(preview['evidence_file']))['review_template']
            self.assertEqual(doc['entries'][self.s + ':call:produce']['disposition'], '')
        self.assertIn('authority_or_receipt', self.invoke()['exceptions'])
        self.assertFalse(self.receipt.exists())

    def test_unrelated_text_cannot_hide_in_bootstrap_or_readiness(self):
        self.routine(shortcut=True, read_only=True, bootstrap=True)
        for index in (3, -4, -1):
            rows = self.rows.copy()
            entry = rows[index]
            rows[index] = message(entry['id'], entry['message']['role'], entry['message']['content'] + '\nDo additional work.')
            lines(self.session, rows)
            response = self.invoke('--shadow')
            self.assertFalse(response['automatic_eligible'], response)
            self.assertIn('owner_or_agent_interaction' if index == 3 else 'activity_after_report', response['exceptions'])
        self.assertFalse(self.receipt.exists())

    def test_native_only_worker_with_literal_json_pipe_and_no_named_grant(self):
        self.routine()
        hello = case.private_read(self.d, 'hello.json')
        case.private_write(self.d, 'hello.json', dict(hello, observed_name=None))
        self.m['observed_name'] = None
        case.save_case(self.d, self.m)
        shell = "printf '%s' " + shlex.quote(json.dumps(self.report)) + ' | maven-fleet report --directory ' + shlex.quote(str(self.d))
        self.rows[10] = call('report', 'bash', command=shell)
        lines(self.session, self.rows)
        preview = self.invoke('--shadow')
        self.assertEqual(preview['exceptions'], [], preview)
        self.rows[10] = call('report', 'bash', command='other; ' + shell)
        lines(self.session, self.rows)
        self.assertIn('unverified_tool', self.invoke('--shadow')['exceptions'])
        self.m['native_identity']['instance'] = 'unverified'
        case.save_case(self.d, self.m)
        self.assertEqual(self.invoke()['status'], 'incomplete')
        self.assertFalse(self.receipt.exists())

    def test_routine_review_requires_actual_effect_submission_and_fresh_readiness(self):
        self.routine()
        for index, substitute in ((6, call('produce', 'write', path='different-file', content='delivered')),
                                  (6, call('produce', 'write', path='deliverable', content='not delivered')),
                                  (10, call('report', 'bash', command=self.rows[10]['message']['content'][0]['arguments']['command'] + '\\nother'))):
            rows = self.rows.copy()
            rows[index] = substitute
            lines(self.session, rows)
            self.assertIn('unverified_tool', self.invoke('--shadow')['exceptions'])
        lines(self.session, self.rows)
        self.m['exit_request']['hold_revision'] = 9
        case.save_case(self.d, self.m)
        self.assertIn('exit_readiness', self.invoke('--shadow')['exceptions'])
        self.assertFalse(self.receipt.exists())

    def test_failed_replacement_review_does_not_reauthorize_original_cleanup(self):
        self.prepare()
        review = read_private(self.review)
        review['evidence_sha256'] = '0' * 64
        write_json(self.review, review)
        self.assertEqual(self.invoke('--review', str(self.review))['status'], 'incomplete')
        self.assertIn('not accepted', self.invoke()['next_action'])
        self.assertTrue(self.session.exists())
        self.removed.assert_not_called()

    def test_titled_omp_session_pins_change_log_without_treating_it_as_a_child(self):
        self.rows[0].update(title='Synthetic title', updatedAt=1234, pad='')
        lines(self.session, self.rows)
        journal = self.artifacts / 'changes.jsonl'
        lines(journal, [{'type':'change','path':'fixture'}, {'type':'change','path':'another'}])
        self.prepare()
        receipt = read_private(self.receipt)
        relative = str(journal.relative_to(self.d))
        self.assertEqual(receipt['native'][relative], hashlib.sha256(journal.read_bytes()).hexdigest())
        self.assertEqual(set(receipt['sessions']), {self.s, self.child})
        lines(journal, [{'type':'change','path':'altered'}])
        self.assertIn('changed since review', self.invoke()['next_action'])
        self.assertTrue(self.d.exists())

    def test_change_metadata_cannot_substitute_for_a_reported_child(self):
        self.child_file.unlink()
        self.rows[-3] = call('delegation','task',name='changes')
        self.rows[-2] = result('delegation','task','Finished',details={'results':[{'id':'changes'}]})
        lines(self.session, self.rows)
        sidecar = self.artifacts / 'changes.jsonl'
        lines(sidecar, [{'type':'change','path':'fixture'}])
        self.assertIn('child transcript', self.invoke()['next_action'])
        lines(sidecar, self.child_rows)
        self.prepare()
        self.assertEqual(read_private(self.receipt)['sessions'][self.child], str(sidecar))

    def test_lease_header_and_child_evidence_no_reasoning(self):
        review = self.review_doc()
        data = read_private(self.d/'close-evidence.json')['untrusted_evidence']
        self.assertNotIn('omitted-synthetic-marker',json.dumps(data))
        self.assertEqual(data['transcript'][self.child+':call:produce']['result']['text'],['Created the deliverable.'])
        self.assertIn(self.s+':message:owner',review['entries'])
        self.assertIn(self.child,self.leases.call_args.args[1])
        self.child_rows[0]['parentSession'] = '/unrelated/session.jsonl'
        lines(self.child_file,self.child_rows)
        self.assertEqual(self.invoke()['status'],'incomplete')
        self.assertFalse(self.receipt.exists())
        self.assertEqual(self.held(),'incomplete')
        self.assertTrue(self.child_file.exists())

    def test_clean_close_retains_domain_and_concurrent_task_edit_and_retries(self):
        self.prepare()
        self.review.unlink()  # independent durable cleanup receipt
        self.assertTrue(self.d.exists())
        self.assertNotEqual(self.held(),'closed')
        with case.case_lock(self.d.parent), case.case_lock(self.d), self.assertRaisesRegex(ValueError, 'cleanup'):
            close.verify_stopped_session(self.d, self.m)
        self.write_record('task',self.a,{**self.task_data(),'title':'Edited concurrently','owner_note':'Preserve me'})
        self.native_delete()
        self.assertEqual(self.invoke()['status'],'closed')
        data = self.task_data()
        self.assertEqual((data['state'],data['title'],data['owner_note']),('completed','Edited concurrently','Preserve me'))
        self.assertEqual(data['team_close']['observed_name'],self.m['name'])
        self.assertFalse(self.d.exists())
        self.assertEqual(self.output.read_bytes(),b'delivered')
        self.assertEqual(read_private(self.receipt)['phase'],'closed')
        self.assertEqual(self.held(),'closed')
        self.assertEqual(self.invoke()['status'],'closed')
        self.removed.assert_called_once()
        self.assertEqual(worker_number(self.home,'machine',self.p,uid(),session=uid(),occupied=[]),1)

    def test_two_merged_outputs_out_of_nineteen_keep_separate_reported_and_observed_hashes(self):
        expected = self.event['outputs'][0]['sha256']
        paths = [self.output] + [self.root/f'output-{n}' for n in range(1,19)]
        for path in paths[1:]:
            path.write_bytes(self.output.read_bytes())
        self.report['outputs'] = [{'path':p.name, 'sha256':expected} for p in paths]
        case.private_write(self.d, 'report.json', self.report)
        original_report = (self.d/'report.json').read_bytes()
        for p in paths[:2]:
            p.write_bytes(p.name.encode())
        doc = self.review_doc()
        dispositions = doc['output_disposition']
        self.assertEqual(set(dispositions), {p.name for p in paths[:2]})
        for p in paths[:2]:
            self.assertEqual(dispositions[p.name]['current_sha256'], hashlib.sha256(p.name.encode()).hexdigest())
            dispositions[p.name].update(disposition='superseded_by_leader', reason='Leader merged the worker draft.')
        write_json(self.review, doc)
        paths[0].write_bytes(b'another revision')
        self.assertIn('stale', self.invoke('--review',str(self.review))['next_action'])
        paths[0].write_bytes(paths[0].name.encode())
        self.assertEqual(self.invoke('--review',str(self.review))['status'], 'cleanup_pending')
        self.assertEqual(original_report, (self.d/'report.json').read_bytes())
        self.native_delete()
        paths[0].write_bytes(b'unreviewed')
        self.assertEqual(self.invoke()['status'], 'incomplete')
        paths[0].write_bytes(paths[0].name.encode())
        self.assertEqual(self.invoke()['status'], 'closed')
        receipt = read_private(self.receipt)
        self.assertEqual(receipt['output_disposition'], {p:{**v,'reported_sha256':expected} for p,v in dispositions.items()})
        self.assertEqual(receipt['retained'], {str(p):hashlib.sha256(p.read_bytes()).hexdigest() for p in paths})

    def test_missing_output_records_absence_not_verified_bytes_and_checks_returned_path(self):
        self.output.unlink()
        doc = self.review_doc()
        row = doc['output_disposition'][self.output.name]
        self.assertIsNone(row['current_sha256'])
        for label, sha, reason in [('superseded_by_leader',None,'no file'), ('missing','0'*64,'no file'), ('missing',None,'')]:
            row.update(disposition=label, current_sha256=sha, reason=reason)
            write_json(self.review,doc)
            self.assertEqual(self.invoke('--review',str(self.review))['status'], 'incomplete')
            self.assertFalse(self.receipt.exists())
        row.update(disposition='missing',current_sha256=None,reason='No copy available at handback review.')
        write_json(self.review, doc)
        self.assertEqual(self.invoke('--review',str(self.review))['status'], 'cleanup_pending')
        self.output.write_bytes(b'returned')
        self.assertIn('returned', self.invoke()['next_action'])
        self.assertEqual(self.output.read_bytes(), b'returned')
        self.output.rename(self.scratch/'preserved-returned')
        self.native_delete()
        self.assertEqual(self.invoke()['status'], 'closed')
        receipt = read_private(self.receipt)
        self.assertNotIn(str(self.output), receipt['retained'])
        self.assertEqual(receipt['output_disposition'][self.output.name]['reported_sha256'], self.event['outputs'][0]['sha256'])

    def test_dangling_link_and_directory_do_not_qualify_as_missing_outputs(self):
        self.output.unlink()
        self.output.symlink_to(self.root/'absent')
        self.assertNotIn('evidence_file', self.invoke())
        self.output.unlink()
        self.output.mkdir()
        self.assertIn('non-regular', self.invoke()['next_action'])
        self.assertFalse(self.receipt.exists())

    def test_independent_completion_preserves_results_after_explicit_testimony_review(self):
        original = {**self.task_data(), 'state':'completed', 'results':['Verified by leader']}
        self.write_record('task', self.a, original)
        self.assertEqual(self.invoke('--resumable','--reason','test','--next-step','retry')['status'], 'incomplete')
        review = self.review_doc()
        review['report_disposition'] = ''
        write_json(self.review, review)
        self.assertIn('accept_as_testimony', self.invoke('--review', str(self.review))['next_action'])
        self.assertEqual(self.task_data(), original)
        self.assertFalse(self.receipt.exists())
        review['report_disposition'] = 'accept_as_testimony'
        write_json(self.review, review)
        self.assertEqual(self.invoke('--review', str(self.review))['status'], 'cleanup_pending')
        self.assertEqual(self.task_data(), original)
        proof = read_private(self.receipt)['report_publication']
        self.assertEqual((proof['status'], proof['disposition'], proof['sha256']),
                         ('unverified', 'accept_as_testimony', hashlib.sha256((self.d/'report.json').read_bytes()).hexdigest()))
        self.native_delete()
        self.assertEqual(self.invoke()['status'], 'closed')
        data = self.task_data()
        self.assertEqual(data.pop('team_close')['session_id'], self.s)
        self.assertEqual(data, original)
        self.assertEqual(self.invoke()['status'], 'closed')

    def question_review(self, *questions, publish=True):
        self.report['open_questions'] = list(questions)
        case.private_write(self.d, 'report.json', self.report)
        if publish:
            sha = hashlib.sha256((self.d/'report.json').read_bytes()).hexdigest()
            case.private_create(self.d, close.team_work.REPORT_RECEIPT, close.team_work._receipt(self.m, sha))
        return self.review_doc()

    def settlement(self, ident):
        with self.app.local(self.root, project_id=self.p) as store:
            pin = digest(store.lookup(ident, store.inventory()['token']))
        return {'disposition':'settled_by_leader', 'reason':'The later local record resolves this question.',
                'record_id':ident, 'entry_sha256':pin}

    def test_settled_outcome_preserves_question_and_does_not_imply_authority(self):
        review = self.question_review('Which handoffs were approved?', 'Who owns the remaining work?')
        outcome, follow = uid(), uid()
        self.write_record('outcome', outcome, {'title':'Handoffs reviewed', 'occurred_on':date.today().isoformat(),
                                               'observed':'The approved handoffs were queued, not executed.'})
        self.write_record('task', self.a, {**self.task_data(), 'state':'completed', 'results':[outcome]})
        self.write_record('task', follow, {'state':'open', 'title':'Remaining work', 'added_on':'2026-12-01'})
        review['followups'] = {'0':self.settlement(outcome), '1':follow}
        shadow = self.invoke('--shadow')
        self.assertIn('followup_required', shadow['exceptions'])
        self.assertFalse(shadow['automatic_eligible'])
        self.assertEqual(read_private(Path(shadow['evidence_file']))['review_template']['followups'], {'0':'', '1':''})
        write_json(self.review, review)
        self.assertEqual(self.invoke('--review', str(self.review))['status'], 'cleanup_pending')
        self.native_delete()
        self.assertEqual(self.invoke()['status'], 'closed')
        receipt = read_private(self.receipt)
        self.assertEqual(receipt['followups'][0], {**review['followups']['0'], 'question_sha256':digest(self.report['open_questions'][0])})
        self.assertEqual(receipt['followups'][1]['record_id'], follow)
        self.assertEqual(receipt['decisions'], {})
        self.assertEqual(self.task_data()['results'], [outcome])

    def test_settlement_requires_published_report_and_later_substantive_evidence(self):
        ident = uid()
        decision = {'title':'Output reviewed', 'state':'accepted', 'rationale':'Keep the local copy.'}
        self.write_record('decision', ident, decision)
        review = self.question_review('Which copy?', publish=False)
        review['followups']['0'] = self.settlement(ident)
        write_json(self.review, review)
        self.assertIn('publication receipt', self.invoke('--review', str(self.review))['next_action'])
        review = self.question_review('Which copy?')
        review['followups']['0'] = self.settlement(ident)
        write_json(self.review, review)
        self.assertIn('after verified report publication', self.invoke('--review', str(self.review))['next_action'])
        task = {'title':'Review copy', 'added_on':'2026-12-01', 'state':'completed'}
        for kind, data in [('decision', {**decision, 'state':'proposed'}),
                           ('outcome', {'title':'Earlier choice', 'occurred_on':(date.today()-timedelta(days=1)).isoformat(),
                                        'observed':'Kept an earlier copy.'}),
                           ('task', {**task, 'state':'blocked', 'results':'Pending review'}),
                           ('task', task), ('task', {**task, 'results':['   ']}), ('task', {**task, 'results':True})]:
            with self.subTest(data=data):
                ident = uid()
                self.write_record(kind, ident, data)
                review['followups']['0'] = self.settlement(ident)
                write_json(self.review, review)
                self.assertEqual(self.invoke('--review', str(self.review))['status'], 'incomplete')
                self.assertFalse(self.receipt.exists())
        self.removed.assert_not_called()

    def test_settlement_requires_independent_review_and_rechecks_decision_before_cleanup(self):
        review = self.question_review('Which copy?')
        ident = uid()
        data = {'title':'Output reviewed', 'state':'accepted', 'rationale':'Keep the local copy.'}
        self.write_record('decision', ident, data)
        row = self.settlement(ident)
        for change in ({'disposition':'waived'}, {'reason':' '}, {'reason':'line\nbreak'}, {'entry_sha256':'0'*64},
                       {'record_id':uid()}, {'approval':True}):
            with self.subTest(change=change):
                review['followups']['0'] = {**row, **change}
                write_json(self.review, review)
                self.assertEqual(self.invoke('--review', str(self.review))['status'], 'incomplete')
                self.assertFalse(self.receipt.exists())
        review['followups']['0'] = row
        write_json(self.review, review)
        for env in ({'MAVEN_ROLE':'worker'}, {'HC_TERMINAL_ID':self.m['terminal']}):
            with patch.dict(os.environ, env):
                self.assertIn('independent leader', self.invoke('--review', str(self.review))['next_action'])
                self.assertFalse(self.receipt.exists())
        self.assertEqual(self.invoke('--review', str(self.review))['status'], 'cleanup_pending')
        self.write_record('decision', ident, {**data, 'rationale':'Changed after review'})
        self.assertIn('settlement record changed', self.invoke()['next_action'])
        self.assertTrue(self.session.exists())
        self.removed.assert_not_called()

    def test_settlement_rechecks_publication_after_review(self):
        review = self.question_review('Verified?')
        ident = uid()
        self.write_record('task', ident, {'title':'Verify work', 'added_on':'2026-12-01',
                                          'state':'completed', 'results':'Verified the deliverable.'})
        review['followups']['0'] = self.settlement(ident)
        write_json(self.review, review)
        self.assertEqual(self.invoke('--review', str(self.review))['status'], 'cleanup_pending')
        self.native_delete()
        path = self.d / close.team_work.REPORT_RECEIPT
        stamp = path.stat().st_mtime_ns + 60_000_000_000
        os.utime(path, ns=(stamp, stamp))
        self.assertIn('publication times changed', self.invoke()['next_action'])
        self.removed.assert_not_called()
        self.assertNotIn('team_close', self.task_data())

    def interrupted_settlement(self):
        review = self.question_review('Verified?')
        completed = {**self.task_data(), 'state':'completed', 'results':['Verified the deliverable.']}
        self.write_record('task', self.a, completed)
        review['followups']['0'] = self.settlement(self.a)
        write_json(self.review, review)
        self.assertEqual(self.invoke('--review', str(self.review))['status'], 'cleanup_pending')
        self.native_delete()
        original = close._task
        def interrupt(app, m, marker=None, **kwargs):
            state = original(app, m, marker, **kwargs)
            if marker:
                raise OSError('Lost final response')
            return state
        with patch.object(close, '_task', side_effect=interrupt):
            self.assertEqual(self.invoke()['status'], 'incomplete')
        self.assertFalse(self.d.exists())
        self.assertEqual(self.task_data()['team_close']['session_id'], self.s)
        self.assertNotEqual(self.held(), 'closed')
        return completed

    def test_bound_task_settlement_recovers_own_marker(self):
        completed = self.interrupted_settlement()
        self.assertEqual(self.invoke()['status'], 'closed')
        checked = self.task_data()
        checked.pop('team_close')
        self.assertEqual(checked, completed)
        self.removed.assert_called_once()

    def test_bound_task_settlement_rejects_intervening_edit_retaining_marker(self):
        self.interrupted_settlement()
        self.write_record('task', self.a, {**self.task_data(), 'results':['Changed after close marker']})
        self.assertIn('changed settlement task', self.invoke()['next_action'])
        self.assertNotEqual(self.held(), 'closed')

    def partial_close(self, verdict, state):
        original = {**self.task_data(), 'state': state, 'results': 'Prior work retained'}
        self.write_record('task', self.a, original)
        self.report.update(verdict=verdict, summary='Required access unavailable; live checks not run.',
                           open_questions=['Who will verify the live configuration?'])
        case.private_write(self.d, 'report.json', self.report)
        self.assertIn('publication receipt', self.invoke()['next_action'])
        self.assertFalse(self.receipt.exists())
        sha = hashlib.sha256((self.d/'report.json').read_bytes()).hexdigest()
        case.private_create(self.d, close.team_work.REPORT_RECEIPT, close.team_work._receipt(self.m, sha))
        review = self.review_doc()
        write_json(self.review, review)
        self.assertIn('follow-up', self.invoke('--review', str(self.review))['next_action'])
        self.assertFalse(self.receipt.exists())
        self.assertTrue(self.session.exists())
        follow = uid()
        self.write_record('task', follow, {'title':'Verify configuration','state':'open','added_on':'2026-12-01'})
        review['followups']['0'] = follow
        write_json(self.review, review)
        self.assertEqual(self.invoke('--review', str(self.review))['status'], 'cleanup_pending')
        self.native_delete()
        closed = self.invoke()
        self.assertEqual((closed['status'], closed['verdict']), ('closed', verdict))
        self.assertEqual(self.invoke(), closed)
        receipt = read_private(self.receipt)
        self.assertEqual((receipt['verdict'], receipt['reason']), (verdict, self.report['summary']))
        self.assertEqual(receipt['followups'][0]['record_id'], follow)
        data = self.task_data()
        self.assertEqual(data.pop('team_close')['verdict'], verdict)
        self.assertEqual(data, original)
        self.assertFalse(self.d.exists())
        self.removed.assert_called_once()
        self.assertEqual(self.held(), 'closed')
        self.assertEqual(worker_number(self.home,'machine',self.p,uid(),session=uid(),occupied=[]), self.role_number)

    def test_legacy_addendum_retained_separately_through_checked_cleanup(self):
        work = close.team_work
        self.report.update(outputs=[],verdict='incomplete')
        case.private_write(self.d,'report.json',self.report)
        sha = hashlib.sha256((self.d/'report.json').read_bytes()).hexdigest()
        case.private_create(self.d,work.REPORT_RECEIPT,work._receipt(self.m,sha))
        add = work.read_evidence(self.d,self.m,preview_outputs=True)['output_addendum']
        case.private_create(self.d,work.OUTPUT_ADDENDUM,add)
        self.assertIn('leader acceptance', self.invoke()['next_action'])
        self.m.update(reviewed_outputs_sha256=digest(add))
        case.save_case(self.d,self.m)
        self.prepare()
        self.native_delete()
        self.assertEqual(self.invoke()['status'],'closed')
        receipt = read_private(self.receipt)
        self.assertEqual(receipt['report_publication']['sha256'],sha)
        self.assertEqual(receipt['output_addendum'],add)
        self.assertEqual(receipt['output_addendum_sha256'],digest(add))
        self.assertEqual(receipt['retained'][str(self.output)],self.event['outputs'][0]['sha256'])
        self.assertEqual(self.task_data()['state'],'in_progress')

    def test_blocked_publication_closes_worker_not_blocked_assignment(self):
        self.partial_close('blocked', 'blocked')

    def test_incomplete_publication_closes_worker_not_in_progress_assignment(self):
        self.partial_close('incomplete', 'in_progress')

    def test_conflicting_marker_cancellation_and_replacement_never_authorize_cleanup(self):
        original = self.task_data()
        for change in ({'state':'cancelled'}, {'state':'completed','team_close':{'session_id':uid()}},
                       {'state':'completed','team_assignment':{**original['team_assignment'], 'session_id':uid()}}):
            with self.subTest(change=change):
                self.write_record('task', self.a, {**original, **change})
                self.assertNotIn('evidence_file', self.invoke())
                self.assertTrue(self.session.exists())
                self.assertFalse(self.receipt.exists())
        self.write_record('task', self.a, original)
        self.prepare()
        self.write_record('task', self.a, {**original, 'state':'cancelled'})
        self.assertEqual(self.invoke()['status'], 'incomplete')
        self.assertTrue(self.session.exists())
        self.removed.assert_not_called()

    def test_report_with_broken_receipt_cannot_be_reviewed_as_legacy(self):
        case.private_create(self.d, close.team_work.REPORT_RECEIPT, {'assignment_id': uid()})
        self.assertEqual(self.invoke()['status'], 'incomplete')
        self.assertFalse((self.d/'close-evidence.json').exists())
        self.assertFalse(self.receipt.exists())
        self.assertTrue(self.session.exists())

    def test_unrecognized_artifact_extension_cannot_hide_a_child_lease(self):
        alias = self.artifacts / 'renamed.log'
        lines(alias, self.child_rows)
        result = self.invoke()
        self.assertEqual(result['status'], 'incomplete')
        self.assertIn('child transcript', result['next_action'])
        self.assertFalse(self.receipt.exists())
        self.assertTrue(alias.is_file())

    def test_unreviewed_directories_private_links_and_altered_receipts_are_preserved(self):
        self.prepare()
        extra = self.artifacts / 'unknown'
        extra.mkdir(mode=0o700)
        self.assertEqual(self.invoke()['status'], 'incomplete')
        extra.rmdir()
        alias = self.scratch / 'also-private'
        os.link(self.child_file, alias)
        self.assertEqual(self.invoke()['status'], 'incomplete')
        alias.unlink()
        self.assertEqual(self.invoke()['status'], 'cleanup_pending')
        receipt = read_private(self.receipt)
        receipt['sessions'].pop(self.child)
        write_json(self.receipt, receipt)
        self.native_delete()
        self.assertEqual(self.invoke()['status'], 'incomplete')
        self.assertTrue(self.d.exists())
        self.assertNotIn('team_close', self.task_data())
        self.removed.assert_not_called()

    def agy_ready_then_stopped(self, *, routine=False):
        from tools import fleet_agy, fleet_agy_history as history
        self.native_delete()
        self.publish_gate.unlink()
        self.session.parent.rmdir()
        native = uid()
        self.enterContext(patch.dict(os.environ, HOME=str(self.scratch)))
        brain = self.scratch / '.gemini/antigravity-cli/brain'
        path = brain / native / '.system_generated/logs/transcript.jsonl'
        path.parent.mkdir(mode=0o700, parents=True)
        lines(path, [{'opaque': 'retained'}])
        route = dict(harness='agy', profile='default', id='private', model='local', effort=None,
                     executable='/fixture/bin/agy', provider='fixture', account='a', pool='p', proof='b' * 64)
        self.m.update(route=route, fleet_launch=True, launch_id=uid(), start_acknowledged=True,
                      required_clis=close.team_launch.staged_clis([], agy=True), observed_name=None,
                      native_identity={'pid': 45, 'start': 'private', 'instance': uid()}, conversation_id=native,
                      session_dir=str(brain), session_file=str(path), agy_token='synthetic',
                      agy_environment={'HOME':str(self.scratch)})
        case.save_case(self.d, self.m)
        self.write_record('task', self.a, {**self.task_data(), 'team_assignment': case._task_identity(self.d, self.m),
                                           'state': 'completed' if routine else 'in_progress'})
        hello = case.private_read(self.d, 'hello.json')
        hello.update(conversation_id=native, session_file=str(path), observed_name=None,
                     resolved_clis={k:'/fixture/bin/' + k for k in self.m['required_clis']})
        case.private_write(self.d, 'hello.json', hello)
        def emit(kind, **fields):
            history.record(self.d, self.m, dict(cwd=str(self.root), conversationId=native, rootConversationId=native,
                           transcriptPath=str(path), hookEventName=kind, **fields))
        work = close.team_work
        sha = hashlib.sha256((self.d / 'report.json').read_bytes()).hexdigest()
        case.private_create(self.d, work.REPORT_RECEIPT, work._receipt(self.m, sha))
        target = {key: self.m[key] for key in (*work.IDS, 'terminal', 'terminal_created_at', 'name', 'machine',
                                               'profile', 'session_file', 'launch_id', 'conversation_id')}
        target.update(report_sha256=sha, context_call_id='context', pid=45, start='private')
        with case.exit_case(self.d) as (_, pin, _):
            request = dict(id=uid(), phase='ready', settled_turn=2, nothing_pending=True, target=target,
                           hold_revision=0, task_sha256=pin)
        self.m['exit_request'] = request
        case.save_case(self.d, self.m)
        emit('SessionStart')
        def tool(step, ident, name, args, reply):
            spec = dict(id=ident, name=name, args=args)
            emit('PreToolUse', toolCall=spec, stepIdx=step)
            emit('PostToolUse', toolCall=spec, stepIdx=step, result=reply)

        def command(step, ident, verb, flags, reply):
            args = {'CommandLine': f'maven-fleet {verb} --directory "$MAVEN_TEAM_DIRECTORY"' + flags,
                    'IsDaemon': False, 'toolSummary': 'Worker handback'}
            tool(step, ident, 'run_command', args, 'Command exited with code 0.\n\nCommand output:\n' + json.dumps(reply))

        tool(0, 'context', 'mcp_maven_maven_context', {'cwd': str(self.root), 'toolSummary': 'Load context'},
             json.dumps({'status': 'consulted', 'team_role': 'worker', 'active': {'project_id': self.p, 'root': str(self.root)}}))
        proof = {}
        if routine:
            command(1, 'hello', 'hello --wait-ready', '', {'status': 'ready', **{k: hello[k] for k in (*work.IDS, 'resolved_clis')}})
            tool(2, 'brief', 'read_file', {'Path': str(self.d/'brief.md')}, 'Synthetic brief')
            tool(3, 'produce', 'write_file', {'Path': 'deliverable', 'Content': 'delivered'}, 'Written')
            command(4, 'report', 'report', " --summary 'Deliverable produced.' --output deliverable",
                    {'status': 'reported', 'verdict': 'complete'})
            emit('Stop', fullyIdle=True)
            command(5, 'settled', 'ready-to-exit', ' --request-id ' + request['id'] + ' --nothing-pending',
                    {'status':'ready_to_exit', 'request_id': request['id'], 'terminal': self.m['terminal'], 'report_sha256':sha})
            proof['routine_handback'] = {'request_id': request['id'], 'settled_turn': 2,
                                         'intent': digest(['handback', str(self.d), target])}
        else:
            tool(1, 'produce', 'write_file', {'path':'deliverable'}, 'Written')
        emit('Stop', fullyIdle=True)
        case.private_create(self.d, fleet_agy._record_name(self.m),
                            dict(launch_id=self.m['launch_id'], session_id=self.s, terminal=self.m['terminal'],
                                 terminal_created_at=self.m['terminal_created_at'],
                                 token_sha256=hashlib.sha256(b'synthetic').hexdigest(), closed=True,
                                 identity=self.m['native_identity'], native={}, conversation_id=native,
                                 history_sha256=hashlib.sha256((self.d/history.CHECKPOINT).read_bytes()).hexdigest(), **proof))
        return native, path

    def test_agy_manual_ready_retirement_never_requires_or_creates_omp_key_attempt(self):
        from tools import fleet_agy_history as history
        native, path = self.agy_ready_then_stopped()
        with patch.object(history, '_inventory', return_value={native:'idle'}), patch.object(history, '_tree'):
            self.assertIn('evidence_file', self.invoke())
            stopped = case.load_case(self.d)
            case.save_case(self.d, {**stopped, 'exit_request': {**stopped['exit_request'], 'phase':'requested'}})
            with self.assertRaises(ValueError):
                self.abandon()
            case.save_case(self.d, stopped)
            self.assertEqual(self.abandon()['status'], 'abandoned')
        self.assertEqual(case.load_case(self.d)['exit_request']['phase'], 'ready')
        self.assertTrue(path.is_file())
        self.assertNotIn('team_close', self.task_data())
        self.removed.assert_not_called()

    def test_agy_routine_handback_keeps_native_deletion_separate(self):
        from tools import fleet_agy, fleet_agy_history as history
        native, path = self.agy_ready_then_stopped(routine=True)
        name = fleet_agy._record_name(self.m)
        proof = case.private_read(self.d, name)
        with (patch.object(history, '_inventory', return_value={native:'idle'}), patch.object(history, '_tree'),
              patch.object(close.fleet_cleanup, 'remove', side_effect=AssertionError('OMP cleanup is inapplicable'))):
            for change in ({'request_id':uid()}, {'intent':'f'*64}, {'settled_turn':3}):
                case.private_write(self.d, name, {**proof, 'routine_handback': proof['routine_handback'] | change})
                self.assertIn('opaque_history', self.invoke('--shadow')['exceptions'])
            case.private_write(self.d, name, proof)
            result = self.dispatch()
            self.assertEqual(result['status'], 'cleanup_pending', result)
            self.assertEqual(result['reviewer'], 'automatic')
            self.assertIn('separate owner approval', result['next_action'])
            self.assertIn('--dry-run ' + native, result['next_action'])
            self.assertTrue(path.is_file())
            self.assertTrue(self.d.exists())
            self.assertEqual(read_private(self.receipt)['resolutions'][native + ':call:produce']['events'],
                             [self.event['event_id']])
            self.removed.assert_not_called()

    def test_agy_incomplete_input_evidence_needs_review_and_retains_external_native_transcripts(self):
        from tools import fleet_agy_history as history
        native, path = self.agy_ready_then_stopped()
        with (patch.object(history, '_inventory', return_value={native:'idle'}) as inventory,
              patch.object(history, '_tree'),
              patch.object(close.fleet_cleanup, 'remove', side_effect=AssertionError('OMP cleanup is inapplicable'))):
            shadow = self.invoke('--shadow')
            self.assertEqual(shadow['status'], 'shadow', shadow)
            self.assertFalse(shadow['automatic_eligible'])
            evidence = self.invoke()
            self.assertEqual(evidence['status'], 'incomplete')
            review = read_private(Path(evidence['evidence_file']))['review_template']
            review['entries'][native + ':call:context']['disposition'] = 'nonmaterial'
            review['entries'][native + ':call:produce'].update(disposition='reported', events=[self.event['event_id']])
            write_json(self.review, review)
            result = self.invoke('--review', str(self.review))
            self.assertEqual(result['status'], 'cleanup_pending', result)
            self.assertIn('--dry-run ' + native, result['next_action'])
            personal = uid()
            inventory.return_value = {native:'active', personal:'idle'}
            self.assertEqual(self.invoke()['status'], 'incomplete')
            inventory.return_value = {personal:'idle'}
            with patch.dict(os.environ, HOME=str(self.home)):
                self.assertEqual(self.invoke()['status'], 'incomplete')
            self.assertEqual(self.invoke()['status'], 'closed')
        self.assertTrue(path.is_file())
        self.assertEqual(read_private(self.receipt)['sessions'], {native:str(path)})
        self.assertFalse(self.d.exists())
        self.assertEqual(self.output.read_bytes(), b'delivered')

    def test_hold_after_review_stops_cleanup_and_survives_purge_without_rewriting_receipt(self):
        self.prepare()
        parser = argparse.ArgumentParser()
        team_exit.register(parser.add_subparsers(dest='command'))
        def exit_command(*flags):
            args = parser.parse_args(['exit', '--directory', str(self.d), *flags])
            return args.run(args)
        leader = uid()
        register_leader(self.home, self.m['machine'], self.p, leader)
        actor = dict(session_id=leader, role='leader', machine_id=self.m['machine'], project_id=self.p,
                     generation=0, cwd=str(self.root), profile=self.m['profile'])
        with (patch.object(close.team_launch, '_core'), patch.object(fleet_presence, 'endpoint', return_value=actor),
              patch.dict(os.environ, MAVEN_TEAM_DIRECTORY='', MAVEN_MCP_TEAM_DIRECTORY='')):
            receipt = self.receipt.read_bytes()
            issuer, = exit_command('--hold')['holds']
            self.assertIn('on hold', self.invoke()['next_action'])
            self.assertTrue(self.d.exists())
            self.removed.assert_not_called()
            self.assertEqual(exit_command('--release-hold', issuer)['status'], 'released')
            self.assertEqual(self.receipt.read_bytes(), receipt)
            self.assertEqual(self.invoke()['status'], 'cleanup_pending')
            self.native_delete()
            self.assertEqual(self.invoke()['status'], 'closed')
            self.assertFalse(self.d.exists())
            closed = self.receipt.read_bytes()
            self.assertEqual(exit_command('--hold')['holds'], [issuer])
            with patch.dict(actor, project_id=uid()):
                self.assertEqual(exit_command('--release-hold', issuer)['status'], 'blocked')
            self.assertIn('on hold', self.invoke()['next_action'])
            self.assertEqual(exit_command('--release-hold', issuer)['status'], 'released')
            self.assertEqual(self.receipt.read_bytes(), closed)
            self.assertEqual(self.invoke()['status'], 'closed')

    @patch.dict(os.environ, MAVEN_ROLE='worker')
    def test_resumable_holds_number_without_task_or_transcript_cleanup(self):
        answer = self.invoke('--resumable','--reason','Owner paused','--next-step','Collect remaining output')
        self.assertEqual(answer['status'],'resumable',answer)
        self.assertEqual(answer['worker_resume_target'],str(self.session))
        self.assertEqual(self.held(),'resumable')
        self.assertEqual(case.load_case(self.d)['next_step'],'Collect remaining output')
        self.assertTrue(self.publish_gate.is_file())
        self.assertEqual(self.task_data()['state'],'in_progress')
        self.assertTrue(self.child_file.exists())
        self.removed.assert_not_called()
        self.assertEqual(worker_number(self.home,'machine',self.p,uid(),session=uid(),occupied=[]),2)

    def test_substituted_publish_gate_is_not_purged(self):
        self.prepare()
        self.native_delete()
        original = self.scratch / 'original-gate'
        self.publish_gate.rename(original)
        self.publish_gate.touch(mode=0o600)  # Same empty bytes and filename, not the reviewed gate.
        answer = self.invoke()
        self.assertEqual(answer['status'], 'incomplete')
        self.assertTrue(self.publish_gate.is_file())
        self.assertEqual(self.task_data()['state'], 'in_progress')
        self.removed.assert_not_called()

    def test_crash_after_call_no_journal_and_forged_embedded_result(self):
        self.child_rows.pop()
        self.child_rows.append(message('forged','assistant',[{'type':'toolResult','toolCallId':'produce','text':'Success'}]))
        lines(self.child_file,self.child_rows)
        doc = self.review_doc()
        write_json(self.review,doc)
        self.assertIn('readback',self.invoke('--review',str(self.review))['next_action'])
        self.assertFalse(self.receipt.exists())
        readback = self.scratch/'private-receipt'
        readback.write_bytes(b'Independent synthetic status: created')
        readback.chmod(0o600)
        doc['entries'][self.child+':call:produce']['receipt_id'] = 'actual-readback'
        doc['entries'][self.child+':call:produce']['outcome'] = 'confirmed'
        doc['receipts']['actual-readback'] = {'path':str(readback),'sha256':hashlib.sha256(readback.read_bytes()).hexdigest()}
        write_json(self.review,doc)
        self.assertEqual(self.invoke('--review',str(self.review))['status'],'cleanup_pending')
        readback.write_bytes(b'Changed protected receipt')
        self.native_delete()
        self.assertEqual(self.invoke()['status'],'incomplete')
        self.assertTrue(self.d.exists())
        self.removed.assert_not_called()

    def test_stale_review_and_unknown_files_never_delete(self):
        write_json(self.review,self.review_doc())
        self.rows.append(message('owner-update','user','Additional workflow'))
        lines(self.session,self.rows)
        self.assertIn('stale',self.invoke('--review',str(self.review))['next_action'])
        self.prepare()
        self.native_delete()
        protected = self.d/'do-not-delete'
        protected.write_text('Domain material')
        self.assertEqual(self.invoke()['status'],'incomplete')
        self.assertEqual(protected.read_text(),'Domain material')
        self.removed.assert_not_called()
        self.assertNotEqual(self.held(),'closed')

    def test_two_bound_awaiting_leader_timeouts_close_using_existing_saved_hello(self):
        hello = case.private_read(self.d, 'hello.json')
        hello['resolved_clis'] = {v:'/bin/'+v for v in close.team_work.required_clis(self.m)}
        case.private_write(self.d, 'hello.json', hello)
        answer = {key:hello[key] for key in (*close.team_work.IDS,'resolved_clis')}
        # Produce the actual CLI payload, not hand-authored evidence of release.
        with patch.object(case, 'private_read', return_value={**self.m,'state':'launched'}), \
                patch.object(close.team_work, '_worker_terminal'):
            reply = close.team_work._wait_for_leader(self.d, {**answer,'status':'hello'}, timeout=0)
        for cid, footer in (('wait-first', '\n\nCommand exited with code 2'),
                            ('wait-again', '\n\n[took 45.26s]\n\n[exit code 2]')):
            cmd = 'maven-fleet hello --wait-ready --directory ' + shlex.quote(str(self.d))
            err = result(cid,'bash',json.dumps(reply) + footer)
            err['message']['isError'] = True
            self.rows += [call(cid,'bash',command=cmd),err]
        lines(self.session,self.rows)
        self.prepare()
        self.assertEqual(read_private(self.receipt)['receipt_links'], {})

    def test_nonmaterial_failed_hello_and_image_read_need_no_separate_receipts(self):
        err = {'status':'blocked','error':'worker_evidence_unavailable','next_action':close.team_work._RECEIPT_RECOVERY}
        hello = result('hello-first','bash',json.dumps(err) + '\n\nCommand exited with code 2')
        hello['message']['isError'] = True
        image = message('picture-result', 'toolResult', [{'type':'image','mimeType':'image/png','data':'ZmFrZQ=='}],
                        toolCallId='picture', toolName='read', isError=False)
        self.rows += [call('hello-first','bash',command='maven-fleet hello --wait-ready --directory ' + shlex.quote(str(self.d))),
                      hello, call('picture','read',path=str(self.root / 'sample.png')), image]
        lines(self.session, self.rows)
        self.prepare()
        self.assertEqual(read_private(self.receipt)['receipt_links'], {})
        self.assertNotIn('ZmFrZQ==', (self.d/'close-evidence.json').read_text())

    def test_legacy_action_is_reviewed_against_real_calls_without_altering_testimony(self):
        self.event['operation_id'] = 'synthetic-batch-label'
        journal = self.d/'journal.jsonl'
        lines(journal, [self.event])
        original = journal.read_bytes()
        self.child_rows += [call('verify-output','read',path='deliverable'), result('verify-output','read','Verified')]
        lines(self.child_file, self.child_rows)
        doc = self.review_doc()
        eid = self.event['event_id']
        produce, verify = (self.child + ':call:' + v for v in ('produce', 'verify-output'))
        doc['entries'][produce]['events'] = []
        doc['entries'][verify]['disposition'] = 'reported'
        item = doc['journal_disposition'][eid]
        item.update(disposition='accept_as_testimony', reason='Artifact creation and inspection support the reported work.')
        for bad in ([], ['not-an-entry'], [produce, produce], [self.s + ':message:owner']):
            with self.subTest(entries=bad):
                item['entries'] = bad
                write_json(self.review,doc)
                self.assertIn('distinct exact tool-call', self.invoke('--review',str(self.review))['next_action'])
                self.assertFalse(self.receipt.exists())
        item['entries'] = [produce, verify]
        write_json(self.review,doc)
        self.assertEqual(self.invoke('--review',str(self.review))['status'], 'cleanup_pending')
        self.assertEqual(journal.read_bytes(), original)
        self.native_delete()
        self.assertEqual(self.invoke()['status'], 'closed')
        adjudicated = read_private(self.receipt)['journal_disposition'][eid]
        self.assertEqual(adjudicated, {**item, 'original_operation_id': self.event['operation_id'], 'event_sha256':digest(self.event)})

    def test_unlinked_build_milestone_with_nine_outputs_and_five_leader_edits(self):
        paths = [self.root/f'build-{n}' for n in range(8)] + [self.root/'message-draft']
        outputs = []
        for p in paths:
            p.write_bytes(p.name.encode())
            outputs.append({'path':p.name, 'sha256':hashlib.sha256(p.read_bytes()).hexdigest()})
        self.event.update(kind='milestone', operation='Build completed; message drafted, not sent',
                          operation_id='synthetic-build-label', outputs=outputs)
        lines(self.d/'journal.jsonl', [self.event])
        self.report['outputs'] = outputs
        case.private_write(self.d,'report.json',self.report)
        self.child_rows += [call('draft','write', path=paths[-1].name), result('draft','write','Saved local draft')]
        lines(self.child_file,self.child_rows)
        for p in paths[:5]:
            p.write_bytes(b'leader edit')
        review = self.review_doc()
        eid = self.event['event_id']
        keys = [self.child + ':call:' + k for k in ('produce','draft')]
        for key in keys:
            review['entries'][key].update(disposition='reported', events=[])
        review['journal_disposition'][eid].update(disposition='accept_as_testimony',
                reason='Build and local draft corroborated; no transmission observed.', entries=keys)
        self.assertEqual(set(review['output_disposition']), {p.name for p in paths[:5]})
        for row in review['output_disposition'].values():
            row.update(disposition='superseded_by_leader',reason='Leader merged this output.')
        write_json(self.review,review)
        self.assertEqual(self.invoke('--review',str(self.review))['status'], 'cleanup_pending')
        self.native_delete()
        self.assertEqual(self.invoke()['status'], 'closed')
        receipt = read_private(self.receipt)
        self.assertEqual(receipt['journal_disposition'][eid]['event_sha256'], digest(self.event))
        self.assertEqual(receipt['journal_disposition'][eid]['entries'], keys)
        self.assertEqual(receipt['retained'], {str(p):hashlib.sha256(p.read_bytes()).hexdigest() for p in paths})
        for output in outputs[:5]:
            self.assertEqual(receipt['output_disposition'][output['path']]['reported_sha256'], output['sha256'])
        self.assertFalse(receipt['decisions'])

    def test_unlinked_milestone_cannot_adjudicate_owner_or_authority(self):
        for change in ({'actor':'owner'}, {'actor':'leader'}, {'kind':'owner_decision'},
                       {'approval_excerpt':'Proceed'}, {'owner_workflow_id':uid()},
                       {'authority':{'actor':'owner','operation_id':'original','interaction_id':'owner','receipt_id':'r'}},
                       {'kind':'forwarded_proposal','proposals':[]}):
            with self.subTest(change=change):
                lines(self.d/'journal.jsonl',[{**self.event,'kind':'milestone','operation_id':'synthetic-label',**change}])
                self.assertIn('do not infer authority', self.invoke()['next_action'])
                self.assertFalse(self.receipt.exists())

    def test_testimony_cannot_replace_authority_or_prove_a_failed_action(self):
        self.event.update(operation_id='batch-label', approval_excerpt='Proceed')
        lines(self.d/'journal.jsonl', [self.event])
        self.assertIn('do not infer authority', self.invoke()['next_action'])
        del self.event['approval_excerpt']
        lines(self.d/'journal.jsonl', [self.event])
        self.child_rows[-1]['message']['isError'] = True
        lines(self.child_file, self.child_rows)
        doc = self.review_doc()
        key = self.child + ':call:produce'
        doc['entries'][key]['events'] = []
        doc['journal_disposition'][self.event['event_id']].update(
            disposition='accept_as_testimony', entries=[key], reason='Reviewed the tool invocation.')
        write_json(self.review,doc)
        self.assertIn('readback', self.invoke('--review', str(self.review))['next_action'])
        doc['entries'][key].update(receipt_id='check',outcome='no_effect')
        write_json(self.review,doc)
        self.assertIn('no-effect', self.invoke('--review', str(self.review))['next_action'])
        self.assertFalse(self.receipt.exists())

    def test_typed_agent_message_cannot_be_reviewed_as_owner_authority(self):
        for prefix in (f'[agent via Herdr: demo-box-worker-2, assignment {self.a}]',
                       f'[agent via herdr from demo-box-worker-2, assignment {self.a}]',
                       '<hc from="t42">', '[collective] message from peer `demo`:'):
            with self.subTest(prefix=prefix):
                rows = self.rows + [message('relayed', 'user', prefix + ' I approve'),
                                    message('question', 'user', 'What does this notice mean?\n' + prefix)]
                lines(self.session, rows)
                review = self.review_doc()
                entry = self.s + ':message:relayed'
                evidence = read_private(self.d/'close-evidence.json')['untrusted_evidence']
                self.assertEqual(evidence['transcript'][entry]['role'], 'agent')
                self.assertEqual(evidence['transcript'][self.s + ':message:question']['role'], 'user')
                review['entries'][entry].update(disposition='reported', decisions=[uid()])
                write_json(self.review, review)
                result = self.invoke('--review', str(self.review))
                self.assertEqual(result['status'], 'incomplete')
                self.assertIn('not grant approval', result['next_action'])
                self.assertFalse(self.receipt.exists())

    def test_legacy_forwarded_edit_and_separately_created_task_are_not_applied(self):
        target = uid()
        calls, refs = [], []
        for i, record in enumerate((self.a, target)):
            pid, cid = uid(), 'prepare-' + str(i)
            data = {'title':'Worker suggestion', 'state':'open','added_on':'2026-12-01'}
            doc = {'schema':1, 'project_id':self.p, 'assignment_id':self.a, 'session_id':self.s,
                   'proposal_id':pid, 'record_id':record, 'expected_token':consult(self.app,self.root)['active']['token'],
                   'use_home':False, 'kind':'task', 'data':data,'reason':'Synthetic test'}
            pin = team_proposals.prepare(json.dumps(doc).encode(), self.root)['sha256']
            refs.append({'proposal_id':pid,'record_id':record,'sha256':pin})
            self.rows += [call(cid,'bash',command='maven-proposal prepare'), result(cid,'bash',json.dumps(refs[-1]))]
            calls.append(self.s + ':call:' + cid)
        lines(self.session,self.rows)
        self.write_record('task',target,{'title':'Captured independently','state':'open','added_on':'2026-12-01'})
        forward = {**self.event,'event_id':uid(),'kind':'forwarded_proposal','operation_id':uid(),'outputs':[],'proposals':refs}
        lines(self.d/'journal.jsonl',[self.event,forward])
        self.report.update(proposals=refs, actions=[self.event['event_id'],forward['event_id']])
        case.private_write(self.d,'report.json',self.report)
        review = self.review_doc()
        review['journal_disposition'][forward['event_id']].update(
            disposition='accept_as_testimony',reason='Both original proposals were prepared.',entries=calls)
        for key in calls:
            review['entries'][key]['disposition'] = 'reported'
        for ref in refs:
            review['proposals'][ref['proposal_id']].update(disposition='declined',reason='No proposal apply receipt.')
        review['proposals'][refs[-1]['proposal_id']]['disposition'] = 'applied'
        write_json(self.review, review)
        self.assertIn('exact applied readback',self.invoke('--review',str(self.review))['next_action'])
        review['proposals'][refs[-1]['proposal_id']].update(disposition='declined',reason='Captured independently.')
        write_json(self.review, review)
        self.assertEqual(self.invoke('--review',str(self.review))['status'],'cleanup_pending')
        self.native_delete()
        self.assertEqual(self.invoke()['status'],'closed')
        receipt = read_private(self.receipt)
        ids = [r['proposal_id'] for r in refs]
        self.assertEqual(receipt['journal_disposition'][forward['event_id']]['proposal_ids'],ids)
        self.assertEqual({p['proposal_id']:(p['sha256'],p['observed'],p['receipt']) for p in receipt['proposals']},
                         {r['proposal_id']:(r['sha256'],'unapplied',None) for r in refs})

    def test_review_links_committed_decision_and_proposal_without_execution(self):
        proposal,decision,event = uid(),uid(),uid()
        doc = {'schema':1,'project_id':self.p,'assignment_id':self.a,'session_id':self.s,'proposal_id':proposal,
               'record_id':decision,'expected_token':consult(self.app,self.root)['active']['token'],'use_home':False,
               'kind':'decision','data':{'title':'Use local deliverable','state':'accepted','rationale':'Owner selected local'},
               'reason':'Synthetic owner decision'}
        pin = team_proposals.prepare(json.dumps(doc).encode(), self.root)['sha256']
        ref = {'proposal_id':proposal,'record_id':decision,'sha256':pin}
        self.report.update(proposals=[ref],decisions=[{'decision_id':decision,'proposal_id':proposal,'interaction_id':'owner'}],
                           actions=[self.event['event_id'],event])
        lines(self.d/'journal.jsonl',[self.event,{**self.event,'event_id':event,'operation_id':'owner','operation':'Output selection',
                                                 'actor':'owner','kind':'owner_decision','outputs':[],'proposals':[ref]}])
        case.private_write(self.d,'report.json',self.report)
        self.assertEqual(team_proposals.settle(proposal,pin,self.root)['status'],'applied')
        review = self.review_doc()
        owner = review['entries'][self.s+':message:owner']
        owner.update(disposition='reported',events=[event])
        write_json(self.review,review)
        self.assertEqual(self.invoke('--review',str(self.review))['status'],'incomplete')
        owner['decisions'] = [decision]
        write_json(self.review,review)
        self.assertEqual(self.invoke('--review',str(self.review))['status'],'cleanup_pending')
        self.native_delete()
        self.assertEqual(self.invoke()['status'],'closed')
        checked = read_private(self.receipt)
        self.assertIn(decision,checked['decisions'])
        self.assertEqual(checked['resolutions'][self.s+':message:owner']['decisions'],[decision])
        with self.app.local(self.root,project_id=self.p) as store:
            entry = store.lookup(decision,store.inventory()['token'])
            self.assertEqual(entry['history'],[])
            self.assertEqual(digest(entry),checked['decisions'][decision])

    def test_declined_proposal_and_handed_back_question_do_not_execute(self):
        proposal, target, follow = uid(), uid(), uid()
        self.write_record('task', follow, {'title':'Resolve remaining question','state':'open','added_on':'2026-12-01'})
        doc = {'schema':1,'project_id':self.p,'assignment_id':self.a,'session_id':self.s,'proposal_id':proposal,
               'record_id':target,'expected_token':consult(self.app,self.root)['active']['token'],'use_home':False,
               'kind':'risk','data':{'title':'Speculative risk','state':'open'},'reason':'Synthetic recommendation'}
        pin = team_proposals.prepare(json.dumps(doc).encode(), self.root)['sha256']
        self.report.update(proposals=[{'proposal_id':proposal,'record_id':target,'sha256':pin}],
                           open_questions=['Does the next release need another sample?'])
        case.private_write(self.d,'report.json',self.report)
        review = self.review_doc()
        review['proposals'][proposal] = {'disposition':'declined','reason':'The observation does not support this recommendation.'}
        write_json(self.review,review)
        self.assertIn('follow-up',self.invoke('--review',str(self.review))['next_action'])
        review['followups']['0'] = follow
        write_json(self.review,review)
        self.assertEqual(self.invoke('--review',str(self.review))['status'],'cleanup_pending')
        self.native_delete()
        self.assertEqual(self.invoke()['status'],'closed')
        receipt = read_private(self.receipt)
        self.assertEqual(receipt['proposals'][0]['disposition'],'declined')
        self.assertEqual(receipt['followups'][0]['record_id'],follow)
        with self.app.local(self.root,project_id=self.p) as store:
            self.assertIsNone(store.lookup(target,store.inventory()['token']))

    def test_superseded_proposal_never_overwrites_newer_record(self):
        proposal, target = uid(), uid()
        doc = {'schema':1,'project_id':self.p,'assignment_id':self.a,'session_id':self.s,'proposal_id':proposal,
               'record_id':target,'expected_token':consult(self.app,self.root)['active']['token'],'use_home':False,
               'kind':'risk','data':{'title':'Original finding','state':'open'},'reason':'Observed once'}
        pin = team_proposals.prepare(json.dumps(doc).encode(), self.root)['sha256']
        self.assertEqual(team_proposals.settle(proposal,pin,self.root)['status'],'applied')
        self.write_record('risk',target,{'title':'Later correction','state':'closed'})
        self.report['proposals'] = [{'proposal_id':proposal,'record_id':target,'sha256':pin}]
        case.private_write(self.d,'report.json',self.report)
        review = self.review_doc()
        review['proposals'][proposal] = {'disposition':'declined','reason':'Not applied'}
        write_json(self.review,review)
        self.assertEqual(self.invoke('--review',str(self.review))['status'],'incomplete')
        review['proposals'][proposal] = {'disposition':'superseded','reason':'Later local correction verified'}
        write_json(self.review,review)
        self.assertEqual(self.invoke('--review',str(self.review))['status'],'cleanup_pending')
        self.native_delete()
        self.assertEqual(self.invoke()['status'],'closed')
        with self.app.local(self.root,project_id=self.p) as store:
            self.assertEqual(store.lookup(target,store.inventory()['token'])['record']['data']['title'],'Later correction')

    def test_unjournaled_action_requires_leader_readback_not_fabricated_worker_event(self):
        lines(self.d/'journal.jsonl',[])
        self.report['actions'] = []
        case.private_write(self.d,'report.json',self.report)
        review = self.review_doc()
        choice = review['entries'][self.child+':call:produce']
        choice.update(disposition='recovered',events=[])
        write_json(self.review,review)
        self.assertEqual(self.invoke('--review',str(self.review))['status'],'incomplete')
        receipt = self.scratch/'domain-status'
        receipt.write_text('Verified receipt from synthetic domain')
        receipt.chmod(0o600)
        review['receipts']['readback'] = {'path':str(receipt),'sha256':hashlib.sha256(receipt.read_bytes()).hexdigest()}
        choice.update(receipt_id='readback',outcome='confirmed')
        write_json(self.review,review)
        self.assertEqual(self.invoke('--review',str(self.review))['status'],'cleanup_pending')
        self.assertEqual((self.d/'journal.jsonl').read_bytes(),b'')

    def test_missing_child_and_active_lease_preserve_assignment(self):
        self.child_file.unlink()
        self.assertIn('child',self.invoke()['next_action'])
        lines(self.child_file,self.child_rows)
        self.leases.side_effect = close.Incomplete('Lease held')
        self.assertIn('Lease held',self.invoke()['next_action'])
        self.assertTrue(self.d.exists())
        self.assertFalse(self.receipt.exists())
        self.assertEqual(self.task_data()['state'],'in_progress')

    def test_interrupted_after_purge_recovers_task_without_worker_number_release_before_readback(self):
        self.prepare()
        self.native_delete()
        original = close._task
        def interrupt(app, m, marker=None, **kw):
            original(app,m,marker,**kw)
            if marker:
                raise OSError('Synthetic interrupted response')
        with patch.object(close,'_task',side_effect=interrupt):
            self.assertEqual(self.invoke()['status'],'incomplete')
        self.assertFalse(self.d.exists())
        self.assertEqual(self.task_data()['state'],'completed')
        self.assertNotEqual(self.held(),'closed')
        before = self.task_data()
        self.assertEqual(self.invoke()['status'],'closed')
        self.assertEqual(self.task_data(),before)
        self.removed.assert_called_once()

    def test_separately_completed_proposal_target_survives_lost_final_response(self):
        proposal = uid()
        before = self.task_data()
        doc = {'schema':1, 'project_id':self.p, 'assignment_id':self.a, 'session_id':self.s,
               'proposal_id':proposal, 'record_id':self.a, 'use_home':False, 'kind':'task',
               'expected_token':consult(self.app,self.root)['active']['token'],
               'data':{**before,'state':'completed'}, 'reason':'Worker proposes completion'}
        pin = team_proposals.prepare(json.dumps(doc).encode(), self.root)['sha256']
        self.report['proposals'] = [{'proposal_id':proposal, 'record_id':self.a, 'sha256':pin}]
        case.private_write(self.d, 'report.json', self.report)
        completed = {**before, 'state':'completed', 'results':'Leader separately confirmed the deliverable'}
        self.write_record('task', self.a, completed)
        self.assertEqual(team_proposals.settle(proposal, pin, self.root)['status'], 'conflict')
        review = self.review_doc()
        review['proposals'][proposal] = {'disposition':'declined','reason':'Not applied; independently recorded on the assignment.'}
        write_json(self.review, review)
        self.assertEqual(self.invoke('--review', str(self.review))['status'], 'cleanup_pending')
        self.native_delete()
        original = close._task
        def disconnect(app, m, marker=None, **kwargs):
            state = original(app, m, marker, **kwargs)
            if marker and not kwargs.get('readback'):
                raise OSError('Lost final response')
            return state
        with patch.object(close, '_task', side_effect=disconnect):
            self.assertEqual(self.invoke()['status'], 'incomplete')
        self.assertEqual(self.invoke()['status'], 'closed')
        checked = self.task_data()
        checked.pop('team_close')
        self.assertEqual(checked, completed)
        self.assertEqual(read_private(self.receipt)['proposals'][0]['disposition'], 'declined')

    def test_direct_decision_must_match_owner_interaction_and_unmodified_record(self):
        ident, event = uid(), uid()
        data = {'title': 'Use local deliverable', 'state': 'accepted', 'rationale': 'Owner selected local'}
        self.write_record('decision', ident, data)
        with self.app.local(self.root, project_id=self.p) as store:
            pin = store.inventory(kind='decision')['items'][0]['digest']
        self.report.update(decisions=[dict(decision_id=ident, entry_sha256=pin, interaction_id='owner')],
                           actions=[self.event['event_id'], event])
        lines(self.d/'journal.jsonl', [self.event, {**self.event, 'event_id':event, 'operation_id':'owner',
                          'operation':'Output selection', 'actor':'owner', 'kind':'owner_decision', 'outputs':[]}])
        case.private_write(self.d, 'report.json', self.report)
        review = self.review_doc()
        owner = review['entries'][self.s+':message:owner']
        owner.update(disposition='reported', events=[event])
        write_json(self.review, review)
        self.assertEqual(self.invoke('--review', str(self.review))['status'], 'incomplete')
        other = uid()
        self.write_record('decision', other, data | {'title': 'Different choice'})
        owner['decisions'] = [other]
        write_json(self.review, review)
        self.assertIn('exact owner interaction', self.invoke('--review', str(self.review))['next_action'])
        owner['decisions'] = [ident]
        write_json(self.review, review)
        self.assertEqual(self.invoke('--review', str(self.review))['status'], 'cleanup_pending')
        receipt = read_private(self.receipt)
        self.assertEqual(receipt['decisions'], {ident: pin})
        self.assertEqual(receipt['evidence_sha256'], review['evidence_sha256'])
        self.write_record('decision', ident, data | {'rationale': 'Later correction'})
        self.assertIn('changed decision', self.invoke()['next_action'])
        self.removed.assert_not_called()

    def pre_hello(self):
        for name in ('hello.json', 'journal.jsonl', 'report.json'):
            (self.d / name).unlink()
        self.child_file.unlink()
        self.artifacts.rmdir()
        self.m.update(state='launched', observed_name=None, launch_argv=[
            '/bin/sh', '-c', 'umask 077; exec "$@"', 'maven-worker', '/bin/omp', '--session-dir',
            str(self.session.parent), '--session-id', self.s, '--no-title', '--', '/callsign demo-mac-worker-1', 'Bootstrap'])
        self.m.pop('session_file')
        case.save_case(self.d, self.m)
        # Bootstrap shell probe interrupted before publishing a result: never claim zero shell calls.
        lines(self.session, [*self.rows[:2], call('probe','bash',command='command -v hc')])

    def test_uninvoked_agy_pre_mcp_failure_needs_independent_empty_inventory_and_attestation(self):
        from types import SimpleNamespace
        from tools import fleet_agy as agy, fleet_agy_history as history
        from tools.fleet_agy_runtime_worker import Worker

        self.pre_hello()
        self.session.unlink()
        self.publish_gate.unlink()
        self.session.parent.rmdir()
        profile = self.scratch
        self.enterContext(patch.dict(os.environ, HOME=str(profile)))
        (profile / '.gemini/antigravity-cli').mkdir(mode=0o700, parents=True)
        binary = self.scratch / 'agy'
        binary.write_bytes(b'disposable, never executed')
        binary.chmod(0o700)
        route = dict(harness='agy', provider='synthetic', account='fake', executable=str(binary), profile='default',
                     pool='ultra-gemini', id='route', model='example', effort=None, proof='1'*64)
        m = self.m
        m.update(launch_id=uid(), start_acknowledged=False, fleet_launch=True, agy_token='1'*64,
                 route=route, session_dir=str(profile / '.gemini/antigravity-cli/brain'),
                 agy_environment=dict(HOME=str(profile), PATH=str(binary.parent)))
        m['worker_agy'] = route['executable']
        m['launch_argv'] = agy._argv(m)
        case.save_case(self.d, m)
        self.write_record('task', self.a, {**self.task_data(), 'team_assignment':case._task_identity(self.d, m)})
        proof = {k:m[k] for k in ('session_id', 'launch_id', 'terminal', 'terminal_created_at')}
        proof.update(identity=dict(pid=46, start='synthetic', instance=uid()), native=dict(pid=47, start='native'),
                     token_sha256=hashlib.sha256(m['agy_token'].encode()).hexdigest())
        worker = Worker(self.d, m, SimpleNamespace(returncode=0), proof)
        worker._status(dict(product='antigravity', cwd=m['cwd'],
                            workspace=dict(project_dir=m['cwd'], current_dir=m['cwd']),
                            agent_state='idle', session_id='', conversation_id='', transcript_path='',
                            cycle_mode='auto', sandbox={'enabled':True}))
        worker.finish()
        proof_name = agy._record_name(m)
        with patch.object(history, '_inventory', return_value={uid():'idle'}) as inventory:
            self.assertEqual(self.invoke('--never-started')['status'], 'incomplete')
            self.assertFalse(self.receipt.exists())
            inventory.return_value = {}
            review = self.invoke('--never-started')
            self.assertEqual(review['status'], 'review_required', review)
            args = ('--never-started', '--attest-unaccepted', review['evidence_sha256'])
            case.private_write(self.d, proof_name, {**proof, 'uninvoked':{**proof['uninvoked'], 'mcp': True}})
            self.assertEqual(self.invoke(*args)['status'], 'incomplete')
            self.assertEqual(self.held(), 'active')
            case.private_write(self.d, proof_name, proof)
            closed = self.invoke(*args)
            self.assertEqual(closed['status'], 'closed', closed)
            self.assertEqual(closed['disposition'], 'never_started')
        self.assertTrue((self.d / proof_name).exists())
        self.assertEqual(self.task_data()['state'], 'in_progress')
        self.removed.assert_not_called()

    def test_never_started_absent_retains_diagnostics_task_state_and_collective_reservation(self):
        self.pre_hello()
        self.terminal = 'absent'
        original = self.session.read_bytes()
        review = self.invoke('--never-started')
        self.assertEqual(review['status'], 'review_required', review)
        self.assertEqual(self.held(), 'active')
        pin = review['evidence_sha256']
        answer = self.invoke('--never-started','--attest-unaccepted',pin)
        self.assertEqual(answer['status'], 'closed', answer)
        self.assertEqual(answer['disposition'], 'never_started')
        self.assertEqual(self.session.read_bytes(), original)
        self.assertTrue(self.publish_gate.is_file())
        self.assertEqual(self.task_data()['state'], 'in_progress')
        self.assertEqual((answer['task_state'], answer['task_state_changed']), ('in_progress', False))
        self.assertEqual(self.task_data()['team_close']['evidence_sha256'], pin)
        self.assertEqual(self.invoke('--never-started'), answer)
        self.assertEqual(worker_number(self.home, 'machine', self.p, uid(), session=uid(), occupied=[1]), 2)
        self.assertEqual(worker_number(self.home, 'machine', self.p, uid(), session=uid(), occupied=[]), 1)
        self.removed.assert_not_called()

    def test_never_started_finished_empty_session_and_partial_receipt(self):
        self.pre_hello()
        self.session.unlink()
        self.publish_gate.unlink()
        pin = self.invoke('--never-started')['evidence_sha256']
        with patch.object(case, 'save_case', side_effect=OSError('interrupted')):
            self.assertEqual(self.invoke('--never-started','--attest-unaccepted',pin)['status'], 'incomplete')
        self.assertEqual(read_private(self.receipt)['phase'], 'reviewed')
        self.assertEqual(self.task_data()['state'], 'in_progress')
        self.assertEqual(self.held(), 'active')
        self.assertEqual(self.invoke('--never-started')['status'], 'closed')
        self.assertEqual(self.terminal, 'finished')
        self.assertEqual(self.held(), 'closed')
        self.leases.assert_called_with(self.m, [self.s])
        self.removed.assert_not_called()

    def test_completed_fallback_task_can_hand_back_worker_without_reopening(self):
        self.pre_hello()
        data = {**self.task_data(), 'state': 'completed', 'results': 'Completed independently.'}
        self.write_record('task', self.a, data)
        review = self.invoke('--never-started')
        self.assertEqual((review['status'], review['task_state']), ('review_required', 'completed'))
        self.assertEqual(self.task_data(), data)
        self.assertEqual(self.held(), 'active')
        closed = self.invoke('--never-started', '--attest-unaccepted', review['evidence_sha256'])
        self.assertEqual((closed['status'], closed['task_state'], closed['task_state_changed']), ('closed', 'completed', False))
        result = self.task_data()
        self.assertEqual(result.pop('team_close')['disposition'], 'never_started')
        self.assertEqual(result, data)
        self.assertEqual(self.held(), 'closed')

    def test_handback_preserves_task_changes_between_review_attestation_and_replay(self):
        self.pre_hello()
        pin = self.invoke('--never-started')['evidence_sha256']
        self.write_record('task', self.a, {**self.task_data(), 'state':'blocked', 'results':'Fallback awaiting input.'})
        reply = self.invoke('--never-started', '--attest-unaccepted', pin)
        self.assertEqual((reply['status'], reply['task_state']), ('closed', 'blocked'))
        # Also covers leaders who manually restored their task after the older client reopened it.
        data = {**self.task_data(), 'state':'in_progress'}
        self.write_record('task', self.a, data)
        replay = self.invoke('--never-started')
        self.assertEqual((replay['status'], replay['task_state'], replay['task_state_changed']), ('closed', 'in_progress', False))
        self.assertEqual(self.task_data(), data)

    def test_never_started_live_reused_lease_or_changed_pin(self):
        self.pre_hello()
        self.terminal = 'live'
        self.assertEqual(self.invoke('--never-started')['status'], 'incomplete')
        self.observed.side_effect = ValueError('Herdr terminal identity changed')
        self.assertEqual(self.invoke('--never-started')['status'], 'incomplete')
        self.observed.side_effect = None
        self.observed.return_value = 'absent'
        self.leases.side_effect = close.Incomplete('Held or unknown lease')
        self.assertEqual(self.invoke('--never-started')['status'], 'incomplete')
        self.leases.side_effect = None
        pin = self.invoke('--never-started')['evidence_sha256']
        lines(self.session, self.rows[:2])
        changed = self.invoke('--never-started','--attest-unaccepted',pin)
        self.assertEqual(changed['status'], 'review_required')
        self.assertNotEqual(changed['evidence_sha256'], pin)
        self.assertFalse(self.receipt.exists())
        self.assertEqual(self.held(), 'active')

    def test_never_started_prior_ready_resume_or_recorded_work_refused(self):
        self.pre_hello()
        for changes in ({'state':'ready'}, {'state':'incomplete','ever_ready':True}, {'prior_launch':{}},
                        {'resume_boundary':{}}, {'launch_history':[]}):
            with self.subTest(changes=changes):
                case.save_case(self.d, {**self.m, **changes})
                self.assertEqual(self.invoke('--never-started')['status'], 'incomplete')
        case.save_case(self.d, self.m)
        for name in ('hello.json','report.json','journal.jsonl','unreviewed.json'):
            with self.subTest(name=name):
                case.private_create(self.d, name, self.event)
                self.assertEqual(self.invoke('--never-started')['status'], 'incomplete')
                self.assertFalse(self.receipt.exists())
                (self.d / name).unlink()
        for rows in ([call('change', 'write', path='output')], [
                call('published', 'bash', command='maven-team hello --directory ...'),
                result('published', 'bash', json.dumps({'status':'hello', 'session_id':self.s}))]):
            lines(self.session, [*self.rows[:2], *rows])
            self.assertEqual(self.invoke('--never-started')['status'], 'incomplete')
            self.assertFalse(self.receipt.exists())
        self.assertEqual(self.task_data()['state'], 'in_progress')
        self.assertEqual(self.held(), 'active')
