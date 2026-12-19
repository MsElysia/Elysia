"""Run with python -B tools/test_development_map.py. Only synthetic files are used."""
import copy
import json
from pathlib import Path
import tempfile
import unittest

from development_map import ROOT, lookup


class MapTests(unittest.TestCase):
    def setUp(self):
        self.data = json.loads((ROOT / 'docs/development_map.json').read_text(encoding='utf-8'))

    def test_lanes_and_roles(self):
        for lane, relay, branch in [('manual', 212, 'integration/windows-canonical'),
                                    ('auto', 233, 'auto/staging')]:
            for number, role in enumerate(['FIX', 'TEST', 'INTEGRATE', 'VERIFY', 'ORCHESTRATOR'], 1):
                answer = lookup(self.data, lane, str(number))
                self.assertEqual((answer['relay'], answer['branch'], answer['role']), (relay, branch, role))
                self.assertEqual(len(answer['matches']), 7)
                self.assertFalse({'assignment', 'next', 'status', 'token'} & answer.keys())

    def test_search_overlap_and_coverage(self):
        def find(lane, q):
            return lookup(self.data, lane, '2', q)['matches']
        self.assertEqual(find('manual', '#260'), find('manual', 'resume'))
        self.assertEqual(len(find('auto', '234')), 3)
        self.assertIn('chat', find('manual', 'resume')[0]['shared_files'])
        self.assertIn('gap', find('auto', '248')[0])
        self.assertNotIn('gap', find('manual', '248')[0])
        self.assertIn('tests/test_document_save_queue.js', find('auto', '235')[0]['tests'])
        self.assertNotIn('tests/test_document_save_queue.js', find('manual', '235')[0]['tests'])
        with self.assertRaises(ValueError):
            find('manual', 'unknown')

    def test_reject_invalid(self):
        for key, value in [('requires', ['chat']), ('requires', ['missing']),
                           ('source', ['tests/../outside']), ('lane_tests', {'x': []})]:
            data = copy.deepcopy(self.data)
            data['capabilities']['resume'][key] = value
            with self.assertRaises(ValueError):
                lookup(data, 'manual', '1')
        self.data['lanes']['auto']['branch'] = 'main'
        with self.assertRaises(ValueError):
            lookup(self.data, 'auto', '3')

    def test_missing_paths(self):
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaisesRegex(ValueError, 'missing on'):
                lookup(self.data, 'manual', '5', root=Path(d))


if __name__ == '__main__':
    unittest.main()
