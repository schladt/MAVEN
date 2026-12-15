"""Synthetic native evidence only; do not run a CLI or inspect an attachment."""
import json
from pathlib import Path
import shlex
import unittest

from tools import team_readback as policy, team_work
from tools.team_launch import CollectiveError


DIRECTORY = Path('/project with spaces/.maven/team/assignment/session')
COMMAND = 'maven-fleet hello --wait-ready --directory ' + shlex.quote(str(DIRECTORY))
HISTORICAL = 'maven-team hello --wait-ready --directory ' + shlex.quote(str(DIRECTORY))
PLAIN = {'disposition': 'nonmaterial', 'events': [], 'decisions': []}
REFUSED = {'status': 'blocked', 'error': 'worker_evidence_unavailable', 'next_action': team_work._RECEIPT_RECOVERY}
IMAGE = {'type': 'image', 'mimeType': 'image/png', 'data': 'iVBORw0KGgo='}


def item(name, args, blocks, error):
    return {'role': 'tool', 'operation_id': 'call-7', 'name': name, 'arguments': args,
            'attachment': any(b['type'] in ('image', 'file', 'audio') for b in blocks),
            'result': {'entry_id': 'result-7', 'text': [b['text'] for b in blocks if b['type'] == 'text'],
                       'readback_shape': policy.result_shape(blocks), 'is_error': error}}


def hello(command=COMMAND, *, response=REFUSED, suffix='\n[exit code 2]', **args):
    return item('bash', {'command': command, **args}, [{'type': 'text', 'text': json.dumps(response) + suffix}], True)


def image(*blocks, path='screens/review screenshot.png', error=False, **args):
    return item('read', {'path': path, **args}, list(blocks), error)


def routine(call, row=PLAIN):
    return policy.routine_nonmaterial(call, row, DIRECTORY)


class RoutineReadback(unittest.TestCase):
    def test_correlated_cli_prepublication_refusal_is_sufficient(self):
        self.assertTrue(routine(hello()))
        self.assertTrue(routine(hello(suffix='\n\nCommand exited with code 2', pty=False, timeout=60)))
        self.assertFalse(routine(hello(suffix='\nUnknown write status.')))
        self.assertFalse(routine(hello(suffix='\nCommand exited with code 1')))
        self.assertFalse(routine(hello(response=REFUSED | {'status': 'ready'})))
        self.assertFalse(routine(hello(response=REFUSED | {'outputs': ['deliverable']})))

    def test_historical_refusals_require_their_exact_executable_and_diagnostic(self):
        for code, old, new in (
            ('worker_evidence_unavailable', team_work._RECEIPT_RECOVERY.replace('maven-fleet', 'maven-team'),
             team_work._RECEIPT_RECOVERY),
            ('worker_evidence_unavailable', 'Cannot verify the live terminal, collective grant and native session. '
             'Have the leader inspect maven-team status for this case; do not publish from another process or terminal.',
             team_work._LIVE_RECOVERY),
            ('worker_case_busy', 'The bounded wait for the installation or project lock expired before publication. '
             'This invocation published nothing. Let the current operation finish, then submit '
             'the same command and unchanged evidence in the original worker; do not replay the work.',
             team_work._BUSY_RECOVERY),
        ):
            with self.subTest(detail=old):
                previous = REFUSED | {'error': code, 'next_action': old}
                current = REFUSED | {'error': code, 'next_action': new}
                self.assertTrue(routine(hello(HISTORICAL, response=previous)))
                self.assertTrue(routine(hello(COMMAND, response=current)))
                self.assertFalse(routine(hello(HISTORICAL, response=current)))
                self.assertFalse(routine(hello(COMMAND, response=previous)))
                self.assertFalse(routine(hello(HISTORICAL + '; true', response=previous)))

    def test_wait_timeout_is_saved_hello_not_release_and_requires_corroboration(self):
        saved = {'project_id':'project','assignment_id':DIRECTORY.parent.name,'session_id':DIRECTORY.name,
                 'resolved_clis':{'omp':'/bin/omp'}}
        result = {**saved, 'status':'awaiting_leader','next_action':team_work._AWAITING_LEADER_ACTION}
        def eligible(call, proof=saved):
            return policy.routine_nonmaterial(call, PLAIN, DIRECTORY, saved_hello=proof)
        self.assertTrue(eligible(hello(response=result, suffix='\n\nCommand exited with code 2')))
        for suffix in ('\n\n[took 45.26s]\n\n[exit code 2]', '\n\n[exit code 2]\n\n[took 45.26s]'):
            with self.subTest(suffix=suffix):
                self.assertTrue(eligible(hello(response=result, suffix=suffix)))
        for suffix in ('', '\n[took 45.26s]', '\n[took 45.26s]\n[exit code 1]',
                       '\n[exit code 2]\n[exit code 1]', '\n[exit code 2]\n[exit code 2]',
                       '\n{}\n[exit code 2]', '\ntrailing output\n[exit code 2]'):
            with self.subTest(suffix=suffix):
                self.assertFalse(eligible(hello(response=result, suffix=suffix)))
        self.assertTrue(eligible(hello('maven-fleet hello --directory "$MAVEN_TEAM_DIRECTORY" --wait-ready', response=result)))
        historical = result | {'next_action': 'Hello is saved. Ask the leader to check maven-team status for this directory; '
                               'rerun hello --wait-ready in this worker. Do not start on a timeout.'}
        self.assertTrue(eligible(hello(HISTORICAL, response=historical)))
        self.assertFalse(eligible(hello(HISTORICAL, response=historical), None))
        self.assertFalse(eligible(hello(HISTORICAL, response=result)))
        self.assertFalse(eligible(hello(response=historical)))
        self.assertFalse(eligible(hello(response=result), None))
        self.assertFalse(eligible(hello(response=result | {'session_id':'other'})))
        self.assertFalse(eligible(hello(response=result | {'project_id':'other'})))
        self.assertFalse(eligible(hello(response=result | {'resolved_clis':{}})))
        self.assertFalse(eligible(hello(COMMAND.replace(' --wait-ready',''), response=result)))
        self.assertFalse(eligible(hello(COMMAND + '; true', response=result)))

    def test_unknown_and_postpublication_failures_stay_protected(self):
        for code, status, detail in (
            ('worker_evidence_unavailable', 'blocked', 'Check the exact launch identity, worker MCP context, private evidence and command schema before proceeding.'),
            ('worker_evidence_unavailable', 'blocked', 'Run this inside the assigned worker terminal with its launch environment.'),
            ('worker_clis_missing', 'blocked', 'Changed worker PATH status.'),
            ('', 'awaiting_leader', 'Hello is saved.'),
        ):
            with self.subTest(code=code, detail=detail):
                self.assertFalse(routine(hello(response={'status': status, 'error': code, 'next_action': detail})))
        self.assertFalse(routine(hello() | {'result': None}))
        self.assertFalse(routine(item('bash', {'command': COMMAND}, [], True)))
        self.assertFalse(routine(item('bash', {'command': COMMAND}, [{'type': 'text', 'text': 'timed out'}], True)))

    def test_evidence_is_about_one_literal_call_not_shell_source_containing_it(self):
        for command in (COMMAND + '; touch saved', COMMAND + ' && true', COMMAND + ' || true', COMMAND + ' | cat',
                        COMMAND + '\nprintf ok', 'echo ' + COMMAND, "bash -c " + shlex.quote(COMMAND),
                        COMMAND + ' >receipt', COMMAND + ' 2>&1', COMMAND + ' $(touch saved)', COMMAND + ' `id`',
                        COMMAND.replace('hello', 'journal'), COMMAND.replace('session', 'another'),
                        'maven-fleet hello --directory "${MAVEN_TEAM_DIRECTORY:=$(touch saved)}"'):
            with self.subTest(command=command):
                self.assertFalse(routine(hello(command)))
        for args in ({'async': True}, {'env': {'PATH': '/elsewhere'}}, {'name': 'background'}, {'ready': {'port': 1}}):
            with self.subTest(args=args):
                self.assertFalse(routine(hello(**args)))

    def test_mutable_directory_variable_needs_case_bound_diagnostic(self):
        command = 'maven-fleet hello --directory "$MAVEN_TEAM_DIRECTORY"'
        m = {'name': 'worker', 'terminal': 't2', 'profile': 'test', 'cwd': str(DIRECTORY.parents[3])}
        missing = CollectiveError('collective_presence_missing', 'Live terminal, but no collective presence for its process in the assigned profile.')
        result = {'status': 'blocked', 'project_id': 'project', 'assignment_id': DIRECTORY.parent.name,
                  'session_id': DIRECTORY.name, **missing.diagnostic(DIRECTORY, m)}
        self.assertTrue(routine(hello(command, response=result)))
        self.assertFalse(routine(hello(command)))
        self.assertFalse(routine(hello(command, response=result | {'session_id': 'other'})))
        self.assertFalse(routine(hello(command.replace('"', ''), response=result)))
        self.assertFalse(routine(hello(command, response=result | {'error': 'collective_identity_conflict'})))

    def test_image_requires_native_success_and_a_single_local_image(self):
        self.assertTrue(routine(image(IMAGE)))
        self.assertTrue(routine(image({'type': 'text', 'text': 'Preview'}, IMAGE, rev=None)))
        for blocks in ([], [IMAGE, IMAGE], [IMAGE, {'type': 'file'}], [IMAGE, {'type': 'audio'}],
                       [IMAGE, {'type': 'unknown'}], [IMAGE | {'data': ''}], [IMAGE | {'mimeType': 'text/plain'}],
                       [{'type': 'text', 'text': 'An image is attached.'}]):
            with self.subTest(blocks=blocks):
                self.assertFalse(routine(image(*blocks)))
        for path in ('ssh://host/file.png', 'example.com:80/file.png', 'doc.pdf', 'bundle.zip:member.png'):
            with self.subTest(path=path):
                self.assertFalse(routine(image(IMAGE, path=path)))
        self.assertFalse(routine(image(IMAGE, rev='HEAD')))
        self.assertFalse(routine(image(IMAGE, error=True)))
        self.assertFalse(routine(image(IMAGE) | {'result': None}))
        for name in ('bash', 'write', 'mcp__read', 'send'):
            with self.subTest(name=name):
                self.assertFalse(routine(image(IMAGE) | {'name': name}))

    def test_a_readback_exception_never_establishes_approval_recovery_or_material_work(self):
        for call in (hello(), image(IMAGE)):
            for role in ('assistant', 'user', 'agent'):
                self.assertFalse(routine(call | {'role': role}))
            for change in ({'disposition': 'reported', 'events': ['output-action']},
                           {'disposition': 'recovered', 'receipt_id': 'protected', 'outcome': 'confirmed'},
                           {'decisions': ['approval']}, {'events': ['material-action']}, {'outcome': 'no_effect'}):
                with self.subTest(name=call['name'], change=change):
                    self.assertFalse(routine(call, PLAIN | change))
