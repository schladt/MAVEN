"""Worker policy decisions do not depend on request-supplied roles or names."""
import os
import unittest
from unittest.mock import patch
from uuid import UUID

from tools.team_policy import WorkerRestricted, enforce_tool, leader_only


class TeamPolicyTests(unittest.TestCase):
    def test_exact_process_delegation_is_not_a_grant_or_a_role_switch(self):
        selected, other = (str(UUID(int=n)) for n in (81, 82))
        def request(key):
            return {'action':'execute', 'parameters':{'invocation':{'invocation_id':key}}}
        with patch.dict(os.environ, MAVEN_ROLE='worker', MAVEN_DELEGATED_INVOCATION=selected):
            enforce_tool('maven_secret_adapter', request(selected))
            for tool, args in [('maven_secret_adapter', request(other)),
                               ('maven_secret_adapter', {**request(selected), 'action':'approve'}),
                               ('maven_local_write', {'role':'leader', 'approved':True}),
                               ('new_future_tool', {})]:
                with self.subTest(tool=tool,args=args), self.assertRaises(WorkerRestricted):
                    enforce_tool(tool,args)
            with self.assertRaises(WorkerRestricted):
                leader_only('domain archive')
        with patch.dict(os.environ, MAVEN_ROLE='typo', MAVEN_DELEGATED_INVOCATION=selected), self.assertRaises(WorkerRestricted):
            enforce_tool('maven_secret_adapter', request(selected))
        with patch.dict(os.environ, MAVEN_ROLE='worker', MAVEN_DELEGATED_INVOCATION='*'), self.assertRaises(WorkerRestricted):
            enforce_tool('maven_secret_adapter', request('*'))

    def test_workspace_preview_is_not_permission_to_publish(self):
        with patch.dict(os.environ, MAVEN_ROLE='worker'):
            for request in ({}, {'output':None}, {'output':'team-status.md','check':True}):
                enforce_tool('maven_workspace', {'action':'status','request':request})
            for request in ({'output':'team-status.md'}, {'output':'team-status.md','check':'yes'}):
                with self.assertRaises(WorkerRestricted):
                    enforce_tool('maven_workspace', {'action':'status','request':request})
