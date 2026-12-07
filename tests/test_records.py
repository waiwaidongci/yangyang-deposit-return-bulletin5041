import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from service.application import Application
from service.domain import records, workflow
from service.errors import ServiceError


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.app = Application(Path(directory.name) / 'records.db', workflow.configure, workflow.ACTIONS)
        self.sample = json.loads(Path('fixtures/packaging-bulletin.json').read_text())
        self.focus = self.sample['entries'][0]['id']
        self.app.dispatch('stage-packaging-bulletin', self.sample)

    def stage(self, rows):
        return self.app.dispatch('stage-packaging-bulletin', {'revision': 'later', 'parent': 'morning',
                                               'source': 'upstream correction', 'entries': rows})[0]

    def test_browse_pages_records_without_dropping_the_last_key(self):
        with self.app.storage.connection() as db:
            first = records.browse(db, {'revision': 'morning', 'limit': 1})
            second = records.browse(db, {'revision': 'morning', 'after': first['next_after']})
        self.assertEqual(len(first['records'] + second['records']), 2)
        self.assertIsNone(second['next_after'])

    def test_dirty_source_entry_does_not_poison_good_siblings(self):
        with self.app.storage.connection() as db:
            bad = records.quarantine(db, {'revision': 'morning'})['quarantined']
            accepted = records.load(db, 'morning')
        self.assertEqual([(item['ordinal'], item['identifier']) for item in bad], [(3, self.sample['entries'][2]['id'])])
        self.assertIn(self.focus, {item['id'] for item in accepted})

    def test_delta_withdrawal_leaves_prior_snapshot_intact(self):
        self.assertEqual(self.stage([{'op': 'withdraw', 'id': self.focus}])['accepted'], 1)
        with self.app.storage.connection() as db:
            self.assertIn(self.focus, {item['id'] for item in records.load(db, 'morning')})
            self.assertNotIn(self.focus, {item['id'] for item in records.load(db, 'later')})
            self.assertEqual(records.changes(db, {'revision': 'later'})['changes'],
                             [{'id': self.focus, 'operation': 'withdraw'}])
            self.assertEqual({item['source_revision'] for item in records.load(db, 'later')}, {'morning'})

    def test_duplicate_ids_report_original_positions(self):
        original = self.sample['entries'][0]
        changed = dict(original, id='another-entry')
        self.assertEqual(self.stage([changed, changed])['accepted'], 1)
        with self.app.storage.connection() as db:
            rejected = records.quarantine(db, {'revision': 'later'})['quarantined']
            self.assertEqual(rejected, [{'ordinal': 2, 'identifier': 'another-entry', 'reason': 'duplicate_id'}])

    def test_withdrawing_a_nonsnapshot_member_does_not_publish_null_changes(self):
        self.assertEqual(self.stage([{'op': 'withdraw', 'id': 'unknown-record'}])['rejected'], 1)
        self.app.dispatch('publish-packaging-bulletin', {'revision': 'morning', 'expected_epoch': 0})
        with self.assertRaises(ServiceError) as caught:
            self.app.dispatch('publish-packaging-bulletin', {'revision': 'later', 'expected_epoch': 1})
        self.assertEqual(caught.exception.code, 'no_usable_changes')

    def test_unchanged_row_retains_original_source_provenance(self):
        self.assertEqual(self.stage([self.sample['entries'][0]])['rejected'], 1)
        with self.app.storage.connection() as db:
            rows = records.load(db, 'later')
            self.assertEqual([row['source_revision'] for row in rows if row['id'] == self.focus], ['morning'])
            self.assertEqual(records.quarantine(db, {'revision': 'later'})['quarantined'][0]['reason'], 'unchanged_record')
