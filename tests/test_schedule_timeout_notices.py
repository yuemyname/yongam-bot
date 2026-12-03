import datetime as dt
import logging
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock

from test_watcher import make_config
from watcher import ALERT_SYSTEM, FetchError, ScanPlan, Watcher


class TimeoutNoticeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cfg = make_config(Path(tmp.name))
        self.a = self.cfg.local_today() + dt.timedelta(days=1)
        self.b = self.a + dt.timedelta(days=1)
        self.c = self.b + dt.timedelta(days=1)
        self.boot()

    def boot(self):
        self.w = Watcher(self.cfg, logger=logging.getLogger("timeout-test"))
        self.w.cgv = Mock()
        self.w.telegram = Mock()
        self.w._broadcast_message = Mock(return_value=(1, 0, 1))

    def cycle(self, rows):
        days = tuple(rows)
        self.w._plan_scan = lambda today: ScanPlan(days, full_scan=True)
        def fetch(day):
            value = rows[day]
            if value == "slow":
                raise FetchError("CGV 연결 실패: The read operation timed out") from TimeoutError("timed out")
            if value:
                raise FetchError(value)
            return {"data": []}
        self.w.cgv.fetch_date.side_effect = fetch
        self.w._broadcast_message.reset_mock()
        result = self.w.run_cycle()
        sent = [c for c in self.w._broadcast_message.call_args_list if c.kwargs["category"] == ALERT_SYSTEM]
        for c in sent:
            self.assertEqual(c.kwargs["recipients"], (self.cfg.telegram_chat_id,))
        return result, [c.args[0] for c in sent]

    def test_per_date_attempts_skips_restarts_and_success(self):
        result, notices = self.cycle({self.a:"slow", self.c:None})
        self.assertEqual((result.failed_dates, notices), (1, []))
        self.assertIn(self.a, self.w.state.failed_schedule_dates())
        self.w.state.note_schedule_failure(self.a)  # skipped due to another date's block
        self.w.state.record_failed_schedule_attempt(self.a, self.cfg.local_now())  # retry metadata only
        self.w.state.save()
        self.boot()
        self.assertEqual(self.cycle({self.b:"slow", self.c:None})[1], [])
        self.assertEqual(self.cycle({self.c:None})[1], [])  # A not queried
        _, notices = self.cycle({self.a:"slow", self.c:None})
        self.assertEqual(len(notices), 1)
        self.assertIn(f"{self.a} (2회)", notices[0])
        self.assertNotIn(str(self.b), notices[0])
        self.boot()
        self.assertEqual(self.cycle({self.a:"slow", self.c:None})[1], [])
        self.cycle({self.a:None})
        self.assertNotIn(self.a, self.w.state.failed_schedule_dates())
        self.assertEqual(self.cycle({self.a:"slow", self.c:None})[1], [])
        self.assertIn(f"{self.a} (2회)", self.cycle({self.a:"slow", self.c:None})[1][0])

    def test_all_attempts_fail_without_waiting_for_second_attempt(self):
        _, notices = self.cycle({self.a:"slow", self.b:"slow"})
        self.assertEqual(len(notices), 1)
        self.assertIn("전체", notices[0])
        self.assertIn("2/2", notices[0])
        self.assertEqual(self.cycle({self.a:"slow", self.b:None})[1], [])

    def test_http_and_other_failures_are_not_debounced(self):
        for code in ("HTTP 403", "HTTP 429", "JSON 오류"):
            with self.subTest(code=code):
                self.cycle({self.a:None, self.b:None})
                _, notices = self.cycle({self.c:None, self.a:"slow", self.b:code})
                self.assertEqual(len(notices), 1)
                self.assertIn(code, notices[0])
                self.assertNotIn("timed out", notices[0])

    def test_non_timeout_breaks_streak_and_full_outage_escalates(self):
        self.cycle({self.a:"slow", self.c:None})
        self.assertTrue(self.cycle({self.a:"JSON 오류", self.c:None})[1])
        self.assertFalse(self.cycle({self.a:"slow", self.c:None})[1])
        self.assertIn("(2회)", self.cycle({self.a:"slow", self.c:None})[1][0])
        self.assertIn("전체", self.cycle({self.a:"slow", self.b:"slow"})[1][0])

    def test_a_new_full_outage_is_not_masked_by_partial_recovery(self):
        self.assertEqual(len(self.cycle({self.a:"slow"})[1]), 1)
        self.assertFalse(self.cycle({self.a:"slow", self.b:None})[1])
        self.assertIn("전체", self.cycle({self.a:"slow"})[1][0])

    def test_reminder_cooldown_is_per_date(self):
        from unittest.mock import patch
        with patch("watcher.time.time", return_value=1000):
            self.cycle({self.a:"slow", self.c:None})
            self.assertTrue(self.cycle({self.a:"slow", self.c:None})[1])
        with patch("watcher.time.time", return_value=1000 + self.cfg.error_alert_cooldown_seconds):
            self.assertIn("(3회)", self.cycle({self.a:"slow", self.c:None})[1][0])
