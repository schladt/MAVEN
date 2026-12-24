"""Disposable native case claims, binding checks and filesystem safety."""
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from tests.team_home_fixture import bind, task, uid
from tools import team_case as case
from tools.coordination import CoordinationBusy


class CaseTests(TestCase):
    def setUp(self):
        base = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.home, self.root = base / 'profile', base / 'work'
        self.root.mkdir(mode=0o700)
        self.enterContext(patch.dict(os.environ, HOME=str(base), MAVEN_ROOT=str(self.home), clear=True))
        self.p, self.a = uid(), uid()
        self.binding = bind(self.home, self.root, self.p)
        task(self.home, self.p, self.a, title='Inspect', state='open')
        self.route = dict(id='fixture', harness='omp', profile='default', executable='/fixture/omp',
                          model='fixture/model', effort='high')

    def start(self, **changes):
        args = dict(brief='Check the synthetic workspace.', route=self.route, worker_permissions='safe')
        return case.init_case(self.root, self.p, self.a, 'fixture', 'mac', 'default', **(args | changes))

    def test_recover_prepared_session_after_interrupted_claim(self):
        with patch.object(case, '_claim_task', side_effect=OSError), self.assertRaises(OSError):
            self.start()
        directory, = (self.root / '.maven/team' / self.a).iterdir()
        with self.assertRaises(case.TeamInputError):
            self.start(brief='Replacement assignment')
        path, manifest = self.start()
        self.assertEqual(path, directory)
        self.assertEqual(self.start(), (path, manifest))
        row = task(self.home, self.p, self.a)['data']
        self.assertEqual(row['state'], 'in_progress')
        self.assertEqual(row['team_assignment']['binding'], self.binding)
        self.assertEqual(row['team_assignment']['session_id'], path.name)
        self.assertEqual(row['title'], 'Inspect')

    def test_stale_claim_or_replaced_workspace_never_authorizes_worker(self):
        directory, m = self.start()
        claim = case._task_identity(directory, m)
        task(self.home, self.p, self.a, team_assignment=dict(claim, session_id=uid()))
        with self.assertRaises(case.TeamInputError):
            case.load_case(directory)
        task(self.home, self.p, self.a, team_assignment=claim)
        old = self.root.rename(self.root.with_name('moved'))
        self.root.mkdir(mode=0o700)
        (old / '.maven').rename(self.root / '.maven')
        with self.assertRaises(ValueError):
            case.load_case(directory)

    def test_busy_private_case_does_not_block_independent_assignment(self):
        directory, _ = self.start()
        with case.case_lock(directory.parent):
            with self.assertRaises(CoordinationBusy), case.case_lock(directory.parent, timeout=0):
                self.fail('contended lock acquired')
            self.a = uid()
            task(self.home, self.p, self.a, title='Independent work', state='open')
            self.assertNotEqual(self.start()[0], directory)

    def test_changed_brief_or_symlink_cannot_be_used_on_retry(self):
        directory, _ = self.start()
        brief = directory / 'brief.md'
        brief.write_text('Different work')
        with self.assertRaises(case.TeamInputError):
            self.start()
        original = brief.rename(directory / 'outside')
        brief.symlink_to(original)
        with self.assertRaises((ValueError, OSError)):
            self.start()
        self.assertEqual(original.read_text(), 'Different work')
