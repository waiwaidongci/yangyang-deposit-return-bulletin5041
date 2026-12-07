import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from service.application import Application
from service.domain import receipts, workflow
from service.errors import ServiceError


class HandoffTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.app = Application(Path(directory.name) / 'handoff.db', workflow.configure, workflow.ACTIONS)
        inputs = json.loads(Path('fixtures/packaging-bulletin.json').read_text())
        self.target = inputs['entries'][0]['id']
        self.app.dispatch('stage-packaging-bulletin', inputs)
        self.query = {'barcode': '4006-381333931', 'market': 'west-bay', 'day': '2026-11-18'}

    def publish(self):
        self.app.dispatch('publish-packaging-bulletin', {'revision': 'morning', 'expected_epoch': 0})

    def issue(self):
        return self.app.dispatch('issue-packaging-return-slip', self.query)[0]['handoff']

    def test_reject_handoff_before_a_source_edition_is_live(self):
        with self.assertRaises(ServiceError) as caught:
            self.issue()
        self.assertEqual(caught.exception.code, 'review_required')

    def test_operand_retry_reuses_the_stable_handoff_key(self):
        self.publish()
        one, two = self.issue(), self.issue()
        self.assertEqual(one, two)
        with self.app.storage.connection() as db:
            rows = receipts.recently_issued(db, {})['handoffs']
            self.assertEqual([(row['token'], row['revision']) for row in rows], [(one, 'morning')])

    def test_recheck_detects_evidence_removed_by_notice(self):
        self.publish()
        handoff = self.issue()
        notice = {'notice': 'review', 'target': self.target, 'from': self.query['day'], 'effect': 'suppress',
                  'reason': 'Source editor requested review', 'expected_notice_epoch': 0}
        self.app.dispatch('post-notice', notice)
        result = self.app.dispatch('recheck-handoff', {'handoff': handoff})[0]
        self.assertEqual(result['status'], 'evidence_changed')
        self.assertEqual(result['match_changes'], {'added': [], 'removed': [self.target], 'updated': []})

    def test_unrelated_notice_epoch_revalidates_instead_of_revoking(self):
        self.publish()
        handoff = self.issue()
        notice = {'notice': 'review', 'target': 'record-not-in-index', 'from': self.query['day'], 'effect': 'warn',
                  'reason': 'Separate source cleanup', 'expected_notice_epoch': 0}
        self.app.dispatch('post-notice', notice)
        self.assertEqual(self.app.dispatch('recheck-handoff', {'handoff': handoff})[0]['status'], 'revalidated')

    def test_paginate_historic_checks_and_keep_issued_evidence(self):
        self.publish()
        handoff = self.issue()
        for _ in range(2):
            self.app.dispatch('recheck-handoff', {'handoff': handoff})
        with self.app.storage.connection() as db:
            first = receipts.details(db, {'handoff': handoff, 'limit': 1})
            second = receipts.details(db, {'handoff': handoff, 'before': first['next_before']})
            self.assertEqual([item['sequence'] for item in first['checks'] + second['checks']], [2, 1])
            self.assertEqual(second['issued']['match_ids'], [self.target])
