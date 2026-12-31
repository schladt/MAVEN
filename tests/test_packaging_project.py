"""Offline harness resources and skill bundle integrity."""
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from maven_resources import resource_path


class ProjectPackagingTests(unittest.TestCase):
    def test_resources_are_contained(self):
        self.assertTrue(resource_path('templates/harness/startup.md').is_file())
        self.assertTrue(resource_path('templates/harness/maven-fleet.js').is_file())
        self.assertFalse((resource_path('templates/harness') / 'maven-turn.js').exists())
        skills = resource_path('templates/skills')
        names = {'maven-core', 'maven-recall', 'maven-review', 'maven-approver', 'maven-reconcile'}
        self.assertEqual(set(skills.rglob('SKILL.md')), {skills / name / 'SKILL.md' for name in names})
        for name in names:
            self.assertIn(f'name: {name}', (skills / name / 'SKILL.md').read_text().splitlines())
        router = (skills / 'maven-core/SKILL.md').read_text()
        for name in ('project', 'reconcile', 'secrets', 'update', 'addressing', 'team'):
            relative = f'references/{name}.md'
            self.assertIn(relative, router)
            self.assertTrue((skills / 'maven-core' / relative).read_text().strip())
        for value in ('../pyproject.toml', '/etc/passwd', ''):
            with self.assertRaises(ValueError):
                resource_path(value)

    def test_offline_skill_release_verifies_and_rejects_tampering_without_cloud_sdk(self):
        checkout = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as directory:
            subprocess.run([sys.executable, '-I', '-S', '-B', '-c', '''
import hashlib
from pathlib import Path
import sys
sys.path.insert(0, sys.argv[1])
from tools.memory.errors import MemoryClientError
from tools.memory.skills import prepare_bundle, _verified

source = Path('skill')
source.mkdir()
body = b'Local skill'
(source / 'SKILL.md').write_bytes(body)
manifest = dict(format_version=1, slug='offline', version='1', files=[
    dict(path='SKILL.md', size_bytes=len(body), sha256=hashlib.sha256(body).hexdigest())])
archive = Path('bundle.zip')
bundle = prepare_bundle(source, manifest, archive)
bundle.pop('output')
bundle['load_policy'] = 'on-demand'
raw = archive.read_bytes()
assert _verified(raw, bundle, 'offline') == manifest
try:
    _verified(raw[:-1], bundle, 'offline')
except MemoryClientError as exc:
    assert exc.code == 'skill_bundle_invalid'
else:
    raise AssertionError('accepted a truncated offline bundle')
''', str(checkout)], cwd=directory, check=True)

if __name__ == '__main__':
    unittest.main()
