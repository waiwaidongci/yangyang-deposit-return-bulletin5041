import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from service.application import Application
from service.domain import revisions, workflow
from service.errors import ServiceError


class EditionTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.app = Application(Path(directory.name) / 'editions.db', workflow.configure, workflow.ACTIONS)
        self.sample = json.loads(Path('fixtures/packaging-bulletin.json').read_text())

    def stage(self, data):
        return self.app.dispatch('stage-packaging-bulletin', data)[0]

    def activate(self, name, epoch):
        return self.app.dispatch('publish-packaging-bulletin', {'revision': name, 'expected_epoch': epoch})[0]

    def test_live_pointer_starts_unset_and_stage_does_not_publish(self):
        self.stage(self.sample)
        with self.app.storage.connection() as db:
            self.assertEqual(revisions.current(db), {'revision': None, 'epoch': 0})

    def test_identical_source_replay_reuses_immutable_edition(self):
        self.assertEqual(self.stage(self.sample), self.stage(self.sample))
        with self.app.storage.connection() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM index_revision').fetchone()[0], 1)

    def test_existing_edition_refuses_mutated_source(self):
        self.stage(self.sample)
        with self.assertRaises(ServiceError) as caught:
            self.stage(dict(self.sample, source='changed edition content'))
        self.assertEqual(caught.exception.code, 'edition_changed')

    def test_stale_control_plane_epoch_cannot_move_pointer(self):
        self.stage(self.sample)
        self.activate('morning', 0)
        with self.assertRaises(ServiceError) as caught:
            self.activate('morning', 0)
        self.assertEqual(caught.exception.code, 'epoch_changed')
        with self.app.storage.connection() as db:
            self.assertEqual(revisions.current(db), {'revision': 'morning', 'epoch': 1})

    def test_branch_must_be_based_on_live_parent(self):
        self.stage(self.sample)
        self.stage(dict(self.sample, revision='fork'))
        self.activate('morning', 0)
        with self.assertRaises(ServiceError) as caught:
            self.activate('fork', 1)
        self.assertEqual(caught.exception.code, 'edition_fork')

    def test_restore_demands_a_prior_live_version(self):
        self.stage(self.sample)
        with self.app.storage.connection() as db, self.assertRaises(ServiceError) as caught:
            revisions.set_live(db, {'revision': 'morning', 'expected_epoch': 0, 'reason': 'review'}, restore=True)
        self.assertEqual(caught.exception.code, 'not_previously_live')

    def test_switch_feed_orders_rollback_after_incremental_publication(self):
        self.stage(self.sample)
        self.activate('morning', 0)
        record = self.sample['entries'][0]
        self.stage({'revision': 'removed', 'parent': 'morning', 'source': 'source correction',
                    'entries': [{'op': 'withdraw', 'id': record['id']}]})
        self.activate('removed', 1)
        self.app.dispatch('rollback-packaging-bulletin', {'revision': 'morning', 'expected_epoch': 2, 'reason': 'review complete'})
        with self.app.storage.connection() as db:
            first = revisions.history(db, {'limit': 1})
            self.assertEqual(first['switches'][0]['previous'], 'removed')
            second = revisions.history(db, {'before_epoch': first['next_before_epoch']})
            self.assertEqual([item['current'] for item in second['switches']], ['removed', 'morning'])
