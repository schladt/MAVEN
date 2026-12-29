"""Synthetic observations, in-memory peer keys and private disposable packages only."""
from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from tests.maven_keys import MemoryKeys
from tools.maven import machines, peer_identity, peer_stream, recovery
from tools.maven.runtime import Runtime
from tools.maven.store import Store


class Supervisor:
    def __init__(self):
        self.facts = dict(sessions_idle=True, runtime=True, herdr=True, generation=1, safe_restart=True)
        self.starts = 0
        self.terminal = None

    def observe(self):
        return self.facts.copy()

    def restart_if_stopped(self, generation):
        if generation != self.facts['generation'] or self.facts['runtime'] is not False:
            return False
        self.starts += 1
        self.facts.update(runtime=True, generation=generation + 1)
        return True

    def open_observer(self, pin):
        return self.terminal == pin


class Machines(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.keys = MemoryKeys()
        self.adapter = Supervisor()
        self.s = self.open('a')
        self.s.machine_adapter = self.adapter
        self.device = self.s.device_id

    def open(self, name):
        return self.enterContext(closing(Store(self.base / name, key_store=self.keys)))

    def call(self, op, **args):
        return machines.handle(self.s, 'machine.' + op, args)

    def peer(self, name='b'):
        other = self.open(name)
        for a, b in [(self.s, other), (other, self.s)]:
            card = peer_identity.identity(a)
            peer_identity.admit(b, card, card['fingerprint'])
        return other

    def test_owner_channel_only_and_no_label_authority(self):
        other = self.peer()
        identity = other.device_id
        self.s.put('work', 'assignment', 'pending', {'device':identity, 'state':'reserved', 'scope':'private text'},
                   expected=None, request_id='work')
        runtime = Runtime(self.s.root)
        args = dict(device_id=identity, alias='node-2')
        with self.assertRaises(ValueError):
            runtime.dispatch('machine.rename', args)
        runtime.dispatch('machine.rename', args, channel='owner')
        self.assertEqual(self.call('health', device_id=identity)['alias'], 'node-2')
        with self.assertRaises(ValueError):
            self.call('health', device_id='node-2')
        review = self.call('remove.preview', device_id=identity)
        self.assertEqual(review['known_work'][0]['count'], 1)
        self.assertNotIn('private text', json.dumps(review))
        self.assertFalse(review['remote_wipe'])
        self.assertEqual(review['offline_copies'], 'unverified')
        peer_identity.revoke(self.s, identity)
        new = self.peer('c')
        self.call('rename', device_id=new.device_id, alias='node-2')
        self.assertEqual(self.call('health', device_id=identity)['link'], 'revoked')
        self.assertFalse(self.call('remove.preview', device_id=new.device_id)['known_work'])
        self.assertEqual(self.s.get('work','assignment','pending')['data']['device'], identity)

    def test_private_inventory_separates_auth_discovery_and_component_failures(self):
        self.adapter.facts.update(components={'agy': {'installed':'1.0', 'authenticated':False, 'config':'hidden'}},
            sources=[dict(provider='outlook', id='private-account', authorized=[self.device], preferred=self.device,
                          authenticated=False, raw='hidden', last_attempt=9, last_success=5),
                     dict(provider='teams', id='private-account', authenticated=True, authorized=[self.device])],
            models=[dict(id='private-model', harness='omp', entitled=False)], terminal='hidden')
        with patch.object(machines, '_memory', return_value=None):
            output = self.call('diagnose')
        sample = output['sample']
        self.assertFalse(sample['components']['agy']['authenticated'])
        self.assertIsNone(sample['models'][0]['quota_remaining'])
        self.assertIsNone(sample['memory_bytes'])
        self.assertEqual(sample['sources'][0]['remedy'], 'owner_sign_in_on_this_device')
        self.assertIsNone(sample['sources'][1]['remedy'])
        self.assertNotIn('hidden', json.dumps(output))
        self.assertNotIn('private-', json.dumps(output))
        self.assertEqual(self.s.list(), [])
        self.adapter.facts['herdr'] = False
        self.assertIn('herdr_unavailable', self.call('diagnose')['findings'])
        del self.s.machine_adapter
        self.assertIsNone(self.call('health')['sample']['herdr'])
        with self.assertRaises(ValueError):
            self.call('health', runtime=True)

    def test_published_sample_is_redacted_authenticated_and_not_proof_of_connectivity(self):
        b = self.peer()
        b.machine_adapter = self.adapter
        self.adapter.facts['sources'] = [dict(id='hidden', provider='mail', authorized=[b.device_id])]
        result = machines.handle(b,'machine.publish',dict(request_id='once', expected=None))
        self.assertNotIn('sources', result['data'])
        peer_stream.ingest(self.s, b.device_id, peer_stream.outbound(b, self.device, delayed=True), delayed=True)
        health = self.call('health', device_id=b.device_id)
        self.assertEqual(health['link'], 'unknown')
        self.assertTrue(health['sample']['runtime'])
        self.s.put('nexus','machine_sample',b.device_id,{'free_bytes':1},expected=result['revision'], request_id='fake')
        self.assertEqual(self.call('health', device_id=b.device_id)['sample'], {})

    def test_capacity_blocks_and_missing_pin_is_not_a_restore(self):
        self.s.put('p','inventory.asset','item',dict(status='active',policy={'transfer':'selected'},
                   locations=[{'machine_id':self.device, 'digest':'d'*64, 'available':True}]),expected=None,request_id='asset')
        self.s.put('p','assignment','item',dict(device=self.device,state='running'),expected=None,request_id='busy')
        self.adapter.facts.update(leader_projects=['p'], pressure=True)
        recovery._ensure_schema(self.s)
        self.s.db.execute("INSERT INTO recovery_drill_schedule(schedule_id,cadence_hours,enabled,updated_at) VALUES('scheduled',24,1,'today')")
        health = self.call('health')
        self.assertEqual(health['sample']['active'], 2)
        self.assertEqual(health['protection']['selected_without_pin'], 1)
        self.assertIsNone(health['protection']['tested_restore'])
        self.assertTrue(health['protection']['drill_overdue'])
        self.assertIn('pressure', health['findings'])

    def test_terminal_observer_pins_device_session_and_birth(self):
        self.adapter.terminal = dict(device_id=self.device, terminal='t2', session_id='session-1', created_at=1)
        self.assertEqual(self.call('terminal.observe', **self.adapter.terminal)['mode'], 'observation')
        for change in ({'session_id':'replacement'}, {'created_at':2}, {'device_id':self.peer().device_id}, {'input':'x'}):
            with self.assertRaises(ValueError):
                self.call('terminal.observe', **dict(self.adapter.terminal, **change))

    def test_supervisor_restart_refuses_unknown_live_and_crash_loop(self):
        with self.assertRaises(ValueError):
            self.call('restart')
        self.adapter.facts['runtime'] = None
        with self.assertRaises(ValueError):
            self.call('restart')
        self.assertEqual(self.adapter.starts, 0)
        for now in (100, 116, 147):
            self.adapter.facts['runtime'] = False
            with patch.object(machines.time, 'time', return_value=now):
                self.assertTrue(self.call('restart')['verified'])
                self.adapter.facts['runtime'] = False
                with self.assertRaises(ValueError):
                    self.call('restart')
        self.assertEqual(self.adapter.starts, 3)
        with patch.object(machines.time,'time',return_value=500), self.assertRaisesRegex(ValueError,'Repeated'):
            self.call('restart')

    def package(self, text):
        data = text.encode()
        digest = sha256(data).hexdigest()
        path = self.lab / (digest + '.pkg')
        path.write_bytes(data)
        path.chmod(0o600)
        return dict(sha256=digest, size=len(data))

    def prepare(self):
        self.call('artifact.prepare', disposable=True)
        self.lab = self.s.root / 'machine-lab'
        self.file = self.lab / 'maven.artifact'
        self.old, self.new = self.package('original'), self.package('updated')
        self.call('artifact.create', disposable=True, component='maven', version='1.0', **self.old)
        sample = self.call('status')
        self.target = dict(self.new, device_id=self.device, os=sample['os'], arch=sample['arch'],expected=self.old['sha256'])
        self.plan = dict(component='maven',version='2.0',targets=[self.target],disposable=True)
        return self.call('rollout.preview', plan=self.plan)['preview']

    def test_release_pin_replay_rollback_missing_repair_and_drift(self):
        key = self.prepare()
        with self.assertRaises(ValueError):
            self.call('rollout.stage', plan=dict(self.plan, version='3.0'), preview=key)
        self.call('rollout.stage', plan=self.plan, preview=key)
        self.assertTrue(self.call('rollout.apply', plan_id=key)['complete'])
        self.assertEqual(self.file.read_bytes(), b'updated')
        inode = self.file.stat().st_ino
        self.s = self.open('a')
        self.s.machine_adapter = self.adapter
        self.assertTrue(self.call('rollout.apply', plan_id=key)['complete'])
        self.assertEqual(self.file.stat().st_ino, inode)
        self.call('artifact.rollback', component='maven', expected=self.new['sha256'], disposable=True)
        self.assertEqual(self.file.read_bytes(), b'original')
        self.file.unlink()
        self.call('artifact.repair', component='maven', expected=self.old['sha256'], disposable=True)
        self.assertEqual(self.file.read_bytes(), b'original')
        self.file.write_bytes(b'unexpected edit')
        for op in ('artifact.rollback','artifact.repair'):
            with self.assertRaises(ValueError):
                self.call(op, component='maven', expected=self.old['sha256'], disposable=True)
            self.assertEqual(self.file.read_bytes(), b'unexpected edit')

    def test_disposable_ownership_no_alias_or_migration(self):
        with self.assertRaises(ValueError):
            self.call('artifact.prepare', disposable=False)
        key = self.prepare()
        with self.assertRaises(ValueError):
            self.call('rollout.stage', plan=dict(self.plan, migration=True), preview=key)
        self.file.unlink()
        other = self.base / 'unmanaged'
        other.write_bytes(b'original')
        self.file.symlink_to(other)
        self.assertIn('drift_or_missing', self.call('rollout.preview', plan=self.plan)['checks'][0]['blockers'])
        with self.assertRaises(ValueError):
            self.call('artifact.repair', component='maven', expected=self.old['sha256'], disposable=True)
        self.assertTrue(self.file.is_symlink())
        self.assertEqual(other.read_bytes(), b'original')

    def test_policy_is_scoped_and_cancellation_fences_returning_targets(self):
        b = self.peer()
        self.prepare()
        opt = dict(component='maven', device_id=self.device, automatic=True)
        self.call('policy.set', preview=self.call('policy', **opt)['preview'], **opt)
        self.assertFalse(self.call('policy', device_id=b.device_id)['automatic'])
        self.adapter.facts['sessions_idle'] = False
        self.plan['targets'].append(dict(self.target, device_id=b.device_id))
        key = self.call('rollout.preview', plan=self.plan)['preview']
        status = self.call('rollout.stage', plan=self.plan, preview=key)
        self.assertIn('work_or_session_unconfirmed', status['checks'][0]['blockers'])
        self.assertIn('previous_target_unverified', status['checks'][1]['blockers'])
        self.call('rollout.cancel', plan_id=key)
        self.adapter.facts['sessions_idle'] = True
        self.assertEqual(self.call('rollout.apply', plan_id=key)['phase'],'cancelled')
        self.assertEqual(self.file.read_bytes(), b'original')

    def test_offline_or_revoked_first_target_never_unblocks_next(self):
        b = self.peer()
        self.prepare()
        self.plan['targets'].insert(0,dict(self.target, device_id=b.device_id))
        key = self.call('rollout.preview', plan=self.plan)['preview']
        staged = self.call('rollout.stage', plan=self.plan, preview=key)
        self.assertIn('await_verified_device',staged['checks'][0]['blockers'])
        peer_identity.revoke(self.s,b.device_id)
        self.assertIn('identity_changed',self.call('rollout.status',plan_id=key)['checks'][0]['blockers'])
        with self.assertRaises(ValueError):
            self.call('rollout.apply',plan_id=key)
        self.assertEqual(self.file.read_bytes(), b'original')

    def test_failed_post_check_restores_prior_bytes_and_stops_plan(self):
        key = self.prepare()
        self.call('rollout.stage', plan=self.plan, preview=key)
        self.adapter.observe = lambda: dict(self.adapter.facts, herdr=self.file.read_bytes() == b'original')
        result = self.call('rollout.apply', plan_id=key)
        self.assertEqual(result['phase'], 'rolled_back')
        self.assertFalse(result['complete'])
        self.assertEqual(self.file.read_bytes(), b'original')
