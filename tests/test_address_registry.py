"""Observer-local addresses require no provider, project replica, or registry service."""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from tests.team_home_fixture import uid
from tools.address_registry import enroll_machine, registry, stored_slug


class RegistryTests(TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(TemporaryDirectory())).resolve()

    def test_machine_and_nickname_are_both_unique(self):
        self.assertTrue(enroll_machine(self.home, 'core-a', 'lab')['changed'])
        self.assertFalse(enroll_machine(self.home, 'core-a', 'lab')['changed'])
        for key in [('core-a', 'box'), ('core-b', 'lab')]:
            with self.assertRaises(ValueError):
                enroll_machine(self.home, *key)
        self.assertEqual(registry(self.home), ({'core-a': {'nickname': 'lab'}}, {}))

    def test_same_label_cannot_redirect_an_enrolled_project(self):
        a, b = uid(), uid()
        first = stored_slug(self.home, a, 'Books')
        second = stored_slug(self.home, b, 'Books')
        self.assertNotEqual(first, second)
        self.assertEqual(stored_slug(self.home, a, 'New title'), first)
        with self.assertRaises(ValueError):
            stored_slug(self.home, b, 'Books', rename=first)
        self.assertEqual(registry(self.home)[1], {a: first, b: second})
        stored_slug(self.home, a, 'New title', rename='demo')
        self.assertEqual(registry(self.home)[1], {a: 'demo', b: second})
