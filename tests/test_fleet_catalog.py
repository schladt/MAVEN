"""No user CLI, account, or provider participates in model discovery tests."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from tools import fleet_catalog as catalog


class NativeCatalogTests(TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.seat = {'profile': 'example'}
        self.enterContext(patch.object(catalog, '_cli', side_effect=lambda harness: {'executable': '/bin/' + harness}))
        self.enterContext(patch.object(catalog, 'worker_path', return_value='/bin'))
        self.enterContext(patch('tools.fleet_agy.native_home', return_value=self.home))
        self.run_cli = self.enterContext(patch.object(catalog.subprocess, 'run'))

    def test_omp_missing_or_duplicate_model_is_not_an_implicit_fallback(self):
        row = dict(provider='fixture', id='worker', thinking=['high', 'low'])
        other = dict(provider='fixture', id='second', thinking=None)
        self.run_cli.return_value.stdout = json.dumps({'models': [row, other]}).encode()
        options = catalog.plain_choices(self.home, self.seat, 'omp')['options']
        self.assertEqual([option['effort'] for option in options], ['high', 'low', None])
        selected = options[0]['route']
        for current in ([other], [row, row], [row | dict(thinking=['low'])]):
            self.run_cli.return_value.stdout = json.dumps({'models': current}).encode()
            with self.assertRaises(catalog.TeamInputError):
                catalog.validate_plain(self.home, self.seat, selected, discover=True)

    def test_agy_variant_requires_matching_native_thinking_label(self):
        self.run_cli.return_value.stdout = (b'ID  Name\nvariant-high  Example (high)\nvariant-low  Example (medium)\n'
                                            b'duplicate  First\nduplicate  Second\n')
        options = catalog.plain_choices(self.home, self.seat, 'agy')['options']
        self.assertEqual([(o['model'], o['effort']) for o in options if o['eligible']], [('variant-high', 'high')])
        with self.assertRaises(catalog.TeamInputError):
            catalog.validate_plain(self.home, {'profile': 'other'}, options[0]['route'])
