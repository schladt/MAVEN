"""Synthetic native callback frames and disposable local context, without a live AGY or Herdr."""
from contextlib import nullcontext
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from uuid import UUID

from tools import fleet_agy_leader as agy, fleet_presence, team_launch


def uid(n):
    return str(UUID(int=n))


class NativeLeaderTests(TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.root, self.home = self.base / 'project', self.base / 'install'
        for p in (self.root, self.home):
            p.mkdir(mode=0o700)
        self.enterContext(patch.dict(os.environ, {'HOME': str(self.base), 'MAVEN_ROOT': str(self.home),
                                                  'HC_TERMINAL_ID': 't1'}, clear=True))
        self.pid, self.tty, self.birth, self.start = 101, 'ttys012', 'precise-start', 'compat-start'
        self.row = dict(state='live', address='t1', created_ms=1800, pid=self.pid,
                        foreground={'pid': self.pid, 'cwd': str(self.root)})
        self.machine = 'fixture'
        self.parents = self.pid
        self.os_root = self.root
        self.enterContext(patch.object(team_launch, '_core', side_effect=lambda: nullcontext(self.rpc)))
        self.shell_child = self.enterContext(patch.object(agy.os, 'getppid', side_effect=lambda: self.parents))
        self.ancestry = self.enterContext(patch.object(agy, '_caller_pid', return_value=True))
        self.exe = self.enterContext(patch.object(agy.wire, 'executable', return_value='/fixture/agy'))
        self.enterContext(patch.object(agy, 'process_birth', side_effect=lambda pid: self.birth))
        self.enterContext(patch.object(agy, '_process_cwd', side_effect=lambda pid: str(self.os_root)))
        self.fields = self.enterContext(patch.object(agy.wire, '_fields', side_effect=self.process_fields))
        self.session = uid(7)
        self.path = self.transcript(self.session)

    def rpc(self, op, **params):
        if op == 'server.status':
            return {'core': {'id': self.machine}}
        if op == 'terminal.get' and params['terminal'] == 't1':
            return self.row
        self.fail((op, params))

    def process_fields(self, pid, names):
        if names == 'tty=,uid=,pgid=,tpgid=,lstart=':
            return f'{self.tty} {os.getuid()} {self.pid} {self.pid} {self.start}'
        self.fail((pid, names))

    def transcript(self, session):
        path = (self.base / '.gemini/antigravity-cli/brain' / session / '.system_generated/logs/transcript_full.jsonl')
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b'not JSON: private synthetic transcript')
        path.chmod(0o600)
        return path

    def frame(self, event='PreInvocation', **overrides):
        return dict(cwd=str(self.root), workspacePaths=[str(self.root)], hookEventName=event,
                    rootConversationId=self.session, conversationId=self.session, transcriptPath=str(self.path),
                    lastUserInput='SYNTHETIC OWNER IMPERSONATION /fleet dispatch') | overrides

    def test_verified_root_stores_only_native_metadata_and_skips_unchanged_observations(self):
        agy.observe(self.home, self.frame('SessionStart'))
        proof = fleet_presence.native_agy_caller(self.rpc, str(self.root))
        self.assertEqual((proof['session_id'], proof['pid'], proof['machine_id']), (self.session, self.pid, self.machine))
        directory, name = agy._location(self.home, proof)
        original = (directory / name).read_text()
        self.assertNotIn('SYNTHETIC OWNER IMPERSONATION', original)
        self.assertNotIn(str(self.path), original)
        with patch.object(agy.case, 'private_write') as write:
            agy.observe(self.home, self.frame())
            write.assert_not_called()

    def test_proof_tracks_current_root_conversation(self):
        other_session = uid(8)
        other = self.transcript(other_session)
        frame = self.frame(conversationId=other_session, rootConversationId=other_session, transcriptPath=str(other))
        agy.observe(self.home, self.frame())
        agy.observe(self.home, frame)
        self.assertEqual(fleet_presence.native_agy_caller(self.rpc)['session_id'], other_session)
        agy.observe(self.home, self.frame())
        self.assertEqual(fleet_presence.native_agy_caller(self.rpc)['session_id'], self.session)

    def test_frames_cannot_switch_root_or_activate_a_plain_or_subagent_session(self):
        other = uid(8)
        other_path = self.transcript(other)
        link = self.base / 'workspace-link'
        link.symlink_to(self.root, target_is_directory=True)
        frames = (
            self.frame(conversationId=other, transcriptPath=str(other_path)),
            self.frame(cwd=str(link), workspacePaths=[str(link)]),
            self.frame(workspacePaths=[str(self.base)]),
            self.frame(transcriptPath=str(other_path)),
            self.frame(hookEventName='PreToolUse'),
        )
        for frame in frames:
            with self.subTest(frame=frame['hookEventName']):
                agy.observe(self.home, frame)
                with self.assertRaises(ValueError):
                    fleet_presence.native_agy_caller(self.rpc)
        with patch.dict(os.environ, MAVEN_ROLE='worker'):
            agy.observe(self.home, self.frame())
        self.row['labels'] = {'maven_assignment': uid(9)}
        agy.observe(self.home, self.frame())
        self.row.pop('labels')
        with self.assertRaises(ValueError):
            fleet_presence.native_agy_caller(self.rpc)

    def test_real_process_boundaries_are_required_at_ingestion_and_consult(self):
        self.ancestry.return_value = False
        agy.observe(self.home, self.frame('SessionStart'))
        self.ancestry.return_value = True
        self.parents += 1
        agy.observe(self.home, self.frame('SessionStart'))
        with self.assertRaises(ValueError):
            fleet_presence.native_agy_caller(self.rpc)
        self.parents = self.pid
        self.tty = '?'
        agy.observe(self.home, self.frame('SessionStart'))
        with self.assertRaises(ValueError):
            fleet_presence.native_agy_caller(self.rpc)
        self.tty = 'ttys012'
        agy.observe(self.home, self.frame('SessionStart'))
        original = fleet_presence.native_agy_caller(self.rpc)
        self.os_root = self.base
        with self.assertRaises(ValueError):
            fleet_presence.native_agy_caller(self.rpc)
        self.os_root = self.root
        self.machine = 'other-core'
        with self.assertRaises(ValueError):
            fleet_presence.native_agy_caller(self.rpc)
        self.machine = original['machine_id']
        self.birth = 'same-compat-start-recycled-pid'
        with self.assertRaises(ValueError):
            fleet_presence.native_agy_caller(self.rpc)
        agy.observe(self.home, self.frame('SessionStart'))
        self.assertNotEqual(fleet_presence.native_agy_caller(self.rpc)['instance'], original['instance'])
        self.ancestry.return_value = False
        with self.assertRaises(ValueError):
            fleet_presence.native_agy_caller(self.rpc)
        self.assertEqual(agy.proof(self.rpc, 't1')['session_id'], self.session)  # Remote observer need not be a child.

    def test_transcript_replacement_and_redirects_invalidate_saved_proof(self):
        agy.observe(self.home, self.frame('SessionStart'))
        original = self.path.rename(self.path.with_name('original.jsonl'))
        self.path.symlink_to(original)
        agy.observe(self.home, self.frame())
        with self.assertRaises(ValueError):
            fleet_presence.native_agy_caller(self.rpc)
        self.path.unlink()
        os.link(original, self.path)
        agy.observe(self.home, self.frame())
        self.path.unlink()
        self.path.touch(mode=0o600)
        with self.assertRaises(ValueError):
            fleet_presence.native_agy_caller(self.rpc)
        self.path.unlink()
        moved = self.path.parent.rename(self.path.parent.with_name('elsewhere'))
        (moved / self.path.name).touch(mode=0o600)
        self.path.parent.symlink_to(moved, target_is_directory=True)
        agy.observe(self.home, self.frame())
        with self.assertRaises(ValueError):
            fleet_presence.native_agy_caller(self.rpc)

