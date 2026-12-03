import dataclasses
import datetime as dt
import logging
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from movie_features import DOOMSDAY_MOVIE_NO
from test_movies import row
from test_watcher import make_config, _kst
from watcher import Config, FetchError, Watcher, _CycleTally


class OpeningGapTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.a = dt.date(2026, 12, 16)
        self.b = self.a + dt.timedelta(days=1)
        self.cfg = dataclasses.replace(make_config(Path(temp.name)), target_start=self.a, target_end=self.b,
            multi_movie_enabled=True, open_only_mode=True, poll_interval_seconds=60, movie_selection_required=False,
            movie_selection_optional=True, opening_channel_id="-10011")
        self.now = _kst(self.a)
        clock = patch.object(Config, "local_now", side_effect=lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)
        self.boot()

    def boot(self):
        self.w = Watcher(self.cfg, logger=logging.getLogger("opening-gap-test"))
        self.w.cgv = Mock()
        self.w.telegram = Mock()
        self.w._format_worker = Mock()
        self.w._delivery_worker_running = Mock(return_value=True)

    def scan(self, day, *times, film="30001877", error=None):
        rows = [row(film, "테스트", t, scnYmd=day.strftime("%Y%m%d")) for t in times]
        self.w.cgv.fetch_date.side_effect = error
        self.w.cgv.fetch_date.return_value = {"statusCode": 0, "data": rows}
        tally = _CycleTally()
        self.w._scan_and_alert((day,), {}, tally)
        return tally.new_sessions

    def test_each_date_resumes_independently_and_failed_dates_remain_pending(self):
        self.scan(self.a, error=FetchError("HTTP 429"))
        self.assertEqual(self.scan(self.a, "1500"), 0)
        self.assertTrue(self.w._format_worker.submit.call_args.kwargs["quiet"])
        self.assertFalse(self.w.state.pending_deliveries())
        self.scan(self.b, error=FetchError("timeout"))
        self.boot()  # pending progress is durable independently of process memory
        self.assertEqual(self.scan(self.a, "1500", "1730"), 1)
        copies = [r for _, r in self.w.state.pending_deliveries()]
        self.assertCountEqual([r["category"] for r in copies], ["open", "channel_open"])
        self.assertTrue(all("17:30" in r["text"] and "15:00" not in r["text"] for r in copies))
        self.assertEqual(self.scan(self.b, "2000"), 0)
        self.assertEqual(self.scan(self.b, "2000", "2200"), 1)
        self.assertFalse(self.w.state.data["opening_gap_pending"])
        self.assertEqual(self.scan(self.b, "2000", "2200"), 0)

    def test_empty_day_is_a_baseline_and_new_opening_after_it_is_delivered(self):
        self.w._arm_opening_baseline("restart")
        self.assertEqual(self.scan(self.a), 0)
        self.assertEqual(self.scan(self.a, "1430"), 1)
        self.assertEqual(self.scan(self.b, "1800", film=DOOMSDAY_MOVIE_NO), 0)
        self.assertTrue(any(f":{DOOMSDAY_MOVIE_NO}:" in k for k in self.w.state.data["notified"]))
        self.assertTrue(all(r.get("movie_no") != DOOMSDAY_MOVIE_NO for _, r in self.w.state.pending_deliveries()))

    def test_sleep_gap_not_normal_rotation_and_no_late_discovery_notice(self):
        self.cfg = dataclasses.replace(self.cfg, movie_selection_required=True)
        self.boot()
        self.w.state.finish_movie_baseline()
        self.scan(self.a)
        self.now += dt.timedelta(minutes=6)
        self.assertEqual(self.scan(self.b, "1500"), 0)
        self.assertIn("30001877", self.w.state.movie_catalog())
        self.assertFalse(self.w.state.pending_deliveries())
        self.assertEqual(self.scan(self.a), 0)
        self.scan(self.b, "1600", film="30008888")
        self.assertIn("movie", [r["category"] for _, r in self.w.state.pending_deliveries()])
