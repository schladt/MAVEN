"""Project reconciliation: real stores, queue and write rules on temporary profiles, with a synthetic Herdr core."""
import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
import io
import json
import re
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from tests import test_maven_discussion
from tests.test_maven_discussion import DiscussCase
from tests.test_maven_peer_transport import _pair
from tools import fleet_agy_leader, fleet_identity, fleet_reconcile, team_launch
from tools.maven import capture, discussion, peer_hc, peer_revision, reconcile, runtime, service, sync, version_fleet
from tools.maven.runtime import Runtime
from tools.team_case import TeamInputError


CAPTURE = {name: getattr(capture, name) for name in ('request', 'coverage')}


class ReconcileCase(DiscussCase):
    def setUp(self):
        super().setUp()
        self.runtime = Runtime(self.root / 'host', store_factory=lambda root: self.open('host'))
        self.covered = dict(state='current', bytes_behind=0, captured_through=None, sessions=[])
        self.woken_sources = []
        for target, name, value in (
                (reconcile, 'time', SimpleNamespace(time=lambda: self.now)), (version_fleet, '_hosts', lambda minute: {}),
                (capture, 'request', lambda store, project: self.woken_sources.append(project)),
                (capture, 'coverage', lambda store, project: json.loads(json.dumps(self.covered)))):
            self.enterContext(patch.object(target, name, value))

    def omp(self, terminal, folder, **extra):
        proof = self.desk.add_omp(terminal, self.root / folder, **extra)
        proof['can_reconcile'] = True
        return proof

    def call(self, op, store=None, **args):
        return reconcile.handle(store or self.store, 'reconcile.' + op, args)

    def typed(self, proof, command='/maven-reconcile', harness='omp', request=None, **extra):
        return self.call('begin', request=request or str(uuid4()), harness=harness, session_id=proof['session_id'],
                         command=command, **extra)

    def step(self, proof, action, harness='omp', **args):
        return self.call('step', harness=harness, session_id=proof['session_id'], action=action, **args)

    def turn(self, project, text, ago=60, role='owner', store=None, **data):
        key = 'turn-' + uuid4().hex[:20]
        return (store or self.store).put(project, 'turn', key, dict(
            turn_id=key, role=role, content=text, harness='omp', harness_session_id=str(uuid4()),
            created_at=reconcile._iso(self.now - ago), **data), expected=None, request_id=key)

    def session(self, state, ago=None, gaps=(), behind=9):
        return dict(harness='omp', session_id='s', state=state, bytes_behind=behind, gaps=list(gaps),
                    last_captured_at=ago if ago is None else reconcile._iso(self.now - ago))

    def cover(self, *sessions):
        states = {s['state'] for s in sessions}
        self.covered = dict(state=next((s for s in ('blocked', 'catching_up', 'partial', 'current') if s in states), 'none'),
                            bytes_behind=0, captured_through=reconcile._iso(self.now), sessions=list(sessions))

    def arrives(self, project, kind, key, data, parents, store=None):
        """One revision as another device's sync would deliver it."""
        store = store or self.store
        item = peer_revision.make(project, kind, key, data, parents, str(uuid4()), str(uuid4()))
        with store.transaction():
            store._accept(item)
        return item

    def dispute(self, project, store=None):
        store = store or self.store
        old = store.get(project, 'project', project)
        store.put(project, 'project', project, {**old['data'], 'title': 'Here'}, expected=old['revision'], request_id=str(uuid4()))
        self.arrives(project, 'project', project, {**old['data'], 'title': 'There'}, [old['revision']], store)
        with self.assertRaises(ValueError):
            store.get(project, 'project', project)

    def read(self, proof, **extra):
        """Every page of the current project, and the number of the last."""
        texts, number = [], 0
        while True:
            text = self.step(proof, 'next', page=number, **extra)['text']
            if '[End of page' not in text:
                return '\n'.join(texts), number
            texts.append(text)
            number += 1

    def review(self, proof, project, **finish):
        text, page = self.read(proof)
        return text, self.step(proof, 'finish', **{'project_id': project, 'page': page, **finish})

    def picked(self, proof, project):
        """One project chosen on its dashboard row, delivered to this session."""
        run = self.call('start', **self.choose(proof['terminal'], projects=[project]))
        self.tick()
        self.assertIn(project, DiscussCase.read(self, run['id'], proof))
        return run

    def remember(self, text, status='active', was=None, **data):
        key = was['id'] if was else 'mem-' + uuid4().hex[:16]
        return self.store.put(self.alpha, 'memory_item', key, dict(
            memory_id=key, workstream_id='side', category='outstanding_work', topic='Herons', content=text, status=status,
            authority='agent', evidence_type='agent_assertion', updated_at=reconcile._iso(self.now), **data),
            expected=was and was['revision'], request_id=str(uuid4()))

    def row(self, project, store=None, **args):
        return next(p for p in self.call('overview', store, **args)['projects'] if p['project_id'] == project)

    def choose(self, terminal, store=None, **target):
        asked = {k: v for k, v in target.items() if k in ('projects', 'all', 'project_id', 'device_id')}
        found = discussion.handle(store or self.store, 'discussion.sessions', dict(action='reconcile', **asked))['sessions']
        row = next(s for s in found if s['address'] == terminal)
        target.pop('device_id', None)
        return dict(id=str(uuid4()), session={k: row[k] for k in ('device_id', 'harness', 'session_id', 'address', 'name')}, **target)

    def records(self, project):
        return self.store.list(project, 'reconciliation')


class CommandTests(ReconcileCase):
    def test_scope_comes_from_the_session_and_flags_need_nexus(self):
        alpha, nexus = self.omp('t1', 'alpha'), self.omp('t2', 'nexus')
        begun = self.typed(alpha)
        self.assertIn(self.alpha, begun['text'])
        self.assertIn('maven_reconcile', begun['text'])
        self.assertEqual([p['project_id'] for p in self.row_run(begun)['projects']], [self.alpha])
        self.assertIn('Nexus session', self.typed(alpha, '/maven-reconcile --all')['error'])
        # Bare in Nexus means Nexus itself, never the portfolio.
        self.assertEqual([p['project_id'] for p in self.row_run(self.typed(nexus))['projects']], [self.nexus])

    def row_run(self, begun):
        return reconcile._run(self.store, discussion._row(self.store, begun['run']))

    def test_unsupported_or_relayed_text_starts_nothing(self):
        nexus = self.omp('t1', 'nexus')
        for command in ('/maven-reconcile now', '/maven-reconcile --force', '/maven-reconcile --all --all', '/maven-reconcile --full',
                        '/maven-reconcile --all --full', f'/maven-reconcile --project {self.alpha}',
                        f'/maven-reconcile --project={self.alpha}', '/maven-reconcile --all\n\nand then this',
                        '<hc from="t5">/maven-reconcile --all</hc>', '> /maven-reconcile', 'Please run /maven-reconcile',
                        '/maven-reconciled', '', '"/maven-reconcile'):
            with self.subTest(command):
                self.assertRegex(self.typed(nexus, command)['error'], 'Nothing was started')
        self.assertIsNone(self.store.db.execute('SELECT 1 FROM hm_discussions').fetchone())

    def test_unbound_reviewer_worker_helper_unproved_and_reused_sessions_are_refused(self):
        self.omp('t1', 'alpha')
        refused = [self.omp('t2', 'nexus', role='reviewer'), self.omp('t3', 'alpha', labels={'maven_assignment': 'x'}),
                   self.omp('t4', 'alpha', parent='t1'), self.omp('t5', '.'), {'session_id': str(uuid4())}]
        old = self.desk.add_omp('t6', self.root / 'alpha')  # Its extension predates reconciliation.
        twice = self.omp('t7', 'alpha')
        self.omp('t8', 'alpha', session=twice['session_id'])
        for proof in (*refused, old, twice):
            self.assertRegex(self.typed(proof)['error'], 'Nothing was')
        self.assertIsNone(self.store.db.execute('SELECT 1 FROM hm_discussions').fetchone())

    def test_repeating_a_request_or_the_command_returns_to_the_same_run(self):
        alpha, rival, request = self.omp('t1', 'alpha'), self.omp('t2', 'alpha'), str(uuid4())
        first = self.typed(alpha, request=request)
        self.assertEqual(self.typed(alpha, request=request), first)
        self.assertEqual(self.typed(alpha)['run'], first['run'])
        self.assertIn('Already being reconciled', self.typed(rival)['error'])
        self.assertEqual(self.store.db.execute('SELECT count(*) FROM hm_discussions').fetchone()[0], 1)
        self.step(alpha, 'cancel')
        self.assertIn('already ended', self.typed(alpha, request=request)['error'])

    def test_agy_is_told_why_nothing_started_and_how_to_run_each_step(self):
        agy = self.desk.add_agy('t1', self.root / 'alpha')
        refused = self.typed(agy, '/maven-reconcile --all', harness='agy', terminal='t1')
        self.assertIn('did not start', refused['text'])
        self.assertIn('error', self.typed(agy, harness='agy', terminal='t9'))
        text = self.typed(agy, harness='agy', terminal='t1')['text']
        self.assertIn('reconcile next', text)
        self.assertIn(str(self.store.root), text)
        # The hook names a step, not a UUID. Seeing it again returns to the same run.
        runs = {self.typed(agy, harness='agy', terminal='t1', request='12:/maven-reconcile')['run'] for _ in range(2)}
        self.assertEqual(len(runs), 1)
        self.put(self.alpha)
        self.assertIn('# Tasks', self.step(agy, 'next', harness='agy', page=0)['text'])


class EvidenceTests(ReconcileCase):
    def test_first_review_pages_the_baseline_and_the_next_only_covers_changes(self):
        omp = self.omp('t1', 'alpha')
        for n in range(40):
            self.turn(self.alpha, f'Exchange {n:02} ' + 'word ' * 200, ago=5000 - n)
        self.turn(self.alpha, 'RAW TOOL OUTPUT', role='tool')
        self.put(self.alpha, title='Closed long ago', state='completed')
        open_task = self.put(self.alpha, title='Still open')
        self.put(self.alpha, 'knowledge', title='House rule', body='Weigh every heron', status='accepted')
        self.typed(omp)
        text, done = self.review(omp, self.alpha)
        for n in range(40):
            self.assertEqual(text.count(f'Exchange {n:02} '), 1)
        for part in ('Closed long ago', 'Still open', open_task['revision'], 'Weigh every heron', 'No complete review'):
            self.assertIn(part, text)
        self.assertNotIn('RAW TOOL OUTPUT', text)
        self.assertEqual((done['status'], self.woken_sources), ('completed', [self.alpha]))
        self.assertEqual(self.row(self.alpha)['latest']['coverage']['tool_turns'], 1)

        self.now += 100
        self.turn(self.alpha, 'A later decision', ago=10)
        self.turn(self.alpha, 'History captured late', ago=4000)
        self.typed(omp)
        text, done = self.review(omp, self.alpha)
        for part in ('A later decision', 'History captured late', 'Still open'):
            self.assertIn(part, text)
        for part in ('Exchange', 'Closed long ago', 'Weigh every heron'):
            self.assertNotIn(part, text)
        self.assertEqual(done['status'], 'completed')

    def test_an_earlier_kind_of_review_is_no_checkpoint_but_keeps_its_date(self):
        omp = self.omp('t1', 'alpha')
        self.turn(self.alpha, 'I promised Ada the heron count', ago=9000)
        self.typed(omp)
        self.step(omp, 'next', page=0)
        closed = self.step(omp, 'save_task', project_id=self.alpha, key='old', data={'title': 'Settled then', 'state': 'completed'})
        self.review(omp, self.alpha)
        last = self.row(self.alpha)['last']
        # As the previous version left it.
        self.store.db.execute('ALTER TABLE hm_reconciles DROP COLUMN whole')
        self.now += 100
        for finish, expected in ((dict(partial='Stopped'), 'partial'), ({}, 'completed')):
            self.typed(omp)
            self.assertEqual(self.row(self.alpha)['last'], last)
            text, done = self.review(omp, self.alpha, **finish)
            for part in ('I promised Ada', closed['id'], 'No complete review'):
                self.assertIn(part, text)
            self.assertEqual(done['status'], expected)
            self.now += 100
        self.assertNotEqual(self.row(self.alpha)['last'], last)
        # Nothing new: only open work and active memory are left to check.
        self.typed(omp)
        text, done = self.review(omp, self.alpha)
        self.assertNotIn('I promised Ada', text)
        self.assertNotIn(closed['id'], text)
        self.assertEqual((done['status'], sum(done['counts'].values())), ('completed', 0))

    def test_active_memory_of_any_workstream_is_served_every_time(self):
        omp, active = self.omp('t1', 'alpha'), self.remember('Reply to Ada about the herons')
        for status in ('superseded', 'completed', 'abandoned', 'contradicted'):
            self.remember(f'Was {status}', status)
        for _ in range(2):
            self.typed(omp)
            text, done = self.review(omp, self.alpha)
            self.assertEqual((text.count('Reply to Ada'), done['status']), (1, 'completed'))
            self.assertIn('workstream side', text)
            self.assertNotIn('Was ', text)
            self.now += 10
        self.remember('Reply to Ada about the herons', 'superseded', was=active)
        self.typed(omp)
        self.assertNotIn('Reply to Ada', self.review(omp, self.alpha)[0])

    def test_a_long_message_is_served_to_its_end(self):
        omp = self.omp('t1', 'alpha')
        self.turn(self.alpha, 'word ' * 2000 + 'and I owe Ada a reply')
        self.typed(omp)
        self.assertIn('I owe Ada a reply', self.review(omp, self.alpha)[0])

    def test_evidence_withheld_from_one_review_is_served_once_allowed(self):
        omp, task, turn = self.omp('t1', 'alpha'), self.put(self.alpha, title='Hidden plan', state='completed'), self.turn(self.alpha, 'Hidden words')
        with patch.object(discussion, '_is_model_permitted', lambda store, project, kind, key, data: key not in (task['id'], turn['id'])):
            for _ in range(2):
                self.typed(omp)
                text, done = self.review(omp, self.alpha)
                self.assertEqual(('Hidden' in text, done['status'], self.row(self.alpha)['latest']['coverage']['withheld']),
                                 (False, 'completed', 2))
                self.now += 10
        for expected in (True, False):
            self.typed(omp)
            text, _ = self.review(omp, self.alpha)
            self.assertEqual(('Hidden plan' in text, 'Hidden words' in text), (expected, expected))
            self.now += 10

    def test_a_lost_page_is_served_again_and_skipping_one_is_refused(self):
        omp = self.omp('t1', 'alpha')
        for n in range(30):
            self.turn(self.alpha, f'Exchange {n:02} ' + 'word ' * 250)
        self.typed(omp)
        first = self.step(omp, 'next', page=0)
        self.assertEqual(self.step(omp, 'next', page=0), first)
        second = self.step(omp, 'next', page=1)
        self.assertEqual(self.step(omp, 'next', page=1), second)
        with self.assertRaisesRegex(ValueError, 'last one sent'):
            self.step(omp, 'next', page=3)
        with self.assertRaisesRegex(ValueError, 'left to review'):
            self.step(omp, 'finish', project_id=self.alpha, page=2)
        early = self.step(omp, 'finish', project_id=self.alpha, page=2, partial='The owner asked me to stop')
        self.assertEqual((early['status'], self.records(self.alpha)), ('partial', []))

    def test_messages_after_the_start_wait_for_the_next_review(self):
        omp = self.omp('t1', 'alpha')
        self.typed(omp)
        self.step(omp, 'next', page=0)
        self.now += 60
        self.turn(self.alpha, 'Said during the review', ago=30)
        text, done = self.review_from(omp, 1)
        self.assertEqual((text, done['status']), ('', 'completed'))
        self.typed(omp)
        self.assertIn('Said during the review', self.review(omp, self.alpha)[0])

    def review_from(self, omp, page):
        text = self.step(omp, 'next', page=page)['text']
        return text if '[End of page' in text else '', self.step(omp, 'finish', project_id=self.alpha, page=page)

    def test_first_page_shows_conflicts_and_lookups_stay_in_the_project(self):
        omp = self.omp('t1', 'alpha')
        turn = self.turn(self.alpha, 'The heron ledger lives in the blue binder. ' + 'detail ' * 400)
        beta = self.put(self.beta, title='Heron secrets elsewhere')
        self.typed(omp)
        disputed = [dict(project_id=self.alpha, kind='task', id='disputed', heads=[{'data': {}}, {'data': {}}])]
        with patch.object(self.store, 'conflicts', return_value=disputed):
            text, done = self.review_open(omp)
        self.assertIn('task disputed: 2 versions', text)
        self.assertEqual((done['status'], done['counts']['conflicts']), ('completed', 1))
        self.typed(omp)
        self.step(omp, 'next', page=0)
        found = self.step(omp, 'evidence', query='heron')['text']
        self.assertIn('blue binder', found)
        self.assertNotIn('elsewhere', found)
        whole = self.step(omp, 'evidence', kind='turn', id=turn['id'])['text']
        self.assertGreater(whole.count('detail'), 390)
        for bad in (dict(kind='task', id=beta['id']), dict(query='heron', project_id=self.beta)):
            with self.assertRaises(ValueError):
                self.step(omp, 'evidence', **bad)

    def review_open(self, omp):
        text, page = self.read(omp)
        return text, self.step(omp, 'finish', project_id=self.alpha, page=page)

    def test_a_message_saved_by_two_machines_is_served_once_and_is_no_conflict(self):
        omp, turn = self.omp('t1', 'alpha'), self.turn(self.alpha, 'Ship on Friday')
        self.arrives(self.alpha, 'turn', turn['id'], {**turn['data'], 'device_id': str(uuid4())}, [])
        self.typed(omp)
        text, done = self.review(omp, self.alpha)
        self.assertEqual((text.count('Ship on Friday'), done['status'], done['counts']['conflicts']), (1, 'completed', 0))

    def test_withheld_evidence_is_counted_not_shown(self):
        omp = self.omp('t1', 'alpha')
        hidden = self.put(self.alpha, title='Hidden plan')
        self.store.restrict('record', {'project_id': self.alpha, 'kind': 'task', 'id': hidden['id']}, destinations=['model'])
        self.typed(omp)
        text, done = self.review(omp, self.alpha)
        self.assertNotIn('Hidden plan', text)
        self.assertEqual((done['status'], self.row(self.alpha)['latest']['coverage']['withheld']), ('completed', 1))


class RightsTests(ReconcileCase):
    def test_writes_reach_only_the_current_project_with_ordinary_limits(self):
        nexus, task = self.omp('t1', 'nexus'), self.put(self.beta, title='Ship it')
        self.picked(nexus, self.beta)
        change = dict(project_id=self.beta, key='ship', id=task['id'], expected=task['revision'], data={'state': 'completed'})
        with self.assertRaisesRegex(ValueError, 'No project is open'):
            self.step(nexus, 'save_task', **change)
        self.step(nexus, 'next', page=0)
        with self.assertRaisesRegex(ValueError, 'Only the current project'):
            self.step(nexus, 'save_task', **{**change, 'project_id': self.alpha})
        saved = self.step(nexus, 'save_task', **change)
        self.assertEqual(saved['status'], 'saved')
        # A reply was lost: the same call returns the first receipt and writes nothing.
        again = self.step(nexus, 'save_task', **change)
        self.assertEqual((again['revision'], again['replayed']), (saved['revision'], True))
        self.assertEqual(len(self.store.history(self.beta, 'task', task['id'])), 2)
        with self.assertRaisesRegex(ValueError, 'different input'):
            self.step(nexus, 'save_task', **{**change, 'data': {'state': 'open'}})
        proposal = self.step(nexus, 'propose', project_id=self.beta, key='rule', title='Rule', body='Weigh it')
        self.assertEqual(self.store.get(self.beta, 'knowledge', proposal['id'])['data']['status'], 'proposed')
        for data in ({'_scope': {}}, {'classification': 'public'}):
            with self.assertRaisesRegex(ValueError, 'sharing attributes'):
                self.step(nexus, 'save_task', project_id=self.beta, key='share', data={'title': 'x', **data})
        accepted = self.put(self.beta, 'knowledge', title='Fact', body='Old', status='accepted')
        with self.assertRaisesRegex(ValueError, 'cannot revise'):
            self.step(nexus, 'propose', project_id=self.beta, key='fact', id=accepted['id'], expected=accepted['revision'],
                      title='Fact', body='New')
        _, page = self.read_rest(nexus)
        done = self.step(nexus, 'finish', project_id=self.beta, page=page, questions=['Retire the old fact?'], dropped=['share', 'fact'])
        self.assertEqual((done['status'], done['counts']),
                         ('completed', dict(tasks_created=0, tasks_updated=1, proposals=1, conflicts=0, open_questions=1)))
        self.assertEqual(self.row(self.beta)['latest']['questions'], ['Retire the old fact?'])

    def test_results_count_what_was_really_created_and_changed(self):
        omp, task = self.omp('t1', 'alpha'), self.put(self.alpha, title='Count herons')
        self.typed(omp)
        self.step(omp, 'next', page=0)

        def save(key, **args):
            return self.step(omp, 'save_task', project_id=self.alpha, key=key, **args)

        new = save('reply', data={'title': 'Reply to Ada'})
        save('reply-due', id=new['id'], expected=new['revision'], data={'priority': 1})
        same = save('same', id=task['id'], expected=task['revision'], data={'title': 'Count herons', 'priority': 3, 'owner': 'owner'})
        done = self.step(omp, 'finish', project_id=self.alpha, page=1)
        # The first save also filled in two defaults, which is a change. Saving the same again is not.
        self.assertEqual((done['counts']['tasks_created'], done['counts']['tasks_updated']), (1, 1))
        self.assertIn(f'Missing tasks recovered: 1\n- Reply to Ada [task {new["id"]}]\nTasks updated: 1\n- Count herons', done['text'])
        self.typed(omp)
        self.step(omp, 'next', page=0)
        save('same', id=task['id'], expected=same['revision'], data={'title': 'Count herons'})
        done = self.step(omp, 'finish', project_id=self.alpha, page=1)
        self.assertEqual((done['counts']['tasks_created'], done['counts']['tasks_updated']), (0, 0))

    def test_a_new_review_cannot_create_an_existing_task_again_whatever_its_state(self):
        omp = self.omp('t1', 'alpha')
        for state in ('completed', 'cancelled', 'open'):
            self.put(self.alpha, title=f'Send the {state} ledger', state=state)
        self.typed(omp)
        self.step(omp, 'next', page=0)
        made = self.step(omp, 'save_task', project_id=self.alpha, key='ada', data={'title': 'Reply to Ada'})
        self.step(omp, 'finish', project_id=self.alpha, page=1, partial='Out of room')
        self.typed(omp)
        self.assertIn(made['id'], self.step(omp, 'next', page=0)['text'])
        before = {r['id']: r['revision'] for r in self.store.list(self.alpha, 'task')}
        for n, title in enumerate(('reply to  ADA', 'Send the completed ledger', 'Send the cancelled ledger', 'Send the open ledger')):
            with self.assertRaisesRegex(ValueError, 'already has this title'):
                self.step(omp, 'save_task', project_id=self.alpha, key=f'again-{n}', data={'title': title})
        # An edit without the revision is refused as one, not as a second task.
        with self.assertRaisesRegex(ValueError, 'Stale revision'):
            self.step(omp, 'save_task', project_id=self.alpha, key='edit', id=made['id'], data={'title': 'Reply to Ada'})
        self.assertEqual({r['id']: r['revision'] for r in self.store.list(self.alpha, 'task')}, before)
        self.turn(self.alpha, 'The ledger was sent')
        found = self.step(omp, 'evidence', query='ledger', kind='task')['text']
        self.assertEqual((found.count('State: completed'), found.count('State: cancelled'), found.count('was sent')), (1, 1, 0))
        self.assertIn('was sent', self.step(omp, 'evidence', query='ledger')['text'])
        # Only the refused edit is unsettled, and the next review says so.
        self.step(omp, 'finish', project_id=self.alpha, page=1, partial='Out of room')
        self.typed(omp)
        text = self.step(omp, 'next', page=0)['text']
        self.assertIn(f'still needed:\n- edit: task {made["id"]}', text)
        self.assertNotIn('again-', text)

    def read_rest(self, proof, page=1):
        while '[End of page' in self.step(proof, 'next', page=page)['text']:
            page += 1
        return None, page

    def test_other_sessions_never_share_the_rights(self):
        nexus = self.omp('t1', 'nexus')
        others = [self.omp('t2', 'nexus'), self.omp('t3', 'nexus', role='reviewer'), self.omp('t4', 'beta', labels={'maven_assignment': 'x'})]
        self.picked(nexus, self.beta)
        self.step(nexus, 'next', page=0)
        change = dict(project_id=self.beta, key='k', data={'title': 'Intruder'})
        for proof in others:
            with self.assertRaisesRegex(ValueError, 'No reconciliation is running'):
                self.step(proof, 'save_task', **change)
        # The chosen conversation itself loses them once it is a worker, or can no longer be proved.
        self.desk.rows['t1']['labels'] = {'maven_assignment': 'x'}
        with self.assertRaisesRegex(ValueError, 'ended'):
            self.step(nexus, 'save_task', **change)
        self.assertEqual(self.store.list(self.beta, 'task'), [])

    def test_rights_end_on_finish_cancel_expiry_closing_replacement_and_moving(self):
        def begin():
            for terminal in list(self.desk.rows):
                self.desk.close(terminal)
            omp = self.omp('t1', 'alpha')
            self.typed(omp)
            self.step(omp, 'next', page=0)
            self.step(omp, 'save_task', project_id=self.alpha, key='probe', data={'title': f'Probe {uuid4()}'})
            return omp

        def denied(omp, reason):
            before = len(self.store.list(self.alpha, 'task'))
            with self.assertRaises(ValueError):
                self.step(omp, 'save_task', project_id=self.alpha, key='late', data={'title': 'Late'})
            self.assertEqual((len(self.store.list(self.alpha, 'task')), self.row(self.alpha)['latest']['reason']), (before, reason))

        omp = begin()
        self.step(omp, 'finish', project_id=self.alpha, page=1)
        denied(omp, 'completed')
        omp = begin()
        self.call('cancel', id=self.row(self.alpha)['latest']['run'], project_id=self.alpha)
        denied(omp, 'cancelled')
        omp = begin()
        self.now += reconcile.LEASE + 1
        denied(omp, 'expired')
        omp = begin()
        self.omp('t1', 'alpha')  # /new in the same terminal.
        self.tick()
        denied(omp, 'replaced')
        omp = begin()
        self.desk.close('t1')
        self.tick()
        self.assertEqual(self.row(self.alpha)['latest']['reason'], 'lost')
        self.tick(reconcile.GONE + 1)
        denied(omp, 'closed')
        omp = begin()
        omp['cwd'] = str(self.root / 'beta')
        denied(omp, 'refused')

    def test_a_restarted_conversation_continues_within_two_minutes(self):
        omp = self.omp('t1', 'alpha')
        self.typed(omp)
        self.step(omp, 'next', page=0)
        self.desk.close('t1')
        self.tick()
        self.omp('t5', 'alpha', session=omp['session_id'])
        self.tick(30)
        self.tick(reconcile.GONE)
        self.assertIn('Current project', self.step(omp, 'status')['text'])
        self.assertEqual(self.step(omp, 'finish', project_id=self.alpha, page=1)['status'], 'completed')

    def test_stale_revision_must_be_settled_before_success(self):
        omp, task = self.omp('t1', 'alpha'), self.put(self.alpha, title='Count herons')
        self.typed(omp)
        self.step(omp, 'next', page=0)
        newer = self.put(self.alpha, was=task, title='Count all herons')
        change = dict(project_id=self.alpha, key='count', id=task['id'], data={'priority': 1})
        with self.assertRaisesRegex(ValueError, 'Stale revision'):
            self.step(omp, 'save_task', expected=task['revision'], **change)
        self.assertEqual(self.store.get(self.alpha, 'task', task['id'])['revision'], newer['revision'])
        with self.assertRaisesRegex(ValueError, 'not settled: count'):
            self.step(omp, 'finish', project_id=self.alpha, page=1)
        self.assertEqual(self.records(self.alpha), [])
        self.step(omp, 'save_task', expected=newer['revision'], **change)
        self.assertEqual(self.step(omp, 'finish', project_id=self.alpha, page=1)['status'], 'completed')
        # Unsettled and stopped deliberately is recorded as partial.
        self.typed(omp)
        self.step(omp, 'next', page=0)
        with self.assertRaises(ValueError):
            self.step(omp, 'save_task', expected=task['revision'], **change)
        done = self.step(omp, 'finish', project_id=self.alpha, page=1, partial='Needs the owner')
        self.assertEqual((done['status'], self.row(self.alpha)['latest']['reason']), ('partial', 'unresolved'))

    def test_a_write_whose_receipt_is_gone_is_not_success(self):
        omp = self.omp('t1', 'alpha')
        self.typed(omp)
        self.step(omp, 'next', page=0)
        self.step(omp, 'save_task', project_id=self.alpha, key='new', data={'title': 'Fresh'})
        with patch.object(runtime, '_receipt', return_value={'status': 'unknown'}), self.assertRaisesRegex(ValueError, 'not settled'):
            self.step(omp, 'finish', project_id=self.alpha, page=1)


class OutcomeTests(ReconcileCase):
    def test_a_review_without_changes_succeeds_and_only_success_moves_the_date(self):
        omp = self.omp('t1', 'alpha')
        self.assertIsNone(self.row(self.alpha)['last'])
        self.typed(omp)
        self.assertEqual(self.review(omp, self.alpha)[1]['status'], 'completed')
        last, record = self.row(self.alpha)['last'], self.records(self.alpha)[0]
        self.assertEqual((last['finished_at'], last['counts']['tasks_updated']), (record['data']['finished_at'], 0))
        self.assertEqual((last['session']['session_id'], record['data']['device_id']), (omp['session_id'], self.store.device_id))
        # A repeated finish after a lost reply changes nothing.
        self.assertEqual(self.step(omp, 'finish', project_id=self.alpha, page=1)['status'], 'completed')
        self.now += 500
        gap = dict(id=1, reason='oversized', start=0, end=9)
        for sessions in ([self.session('partial', 0, [gap])], [self.session('blocked', 0)], [self.session('catching_up', 400)],
                         # Its transcript was deleted before it was read. Nothing is recorded as a gap.
                         [self.session('partial')], [self.session('catching_up', -500), self.session('partial')]):
            self.cover(*sessions)
            self.typed(omp)
            _, page = self.read(omp)
            self.now += reconcile.CATCH_UP + 1
            done = self.step(omp, 'finish', project_id=self.alpha, page=page)
            self.assertEqual((done['status'], self.row(self.alpha)['latest']['reason']), ('partial', 'history'))
        self.assertEqual((self.row(self.alpha)['last'], len(self.records(self.alpha))), (last, 1))
        # A live conversation's own newest lines are after the cutoff and do not count against it.
        self.cover(self.session('catching_up', -1), self.session('current', 9000))
        self.typed(omp)
        self.assertEqual(self.review(omp, self.alpha)[1]['status'], 'completed')
        self.assertNotEqual(self.row(self.alpha)['last'], last)

    def test_history_still_being_read_gets_a_moment_first(self):
        omp = self.omp('t1', 'alpha')
        self.cover(self.session('catching_up'))
        self.typed(omp)
        _, page = self.read(omp)
        with self.assertRaisesRegex(ValueError, 'still being read'):
            self.step(omp, 'finish', project_id=self.alpha, page=page)
        self.turn(self.alpha, 'Caught up now')
        self.cover(self.session('current', 60))
        with self.assertRaisesRegex(ValueError, 'left to review'):
            self.step(omp, 'finish', project_id=self.alpha, page=page)
        self.assertIn('Caught up now', self.step(omp, 'next', page=page)['text'])
        self.assertEqual(self.step(omp, 'finish', project_id=self.alpha, page=page + 1)['status'], 'completed')

    def test_batch_continues_past_failures_and_is_partial(self):
        for n in range(55):
            project = str(uuid4())
            self.store.put(project, 'project', project, dict(title=f'P{n:02}', state='active'), expected=None, request_id=project)
        extra = {state: str(uuid4()) for state in ('archived', 'paused')}
        for state, project in extra.items():
            self.store.put(project, 'project', project, dict(title=state, state=state), expected=None, request_id=project)
        secret = str(uuid4())
        self.store.put(secret, 'project', secret, dict(title='Restricted heron', state='active'), expected=None, request_id=secret)
        self.store.restrict('project', secret, destinations=['model'])
        nexus = self.omp('t1', 'nexus')
        overview = self.call('overview')
        self.assertEqual(overview['eligible'], 58)
        self.assertNotIn(extra['archived'], [p['project_id'] for p in overview['projects']])
        self.assertIn(extra['archived'], [p['project_id'] for p in self.call('overview', archived=True)['projects']])
        self.typed(nexus, '/maven-reconcile --all')
        batch = self.call('overview')['batch']
        ids = [p['project_id'] for p in batch['projects']]
        self.assertEqual((batch['count'], len(set(ids)), ids.count(self.nexus), batch['all']), (58, 58, 1, True))
        self.assertFalse({secret, *extra.values()} & set(ids))
        # One loses access and one is archived before their turn.
        late = self.store.get(ids[6], 'project', ids[6])
        self.store.restrict('project', ids[5], destinations=['model'])
        self.store.put(ids[6], 'project', ids[6], {**late['data'], 'state': 'archived'}, expected=late['revision'], request_id='late')
        seen = []
        while True:
            text = self.step(nexus, 'next', page=0)['text']
            if '[End of page' not in text:
                break
            project = re.search(r'\[project ([0-9a-f-]{36})\]', text)[1]
            seen.append(project)
            finish = dict(partial='Stopped') if len(seen) == 3 else {}
            self.step(nexus, 'finish', project_id=project, page=1, **finish)
            if len(seen) == 56:
                break
        self.assertEqual(seen, ids[:5] + ids[7:])
        batch = self.call('overview')['batch']
        self.assertEqual((batch['state'], batch['active'], batch['done']), ('partial', False, 58))
        states = {p['project_id']: (p['state'], p['reason'], p['title']) for p in batch['projects']}
        self.assertEqual(states[ids[5]], ('skipped', 'withheld', 'Restricted project'))
        self.assertEqual(states[ids[6]][:2], ('skipped', 'inactive'))
        self.assertEqual(states[seen[2]][:2], ('partial', 'stopped'))
        self.assertEqual(sum(s[0] == 'completed' for s in states.values()), 55)
        self.assertEqual({r['project_id'] for r in self.store.list(kind='reconciliation')}, set(seen) - {seen[2]})

    def test_all_covers_the_whole_history_of_each_project_once_then_what_is_new(self):
        nexus, projects = self.omp('t1', 'nexus'), (self.alpha, self.beta, self.nexus)
        for project in projects:
            self.turn(project, f'Old promise in {project}', ago=9000)
        unfinished = None

        def everything():
            self.typed(nexus, '/maven-reconcile --all')
            seen = {}
            for _ in projects:
                text, page = self.read(nexus)
                project = re.search(r'\[project ([0-9a-f-]{36})\]', text)[1]
                seen[project] = text
                self.step(nexus, 'finish', project_id=project, page=page, **(dict(partial='Stopped') if project == unfinished else {}))
            self.now += 100
            return {p for p in projects if f'Old promise in {p}' in seen[p]}, seen

        everything()
        self.store.db.execute('ALTER TABLE hm_reconciles DROP COLUMN whole')  # Those were the previous version's reviews.
        unfinished = self.beta
        self.assertEqual(everything()[0], set(projects))
        self.assertEqual(self.call('overview')['batch']['state'], 'partial')
        unfinished = None
        self.turn(self.alpha, 'Recovered from long ago', ago=8000)
        covered, seen = everything()
        self.assertEqual(covered, {self.beta})
        self.assertEqual([p for p in projects if 'Recovered from long ago' in seen[p]], [self.alpha])
        self.assertEqual(everything()[0], set())
        # The same checkpoint serves the other form.
        self.typed(nexus)
        self.assertNotIn('Old promise', self.review(nexus, self.nexus)[0])

    def test_restart_mid_batch_keeps_results_and_never_repeats_a_write(self):
        nexus = self.omp('t1', 'nexus')
        self.typed(nexus, '/maven-reconcile --all')
        first = re.search(r'\[project ([0-9a-f-]{36})\]', self.step(nexus, 'next', page=0)['text'])[1]
        self.step(nexus, 'finish', project_id=first, page=1)
        second = re.search(r'\[project ([0-9a-f-]{36})\]', self.step(nexus, 'next', page=0)['text'])[1]
        change = dict(project_id=second, key='one', data={'title': 'Only once'})
        saved = self.step(nexus, 'save_task', **change)
        self.store = self.open('host')  # The service restarted.
        self.tick()
        status = self.step(nexus, 'status')['text']
        self.assertIn(saved['revision'], status)
        self.assertIn('Before creating a task', status)
        self.assertTrue(self.step(nexus, 'save_task', **change)['replayed'])
        self.assertEqual(len(self.store.list(second, 'task')), 1)
        # Rights moved on with the project.
        with self.assertRaisesRegex(ValueError, 'Only the current project'):
            self.step(nexus, 'save_task', project_id=first, key='two', data={'title': 'Too late'})
        # Its terminal closes for good. A new run finishes the rest and sees what was already saved.
        self.desk.close('t1')
        self.tick()
        self.tick(reconcile.GONE + 1)
        states = {p['project_id']: (p['state'], p['reason']) for p in self.call('overview')['batch']['projects']}
        self.assertEqual((states.pop(first), states.pop(second), *states.values()),
                         (('completed', 'completed'), ('partial', 'closed'), ('skipped', 'not_reached')))
        again = self.omp('t2', 'nexus')
        self.picked(again, second)
        text, done = self.review(again, second)
        self.assertIn('Already saved by an unfinished review', text)
        self.assertIn(saved['revision'], text)
        self.assertEqual((done['status'], len(self.store.list(second, 'task'))), ('completed', 1))

    def test_real_capture_status_decides_between_completed_and_partial(self):
        omp = self.omp('t1', 'alpha')
        with patch.multiple(capture, **CAPTURE):
            self.typed(omp)
            self.assertEqual(self.review(omp, self.alpha)[1]['status'], 'completed')  # No local transcript to wait for.
            self.store.db.execute('''INSERT INTO hm_capture_sources(project,harness,session,workstream,path,woken,state)
                                     VALUES(?,'omp','s','default','/x.jsonl',0,'current')''', (self.alpha,))
            self.store.db.execute("INSERT INTO hm_capture_gaps(source,start,stop,reason) VALUES(1,0,9,'oversized')")
            self.typed(omp)
            text, page = self.read(omp)
            self.assertIn('too large', text)
            self.assertEqual(self.store.db.execute('SELECT state FROM hm_capture_sources').fetchone()[0], 'catching_up')
            self.now += reconcile.CATCH_UP + 1
            self.assertEqual(self.step(omp, 'finish', project_id=self.alpha, page=page)['status'], 'partial')

    def test_repeating_an_earlier_finish_leaves_the_open_project_alone(self):
        nexus = self.omp('t1', 'nexus')
        self.typed(nexus, '/maven-reconcile --all')
        ids = [p['project_id'] for p in self.call('overview')['batch']['projects']]
        for project in ids[:2]:
            self.step(nexus, 'next', page=0)
            self.step(nexus, 'finish', project_id=project, page=1)
        self.step(nexus, 'next', page=0)
        again = self.step(nexus, 'finish', project_id=ids[1], page=1)
        self.assertEqual(again['status'], 'completed')
        self.assertIn(f'{ids[2]} is still open', again['text'])
        self.step(nexus, 'save_task', project_id=ids[2], key='k', data={'title': 'Still mine'})
        self.assertEqual(self.step(nexus, 'finish', project_id=ids[2], page=1)['status'], 'completed')
        self.assertEqual(self.call('overview')['batch']['state'], 'completed')

    def test_a_conflicted_project_stops_only_itself_and_the_batch_says_so(self):
        nexus, _ = self.omp('t1', 'nexus'), self.omp('t2', 'beta')
        self.picked(nexus, self.alpha)
        self.step(nexus, 'next', page=0)
        self.dispute(self.beta)
        self.step(nexus, 'save_task', project_id=self.alpha, key='k', data={'title': 'Unaffected'})
        self.step(nexus, 'cancel')
        self.assertIn('t1', [s['address'] for s in self.offered(self.alpha)['sessions']])
        with self.assertRaisesRegex(ValueError, 'conflicting edits'):
            self.call('start', **{**self.choose('t1', projects=[self.alpha]), 'projects': [self.beta]})
        self.assertIn('all 2 active projects', self.typed(nexus, '/maven-reconcile --all')['text'])
        for _ in range(2):
            project = re.search(r'\[project ([0-9a-f-]{36})\]', self.step(nexus, 'next', page=0)['text'])[1]
            self.step(nexus, 'finish', project_id=project, page=1)
        batch = self.call('overview')['batch']
        self.assertEqual((batch['state'], batch['count']), ('partial', 3))
        self.assertEqual({p['project_id']: (p['state'], p['reason']) for p in batch['projects']}[self.beta], ('skipped', 'conflict'))
        # The dashboard's batch does the same.
        run = self.call('start', **self.choose('t1', all=True))
        self.assertIn(('skipped', 'conflict'), [(p['state'], p['reason']) for p in run['projects']])
        # A panel for one of its projects can neither see nor stop the batch, whatever was skipped.
        for project in (self.alpha, self.nexus, self.beta):
            with self.assertRaisesRegex(ValueError, 'no longer listed'):
                self.call('cancel', id=run['id'], project_id=project)

    def test_a_waiting_run_with_nothing_left_stops_instead_of_breaking_the_queue(self):
        self.omp('t1', 'nexus', can_receive=False)
        run = self.call('start', **self.choose('t1', all=True))
        self.store.db.execute("UPDATE hm_reconciles SET state='skipped',reason='withheld',finished=1 WHERE run=?", (run['id'],))
        discussion.tick(self.store)
        batch = self.call('overview')['batch']
        self.assertEqual((batch['active'], batch['reason']), (False, 'withheld'))

    def test_a_version_that_arrives_out_of_order_is_reviewed_once_visible(self):
        omp, key = self.omp('t1', 'alpha'), str(uuid4())
        rule = dict(title='Rule', status='accepted')
        first = self.store.put(self.alpha, 'knowledge', key, {**rule, 'body': 'v1'}, expected=None, request_id='v1')
        middle = peer_revision.make(self.alpha, 'knowledge', key, {**rule, 'body': 'v2'}, [first['revision']], str(uuid4()), 'v2')
        self.arrives(self.alpha, 'knowledge', key, {**rule, 'body': 'Version three'}, [middle['revision']])
        for expected in (False, False):
            self.typed(omp)
            text, done = self.review(omp, self.alpha)
            self.assertEqual(('Version three' in text, done['status']), (expected, 'completed'))
            self.now += 10
        with self.store.transaction():
            self.store._accept(middle)
        for expected in (True, False):
            self.typed(omp)
            self.assertEqual('Version three' in self.review(omp, self.alpha)[0], expected)
            self.now += 10

    def test_unreadable_status_is_unavailable_not_never(self):
        with patch.object(capture, 'coverage', side_effect=ValueError('broken')):
            row = self.row(self.alpha)
        self.assertEqual((row['error'], row['last'], row['latest']), ('unavailable', None, None))


class DashboardTests(ReconcileCase):
    def test_eligible_sessions_depend_on_the_target(self):
        self.omp('t1', 'alpha')
        self.omp('t2', 'nexus')
        self.omp('t3', 'beta')
        self.omp('t4', 'nexus', role='reviewer')
        self.omp('t5', 'alpha', labels={'maven_assignment': 'x'})
        self.desk.add_omp('t6', self.root / 'alpha')

        def offered(**args):
            result = discussion.handle(self.store, 'discussion.sessions', dict(action='reconcile', **args))
            return result, [(s['address'], s['group']) for s in result['sessions'] if not s['disabled']]

        found, usable = offered(projects=[self.alpha])
        self.assertEqual(usable, [('t1', 'project'), ('t2', 'nexus')])
        reasons = {s['address']: s['disabled'] for s in found['sessions']}
        for address, words in dict(t3='Works in', t4='Inbox Reviewer', t5='worker', t6='restart').items():
            self.assertIn(words, reasons[address])
        found, usable = offered(all=True)
        self.assertEqual(usable, [('t2', 'nexus')])
        self.assertEqual([f['path'] for f in found['start']['folders']], [str(self.root / 'nexus')])
        found, usable = offered(projects=[self.alpha], project_id=self.alpha)
        self.assertEqual({s['address'] for s in found['sessions']}, {'t1', 't5', 't6'})
        for bad in (dict(all=True, project_id=self.alpha), dict(projects=[self.beta], project_id=self.alpha), dict(projects=[])):
            with self.assertRaises(ValueError):
                offered(**bad)
        only = self.call('overview', project_id=self.alpha)
        self.assertEqual(([p['project_id'] for p in only['projects']], only['batch']), ([self.alpha], None))

    def test_double_clicks_and_overlapping_runs_show_the_existing_one(self):
        self.omp('t1', 'alpha')['can_receive'] = False
        self.omp('t2', 'nexus')
        body = self.choose('t1', projects=[self.alpha])
        run = self.call('start', **body)
        self.assertEqual((run['state'], run['count'], run['address'], run['can_cancel']), ('waiting', 1, 't1', True))
        self.assertEqual(self.call('start', **body)['id'], run['id'])
        for other in (self.choose('t2', projects=[self.alpha]), self.choose('t2', all=True), {**body, 'id': str(uuid4())}):
            found = self.call('start', **other)
            self.assertEqual((found['id'], found['existing']), (run['id'], True))
        with self.assertRaisesRegex(ValueError, 'different session'):
            self.call('start', **{**body, 'projects': [self.beta]})
        # It is not a discussion, so neither list shows the other's work.
        self.assertEqual(self.do('status'), {'items': []})
        with self.assertRaises(ValueError):
            self.do('cancel', id=run['id'])
        self.assertEqual(self.call('cancel', id=run['id'], project_id=self.alpha)['state'], 'cancelled')
        self.tick()
        self.assertEqual(self.desk.woken, [])

    def test_a_project_panel_never_receives_a_run_that_covers_other_projects(self):
        self.omp('t1', 'nexus')
        self.omp('t2', 'alpha')
        self.call('start', **self.choose('t1', all=True))
        with self.assertRaisesRegex(ValueError, 'larger run'):
            self.call('start', **self.choose('t2', projects=[self.alpha], project_id=self.alpha))

    def test_two_connections_can_upgrade_the_queue_together(self):
        self.store.db.execute(f'CREATE TABLE hm_discussions({discussion._COLUMNS})')
        other, ready, seen = self.open('host'), discussion._ready, []

        def overtaken(store):
            found = ready(store)
            if not seen:
                seen.append(found)
                discussion._ensure(other)  # After this connection looked, before it locked.
            return found

        with patch.object(discussion, '_ready', overtaken):
            discussion._ensure(self.store)
        self.assertTrue(ready(self.store))

    def test_waits_for_the_session_then_one_wake_and_its_receipt_start_the_review(self):
        omp = self.omp('t1', 'alpha')
        omp['can_receive'] = False
        run = self.call('start', **self.choose('t1', projects=[self.alpha]))
        self.tick()
        self.assertEqual(self.row(self.alpha)['latest']['detail'], discussion.REASONS['busy'])
        with self.assertRaisesRegex(ValueError, 'No reconciliation is running'):
            self.step(omp, 'next', page=0)
        omp['can_receive'] = True
        self.tick()
        self.assertEqual(self.desk.woken, [('t1', f'reconcile {run["id"]}')])
        text = DiscussCase.read(self, run['id'], omp)
        self.assertIn('action=reconcile', text)
        self.assertNotIn('not approval', text)
        self.arrive(omp, text)
        self.tick()
        self.assertEqual(self.row(self.alpha)['latest']['state'], 'waiting')
        self.assertEqual(reconcile._run(self.store, discussion._row(self.store, run['id']))['state'], 'running')
        self.assertEqual(self.review(omp, self.alpha)[1]['status'], 'completed')
        self.tick()
        self.assertEqual(len(self.desk.woken), 1)

    def test_an_unconfirmed_wake_is_not_resent_and_gives_no_rights(self):
        omp = self.omp('t1', 'alpha')
        self.call('start', **self.choose('t1', projects=[self.alpha]))
        self.tick()
        DiscussCase.read(self, self.row(self.alpha)['latest']['run'], omp)
        self.tick(discussion.CONFIRM + 1)
        self.tick()
        self.assertEqual((self.row(self.alpha)['latest']['state'], len(self.desk.woken)), ('not_confirmed', 1))
        with self.assertRaisesRegex(ValueError, 'ended'):
            self.step(omp, 'next', page=0)

    def test_new_sessions_open_in_the_right_folder(self):
        for harness, target, folder in (('omp', dict(projects=[self.alpha]), 'alpha'), ('agy', dict(all=True), 'nexus')):
            start = discussion.handle(self.store, 'discussion.sessions', dict(action='reconcile', **target))['start']
            run = self.call('start', id=str(uuid4()), new=dict(folder=start['folders'][0]['id'], harness=harness), **target)
            self.tick()
            launched = self.desk.named('terminal.run')[-1]
            self.assertEqual((launched['argv'][0], launched['cwd']), (harness, str(self.root / folder)))
            if harness == 'agy':
                notice = discussion.NOTICE.match(launched['argv'][2])
                self.assertEqual(notice[1], run['id'])
                agy, address = {'session_id': str(uuid4())}, self.call('overview')['batch']['address']
                text, = self.hook(agy, launched['argv'][2], address)
                self.assertIn('all 3 active projects', text)
            self.call('cancel', id=run['id'])

    def test_earlier_queue_gains_the_new_fields_without_losing_requests(self):
        self.store.db.execute(f'CREATE TABLE hm_discussions({discussion._COLUMNS})')
        self.desk.add_omp('t1', self.root / 'alpha')
        key = self.start([self.put(self.alpha)], 't1')
        self.assertEqual(self.state(key), ('waiting', 'queued'))

    def test_service_boundary_keeps_host_steps_off_the_dashboard(self):
        self.assertEqual(self.runtime.ui_call('reconcile.overview', {})['eligible'], 3)
        for op in ('reconcile.step', 'reconcile.begin', 'reconcile.accept', 'reconcile.stop'):
            with self.assertRaises(ValueError):
                self.runtime.ui_call(op, {})


class RemoteReconcile(ReconcileCase):
    """The origin sends only identifiers; the host reviews its own copy and the origin mirrors the status."""

    def setUp(self):
        super().setUp()
        self.origin = self.open('origin')
        _pair(self.origin, self.store)
        self.worker = self.enterContext(ThreadPoolExecutor(1))
        self.desk.machines = [dict(id='b' * 32, name='box', state='connected')]

        @contextmanager
        def channel(core, stop=None):
            yield self.desk.call

        self.enterContext(patch.object(peer_hc, 'channel', channel))
        sync.handle(self.origin, 'peer.herdr.configure', dict(
            peer_id=self.store.device_id, local_core='a' * 32, remote_core='b' * 32, receiver=False, route='box',
            remote_root=str(self.store.root), remote_python='/opt/fixture/bin/python'))
        self.payloads, self.desk.exec = [], self.execute
        self.sync()

    def execute(self, params):
        op, sent = params['argv'][-1], base64.b64decode(params['input']).decode()
        self.payloads.append(sent)
        result = (reconcile if op.startswith('reconcile.') else discussion).handle(self.store, op, json.loads(sent))
        return dict(code=0, truncated=False, timed_out=False, stdout=base64.b64encode(json.dumps(result).encode()).decode())

    sync = test_maven_discussion.RemoteTests.sync
    both = test_maven_discussion.RemoteTests.both

    def begin(self, terminal='box/t1', **target):
        return self.call('start', self.origin, **self.choose(terminal, store=self.origin, device_id=self.store.device_id, **target))

    def test_host_owns_the_review_and_the_origin_mirrors_it(self):
        omp = self.omp('t1', 'alpha')
        self.put(self.alpha, title='Host side work')
        self.origin.put(self.alpha, 'task', str(uuid4()), dict(title='Only on the origin', state='open'), expected=None, request_id='o')
        run = self.begin(projects=[self.alpha])
        self.assertEqual((run['machine'], run['device_id']), ('box', self.store.device_id))
        self.both()
        self.both()
        text = DiscussCase.read(self, run['id'], omp)
        self.arrive(omp, text)
        self.tick()
        self.both()
        self.assertEqual(self.mirrored(run)['state'], 'running')
        page, done = self.review(omp, self.alpha, questions=['Private question?'])
        self.assertIn('Host side work', page)
        self.assertNotIn('Only on the origin', page)
        self.assertEqual(done['status'], 'completed')
        # The origin loses sight of it: the last state stays, marked stale, and no date moves.
        self.desk.machines[0]['state'] = 'offline'
        self.both()
        row = self.row(self.alpha, self.origin)
        self.assertEqual((row['latest']['state'], row['latest']['stale'], row['last']), ('waiting', True, None))
        self.desk.machines[0]['state'] = 'connected'
        self.both()
        row = self.row(self.alpha, self.origin)
        self.assertEqual((row['latest']['state'], row['latest']['stale'], row['latest']['session']['machine'], row['last']),
                         ('completed', False, 'box', None))
        self.assertEqual(self.mirrored(run)['state'], 'completed')
        self.sync()
        self.assertEqual(self.row(self.alpha, self.origin)['last']['finished_at'], self.row(self.alpha)['last']['finished_at'])
        for private in ('Only on the origin', 'Host side work', 'Private question', 'Ship the heron ledger'):
            self.assertNotIn(private, str(self.payloads))
        # The host's result is no cutoff for this device: its evidence may not be here.
        self.assertIsNone(reconcile._earlier(self.origin, self.alpha))

    def mirrored(self, run):
        return reconcile._run(self.origin, discussion._row(self.origin, run['id']))

    def test_missing_projects_wait_for_sync_then_are_skipped_without_widening(self):
        nexus, fresh = self.omp('t2', 'nexus'), str(uuid4())
        self.origin.put(fresh, 'project', fresh, dict(title='Fresh', state='active'), expected=None, request_id='fresh')
        only_host = str(uuid4())
        self.store.put(only_host, 'project', only_host, dict(title='Host only', state='active'), expected=None, request_id='host')
        self.origin.restrict('project', self.beta, destinations=['direct'])
        run = self.begin('box/t2', all=True)
        self.both()
        self.assertEqual((self.mirrored(run)['reason'], self.desk.woken), ('syncing', []))
        self.both(discussion.SYNC_WAIT + 1)
        self.assertEqual(self.desk.woken, [('t2', f'reconcile {run["id"]}')])
        DiscussCase.read(self, run['id'], nexus)
        text, page = self.read(nexus)
        self.step(nexus, 'finish', project_id=re.search(r'\[project ([0-9a-f-]{36})\]', text)[1], page=page)
        text, page = self.read(nexus)
        self.step(nexus, 'finish', project_id=re.search(r'\[project ([0-9a-f-]{36})\]', text)[1], page=page)
        self.step(nexus, 'next', page=0)
        self.both()
        states = {p['project_id']: (p['state'], p['reason']) for p in self.mirrored(run)['projects']}
        self.assertEqual(states, {self.alpha: ('completed', 'completed'), self.nexus: ('completed', 'completed'),
                                  fresh: ('skipped', 'not_synced'), self.beta: ('skipped', 'not_shared')})
        self.assertEqual(self.mirrored(run)['state'], 'partial')
        self.assertNotIn(self.beta, str(self.payloads))

    def test_a_late_reply_never_reopens_a_cancelled_run(self):
        self.omp('t1', 'alpha')['can_receive'] = False
        run = self.begin(projects=[self.alpha])
        self.both()
        row = discussion._row(self.origin, run['id'])
        late = discussion._answer(self.store, discussion._row(self.store, run['id']))
        self.call('cancel', self.origin, id=run['id'])
        discussion._copy(self.origin, row, late)
        self.assertEqual(self.row(self.alpha, self.origin)['latest']['state'], 'cancelled')
        # Cancelled before it was ever sent: a pass that had already picked it up sends nothing.
        run = self.begin(projects=[self.alpha])
        row, sent = discussion._row(self.origin, run['id']), len(self.payloads)
        self.call('cancel', self.origin, id=run['id'])
        discussion._mirror(self.origin, row)
        self.assertEqual(len(self.payloads), sent)

    def test_a_refused_remote_request_does_not_hide_the_running_review(self):
        omp = self.omp('t1', 'alpha')
        self.omp('t2', 'alpha')
        self.typed(omp)
        self.step(omp, 'next', page=0)
        run = self.begin('box/t2', projects=[self.alpha])
        self.both()
        self.assertEqual(self.mirrored(run)['reason'], 'overlap')
        self.assertEqual(self.row(self.alpha)['latest']['state'], 'running')
        self.step(omp, 'finish', project_id=self.alpha, page=1)
        self.assertEqual(self.row(self.alpha)['latest']['state'], 'completed')

    def test_an_unreachable_host_does_not_hide_a_newer_local_result(self):
        self.omp('t1', 'alpha')
        self.begin(projects=[self.alpha])
        self.both()
        self.desk.machines[0]['state'] = 'offline'
        self.both()
        self.assertTrue(self.row(self.alpha, self.origin)['latest']['stale'])
        pin = reconcile._pin(self.origin.get(self.alpha, 'project', self.alpha))
        local = str(uuid4())
        discussion._insert(self.origin, id=local, request='r', origin=self.origin.device_id, host=self.origin.device_id,
                           items=json.dumps([pin]), harness='omp', session=str(uuid4()), name='', action='reconcile')
        reconcile.enroll(self.origin, local, [pin])
        discussion._stop(self.origin, local, 'cancelled')
        self.assertEqual(self.row(self.alpha, self.origin)['latest']['run'], local)

    def test_the_host_tells_nothing_about_a_project_it_no_longer_shares(self):
        omp = self.omp('t1', 'alpha')
        run = self.begin(projects=[self.alpha])
        self.both()
        DiscussCase.read(self, run['id'], omp)
        self.step(omp, 'next', page=0)
        self.cover(self.session('current', 1))
        self.step(omp, 'finish', project_id=self.alpha, page=1, questions=['x'])
        self.store.restrict('project', self.alpha, devices=[self.origin.device_id])
        self.both()
        attempt, = self.mirrored(run)['projects']
        self.assertEqual((attempt['state'], attempt['reason'], attempt['counts'], attempt['coverage']), ('skipped', 'not_shared', None, None))
        self.desk.woken.clear()
        again = self.begin(projects=[self.alpha])
        self.both()
        self.assertEqual((self.mirrored(again)['reason'], self.desk.woken), ('not_shared', []))
        self.assertEqual(self.row(self.alpha)['latest']['state'], 'completed')

    def test_restricting_one_project_leaves_out_only_that_one(self):
        nexus = self.omp('t2', 'nexus')
        nexus['can_receive'] = False
        for already_sent in (False, True):
            run = self.begin('box/t2', all=True)
            victim = self.beta if not already_sent else self.alpha
            if already_sent:
                self.both()
            self.payloads.clear()
            self.origin.restrict('project', victim, devices=[self.store.device_id])
            self.both()
            for store in (self.origin, self.store):
                found = reconcile._run(store, discussion._row(store, run['id']))
                self.assertTrue(found['active'])
                states = {p['project_id']: p['state'] for p in found['projects']}
                self.assertEqual((states.pop(victim, 'skipped'), set(states.values()) - {'skipped'}), ('skipped', {'waiting'}))
            if not already_sent:
                self.assertNotIn(victim, str(self.payloads))
            self.call('cancel', self.origin, id=run['id'])

    def test_cancel_reaches_a_running_review_on_the_host(self):
        omp = self.omp('t1', 'alpha')
        run = self.begin(projects=[self.alpha])
        self.both()
        DiscussCase.read(self, run['id'], omp)
        self.step(omp, 'next', page=0)
        self.assertEqual(self.call('cancel', self.origin, id=run['id'])['state'], 'cancelled')
        with self.assertRaisesRegex(ValueError, 'ended'):
            self.step(omp, 'save_task', project_id=self.alpha, key='k', data={'title': 'Late'})


class CallerTests(ReconcileCase):
    """The command a session runs. It names the proved conversation, never one the caller supplies."""

    def run_cli(self, action, body, *, omp=None, agy=None, answer=None):
        sent = []

        def request(root, op, args):
            sent.append((op, args))
            if isinstance(answer, Exception):
                raise answer
            return answer or {'status': 'ok', 'text': 'PAGE'}

        def proof(call, terminal, *, caller=False):
            self.assertTrue(caller)
            if not agy:
                raise fleet_agy_leader.MissingProof('none')
            return {'session_id': agy}

        env = {'HC_TERMINAL_ID': 't1', **({'MAVEN_FLEET_PID': '7'} if omp is not None else {})}
        with patch.dict('os.environ', env), patch.object(service, 'request', request), \
                patch.object(fleet_identity, 'calling', lambda *roles: {'session_id': omp} if omp and 'reviewer' not in roles else None), \
                patch.object(fleet_agy_leader, 'proof', proof), patch.object(team_launch, '_core', lambda: nullcontext(None)), \
                patch('sys.stdin', io.StringIO(json.dumps(body))), patch('sys.stdout', io.StringIO()) as out:
            return fleet_reconcile._run(SimpleNamespace(action=action)), sent, out.getvalue()

    def test_identity_is_proved_and_cannot_be_supplied(self):
        forged = {'page': 0, 'session_id': 'forged', 'harness': 'agy', 'action': 'cancel'}
        result, sent, _ = self.run_cli('next', forged, omp='S')
        self.assertEqual(sent, [('reconcile.step', {'page': 0, 'session_id': 'S', 'harness': 'omp', 'action': 'next'})])
        self.assertEqual(result['text'], 'PAGE')
        result, sent, printed = self.run_cli('next', forged, agy='A')
        self.assertEqual((sent[0][1]['session_id'], sent[0][1]['harness'], printed, 'text' in result), ('A', 'agy', 'PAGE\n', False))
        for nobody in (dict(omp=''), {}):
            with self.assertRaisesRegex(TeamInputError, 'could not be verified'):
                self.run_cli('save_task', {}, **nobody)

    def test_an_agents_shell_cannot_start_a_run_and_a_lost_reply_says_to_repeat(self):
        body = {'request': str(uuid4()), 'command': '/maven-reconcile'}
        with self.assertRaisesRegex(TeamInputError, 'Only the owner'):
            self.run_cli('begin', body, agy='A')
        _, sent, _ = self.run_cli('begin', body, omp='S')
        self.assertEqual(sent, [('reconcile.begin', {**body, 'harness': 'omp', 'session_id': 'S'})])
        refused, _, _ = self.run_cli('begin', body, omp='S', answer={'error': 'No.'})
        self.assertEqual(refused, {'status': 'blocked', 'next_action': 'No.'})
        with self.assertRaisesRegex(TeamInputError, 'Repeat the same call'):
            self.run_cli('save_task', {}, omp='S', answer=ConnectionError('gone'))
