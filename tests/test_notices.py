import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from service.application import Application
from service.domain import notices, workflow
from service.errors import ServiceError


class NoticeTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.app = Application(Path(directory.name) / 'notices.db', workflow.configure, workflow.ACTIONS)
        self.target = json.loads(Path('fixtures/packaging-bulletin.json').read_text())['entries'][0]['id']
        self.notice = {'notice': 'hold-source', 'target': self.target, 'from': '2026-11-18', 'until': '2026-11-21',
                       'effect': 'suppress', 'reason': 'Upstream record is being verified', 'expected_notice_epoch': 0}

    def post(self, data):
        return self.app.dispatch('post-notice', data)[0]

    def test_invalid_calendar_dates_are_rejected(self):
        with self.assertRaises(ValueError):
            notices.day('2026-02-29')

    def test_notice_start_is_inclusive_and_end_is_exclusive(self):
        self.post(self.notice)
        with self.app.storage.connection() as db:
            self.assertNotIn(self.target, notices.for_day(db, '2026-11-17', 1))
            self.assertIn(self.target, notices.for_day(db, '2026-11-18', 1))
            self.assertNotIn(self.target, notices.for_day(db, '2026-11-21', 1))

    def test_retry_reuses_original_notice_epoch_and_immutable_reason(self):
        posted = self.post(self.notice)
        self.assertEqual(self.post(self.notice), posted)
        with self.assertRaises(ServiceError) as caught:
            self.post(dict(self.notice, reason='A different reason'))
        self.assertEqual(caught.exception.code, 'notice_reused')

    def test_close_is_visible_only_at_the_new_notice_epoch(self):
        self.post(self.notice)
        self.app.dispatch('close-notice', {'notice': 'hold-source', 'reason': 'Reviewed', 'expected_notice_epoch': 1})
        with self.app.storage.connection() as db:
            self.assertIn(self.target, notices.for_day(db, '2026-11-19', 1))
            self.assertNotIn(self.target, notices.for_day(db, '2026-11-19', 2))
            self.assertEqual(notices.current(db), 2)

    def test_hard_hold_precedes_warning_for_same_record(self):
        self.post(dict(self.notice, effect='warn'))
        self.post(dict(self.notice, notice='hard-hold', expected_notice_epoch=1))
        with self.app.storage.connection() as db:
            restrictions = notices.for_day(db, '2026-11-19', 2)
            kept, held = notices.apply([{'id': self.target}, {'id': 'unaffected'}], restrictions)
        self.assertEqual(kept, [{'id': 'unaffected', 'notices': []}])
        self.assertEqual([item['effect'] for item in held[0]['notices']], ['suppress', 'warn'])

    def test_stale_editor_cannot_apply_another_notice(self):
        self.post(self.notice)
        with self.assertRaises(ServiceError) as caught:
            self.post(dict(self.notice, notice='late-editor'))
        self.assertEqual(caught.exception.code, 'notice_epoch_changed')
