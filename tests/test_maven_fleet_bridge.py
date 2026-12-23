"""Real disposable Fleet enrollment/claim checks, synthetic project and native process observations."""
from contextlib import closing, contextmanager
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

from tools import address_local, fleet_dispatch, fleet_plain, fleet_presence, project, team_case, team_launch
from tools.maven import fleet_bridge, portfolio
from tools.maven.runtime import Runtime
from tools.maven.store import Store
from tools.reconcile_records import digest


def uid():
    return str(uuid4())


class FleetBridge(unittest.TestCase):
    harness = 'omp'

    def setUp(self):
        base = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.root, self.home = base / 'work', base / 'installation'
        self.root.mkdir(mode=0o700)
        self.home.mkdir(mode=0o700)
        self.profile = base / 'maven'
        self.store = self.enterContext(closing(Store(self.profile)))
        self.p, self.task, self.session, self.leader, self.launch = [uid() for _ in range(5)]
        self.machine = 'testcore'
        self.args = dict(project_id=self.p, workspace_id='local', assignment_id=self.task, session_id=self.session)
        self.store.put(self.p, 'project', self.p, dict(title='Project', state='active'), expected=None, request_id='p')
        self.store.put(self.p, 'task', self.task, dict(title='Task', state='in_progress'), expected=None, request_id='task')
        data = dict(device_id=self.store.device_id, path=str(self.root))
        owner = dict(project_id=self.p, data=data)
        preview = portfolio.handle(self.store,'workspace.preview',owner)['preview']
        portfolio.handle(self.store,'workspace.save',dict(owner,id='local',request_id='workspace',preview=preview),owner=True)
        self.binding = dict(instance_id=uid(), recovery_epoch=1)
        self.proof = dict(terminal='t1', created_ms=123, pid=100, start='born-100', profile='default',
                          cwd=str(self.root), binding=digest([str(self.root), *self.binding.values()]), executable='/native/omp')
        address_local.register_leader(self.home,self.machine,self.p,self.leader,proof=self.proof)
        number = address_local.worker_number(self.home,self.machine,self.p,self.task,session=self.session,occupied=[])
        self.directory = team_case.assignment_path(self.root,self.task,self.session)
        for directory in (self.root / '.maven', self.directory.parent.parent, self.directory.parent, self.directory):
            directory.mkdir(mode=0o700)
        executable = '/native/' + self.harness
        route = dict(id='choice',harness=self.harness,profile='default',model='qualified',effort='high',executable=executable)
        self.brief = 'Private fixture brief not for telemetry.'
        argv = ['/bin/sh','-c','exec "$@"','maven-native',executable,'--model',route['model']]
        if self.harness == 'omp':
            argv += ['--session-id',self.session,'--session-dir',str(self.directory / 'sessions'),'@' + str(self.directory / 'brief.md'),'Summary']
        else:
            argv += ['--prompt-interactive',f'Read {(self.directory / "brief.md").relative_to(self.root)} from the current workspace before doing any work.']
        self.m = dict(schema=1, machine=self.machine, project_id=self.p, assignment_id=self.task, session_id=self.session,
                      home=str(self.home), cwd=str(self.root), binding=self.binding, number=number, nickname='dev',
                      slug='sample', name='sample-dev-worker-1', profile='default', state='ready', launch_id=self.launch,
                      native_identity=dict(pid=200,start='born-200',instance=self.launch), launch_argv=argv,
                      terminal='t2',terminal_created_at=456, fleet_launch=True, start_acknowledged=True,
                      plain_worker=True,worker_permissions='safe',route=route,brief_sha256=sha256(self.brief.encode()).hexdigest())
        self.m['worker_' + self.harness] = executable
        team_case.private_write(self.directory, 'manifest.json', self.m)
        team_case.private_write_bytes(self.directory, 'brief.md', self.brief.encode())
        self.claim = team_case._task_identity(self.directory,self.m)
        with address_local._transaction(self.home) as db:
            for sql in fleet_dispatch._SCHEMA:
                db.execute(sql)
            db.execute('ALTER TABLE fleet_jobs ADD COLUMN route TEXT')
            req = uid()
            db.execute('INSERT INTO fleet_requests VALUES (?,?,?,?,?,?,?,?)',
                       (self.machine,self.p,req,self.task,'fp','owner',self.leader,0))
            db.execute('''INSERT INTO fleet_jobs(machine,project,assignment,request,binding,profile,nickname,
                       brief_sha256,state,session,terminal,created,launch,instance,route) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                       (self.machine,self.p,self.task,req,digest([str(self.home),self.proof['binding']]),'default','dev',
                        self.m['brief_sha256'],'ready',self.session,'t2',456,self.launch,self.launch,json.dumps(route)))
        self.rows = {'t1':dict(address='t1',pid=100,state='live',created_ms=123,cwd=str(self.root)),
                     't2':dict(address='t2',pid=200,state='live',created_ms=456,cwd=str(self.root),name=self.m['name'],
                               labels=team_launch._labels(self.m),argv=argv,foreground={'pid':200},turn=1,
                               status={'app':'omp' if self.harness=='omp' else 'antigravity','state':'working'})}
        self.selection = dict(label='sample')
        self.project_id = self.p
        for module in (fleet_dispatch, fleet_presence, project):
            self.enterContext(patch.object(module,'instance_home',return_value=self.home))
        for module in (team_case,fleet_presence):
            self.enterContext(patch.object(module,'LocalApplication',return_value=self))
        self.enterContext(patch.object(team_launch,'_core',self.core))
        self.enterContext(patch.object(team_launch,'_process_start',side_effect=lambda pid: 'born-' + str(pid)))
        self.enterContext(patch.object(fleet_plain,'process_executable',return_value=executable))
        self.enterContext(patch.object(fleet_presence,'_native_process',return_value='/native/omp'))
        self.enterContext(patch.object(fleet_presence.fleet_identity,'observe',return_value=None))

    # Synthetic legacy LocalApplication adapter. The bridge still runs the real
    # case path, ownership, task claim, dispatch, seat and native pin comparators.
    def close(self):
        pass

    @contextmanager
    def local(self, cwd, **kwargs):
        self.assertEqual(Path(cwd),self.root)
        yield self

    def context_view(self, **kwargs):
        return {'token':'test'}

    def read(self, ids, token, **kwargs):
        self.assertEqual(ids,[self.task])
        return [{'record':{'kind':'task','data':dict(state='in_progress',team_assignment=self.claim)}}]

    @contextmanager
    def core(self, expected):
        self.assertEqual(expected,self.machine)
        def call(method, **params):
            self.assertFalse(self.store.db.in_transaction)
            if method == 'server.status':
                return {'core':{'id':self.machine}}
            self.assertEqual(method,'terminal.get')
            return deepcopy(self.rows[params['terminal']])
        yield call

    def inspect_worker(self):
        return fleet_bridge.handle(self.store,'fleet_bridge.inspect',self.args)

    def bind(self):
        self.review = self.inspect_worker()
        self.bind_args = dict(self.args,inspection=self.review['inspection'],request_id='bind')
        return fleet_bridge.handle(self.store,'fleet_bridge.bind',self.bind_args)

    def refresh(self, result, request='refresh'):
        return fleet_bridge.handle(self.store,'fleet_bridge.refresh',dict(self.args,expected=result['revision'],request_id=request))

    def test_identity_and_closure_remain_native(self):
        before = {p.name:p.read_bytes() for p in self.directory.iterdir()}
        bound = self.bind()
        self.assertEqual(bound['state'],'running')
        self.assertEqual(bound['harness'],self.harness)
        self.assertNotIn(self.brief,json.dumps([bound,self.store.list()]))
        self.assertNotIn(str(self.root),json.dumps(bound))
        self.assertTrue(fleet_bridge.handle(self.store,'fleet_bridge.bind',self.bind_args)['replayed'])
        self.rows['t2']['status']['state'] = 'blocked'
        blocked = self.refresh(bound)
        self.assertEqual(blocked['state'],'blocked')
        self.rows['t2']['status']['state'] = 'done'
        done = self.refresh(blocked,'done')
        self.assertTrue(done['review_required'])
        self.assertEqual(done['native_status'],'done')
        self.assertEqual(done['revision'],blocked['revision'])
        self.assertEqual(self.store.get(self.p,'task',self.task)['data']['state'],'in_progress')
        self.assertEqual(before,{p.name:p.read_bytes() for p in self.directory.iterdir()})
        self.assertEqual(address_local.worker_hold(self.home,self.machine,self.p,self.task,self.session,1),'active')

    def test_handover_and_handover_back_never_delegate_old_worker(self):
        other = uid()
        address_local.handover(self.home,self.machine,self.p,self.leader,other,proof=self.proof)
        with self.assertRaises(ValueError):
            self.inspect_worker()
        address_local.handover(self.home,self.machine,self.p,other,self.leader,proof=self.proof)
        with self.assertRaises(ValueError):
            self.inspect_worker()
        self.assertFalse(self.store.list(kind='assignment'))

    def test_restart_needs_registered_proof_and_preserves_worker_identity(self):
        initial = self.bind()
        self.store.close()
        self.store = self.enterContext(closing(Store(self.profile)))
        self.rows['t1'].update(pid=101,created_ms=450)
        with self.assertRaises(ValueError):
            self.refresh(initial)
        address_local.refresh_leader_proof(self.home,self.machine,self.p,self.leader,0,previous=self.proof,
            current=dict(self.proof,pid=101,start='born-101',created_ms=450))
        self.rows['t2']['turn'] = 2
        updated = self.refresh(initial)
        self.assertEqual(updated['turn'], 2)
        self.assertEqual(updated['inspection'], initial['inspection'])
        self.assertTrue(self.refresh(initial)['replayed'])
        self.rows['t2']['turn'] = 1
        with self.assertRaises(ValueError):
            self.refresh(updated,'backwards')

    def test_wrong_incarnation_cwd_or_hold_cannot_update(self):
        record = self.bind()
        original = deepcopy(self.rows['t2'])
        for change in (dict(created_ms=457),dict(pid=202),dict(foreground={'pid':201}),dict(argv=['other']),
                       dict(cwd=str(self.home)),dict(state='finished'),dict(labels={}),dict(turn=0)):
            self.rows['t2'] = dict(original,**change)
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.refresh(record)
        self.rows['t2'] = original
        address_local.worker_state(self.home,self.machine,self.p,self.task,self.session,'resumable')
        with self.assertRaises(ValueError):
            self.refresh(record)
        self.assertEqual(self.store.get(self.p,'assignment',self.task)['revision'],record['revision'])

    def test_no_caller_metadata_or_fabricated_workspace(self):
        runtime = Runtime(self.store.root)
        for channel in ('local','ui'):
            with self.assertRaises(ValueError):
                runtime.dispatch('fleet_bridge.inspect',self.args,channel=channel)
        for key in ('pin','model','brief','turn','status','directory','leader','machine','task_id'):
            with self.subTest(key=key),self.assertRaises(ValueError):
                fleet_bridge.handle(self.store,'fleet_bridge.inspect',dict(self.args,**{key:'untrusted'}))
        result = runtime.dispatch('fleet_bridge.inspect',self.args,channel='owner')
        self.assertTrue(result['inspection'])
        workspace = self.store.get(self.p,'workspace','local')
        self.store.put(self.p,'workspace','local',dict(workspace['data'],detached=True),
                       expected=workspace['revision'],request_id='detach')
        with self.assertRaises(ValueError):
            self.inspect_worker()

    def test_claim_brief_and_queue_pins_rechecked_on_bind(self):
        inspect = self.inspect_worker()
        def attempt():
            with self.assertRaises(ValueError):
                fleet_bridge.handle(self.store,'fleet_bridge.bind',dict(self.args,request_id='bind',inspection=inspect['inspection']))
        team_case.private_write_bytes(self.directory,'brief.md',b'other')
        attempt()
        team_case.private_write_bytes(self.directory,'brief.md',self.brief.encode())
        self.claim['session_id'] = uid()
        attempt()
        self.claim['session_id'] = self.session
        with address_local._transaction(self.home) as db:
            db.execute('UPDATE fleet_jobs SET launch=?',(uid(),))
        attempt()
        self.assertEqual(self.store.list(kind='assignment'),[])


class AntigravityWorker(FleetBridge):
    harness = 'agy'
