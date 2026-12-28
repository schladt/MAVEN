"""Disposable native events; no harness, transcript or real profile access."""
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

from tools.maven import version_observations as evidence
from tools.maven.hooks import adapters, agy_hook_runner


class VersionObservations(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, {'HOME': str(self.home), 'HC_TERMINAL_ID': 't42',
                                                  'PATH': os.environ['PATH']}, clear=True))
        self.root = self.home / 'profile'
        self.root.mkdir(mode=0o700)
        self.project = str(uuid4())
        self.pid = os.getpid()
        self.build = dict(version='0.2.0', build_id='fast-dev-123')

    def test_mcp_keeps_launch_build_across_same_path_replacement_and_rejects_pid_reuse(self):
        from tools.maven import agent, runtime
        # The server and daemon are different processes and can already be on different releases.
        status = dict(instance=uuid4().hex, device_id=str(uuid4()), version='0.3.0', build_id='fast-dev-456')
        venv = self.home / 'releases/pair-example/venv'
        venv.mkdir(parents=True)
        marker = venv.parent / 'fast-dev.json'
        marker.write_text(json.dumps(self.build))
        with patch.object(runtime.sys, 'prefix', str(venv)), patch.object(runtime, '__file__', str(venv / 'runtime.py')), \
                patch.object(evidence.metadata, 'version', return_value='0.2.0'):
            with patch.object(agent, '_SERVING_BUILD', evidence.software()), patch.object(agent, 'request', return_value=status), \
                    patch.object(agent, '_check_project_scope', return_value=False):
                agent.server(self.root, self.project)
            marker.write_text(json.dumps({'build_id': 'fast-dev-789'}))
            self.assertEqual(evidence.software()['build_id'], 'fast-dev-789')
            self.assertEqual(evidence.lookup(self.root, self.pid), dict(
                **self.build, instance=status['instance'], project_id=self.project, harness='mcp',
                terminal=None, skills=[]))
        with patch.object(evidence.fleet_agy_leader, 'process_birth', return_value='new-generation'):
            self.assertIsNone(evidence.lookup(self.root, self.pid))
            evidence.observe_mcp(self.root, self.project, status['instance'], status)
            self.assertEqual(evidence.lookup(self.root, self.pid)['build_id'], 'fast-dev-456')
        self.assertIsNone(evidence.lookup(self.root, self.pid))

    def test_missing_busy_or_unwritable_cache_is_not_proof_or_a_launch_gate(self):
        self.assertIsNone(evidence.lookup(self.root, self.pid))
        self.assertEqual(list(self.root.iterdir()), [])
        (self.root / evidence._FILE).mkdir()
        evidence.observe_mcp(self.root, self.project, uuid4().hex, self.build)
        self.assertIsNone(evidence.lookup(self.root, self.pid))

    def test_bounded_observations_evict_oldest_without_changing_other_live_builds(self):
        with patch.object(evidence, '_LIMIT', 2), patch.object(evidence.fleet_agy_leader, 'process_birth', return_value='1'):
            for pid in (21, 22, 23):
                evidence._record(self.root, pid, 'mcp', self.project, dict(self.build, build_id=f'fast-dev-{pid}'))
            self.assertIsNone(evidence.lookup(self.root, 21))
            self.assertEqual(evidence.lookup(self.root, 22)['build_id'], 'fast-dev-22')
            self.assertEqual(evidence.lookup(self.root, 23)['build_id'], 'fast-dev-23')

    def _private_skill(self):
        slug = 'maven-example'
        folder = self.home / '.maven/local-releases' / slug / ('a' * 64) / 'skill'
        folder.mkdir(parents=True)
        body = f'---\nname: {slug}\n---\nDisposable instructions only.\n'
        (folder / 'SKILL.md').write_text(body)
        digest = sha256(body.encode()).hexdigest()
        manifest = dict(format_version=1, slug=slug, version='1.2.3',
                        files=[dict(path='SKILL.md', sha256=digest, size_bytes=len(body))])
        (folder / 'manifest.json').write_text(json.dumps(manifest))
        active = self.home / '.maven/skills' / slug
        active.parent.mkdir()
        active.symlink_to(folder)
        link = self.home / '.omp/agent/skills' / slug
        link.parent.mkdir(parents=True)
        link.symlink_to(active)
        return link / 'SKILL.md', body, dict(name=slug, version='1.2.3', digest=digest)

    def test_agy_only_complete_top_level_read_from_native_parent_and_reset(self):
        path, body, skill = self._private_skill()
        self.enterContext(patch.object(os, 'getppid', return_value=self.pid))
        parent = self.enterContext(patch.object(evidence.fleet_agy_runtime, 'executable', return_value='/bin/agy'))
        self.enterContext(patch.object(evidence.fleet_agy_leader, 'observe'))
        conversation = str(uuid4())
        frame = dict(conversationId=conversation, rootConversationId=conversation,
                     artifactDirectoryPath=str(self.home), lastUserInput='never stored')

        def event(name, **values):
            def request(op, args):
                self.assertNotEqual(name, 'PostToolUse')
                return dict(delivery_id='fixture') if op == 'memory.restore' else {}
            return agy_hook_runner.process_hook_event(request, dict(frame, hookEventName=name, **values),
                                                       project_id=self.project, runtime_root=self.root)

        event('SessionStart')
        read = dict(name='read_file', args={'Path': str(path.resolve())})
        for extra in (dict(error='denied'), dict(conversationId='subagent'), dict(result=body[:-10])):
            event('PostToolUse', toolCall=read, **dict({'result': body}, **extra))
        parent.return_value = '/bin/sh'
        event('PostToolUse', toolCall=read, result=body)
        self.assertEqual(evidence.lookup(self.root, self.pid)['skills'], [])
        parent.return_value = '/bin/agy'
        numbered = ''.join(f'{i}: {line}' for i, line in enumerate(body.splitlines(True), 1))
        self.assertEqual(event('PostToolUse', toolCall=read, result=numbered), {})
        observed = evidence.lookup(self.root, self.pid)
        self.assertEqual(observed['harness'], 'agy')
        self.assertEqual(observed['terminal'], 't42')
        self.assertEqual(observed['skills'], [dict(skill, status='observed')])
        raw = (self.root / evidence._FILE).read_bytes()
        for private in (conversation, str(self.home), 'never stored', 'Disposable instructions'):
            self.assertNotIn(private.encode(), raw)
        event('SessionStart')
        self.assertEqual(evidence.lookup(self.root, self.pid)['skills'], [])

    def test_native_symlink_is_observable_but_unregistered_files_are_not(self):
        root = self.home / '.agents/skills'
        root.mkdir(parents=True)
        native = self.home / 'other/application'
        native.mkdir(parents=True)
        (root / 'herdr-core').symlink_to(native)
        file = native / 'SKILL.md'
        file.write_bytes(b'Native instructions')
        names = evidence._entries('omp')
        seen = evidence._skill(file, names, registered=True)
        self.assertEqual((seen['name'], seen['status']), ('herdr-core', 'registered'))
        outside = self.home / 'SKILL.md'
        outside.write_bytes(file.read_bytes())
        self.assertIsNone(evidence._skill(outside, names, registered=True))

    def test_omp_registration_is_not_a_read_and_clearing_context_forgets_reads(self):
        path, body, skill = self._private_skill()
        runner, python = self.home / 'maven', self.home / 'python'
        runner.write_text('#!/bin/sh\ncat >/dev/null\necho "{}"\n')
        python.write_text('#!/bin/sh\ncat >> events\necho >> events\n')
        for item in (runner, python):
            item.chmod(0o700)
        with patch.object(evidence, 'software', return_value=self.build):
            hook = adapters.render_omp_extension(runner, self.root, self.project)
        (self.home / 'hook.mjs').write_text(hook)
        driver = r'''
import ext from './hook.mjs';
import fs from 'node:fs';
const hooks = {};
ext({on: (n,f) => hooks[n] = f, registerCommand() {}});
const name = 'maven-example', filePath = process.argv[2];
const ctx = {agent:{kind:'main'}, sessionManager:{getSessionId:()=> 'private-native-session'}, skills:[{name,filePath}]};
await hooks.session_start({},ctx);
const text = `[Skill file: ${filePath}]\n` + fs.readFileSync(filePath, 'utf8');
for (const path of ['skill://maven-example', filePath, fs.realpathSync(filePath)]) {
  await hooks.tool_result({toolName:'read',input:{path},content:[{type:'text',text}],isError:false},ctx);
}
await hooks.session_clear({},ctx);
'''
        subprocess.run(['node', '--input-type=module', '-', path], input=driver, text=True, cwd=self.home,
                       check=True, timeout=5)
        raw = (self.home / 'events').read_text()
        self.assertNotIn('private-native-session', raw)
        self.assertNotIn('Disposable instructions', raw)
        start, uri, direct, resolved, clear = map(json.loads, raw.splitlines())
        self.enterContext(patch.object(os, 'getppid', return_value=self.pid))
        self.enterContext(patch.object(evidence.fleet_agy_runtime, 'executable', return_value='/bin/omp'))
        for event in (start, uri, direct, resolved, clear):
            evidence._omp(self.root, event)
            value = evidence.lookup(self.root, self.pid)
            self.assertEqual(value['build_id'], 'fast-dev-123')
            self.assertEqual(value['skills'], [dict(skill, status='registered' if event['reset'] else 'observed')])
