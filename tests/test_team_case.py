"""No hosted sessions or credentials. Real temporary binding, task, Git exclusions and files."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

from team_home_fixture import configure_addresses
from tools import team_case as case
from tools import team_launch as launch
from tools.coordination import CoordinationBusy, fleet_timing
from tools.memory.boundary import save_private
from tools.reconcile import local_write
from tools.turn_memory import LocalApplication


def uid():
    return str(uuid4())


class TeamCaseTests(unittest.TestCase):
    def setUp(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root = base / 'project'
        self.home = base / 'home'
        for p in (self.root, self.home):
            p.mkdir(mode=0o700)
        self.enterContext(patch.dict(os.environ, MAVEN_HOME=str(self.home), MAVEN_ROLE='leader'))
        self.project, self.task = uid(), uid()
        self.binding = dict(root=str(self.root), project_id=self.project, schema=2,
                            instance_id=uid(), recovery_epoch=uid())
        save_private(self.root, '.maven/project.json', self.binding)
        configure_addresses(self.home, self.root, 'test')
        with LocalApplication().local(self.root, project_id=self.project) as store:
            local_write(store, store.orient()['token'], 'task',
                        dict(title='Practice', state='in_progress', added_on='2026-12-11'),
                        'Synthetic assignment', record_id=self.task)

    def start(self, **changes):
        args = dict(cwd=self.root, project_id=self.project, assignment_id=self.task, machine='node1',
                    nick='mac', profile='fixture', occupied={1}, brief='Check synthetic inputs only.')
        return case.init_case(**(args | changes))

    def test_case_contention_is_bounded_and_staging_does_not_block_other_dispatchers(self):
        from tools import team_revival
        original = team_revival.stage
        def observe(core, manifest, brief):
            parent = self.root / '.maven/team' / self.task
            with case.case_lock(parent, timeout=0):
                with self.assertRaises(CoordinationBusy), case.case_lock(parent, timeout=0):
                    self.fail('nested operation entered a contended assignment')
            return original(core, manifest, brief)
        with fleet_timing() as metrics, patch.object(team_revival, 'stage', side_effect=observe):
            directory, m = self.start()
        self.assertEqual(metrics['timeouts'], 1)
        self.assertGreater(metrics['longest_lock_ms'], 0)
        self.assertGreater(metrics['lock_wait_ms'], 0)
        with case.case_lock(directory, timeout=0):
            self.assertEqual(case.load_case(directory), m)

    def test_tool_only_brief_pins_requirements_without_requiring_revival(self):
        brief = 'MAVEN-Team: {"required_clis":["jq","g++","omp"]}\nReview synthetic data.'
        directory, m = self.start(brief=brief)
        self.assertEqual(m['required_clis'], [*launch.REQUIRED_CLIS, 'jq', 'g++'])
        self.assertNotIn('revival_scope', m)
        self.assertFalse((directory/'revival.json').exists())
        with self.assertRaisesRegex(case.TeamInputError, 'different inputs'):
            self.start(brief='MAVEN-Team: {"required_clis":[]}\nReview synthetic data.')
        case.save_case(directory, m | {'required_clis':list(launch.REQUIRED_CLIS)})
        with self.assertRaisesRegex(case.TeamInputError, 'no longer claims'):
            case.load_case(directory)

    def test_interrupted_agy_claim_preserves_native_defaults_and_session(self):
        inputs = dict(brief='MAVEN-Team: {"required_clis":["jq"]}\nInspect inputs.', route={'harness': 'agy'})
        with patch.object(case, '_claim_task', side_effect=OSError('interrupted')), self.assertRaises(OSError):
            self.start(**inputs)
        pending = next((self.root / '.maven/team' / self.task).iterdir())
        directory, m = self.start(**inputs)
        self.assertEqual(directory, pending)
        self.assertEqual(case.load_case(directory)['required_clis'], ['hc', 'herdr-app', 'agy', 'maven-fleet', 'jq'])

    def test_interrupted_claim_cannot_drop_tools_from_pinned_brief(self):
        brief = 'MAVEN-Team: {"required_clis":["jq"]}\nReview synthetic data.'
        with patch.object(case, '_claim_task', side_effect=OSError('interrupted')), self.assertRaises(OSError):
            self.start(brief=brief)
        directory = next((self.root / '.maven/team' / self.task).iterdir())
        m = case.private_read(directory, 'manifest.json')
        case.save_case(directory, m | {'required_clis': list(launch.REQUIRED_CLIS)})
        with self.assertRaisesRegex(case.TeamInputError, 'differ from the original brief'):
            self.start(brief=brief)

    def test_invalid_cli_metadata_never_claims_task(self):
        for value in (None, 'jq', 4, {'jq': True}, [''], ['jq', 'jq'], [True], [['jq']], ['/bin/jq'], ['../jq'],
                      ['jq --help'], ['$(date)'], ['jq;ls'], ['.'], ['--help'], ['a\nb']):
            with self.subTest(value=value), self.assertRaisesRegex(case.TeamInputError, 'required_clis'):
                self.start(brief='MAVEN-Team: ' + json.dumps({'required_clis': value}))
        _, m = self.start()
        self.assertEqual(m['required_clis'], list(launch.REQUIRED_CLIS))

    def test_retry_recovers_number_and_exact_session_not_a_second_launch(self):
        with patch.object(case, 'private_create', side_effect=OSError('interrupted manifest write')):
            with self.assertRaises(OSError):
                self.start()
        path, m = self.start()
        self.assertEqual(self.start(), (path, m))
        self.assertEqual(case.load_case(path), m)
        self.assertEqual((path.name, m['name']), (m['session_id'], 'test-mac-worker-2'))
        self.assertEqual(case.private_bytes(path, 'brief.md', 100), b'Check synthetic inputs only.')
        with self.assertRaisesRegex(ValueError, 'different inputs'):
            self.start(brief='Do not adopt new scope')
        with self.assertRaises(FileExistsError):
            case.private_create(path, 'manifest.json', {})
        (path/'brief.md').write_text('changed')
        with self.assertRaisesRegex(ValueError, 'brief changed'):
            self.start()

    def test_interrupted_task_capture_recovers_same_uuid_and_refuses_reassignment(self):
        with patch.object(case, '_claim_task', side_effect=OSError('lost before assignment commit')):
            with self.assertRaises(OSError):
                self.start()
        pending = next((self.root / '.maven/team' / self.task).iterdir())
        with self.assertRaisesRegex(ValueError, 'no longer claims'):
            case.load_case(pending)
        ready, manifest = self.start()
        self.assertEqual(ready, pending)
        with LocalApplication().local(self.root, project_id=self.project) as store:
            token = store.orient()['token']
            data = store.read([self.task], token, include_history=False)[0]['record']['data']
            self.assertEqual(data['team_assignment']['session_id'], manifest['session_id'])
            data['team_assignment']['session_id'] = uid()
            local_write(store, token, 'task', data, 'Independent handover', record_id=self.task)
        with self.assertRaisesRegex(ValueError, 'no longer claims'):
            case.load_case(ready)

    @patch.dict(os.environ, MAVEN_ROLE='worker')
    def test_worker_can_prepare_only_in_verified_project(self):
        with self.assertRaises(ValueError):
            self.start(project_id=uid())
        self.assertFalse((self.root/'.maven/team').exists())
        d, _ = self.start()
        save_private(self.root, '.maven/project.json', self.binding | {'instance_id':uid()})
        with self.assertRaisesRegex(ValueError, 'binding'):
            case.load_case(d)

    def test_git_tracked_or_unignored_and_known_cloud_roots_rejected(self):
        def git(*args):
            subprocess.run(['git','-C',str(self.root),*args], check=True, capture_output=True)
        git('init','-q')
        with self.assertRaisesRegex(ValueError, 'Exclude'):
            self.start()
        (self.root/'.gitignore').write_text('/.maven/\n')
        with patch.dict(os.environ, MAVEN_SYNC_ROOTS=str(self.root.parent)), self.assertRaisesRegex(ValueError, 'cloud-synced'):
            self.start()
        d, _ = self.start()
        git('add','-f',str(d/'brief.md'))
        with self.assertRaisesRegex(ValueError, 'tracked'):
            self.start()

    def test_unsafe_or_foreign_files_not_read_or_replaced(self):
        directory, _ = self.start()
        (directory/'other').symlink_to(directory/'brief.md')
        with self.assertRaises((ValueError,OSError)):
            case.private_write(directory, 'other', {'oops': True})
        with self.assertRaises(ValueError):
            case.private_read(directory, '../manifest.json')
        os.chmod(directory/'manifest.json',0o644)
        with self.assertRaisesRegex(ValueError,'0600'):
            case.load_case(directory)
