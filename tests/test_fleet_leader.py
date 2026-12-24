"""Public leader boundaries: exact local review, live caller projection and offline drift."""
from argparse import Namespace
from contextlib import nullcontext
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

from fleet_install_fixture import install_fleet_launcher
from tools import fleet_intent, fleet_leader, fleet_routes, harness, team_case


class IntentTests(unittest.TestCase):
    def setUp(self):
        home = Path(self.enterContext(TemporaryDirectory())).resolve()
        (home / 'runtime').mkdir(mode=0o700)
        self.enterContext(patch.dict(os.environ, MAVEN_HOME=str(home)))
        self.seat = dict(harness='agy', machine_id='machine', project_id=str(uuid4()), session_id=str(uuid4()),
                         generation=2, binding='project-binding', profile='default', cwd=str(home), terminal='t4',
                         created_ms=30, pid=123, start='process-birth', instance=str(uuid4()))
        self.request = str(uuid4())
        self.plan = {'workers': [dict(key='code', title='Local task', brief='Inspect the synthetic fixture.')]}
        self.fleet = Namespace(seat=self.seat, write=nullcontext, _settings=lambda: (
            dict(harness='agy', model='fixture', effort='high'), 2), _settings_version=lambda *_: 17,
            _permission=lambda _: 'safe')
        self.enterContext(patch.object(fleet_intent, '_owner_client'))
        self.enterContext(patch.object(fleet_intent.team_launch, '_core', return_value=nullcontext(None)))
        self.current = self.enterContext(patch.object(fleet_intent.fleet_presence, 'endpoint', return_value=self.seat.copy()))

    def review(self):
        return fleet_intent._run(Namespace(command='plan-review', request=self.request))

    def approve(self, digest):
        return fleet_intent._run(Namespace(command='plan-approve', request=self.request, digest=digest))

    def test_exact_owner_review_is_required_and_replay_is_bound(self):
        draft = fleet_intent.stage(self.fleet, self.request, self.plan)
        with self.assertRaisesRegex(team_case.TeamInputError, 'explicit owner approval'):
            fleet_intent.approved_plan(self.fleet, self.request)
        with self.assertRaisesRegex(team_case.TeamInputError, 'different plan'):
            fleet_intent.stage(self.fleet, self.request, {'workers': []})
        view = self.review()
        self.assertEqual(view['plan'], self.plan)
        self.assertEqual(view['choice'], {'harness': 'agy', 'model': 'fixture', 'effort': 'high', 'permissions': 'safe'})
        self.assertNotIn('pid', view['leader'])
        with self.assertRaisesRegex(team_case.TeamInputError, 'digest does not match'):
            self.approve('9' * 64)
        with patch.dict(self.current.return_value, instance=str(uuid4())):
            with self.assertRaisesRegex(team_case.TeamInputError, 'leader changed'):
                self.approve(draft['digest'])
        self.assertEqual(self.review()['status'], 'awaiting_owner')
        self.assertEqual(self.approve(draft['digest']), self.approve(draft['digest']))
        self.assertEqual(fleet_intent.approved_plan(self.fleet, self.request), (self.plan, 17))
        with patch.dict(self.seat, pid=124):
            with self.assertRaisesRegex(team_case.TeamInputError, 'leader changed'):
                fleet_intent.approved_plan(self.fleet, self.request)

    def test_agent_process_cannot_use_the_owner_review_role(self):
        with (patch.dict(os.environ, MAVEN_ROLE='leader'),
              patch.object(fleet_intent.fleet_agy_runtime, 'executable', return_value='/fixture/agy')):
            with self.assertRaisesRegex(team_case.TeamInputError, 'separate owner shell'):
                _owner_client()


_owner_client = fleet_intent._owner_client


class LeaderTests(unittest.TestCase):
    def test_status_pins_live_native_caller_not_claimed_terminal(self):
        seat = dict(project_id=str(uuid4()), session_id=str(uuid4()), machine_id='machine', generation=2,
                    cwd=str(Path.cwd().resolve()), terminal='t4', created_ms=42, harness='agy', profile='default',
                    instance=str(uuid4()), role='leader', can_exit=True, pid=123)
        args = Namespace(cwd=seat['cwd'], session=seat['session_id'])
        with (patch.object(fleet_routes, 'current_leader', return_value=seat),
              patch.object(fleet_leader.fleet_watch, 'watching', return_value=True)):
            view = fleet_leader.status(args)
            self.assertEqual((view['status'], view['watcher'], view['pin']), ('verified', 'watching', fleet_routes._pin(seat)))
            self.assertNotIn('pid', view)
            with self.assertRaisesRegex(team_case.TeamInputError, 'exact workspace'):
                fleet_leader.status(Namespace(cwd=args.cwd, session=str(uuid4())))
        with (patch.dict(os.environ, HC_TERMINAL_ID='t4', MAVEN_ROLE='leader'),
              patch.object(fleet_routes, 'current_leader', side_effect=ValueError),
              patch.object(fleet_leader.team_launch, '_core', return_value=nullcontext(None)),
              patch.object(fleet_leader.fleet_presence, 'native_agy_caller', side_effect=ValueError)):
            with self.assertRaisesRegex(team_case.TeamInputError, 'No verified Fleet caller'):
                fleet_leader.status(args)

    def test_herdr_never_delivers_to_draft_or_stale_ended_turn(self):
        target = dict(role='leader', harness='agy', created_ms=99, pid=50, cwd=str(Path.cwd()))
        row = dict(address='t9', state='live', created_ms=99, foreground=dict(pid=50, cwd=target['cwd']),
                   status={'state': 'done'}, turn=5)
        for empty, changed, expected in ((False, False, 'blocked'), (True, True, 'blocked'), (True, False, 'sent')):
            rows = iter((row, row | {'turn': 6} if changed else row))
            sends = []

            def herdr(method, **values):
                if method == 'terminal.get':
                    return next(rows)
                self.assertEqual(method, 'terminal.send')
                sends.append(values)
                return {'turn': 6}

            herdr.methods = ('terminal.get', 'terminal.read', 'terminal.send')
            with self.subTest(empty=empty, changed=changed), patch('tools.team_exit._empty_editor', return_value=empty):
                self.assertEqual(fleet_routes._herdr(herdr, target, 't9', 'Synthetic agent notice'), expected)
                self.assertEqual(len(sends), int(expected == 'sent'))

    def test_reviewed_staged_install_and_shadow_report(self):
        base = Path(self.enterContext(TemporaryDirectory())).resolve()
        home = base / 'runtime-home'
        home.mkdir(mode=0o700)
        install_fleet_launcher(home)
        self.enterContext(patch.dict(os.environ, MAVEN_HOME=str(home), HOME=str(base)))
        source = Path(__file__).resolve().parents[1]
        for change in harness.integration_plan(home, ('omp', 'agy'), user_home=base):
            harness.apply_reviewed_integration(home, source, change)
        from tools.uninstall.local import record_installation
        # Record the full public skills via the same reviewed publication path as install.
        roots = [base / name for name in ('.omp/agent/skills', '.agents/skills')]
        for root in roots:
            for part, body in harness.skill_bodies().items():
                target = root / part
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(body)
        installed = [root / part for root in roots for part in harness.skill_bodies()]
        record_installation(home, source, installed, installed, skill_roots=roots)
        rows = fleet_leader.integration_status(Namespace(harness=None))['harnesses']
        self.assertEqual(rows['agy']['profiles'][0]['components']['native-hook'], 'current')
        self.assertEqual(rows['omp']['profiles'][0]['components']['extension'], 'current')
        self.assertEqual(rows['agy']['profiles'][0]['public_skill'], 'current')
        for name in ('maven', 'maven-core', 'maven-review', 'maven-approver', 'maven-recall'):
            shadow = base / '.gemini/antigravity-cli/skills' / name / 'SKILL.md'
            shadow.parent.mkdir(parents=True)
            shadow.write_text('Unowned shadow')
            with self.subTest(name=name):
                agy = fleet_leader.integration_status(Namespace(harness='agy'))['harnesses']['agy']
                self.assertEqual(agy['profiles'][0]['public_skill'], 'shadowed')
                self.assertEqual(shadow.read_text(), 'Unowned shadow')
            shadow.unlink()
        hook = base / harness.AGY_HOOKS
        hook.write_text('{"maven-leader": {"enabled": false}}')
        agy = fleet_leader.integration_status(Namespace(harness='agy'))['harnesses']['agy']
        self.assertEqual(agy['status'], 'review_required')
        self.assertEqual(agy['profiles'][0]['components']['native-hook'], 'conflict')
        self.assertEqual(agy['profiles'][0]['public_skill'], 'current')
