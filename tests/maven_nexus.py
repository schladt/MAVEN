"""Exercise Nexus MCP and consumers against a disposable, paired local profile."""
from contextlib import closing
from tempfile import TemporaryDirectory
from pathlib import Path
from uuid import uuid4

from tests.maven_keys import MemoryKeys
from tests.test_maven_activation import advance, call, candidate, exchange
from tests.test_maven_nexus_scope import seed_nexus
from tests.test_maven_peer_transport import _pair
from tools.maven.store import Store


def activate_nexus(root, workspace):
    project = str(uuid4())
    workspace.mkdir()
    with TemporaryDirectory() as tmp, closing(Store(root, key_store=MemoryKeys())) as primary, \
            closing(Store(Path(tmp).resolve() / 'peer', key_store=MemoryKeys())) as replica:
        candidate(primary, replica, 'primary')
        candidate(replica, primary, 'replica')
        binding = seed_nexus(primary, project, workspace)
        advance(primary, 'local')
        advance(replica, 'pairing')
        _pair(primary, replica)
        for node in (primary, replica):
            advance(node, 'network')
        exchange(primary, replica)
        review = call(primary, 'activation.preview', stage='active')
        call(primary, 'activation.advance', stage='active', preview=review['preview'], owner_confirmed=True)
    return project, binding
