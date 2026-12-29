"""Discuss with…: real stores and queue, a synthetic Herdr core and native session proofs. Never a live session."""
import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
import json
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

from tests.maven_keys import MemoryKeys
from tests.test_maven_nexus_scope import _project, seed_nexus
from tests.test_maven_peer_transport import HOST, _connect, _pair, _port, _serve
from tools import fleet_agy, fleet_agy_leader, fleet_identity, native_session
from tools.maven import discussion, peer_hc, peer_transport, sync
from tools.maven.hooks import agy_hook_runner
from tools.maven.store import Store
from tools.team_launch import CoreError

SECRET_TITLE, SECRET_NOTE = 'Quarterly heron audit', 'Ask about the unlabelled ledger'
AGY_EMPTY = '\n'.join(('Done.', '─' * 40, '>', '─' * 40, '? for shortcuts         Gemini 4 Carbon · medium'))


class Desk:
    """One synthetic Herdr core, with the native proofs its OMP and AGY sessions would give."""

    def __init__(self, root):
        self.root, self.rows, self.omp, self.agy = root, {}, {}, {}
        self.machines, self.calls, self.woken, self.accepts = [], [], [], True
        self.lose_launch = False
        self.exec = None

    def row(self, address, app, cwd, **extra):
        pid = 1000 + len(self.rows)
        status = {'state': 'idle', **({'app': app} if app else {})}
        self.rows[address] = {**dict(address=address, state='live', pid=pid, created_ms=1, turn=3, cols=40, screen='exact',
                                     foreground=dict(pid=pid, name=app or 'zsh', cwd=str(cwd)), status=status, name='',
                                     labels={}, parent=None), **extra}
        return self.rows[address]

    def add_omp(self, address, cwd, *, role='session', session=None, **extra):
        self.row(address, 'omp', cwd, **extra)
        session = session or str(uuid4())
        self.omp[address] = dict(role=role, terminal=address, session_id=session, cwd=str(cwd), can_receive=True,
                                 session_file=str(self.root / f'{session}.jsonl'))
        return self.omp[address]

    def add_agy(self, address, cwd, **extra):
        row = self.row(address, 'agy', cwd, text=AGY_EMPTY, **extra)
        self.agy[address] = dict(terminal=address, session_id=str(uuid4()), cwd=str(cwd), pid=row['pid'], created_ms=1)
        return self.agy[address]

    def close(self, address):
        self.rows.pop(address), self.omp.pop(address, None), self.agy.pop(address, None)

    def proof(self, _call, terminal):
        if terminal not in self.rows:
            raise ValueError('No terminal')
        if terminal not in self.agy:
            raise fleet_agy_leader.MissingProof('No proof')
        return self.agy[terminal]

    def wake(self, proof, request='wake'):
        self.woken.append((proof['terminal'], request))
        if isinstance(self.accepts, Exception):
            raise self.accepts
        return self.accepts

    def call(self, method, **params):
        self.calls.append((method, params))
        if method == 'machine.list':
            return {'machines': self.machines}
        if method == 'terminal.list':
            wanted = params.get('labels', {}).items()
            return {'terminals': [r for r in self.rows.values() if wanted <= r['labels'].items()]}
        if method == 'terminal.get':
            if params['terminal'] not in self.rows:
                raise CoreError('not_found')
            return self.rows[params['terminal']]
        if method == 'terminal.read':
            return dict(how='screen', complete=True, text=self.rows[params['terminal']]['text'])
        if method == 'terminal.send':
            return {'receipt': 'sent', 'turn': 4}
        if method == 'terminal.run':
            row = self.row(f't{90 + len(self.rows)}', params['argv'][0], params['cwd'], labels=params['labels'], text='')
            if self.lose_launch:
                self.lose_launch = False
                raise OSError('The reply was lost')
            return row
        if method == 'machine.exec' and self.exec:
            return self.exec(params)
        raise ValueError(f'Not part of this desk: {method}')

    def named(self, method):
        return [params for name, params in self.calls if name == method]


class DiscussCase(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(dir='/tmp'))).resolve()
        for part in ('nexus', 'alpha', 'alpha2', 'beta', '.gemini/antigravity-cli/brain'):
            (self.root / part).mkdir(parents=True, mode=0o700)
        self.now = time.time()
        self.desk = Desk(self.root)
        clock = SimpleNamespace(time=lambda: self.now, monotonic=time.monotonic)

        @contextmanager
        def core():
            yield self.desk.call

        for target, name, value in (
                (discussion, 'time', clock), (native_session, 'herdr', core), (native_session, 'environment', dict),
                (fleet_identity, 'sessions', lambda: list(self.desk.omp.values())), (fleet_identity, 'wake', self.desk.wake),
                (fleet_agy_leader, 'proof', self.desk.proof), (fleet_agy, 'native_home', lambda: self.root),
                (discussion, 'shutil', SimpleNamespace(which=lambda name, path=None: f'/bin/{name}'))):
            self.enterContext(patch.object(target, name, value))
        self.store = self.open('host')
        self.nexus, self.alpha, self.beta = (str(uuid4()) for _ in range(3))
        seed_nexus(self.store, self.nexus, self.root / 'nexus')
        _project(self.store, self.alpha, self.root / 'alpha', brief='Ship the heron ledger')
        _project(self.store, self.beta, self.root / 'beta')

    def open(self, name):
        keys = self.__dict__.setdefault('keys', {}).setdefault(name, MemoryKeys())
        return self.enterContext(closing(Store(self.root / name, key_store=keys)))

    def put(self, project, kind='task', store=None, **data):
        store = store or self.store
        old = data.pop('was', None)
        record = store.put(project, kind, old['id'] if old else str(uuid4()), {'title': SECRET_TITLE, 'state': 'open', **data},
                           expected=old and old['revision'], request_id=str(uuid4()))
        return record

    def pin(self, record):
        return {k: record[k] for k in ('project_id', 'kind', 'id', 'revision')}

    def do(self, op, store=None, **args):
        return discussion.handle(store or self.store, 'discussion.' + op, args)

    def offered(self, *projects, store=None, **args):
        return self.do('sessions', store, projects=list(projects), **args)

    def pick(self, records, terminal, store=None, **extra):
        found = self.offered(*{r['project_id'] for r in records}, store=store, **extra)['sessions']
        row = next(s for s in found if s['address'] == terminal)
        return dict(id=str(uuid4()), items=[self.pin(r) for r in records],
                    session={k: row[k] for k in ('device_id', 'harness', 'session_id', 'address', 'name')}, **extra)

    def start(self, records, terminal, **extra):
        body = self.pick(records, terminal, **extra)
        return self.do('start', **body)['id']

    def tick(self, seconds=1, store=None, **kwargs):
        self.now += seconds
        discussion.tick(store or self.store, **kwargs)

    def state(self, key, store=None):
        item = next(i for i in self.do('status', store)['items'] if i['id'] == key)
        return item['state'], item['reason']

    def read(self, key, proof, harness='omp', **extra):
        return self.do('read', id=key, harness=harness, session_id=proof['session_id'], **extra).get('text')

    def arrive(self, proof, text, **row):
        entry = {'type': 'custom_message', 'customType': 'maven.discussion', 'content': text, **row}
        with open(proof['session_file'], 'a') as log:
            log.write(json.dumps(entry) + '\n')

    def log(self, proof, name, content, **row):
        path = self.root / '.gemini/antigravity-cli/brain' / proof['session_id'] / '.system_generated/logs' / name
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open('a') as out:
            out.write(json.dumps({'type': 'SYSTEM_MESSAGE', 'content': content, **row}) + '\n')

    def hook(self, proof, typed, terminal):
        """The real PreInvocation hook, with this store as its service."""
        def service(op, args):
            return discussion.handle(self.store, op, args) if op.startswith('discussion.') else {}

        with patch.dict('os.environ', {'HC_TERMINAL_ID': terminal, 'MAVEN_ROLE': ''}):
            out = agy_hook_runner.process_hook_event(service, dict(
                hookEventName='PreInvocation', conversationId=proof['session_id'], invocationNum=0, lastUserInput=typed,
                artifactDirectoryPath=str(self.root / proof['session_id'])), project_id=self.alpha, runtime_root=self.root / 'host')
        return [s['systemMessage']['systemMessage'] for s in out.get('injectSteps', [])]


class ChoosingTests(DiscussCase):
    def test_same_project_first_then_nexus_and_everything_else_with_a_reason(self):
        desk, alpha = self.desk, self.root / 'alpha'
        desk.add_omp('t1', alpha, role='leader', name='atlas-leader')
        desk.add_omp('t2', alpha, name='side quest')
        desk.add_agy('t3', alpha)
        desk.add_omp('t4', self.root / 'nexus')
        desk.add_omp('t5', self.root / 'beta')
        desk.row('t6', 'omp', alpha)                                     # Opened before the update.
        desk.row('t7', 'agy', alpha)                                     # No prompt yet.
        desk.row('t8', 'codex', alpha)
        desk.add_omp('t9', self.root / 'nexus', role='reviewer')
        desk.add_omp('ta', alpha, labels={'maven_assignment': 'x'})
        desk.add_omp('tb', alpha, parent='t1')
        desk.row('tc', None, alpha)                                      # A shell is not an agent.
        desk.add_omp('td', self.root)
        desk.add_omp('te', alpha)['can_receive'] = False
        desk.rows['t3']['status']['state'] = 'working'
        found = self.offered(self.alpha)['sessions']
        self.assertEqual([(s['address'], s['group']) for s in found if s['group'] != 'other'],
                         [('t1', 'project'), ('t2', 'project'), ('t3', 'project'), ('te', 'project'), ('t4', 'nexus')])
        self.assertEqual({s['address']: s['activity'] for s in found if s['address'] in ('t2', 't3', 'te')},
                         {'t2': 'idle', 't3': 'working', 'te': 'draft'})
        reasons = {s['address']: s['disabled'] for s in found if s['group'] == 'other'}
        self.assertEqual(set(reasons), {'t5', 't6', 't7', 't8', 't9', 'ta', 'tb', 'td'})
        for address, words in dict(t5='not Directory', t6='Reload', t7='one message', t8='codex', t9='Inbox Reviewer',
                                   ta='worker', tb='another agent', td='folder').items():
            self.assertIn(words, reasons[address])
        # A disabled row cannot be used by calling the service directly either.
        task = self.put(self.alpha)
        with self.assertRaisesRegex(ValueError, 'Works in'):
            self.do('start', **self.pick([task], 't5'))

    def test_project_panel_and_mixed_selections_keep_their_scope(self):
        self.desk.add_omp('t1', self.root / 'alpha')
        self.desk.add_omp('t2', self.root / 'nexus')
        self.desk.add_omp('t3', self.root / 'beta')
        only = self.offered(self.alpha, project_id=self.alpha)
        self.assertEqual([s['address'] for s in only['sessions']], ['t1'])
        with self.assertRaises(ValueError):
            self.offered(self.beta, project_id=self.alpha)
        records = [self.put(self.alpha), self.put(self.beta)]
        both = self.offered(self.alpha, self.beta)
        self.assertEqual([(s['address'], s['group']) for s in both['sessions']], [('t2', 'nexus'), ('t1', 'other'), ('t3', 'other')])
        self.assertIn('Nexus', both['sessions'][1]['disabled'])
        self.assertEqual([f['path'] for f in both['start']['folders']], [str(self.root / 'nexus')])
        with self.assertRaises(ValueError):
            self.do('start', **self.pick(records, 't1'))
        with self.assertRaises(ValueError):
            self.do('start', **self.pick(records, 't2'), project_id=self.alpha)
        self.assertEqual(self.do('status')['items'], [])

    def test_only_records_meant_for_discussion_can_be_chosen(self):
        self.desk.add_omp('t1', self.root / 'alpha')
        body = self.pick([self.put(self.alpha)], 't1')
        for kind in ('message', 'secret', 'grant', 'effect', 'job'):
            with self.assertRaisesRegex(ValueError, 'cannot be discussed'):
                self.do('start', **{**body, 'items': [{**body['items'][0], 'kind': kind}]})
        with self.assertRaisesRegex(ValueError, 'once'):
            self.do('start', **{**body, 'items': body['items'] * 2})
        for kind in ('knowledge', 'inventory.asset', 'note', 'decision', 'workstream', 'finding'):
            record = self.put(self.alpha, kind)
            self.assertEqual(self.do('start', **self.pick([record], 't1'))['count'], 1, kind)


class DeliveryTests(DiscussCase):
    def test_exact_context_arrives_once_and_only_its_transcript_is_a_receipt(self):
        omp = self.desk.add_omp('t1', self.root / 'alpha')
        first = self.put(self.alpha, title='Collect feathers')
        hidden = self.put(self.beta, title='Unrelated beta work')
        task = self.put(self.alpha, notes=SECRET_NOTE, criteria=[{'title': 'Ledger balances', 'done': False}],
                        blocked_by=[{'project_id': p['project_id'], 'id': p['id']} for p in (first, hidden)])
        body = self.pick([task], 't1')
        key = self.do('start', **body)['id']
        self.assertEqual(self.do('start', **body)['id'], key)  # A retried click is the same request.
        with self.assertRaisesRegex(ValueError, 'different recipient'):
            self.do('start', **{**body, 'items': [self.pin(first)]})
        self.tick()
        self.tick()
        self.assertEqual(self.desk.woken, [('t1', f'discuss {key}')])
        self.assertIsNone(self.read(key, {'session_id': str(uuid4())}))
        text = self.read(key, omp)
        self.assertIsNone(self.read(key, omp))
        for part in (task['id'], task['revision'], SECRET_TITLE, SECRET_NOTE, 'Ledger balances', 'Collect feathers',
                     'Ship the heron ledger', 'not approval', '1 more not shared'):
            self.assertIn(part, text)
        self.assertNotIn('Unrelated beta work', text)
        self.tick()
        self.assertEqual(self.state(key), ('notified', 'notified'))
        # Quoted, altered or unfinished text is not a receipt.
        self.arrive(omp, text, customType='other')
        self.arrive(omp, text.replace(SECRET_NOTE, 'Something else'))
        self.tick()
        self.assertEqual(self.state(key), ('notified', 'notified'))
        self.arrive(omp, text)
        self.tick()
        self.assertEqual(self.state(key), ('delivered', 'delivered'))
        self.assertEqual(len(self.desk.woken), 1)
        # Record text stays out of Herdr and the queue.
        queue = str([tuple(r) for r in self.store.db.execute('SELECT * FROM hm_discussions')])
        for private in (SECRET_TITLE, SECRET_NOTE):
            self.assertNotIn(private, queue + str(self.desk.calls) + str(self.desk.woken))

    def test_busy_or_drafting_session_waits_and_a_refusal_waits_again(self):
        omp = self.desk.add_omp('t1', self.root / 'alpha')
        omp['can_receive'] = False
        key = self.start([self.put(self.alpha)], 't1')
        self.tick()
        self.assertEqual((self.state(key), self.desk.woken), (('waiting', 'busy'), []))
        # It became busy between the check and the request: a definite refusal is safe to try again.
        omp['can_receive'], self.desk.accepts = True, False
        self.tick()
        self.assertEqual(self.state(key), ('waiting', 'busy'))
        self.desk.accepts = True
        self.tick()
        self.assertTrue(self.read(key, omp))
        # Typing began while the text loaded, so the extension gave it back unsent.
        self.do('release', id=key, harness='omp', session_id=omp['session_id'])
        self.assertEqual(self.state(key), ('waiting', 'busy'))
        self.tick()
        text = self.read(key, omp)
        self.arrive(omp, text)
        self.tick()
        self.assertEqual(self.state(key), ('delivered', 'delivered'))

        omp['can_receive'] = False
        late = self.start([self.put(self.alpha)], 't1')
        self.tick(discussion.WAIT + 1)
        self.assertEqual(self.state(late), ('stopped', 'timed_out'))

    def test_lost_wake_reply_is_never_resent(self):
        self.desk.add_omp('t1', self.root / 'alpha')
        self.desk.accepts = OSError('The connection closed after the request')
        key = self.start([self.put(self.alpha)], 't1')
        for _ in range(3):
            self.tick()
        self.assertEqual((self.state(key), len(self.desk.woken)), (('notified', 'notified'), 1))
        self.tick(discussion.CONFIRM + 1)
        self.tick()
        self.assertEqual((self.state(key), len(self.desk.woken)), (('stopped', 'unconfirmed'), 1))

    def test_queue_survives_a_service_restart(self):
        omp = self.desk.add_omp('t1', self.root / 'alpha')
        omp['can_receive'] = False
        key = self.start([self.put(self.alpha)], 't1')
        self.tick()
        self.store = self.open('host')
        omp['can_receive'] = True
        self.tick()
        text = self.read(key, omp)
        self.store = self.open('host')
        self.arrive(omp, text)
        self.tick()
        self.assertEqual((self.state(key), len(self.desk.woken)), (('delivered', 'delivered'), 1))

    def test_closed_replaced_or_moved_sessions_stop_and_nobody_else_receives_it(self):
        def queued(project=self.alpha):
            omp = self.desk.add_omp('t1', self.root / 'alpha')
            omp['can_receive'] = False
            key = self.start([self.put(project)], 't1')
            self.tick()
            return omp, key

        self.desk.add_omp('t2', self.root / 'alpha')
        _, key = queued()
        self.desk.close('t1')
        self.tick()
        self.assertEqual(self.state(key), ('stopped', 'closed'))

        _, key = queued()
        self.desk.add_omp('t1', self.root / 'alpha')  # /new in the same terminal.
        self.tick()
        self.assertEqual(self.state(key), ('stopped', 'replaced'))

        omp, key = queued()
        omp.update(cwd=str(self.root / 'beta'), can_receive=True)
        self.tick()
        self.assertEqual(self.state(key), ('stopped', 'refused'))
        self.assertEqual(self.desk.woken, [])

        # The same conversation resumed in another terminal is still the one that was chosen.
        omp, key = queued()
        self.desk.close('t1')
        self.desk.add_omp('t8', self.root / 'alpha', session=omp['session_id'])
        self.tick()
        self.assertEqual(self.desk.woken, [('t8', f'discuss {key}')])

    def test_changed_or_newly_restricted_records_are_not_sent(self):
        omp = self.desk.add_omp('t1', self.root / 'alpha')
        task = self.put(self.alpha)
        stale = self.pick([task], 't1')
        omp['can_receive'] = False
        waiting = self.start([task], 't1')
        omp['can_receive'] = True
        self.put(self.alpha, was=task, title='Edited')
        with self.assertRaisesRegex(ValueError, 'changed'):
            self.do('start', **stale)
        self.tick()
        self.assertEqual((self.state(waiting), self.desk.woken), (('stopped', 'changed'), []))
        # It can also change between the wake and the read.
        task = self.put(self.alpha)
        key = self.start([task], 't1')
        self.tick()
        self.put(self.alpha, was=task, title='Edited')
        self.assertIsNone(self.read(key, omp))
        self.assertEqual(self.state(key), ('stopped', 'changed'))
        task = self.put(self.alpha)
        key = self.start([task], 't1')
        self.tick()
        self.store.restrict('project', self.alpha, destinations=['model'])
        self.assertIsNone(self.read(key, omp))
        self.assertEqual(self.state(key), ('stopped', 'withheld'))

    def test_cancel_works_only_before_the_session_is_woken(self):
        omp = self.desk.add_omp('t1', self.root / 'alpha')
        omp['can_receive'] = False
        key = self.start([self.put(self.alpha)], 't1')
        stale = self.store.db.execute('SELECT * FROM hm_discussions').fetchone()
        self.assertEqual(self.do('cancel', id=key)['reason'], 'cancelled')
        # A pass that had already picked it up must not send it.
        omp['can_receive'] = True
        discussion._advance(self.store, stale)
        self.assertEqual((self.state(key), self.desk.woken), (('stopped', 'cancelled'), []))
        key = self.start([self.put(self.alpha)], 't1')
        self.tick()
        self.assertEqual(self.do('cancel', id=key)['state'], 'notified')

    def test_earlier_handoffs_are_dropped_not_replayed(self):
        for table in ('ui_discuss_handoffs', 'hm_discussion_bindings', 'hm_discussion_deliveries'):
            self.store.db.execute(f'CREATE TABLE {table}(id TEXT)')
            self.store.db.execute(f"INSERT INTO {table}(id) VALUES('old')")
        self.assertEqual(self.do('status'), {'items': []})
        self.tick()
        left = {r[0] for r in self.store.db.execute("SELECT name FROM sqlite_schema WHERE name LIKE '%discuss%' AND type='table'")}
        self.assertEqual((left, self.desk.woken), ({'hm_discussions'}, []))


class AgyTests(DiscussCase):
    def test_draft_waits_then_one_notice_loads_the_text_through_the_hook(self):
        agy = self.desk.add_agy('t1', self.root / 'alpha')
        self.desk.rows['t1']['text'] = AGY_EMPTY.replace('\n>\n', '\n> half a thought\n')
        key = self.start([self.put(self.alpha, notes=SECRET_NOTE)], 't1')
        self.tick()
        self.assertEqual((self.state(key), self.desk.named('terminal.send')), (('waiting', 'busy'), []))
        self.desk.rows['t1']['text'] = AGY_EMPTY
        self.tick()
        self.tick()
        sent, = self.desk.named('terminal.send')
        self.assertEqual((sent['terminal'], sent['if']), ('t1', 'idle'))
        self.assertNotIn(SECRET_TITLE, str(self.desk.calls))
        self.assertEqual(self.hook(agy, 'What about ' + sent['text'], 't1'), [])
        self.assertEqual(self.hook({'session_id': str(uuid4())}, sent['text'], 't2'), [])
        text, = self.hook(agy, sent['text'], 't1')
        self.assertIn(SECRET_NOTE, text)
        self.log(agy, 'transcript.jsonl', text)
        self.log(agy, 'transcript_full.jsonl', text, type='USER_INPUT')
        self.tick()
        self.assertEqual(self.state(key), ('notified', 'notified'))
        self.log(agy, 'transcript_full.jsonl', f'The following is a <SYSTEM_MESSAGE>\n{text}\n</SYSTEM_MESSAGE>')
        self.tick()
        self.assertEqual(self.state(key), ('delivered', 'delivered'))

    def test_other_conversation_or_exit_in_that_terminal_stops_it(self):
        for change, reason in ((lambda: self.desk.agy['t1'].update(session_id=str(uuid4())), 'replaced'),
                               (lambda: self.desk.close('t1'), 'closed')):
            self.desk.add_agy('t1', self.root / 'alpha')
            self.desk.rows['t1']['status']['state'] = 'working'
            key = self.start([self.put(self.alpha)], 't1')
            self.tick()
            change()
            self.tick()
            self.assertEqual((self.state(key), self.desk.named('terminal.send')), (('stopped', reason), []))


class NewSessionTests(DiscussCase):
    def begin(self, records, harness, **extra):
        start = self.offered(*{r['project_id'] for r in records})['start']
        return self.do('start', id=str(uuid4()), items=[self.pin(r) for r in records],
                       new=dict(folder=start['folders'][0]['id'], harness=harness), **extra)['id']

    def test_omp_starts_once_in_the_bound_folder_even_if_the_launch_reply_is_lost(self):
        leader = self.desk.add_omp('t1', self.root / 'alpha', role='leader')
        self.desk.lose_launch = True
        key = self.begin([self.put(self.alpha)], 'omp')
        self.tick()
        self.tick()
        run, = self.desk.named('terminal.run')
        self.assertEqual((run['argv'][:2], run['cwd']), (['omp', '--session-id'], str(self.root / 'alpha')))
        self.assertNotIn(SECRET_TITLE, str(run))
        item, = self.do('status')['items']
        self.assertEqual((item['reason'], bool(item['address'])), ('starting', True))
        self.tick(discussion.STARTUP + 1)
        self.assertEqual(self.state(key), ('waiting', 'startup'))
        new = self.desk.add_omp(item['address'], self.root / 'alpha', session=run['argv'][2])
        self.tick()
        self.assertEqual(self.desk.woken, [(item['address'], f'discuss {key}')])
        self.arrive(new, self.read(key, new))
        self.tick()
        self.assertEqual(self.state(key), ('delivered', 'delivered'))
        self.assertEqual((self.desk.omp['t1'], leader['role']), (leader, 'leader'))

    def test_agy_starts_with_the_notice_and_only_that_terminal_can_load_it(self):
        records = [self.put(self.alpha), self.put(self.beta)]
        key = self.begin(records, 'agy')
        self.tick()
        run, = self.desk.named('terminal.run')
        self.assertEqual((run['argv'], run['cwd']), (['agy', '-i', discussion.notice(key)], str(self.root / 'nexus')))
        address = self.do('status')['items'][0]['address']
        self.tick(discussion.STARTUP + 1)
        self.assertEqual(self.state(key), ('notified', 'startup'))  # Folder trust or sign-in may still need the person.
        agy = {'session_id': str(uuid4())}
        self.assertEqual(self.hook(agy, run['argv'][2], 't1'), [])
        text, = self.hook(agy, run['argv'][2], address)
        self.assertEqual(text.count('\ntask '), 2)
        self.log(agy, 'transcript_full.jsonl', text)
        self.tick()
        self.assertEqual((self.state(key), self.desk.named('terminal.send')), (('delivered', 'delivered'), []))

    def test_failures_are_bounded_and_missing_folders_are_explained(self):
        with patch.object(self.desk, 'call', side_effect=self.failing(self.desk.call)):
            key = self.begin([self.put(self.alpha)], 'omp')
            for _ in range(10):
                self.tick(31)
        self.assertEqual(self.state(key), ('stopped', 'launch_failed'))
        self.assertEqual(self.failed, discussion.LAUNCHES)
        gamma = str(uuid4())
        self.store.put(gamma, 'project', gamma, dict(title='Gamma', state='active'), expected=None, request_id=str(uuid4()))
        start = self.offered(gamma)['start']
        self.assertEqual((start['folders'], start['reason']), ([], 'Gamma has no folder on this machine.'))
        with self.assertRaisesRegex(ValueError, 'no folder'):
            self.do('start', id=str(uuid4()), items=[self.pin(self.put(gamma))], new=dict(folder='x', harness='omp'))

    def failing(self, call):
        self.failed = 0

        def inner(method, **params):
            if method == 'terminal.run':
                self.failed += 1
                raise ValueError('No such program')
            return call(method, **params)
        return inner


class RemoteTests(DiscussCase):
    """Two enrolled profiles. The desk is the host's; the origin reaches it only through machine.exec."""

    def setUp(self):
        super().setUp()
        self.origin = self.open('origin')
        _pair(self.origin, self.store)
        self.worker = self.enterContext(ThreadPoolExecutor(1))
        self.desk.machines = [dict(id='b' * 32, name='box', state='connected'), dict(id='c' * 32, name='spare', state='connected')]

        @contextmanager
        def channel(core, stop=None):
            yield self.desk.call

        self.enterContext(patch.object(peer_hc, 'channel', channel))
        sync.handle(self.origin, 'peer.herdr.configure', dict(
            peer_id=self.store.device_id, local_core='a' * 32, remote_core='b' * 32, receiver=False, route='box',
            remote_root=str(self.store.root), remote_python='/opt/fixture/bin/python'))
        self.desk.exec, self.payloads, self.lose = self.execute, [], False
        self.sync()

    def execute(self, params):
        self.assertEqual((params['on'], params['argv'][-3], params['argv'][-1].partition('.')[0]), ('box', str(self.store.root), 'discussion'))
        sent = base64.b64decode(params['input']).decode()
        self.payloads.append(sent)
        result = discussion.handle(self.store, params['argv'][-1], json.loads(sent))
        if self.lose:
            raise OSError('The reply was lost')
        return dict(code=0, truncated=False, timed_out=False, stdout=base64.b64encode(json.dumps(result).encode()).decode())

    def sync(self):
        port = _port()
        listener = self.worker.submit(_serve, self.store.root, self.store.key_store, self.origin.device_id, port)
        _connect(listener, lambda: peer_transport.exchange(self.origin, self.store.device_id, HOST, port, timeout=3))
        listener.result()

    def choose(self, record):
        body = self.pick([record], 'box/t1', store=self.origin, device_id=self.store.device_id)
        body.pop('device_id')
        return body

    def both(self, seconds=1):
        self.tick(seconds, store=self.origin, remote=True)
        self.tick(0)
        self.tick(0, store=self.origin, remote=True)

    def test_remote_session_gets_the_hosts_copy_and_the_origin_mirrors_its_receipt(self):
        omp = self.desk.add_omp('t1', self.root / 'alpha')
        local = self.offered(self.alpha, store=self.origin)
        self.assertEqual([(m['name'], m['state']) for m in local['machines']], [('box', 'connected'), ('spare', 'not_linked')])
        task = self.put(self.alpha, notes=SECRET_NOTE)
        self.sync()
        body = self.choose(task)
        self.lose = True
        key = self.do('start', self.origin, **body)['id']
        self.both()
        self.assertEqual(self.state(key, self.origin), ('waiting', 'offline'))
        self.assertEqual(self.desk.woken, [('t1', f'discuss {key}')])
        self.lose = False
        self.both()
        self.assertEqual(self.state(key, self.origin), ('notified', 'notified'))
        text = self.read(key, omp)
        self.assertIn(SECRET_NOTE, text)
        self.arrive(omp, text)
        self.tick()
        self.both()
        self.assertEqual((self.state(key, self.origin), len(self.desk.woken)), (('delivered', 'delivered'), 1))
        self.assertEqual(self.do('status')['items'], [])  # The host's own dashboard did not ask for it.
        for private in (SECRET_TITLE, SECRET_NOTE, 'Ship the heron ledger'):
            self.assertNotIn(private, str(self.payloads))

    def test_offline_waits_and_the_chosen_conversation_is_never_swapped(self):
        self.desk.add_omp('t1', self.root / 'alpha')
        task = self.put(self.alpha)
        self.sync()
        key = self.do('start', self.origin, **self.choose(task))['id']
        self.desk.machines[0]['state'] = 'reconnecting'
        self.both()
        self.assertEqual((self.state(key, self.origin), self.desk.woken), (('waiting', 'offline'), []))
        # The other machine restarted meanwhile: a different conversation now sits in that terminal.
        self.desk.close('t1')
        self.desk.add_omp('t1', self.root / 'alpha')
        self.desk.machines[0]['state'] = 'connected'
        self.both()
        self.assertEqual((self.state(key, self.origin), self.desk.woken), (('stopped', 'closed'), []))

        key = self.do('start', self.origin, **self.choose(task))['id']
        self.desk.machines[0]['state'] = 'reconnecting'
        self.both(discussion.WAIT + 1)
        self.assertEqual(self.state(key, self.origin), ('stopped', 'timed_out'))

    def test_unsynced_waits_visibly_for_a_limit_and_is_not_called_stale(self):
        omp = self.desk.add_omp('t1', self.root / 'alpha')
        def begin():
            return self.do('start', self.origin, **self.choose(self.put(self.alpha, store=self.origin)))['id']

        key = begin()
        self.both()
        self.assertEqual((self.state(key, self.origin), self.desk.woken), (('waiting', 'syncing'), []))
        self.sync()
        self.both()
        self.assertTrue(self.read(key, omp))
        never = begin()
        self.both()
        self.assertEqual(self.state(never, self.origin), ('waiting', 'syncing'))
        self.both(discussion.SYNC_WAIT + 1)
        self.assertEqual(self.state(never, self.origin), ('stopped', 'not_synced'))

    def test_both_devices_sharing_rules_apply_until_handover(self):
        omp = self.desk.add_omp('t1', self.root / 'alpha')
        omp['can_receive'] = False
        task = self.put(self.alpha)
        self.sync()
        body = self.choose(task)
        key = self.do('start', self.origin, **body)['id']
        self.both()
        self.assertEqual(self.state(key, self.origin), ('waiting', 'busy'))
        self.origin.restrict('project', self.alpha, destinations=['direct'])
        omp['can_receive'] = True
        self.both()
        self.assertEqual((self.state(key, self.origin), self.desk.woken), (('stopped', 'withheld'), []))
        with self.assertRaisesRegex(ValueError, 'sharing policy'):
            self.do('start', self.origin, **{**body, 'id': str(uuid4())})

    def test_cancel_reaches_the_host_and_an_unenrolled_origin_is_refused(self):
        self.desk.add_omp('t1', self.root / 'alpha')['can_receive'] = False
        task = self.put(self.alpha)
        self.sync()
        key = self.do('start', self.origin, **self.choose(task))['id']
        self.both()
        self.lose = True
        with self.assertRaisesRegex(ValueError, 'may still be delivered'):
            self.do('cancel', self.origin, id=key)
        self.lose = False
        self.assertEqual(self.do('cancel', self.origin, id=key)['reason'], 'cancelled')
        self.desk.omp['t1']['can_receive'] = True
        self.both()
        self.assertEqual(self.desk.woken, [])
        with self.assertRaises(ValueError):
            self.do('accept', id=str(uuid4()), origin=str(uuid4()), items=[self.pin(task)], ttl=60,
                    session=dict(harness='omp', session_id=self.desk.omp['t1']['session_id']))
