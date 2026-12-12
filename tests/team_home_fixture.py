"""A real, disposable Home for worker address allocation, separate from the test project."""
from uuid import uuid4

from tools.home import save_home
from tools.memory.boundary import save_private
from tools.project import load_project, save_project_name


def configure_addresses(installation, project, label):
    origin = load_project(project)
    save_project_name(project, origin, label)
    root = installation.parent / 'team-fixture-nexus'
    if (installation / 'home.json').exists():
        return
    root.mkdir(mode=0o700)
    binding = dict(schema=2, root=str(root), project_id=str(uuid4()), instance_id=origin['instance_id'],
                   recovery_epoch=origin['recovery_epoch'])
    save_private(root, '.maven/project.json', binding)
    save_home(installation, root=root, project_id=binding['project_id'], instance_id=binding['instance_id'],
              label='Fixture Nexus', consent={'origin': 'fixture', 'excerpt': 'Disposable address directory.'})
