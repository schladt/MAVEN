"""Disposable SDK host, lease namespace and case; no real launcher or provider."""
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import test_team_close as fixture
from tools import address_local, fleet_cleanup, team_case, team_close, team_exit, team_launch
from tools.uninstall.common import read_private


TEMPLATE = Path(__file__).resolve().parents[1] / 'maven_resources/templates/harness/fleet-cleanup.js'
NODE = shutil.which('node')
# Exercise both sides of the inherited channel. The private fixture SDK moves
# test files into quarantine so we can assert the exact scope even after loss.
_HOST = '''
import {createHash} from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';
import {Socket} from 'node:net';
const profile = 'default';
const pipe = new Socket({fd:Number(process.argv[2]), readable:true, writable:true});
const proc = {stdio:[null,null,null,pipe],exitCode:null,killed:false};
const args = ['recover','--cwd',process.argv[3],'--session',process.argv[4]];
await attachCleanup(proc,args,()=>!fs.existsSync('hold'));
'''
_SDK = '''
import fs from 'node:fs';
const mode = process.argv[5];
const claimed = new Set();
export function probeSessionLeases(ids) {
  return {held:[], unknown:mode==='unknown' ? [ids.at(-1)] : []};
}
export function tryAcquireSessionLease(id) {
  if (mode==='busy' && claimed.size) return null;
  claimed.add(id);
  fs.writeFileSync('leases',JSON.stringify([...claimed]));
  return {assertHeld(){if (!claimed.has(id)) throw Error()},release(){
    claimed.delete(id);fs.writeFileSync('leases',JSON.stringify([...claimed]));
  }};
}
export class FileSessionStorage {
  async deleteSessionWithArtifactsIf(file, shouldDelete) {
    const dir = file.slice(0,-6);
    if (mode==='late') fs.writeFileSync(dir+'/extra','late',{mode:0o600});
    if (mode==='pending') fs.writeFileSync('hold','waiting');
    if (!shouldDelete(fs.readFileSync(file,'utf8'))) return false;
    fs.appendFileSync('calls',file+'\\n');
    if (mode==='false_ack') return true;
    fs.renameSync(file,'isolated.jsonl');
    if (mode!=='partial') fs.renameSync(dir,'isolated');
    if (mode==='disconnect') process.exit(0);
    return true;
  }
}
'''


class NativeLeaseTests(unittest.TestCase):
    def test_disjoint_or_ambiguous_lease_namespace_cannot_commit(self):
        base = Path(self.enterContext(TemporaryDirectory())).resolve()
        cli = base / 'omp'
        cli.write_text('#!/bin/sh\nexec /bin/cat result\n')
        cli.chmod(0o700)
        self.enterContext(patch.object(team_launch, 'worker_path', return_value=str(base)))
        self.enterContext(patch.dict(os.environ, {'HOME':str(base)}, clear=True))
        m = dict(worker_omp=str(cli), cwd=str(base), omp_environment={'HOME':str(base)})
        ids = [fixture.uid(), fixture.uid()]
        path = base / 'result'
        for held, unknown in (([], []), (ids[:1], []), (ids, ids[1:]), (ids + ids[:1], [])):
            path.write_text(json.dumps(dict(held=held, unknown=unknown)))
            with self.assertRaises(team_close.Incomplete):
                team_close._lease(m, ids, reserved=True)
        path.write_text(json.dumps(dict(held=ids[::-1], unknown=[])))
        team_close._lease(m, ids, reserved=True)
        with self.assertRaises(team_close.Incomplete):
            team_close._lease(m, ids)
        path.write_text('{"held":["busy"],"held":[],"unknown":[]}')
        with self.assertRaises(team_close.Incomplete):
            team_close._lease(m, ids)


@unittest.skipUnless(NODE, 'Node required for disposable extension tests')
class SDKCleanupTests(unittest.TestCase):
    def setUp(self):
        c = self.c = fixture.CloseCase()
        self.addCleanup(c.doCleanups)
        c.setUp()
        self.base = c.scratch
        self.enterContext(patch.dict(os.environ, HOME=str(self.base)))
        os.environ.pop('MAVEN_FLEET_CLEANUP_FD', None)
        self.leader = fixture.uid()
        address_local.register_leader(c.home, 'machine', c.p, self.leader)
        c.m.update(fleet_launch=True, start_acknowledged=True, omp_environment=team_launch._environment(c.m),
                   native_identity=dict(pid=57, start='fixed', instance=fixture.uid()))
        hello = team_case.private_read(c.d, 'hello.json')
        hello['resolved_clis'] = {k: '/fixture/bin/' + k for k in team_launch.required_clis(c.m)}
        team_case.private_write(c.d, 'hello.json', hello)
        team_case.save_case(c.d, c.m)
        self.expected = {k: c.m[k] for k in ('assignment_id', 'session_id', 'terminal', 'terminal_created_at', 'binding')}
        self.expected.update(launch_id=None, native_identity={'instance': c.m['native_identity']['instance']})
        self.enterContext(patch.object(team_launch, '_core'))
        self.enterContext(patch.object(team_exit, '_leader', return_value=(self.leader, 0)))
        self.host = self.base / 'host.mjs'
        self.host.write_text(TEMPLATE.read_text() + _HOST)
        self.sdk = self.base / 'node_modules/@oh-my-pi/pi-coding-agent'
        self.sdk.mkdir(parents=True)
        (self.sdk / 'package.json').write_text('{"type":"module","exports":"./index.js"}')
        self.calls = self.base / 'calls'

    def recover(self, **override):
        return team_close.cleanup_reviewed(self.c.d, self.expected | override)

    def run_host(self, mode, *, manual=False, shared=True):
        (self.sdk / 'index.js').write_text('export class FileSessionStorage {}' if mode == 'unsupported' else _SDK)
        def probe(m, ids, *, reserved=False):
            if reserved:
                self.assertEqual(set(ids), {self.c.s, self.c.child})
                self.assertEqual(set(json.loads((self.base / 'leases').read_text())), set(ids))
                if not shared:
                    raise team_close.Incomplete('No shared daemon')
        self.c.leases.side_effect = probe
        client, child = socket.socketpair()
        with client, child, subprocess.Popen([NODE, self.host, str(child.fileno()), self.c.root, self.leader, mode],
                env={'HOME': str(self.base), 'PATH': os.defpath}, cwd=self.base, pass_fds=(child.fileno(),),
                stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
            child.close()
            try:
                with (patch.dict(os.environ, MAVEN_FLEET_CLEANUP_FD='3', MAVEN_FLEET_PID=str(os.getppid())),
                      patch.object(fleet_cleanup.socket, 'fromfd', side_effect=lambda *_: client.dup())):
                    answer = self.c.invoke() if manual else self.recover()
            finally:
                client.close()
                _, errors = proc.communicate(timeout=4)
            self.assertEqual(proc.returncode, 0, errors)
            return answer

    def test_closed_only_after_all_native_ids_removed_and_lost_reply_read_back(self):
        c = self.c
        c.prepare()
        pin = read_private(c.receipt)['review_sha256']
        result = self.run_host('disconnect')
        self.assertEqual(result['status'], 'closed', result)
        self.assertEqual(self.recover(), result)
        self.assertEqual(self.calls.read_text().splitlines(), [str(c.session)])
        self.assertEqual((self.base / 'isolated/Child.jsonl').read_bytes().splitlines()[0], json.dumps(c.child_rows[0]).encode())
        self.assertEqual(c.held(), 'closed')
        self.assertEqual(c.task_data()['team_close']['review_sha256'], pin)
        self.assertTrue(c.review.is_file())
        self.assertEqual(c.output.read_bytes(), b'delivered')
        c.removed.assert_called_once()

    def test_legacy_upgrade_requires_exact_review_and_only_implied_directories(self):
        c = self.c
        native = team_close._native

        def prior_format(*args, **kwargs):
            evidence, pins, ids = native(*args, **kwargs)
            return evidence, {k:v for k,v in pins.items() if not k.endswith('/')}, ids

        with patch.object(team_close, '_native', side_effect=prior_format):
            c.prepare()
        old = read_private(c.receipt)
        old.pop('approval_sha256')
        fixture.write_json(c.receipt, old)
        projection = (c.d / 'close-evidence.json').read_bytes()
        self.assertEqual(self.recover()['status'], 'incomplete')
        review = read_private(c.review)
        other = self.base / 'different-review.json'
        fixture.write_json(other, dict(review, evidence_sha256='0'*64))
        self.assertEqual(c.invoke('--upgrade-review',str(other))['status'], 'incomplete')
        extra = c.artifacts / 'unreviewed'
        extra.mkdir(mode=0o700)
        self.assertEqual(c.invoke('--upgrade-review',str(c.review))['status'], 'incomplete')
        extra.rmdir()
        saved = c.child_file.read_bytes()
        c.child_file.write_bytes(saved + b'\n')
        self.assertEqual(c.invoke('--upgrade-review',str(c.review))['status'], 'incomplete')
        c.child_file.write_bytes(saved)
        with patch.object(team_exit, 'active_holds', return_value=('issuer',)):
            self.assertEqual(c.invoke('--upgrade-review',str(c.review))['status'], 'incomplete')
        self.assertEqual(read_private(c.receipt), old)
        self.assertEqual((c.d / 'close-evidence.json').read_bytes(), projection)
        result = c.invoke('--upgrade-review',str(c.review))
        self.assertEqual(result['status'], 'cleanup_pending', result)
        upgraded = read_private(c.receipt)
        self.assertEqual(upgraded['review_sha256'], old['review_sha256'])
        self.assertEqual(upgraded['legacy_receipt_sha256'], fixture.digest(old))
        self.assertEqual(upgraded['approval_sha256'], team_close._approval_pin(upgraded))
        self.assertIn(str(c.artifacts.relative_to(c.d))+'/', upgraded['native'])
        self.assertFalse(self.calls.exists())
        self.assertEqual(self.run_host('ok')['status'], 'closed')
        self.assertEqual(self.calls.read_text().splitlines(), [str(c.session)])

    def test_no_review_wrong_generation_and_reviewed_hold_have_no_native_authority(self):
        c = self.c
        self.assertEqual(self.recover()['status'], 'incomplete')
        self.assertFalse(c.receipt.exists())
        c.prepare()
        for change in ({'native_identity': {'instance': fixture.uid()}}, {'terminal_created_at': 8},
                       {'launch_id': fixture.uid()}, {'assignment_id': fixture.uid()}):
            self.assertEqual(self.recover(**change)['status'], 'incomplete')
        hold = dict(assignment_id=c.a, session_id=c.s, revision=1, sources=['audit-box-leader'])
        team_case.private_create(c.d.parent, c.s + '.exit-holds.json', hold)
        self.assertIn('hold', self.recover()['next_action'])
        team_case.private_write(c.d.parent, c.s + '.exit-holds.json', dict(hold, revision=2, sources=[]))
        c.terminal = 'absent'
        self.assertEqual(self.recover()['status'], 'incomplete')
        c.terminal = 'finished'
        c.write_record('task', c.a, {**c.task_data(), 'pending_approvals': ['review']})
        self.assertIn('approvals', self.recover()['next_action'])
        c.removed.assert_not_called()
        self.assertTrue(c.session.is_file())

    def test_returned_seat_cannot_commit_deletion_on_original_review(self):
        c = self.c
        c.prepare()
        receipt = c.receipt.read_bytes()
        successor = fixture.uid()
        address_local.handover(c.home, c.m['machine'], c.p, self.leader, successor)
        address_local.handover(c.home, c.m['machine'], c.p, successor, self.leader)
        self.assertEqual(self.run_host('ok')['status'], 'incomplete')
        self.assertEqual(json.loads((self.base / 'leases').read_text()), [])
        self.assertEqual(c.receipt.read_bytes(), receipt)
        self.assertFalse(self.calls.exists())
        self.assertTrue(c.session.exists())
        c.removed.assert_not_called()

    def test_incompatible_sdk_busy_child_unknown_and_nonshared_leases_preserve_everything(self):
        c = self.c
        c.prepare()
        before = c.session.read_bytes(), c.child_file.read_bytes()
        self.assertIn('SDK', self.run_host('unsupported')['next_action'])
        for mode in ('busy', 'unknown'):
            self.assertIn('lease', self.run_host(mode)['next_action'])
        self.assertIn('daemon', self.run_host('ok', shared=False)['next_action'])
        self.assertEqual(json.loads((self.base / 'leases').read_text()), [])
        self.assertEqual(self.run_host('pending')['status'], 'cleanup_pending')
        self.assertFalse(self.calls.exists())
        self.assertEqual(before, (c.session.read_bytes(), c.child_file.read_bytes()))
        c.removed.assert_not_called()

    def test_new_file_inside_sdk_commit_guard_is_not_erased(self):
        c = self.c
        c.prepare()
        result = self.run_host('late')
        self.assertEqual(result['status'], 'cleanup_pending', result)
        self.assertFalse(self.calls.exists())
        self.assertEqual((c.artifacts / 'extra').read_text(), 'late')
        self.assertEqual(self.recover()['status'], 'incomplete')
        self.assertTrue(c.child_file.is_file())
        c.removed.assert_not_called()

    def test_partial_native_deletion_keeps_case_and_never_reissues(self):
        c = self.c
        c.prepare()
        self.assertEqual(self.run_host('partial')['status'], 'incomplete')
        self.assertIn('partial', self.recover()['next_action'])
        self.assertEqual(self.calls.read_text().splitlines(), [str(c.session)])
        self.assertTrue(c.child_file.is_file())
        self.assertEqual(c.held(), 'incomplete')
        self.assertNotIn('team_close', c.task_data())
        c.removed.assert_not_called()

    def test_broker_only_worker_needs_no_legacy_gate_or_replacement(self):
        c = self.c
        c.publish_gate.unlink()
        c.prepare()
        result = self.run_host('ok')
        self.assertEqual(result['status'], 'closed', result)
        self.assertEqual(self.calls.read_text().splitlines(), [str(c.session)])
        self.assertFalse(c.d.exists())
        self.assertEqual(c.held(), 'closed')
        self.assertEqual(c.output.read_bytes(), b'delivered')

    def test_missing_reviewed_gate_stops_before_native_deletion(self):
        c = self.c
        c.prepare()
        c.publish_gate.rename(self.base / 'relocated-gate')
        self.assertEqual(self.run_host('ok')['status'], 'incomplete')
        self.assertFalse(self.calls.exists())
        self.assertTrue(c.session.exists() and c.child_file.exists())
        self.assertEqual(c.held(), 'incomplete')
        c.removed.assert_not_called()

    def test_normal_close_rechecks_claimed_success_and_recovers_lost_terminal_reply(self):
        c = self.c
        c.prepare()
        self.assertEqual(self.run_host('false_ack')['status'], 'cleanup_pending')
        self.assertTrue(c.session.exists())
        c.removed.assert_not_called()
        def interrupt(m):
            c.forget_terminal(m)
            raise OSError('terminal response lost')
        c.removed.side_effect = interrupt
        result = self.run_host('ok', manual=True)
        self.assertEqual(result['status'], 'closed', result)
        self.assertEqual(c.invoke(), result)
        c.removed.assert_called_once()
