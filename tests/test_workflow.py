import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from service.application import Application
from service.domain import workflow
from service.scenario import load_steps, play


class PersistedWorkflowTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / 'workflow.db'
        self.app = Application(self.path, workflow.configure, workflow.ACTIONS, workflow.REPLAY_ACTIONS)

    def test_fresh_database_executes_full_operator_shift(self):
        steps = load_steps('fixtures/demo.json')
        report = play(self.app, steps)
        self.assertEqual(report['passed'], len(steps))
        self.assertEqual(report['steps'][-1]['result']['epoch'], 3)
        self.assertEqual(len(self.app.recent_actions()), len(steps) - 1)

    def test_new_client_resolves_using_the_persisted_release_and_notice_epoch(self):
        steps = load_steps('fixtures/demo.json')
        play(self.app, steps)
        reopened = Application(self.path, workflow.configure, workflow.ACTIONS, workflow.REPLAY_ACTIONS)
        fetched = reopened.dispatch('check-deposit-barcode', {'barcode': '4006-381333931', 'market': 'west-bay', 'day': '2026-11-18'})[0]
        self.assertEqual((fetched['revision'], fetched['epoch'], fetched['notice_epoch']), ('morning', 3, 2))
        self.assertTrue(reopened.storage.ready())

    def test_importing_identical_source_twice_does_not_change_records_or_pointer(self):
        raw = json.loads(Path('fixtures/packaging-bulletin.json').read_text())
        first = self.app.dispatch('stage-packaging-bulletin', raw)[0]
        before = self.app.dispatch('browse-edition', {'revision': raw['revision']})[0]
        second = self.app.dispatch('stage-packaging-bulletin', raw)[0]
        after = self.app.dispatch('browse-edition', {'revision': raw['revision']})[0]
        self.assertEqual(first, second)
        self.assertEqual(before, after)
        self.assertIsNone(self.app.dispatch('check-deposit-barcode', {'barcode': '4006-381333931', 'market': 'west-bay', 'day': '2026-11-18'})[0]['revision'])
