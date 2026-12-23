from unittest import TestCase
from uuid import UUID
from tools.maven.portfolio_export import compare


class SnapshotComparison(TestCase):
    def setUp(self):
        self.pid = str(UUID(int=1))
        self.row = dict(kind='task', id=str(UUID(int=2)), data=dict(title='Old', state='open'),
                        written_at='2026-01-01T00:00:00Z')
        self.tip = dict(self.row, written_at='2026-01-02T00:00:00Z', data=dict(title='New', state='completed'))

    def entry(self, origin, record, *past):
        return dict(origin=origin, project_id=self.pid, record=record,
                    history=[dict(record=item, reason='update') for item in past])

    def test_newer_date_is_not_proof_of_successorship(self):
        cloud = self.entry('cloud', self.row)
        self.assertEqual(compare([cloud, self.entry('other', self.tip)])['divergent'], 1)
        self.assertEqual(compare([self.entry('other', self.tip, self.row), cloud])['descendant'], 1)
        lost = self.entry('mac', self.tip, self.row)
        self.assertEqual(compare([lost, self.entry('cloud', self.tip)])['descendant'], 1)

    def test_local_copies_count_once_per_project_and_repeated_origin_fails(self):
        a = self.entry('mac', self.row)
        b = self.entry('gen', self.row)
        counts = compare([a, b, dict(b, project_id=str(UUID(int=3)))])
        self.assertEqual((counts['local_only'], counts['distinct'], counts['deduplicated']), (2, 2, 1))
        with self.assertRaisesRegex(ValueError, 'Repeated'):
            compare([a, a])

    def test_tombstone_outranks_newer_local_edits(self):
        tomb = dict(id=self.row['id'], written_at='1970-01-01T00:00:00Z', erased=True)
        counts = compare([self.entry('cloud', tomb), self.entry('mac', self.tip)])
        self.assertEqual(counts['erased'], 1)
        self.assertNotIn('divergent', counts)
