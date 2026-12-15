"""A temporary wheel entry point with its installer metadata; never executed."""
import base64
import hashlib


def install_fleet_launcher(home):
    dist = home / 'venv/lib/python3.14/site-packages/maven_cloud_memory-0.1.0.dist-info'
    dist.mkdir(parents=True, exist_ok=True)
    launcher = home / 'venv/bin/maven-fleet'
    launcher.parent.mkdir(parents=True, exist_ok=True)
    launcher.write_text('#!/test-only/python\nfrom tools.team_cli import main\nmain()\n')
    launcher.chmod(0o755)
    digest = base64.urlsafe_b64encode(hashlib.sha256(launcher.read_bytes()).digest()).rstrip(b'=').decode()
    (dist / 'RECORD').write_text(f'../../../bin/maven-fleet,sha256={digest},{launcher.stat().st_size}\n')
    (dist / 'entry_points.txt').write_text('[console_scripts]\nmaven-fleet = tools.team_cli:main\n')
    (dist / 'METADATA').write_text('Name: maven-cloud-memory\nVersion: 0.1.0\n')
    return launcher
