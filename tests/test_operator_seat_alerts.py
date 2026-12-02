import dataclasses
import datetime as dt
import json
import logging
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from test_movies import row
from test_watcher import _kst, make_config
from watcher import ALERT_OPEN, ALERT_SEATS_SWEET, Config, ConfigurationError, Watcher


class OperatorSeatAlertsTests(unittest.TestCase):
    day = dt.date(2027, 1, 4)
    movie = "30009978"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cfg = dataclasses.replace(make_config(Path(tmp.name)), operator_seat_alerts=True,
            multi_movie_enabled=True, seat_alert_sweet_only=True, opening_channel_id="-100456",
            scan_mode="full", target_start=self.day, target_end=self.day)
        clock = patch.object(Config, "local_now", return_value=_kst(self.day))
        clock.start()
        self.addCleanup(clock.stop)
        self.make_watcher()
        self.operator = self.cfg.telegram_chat_id
        self.w.state.add_subscriber("222")
        self.w.state.set_alert_mode(self.operator, "open")
        self.w.state.save()

    def make_watcher(self):
        self.w = Watcher(self.cfg, logger=logging.getLogger("operator-seat-test"))
        self.w.telegram = Mock()
        self.w.cgv.fetch_date = Mock(return_value={"statusCode": 0, "data": [
            row(self.movie, "테스트 영화", "1430", scnYmd="20270104", frSeatCnt=0)]})

    def test_open_then_real_seat_pipeline_targets_only_the_operator(self):
        self.w.run_cycle()
        self.assertEqual({call.kwargs["chat_id"] for call in self.w.telegram.send_message.call_args_list},
                         {"222", self.operator, self.cfg.opening_channel_id})
        self.w.run_cycle()  # establish a sold-out baseline
        self.w.telegram.send_message.reset_mock()
        self.w.cgv.fetch_date.return_value["data"][0]["frSeatCnt"] = 1
        seat_map = [{"seatStusCd": "00", "seatLocNo": "F17", "seatNo": "17", "seatRowNm": "F", "seatSaleYn": "Y"}]
        self.w.cgv._request = Mock(return_value=(200, json.dumps(seat_map).encode(), "application/json", "", {}))
        self.w.run_cycle()
        self.w.run_cycle()
        self.w.telegram.send_message.assert_called_once()
        sent = self.w.telegram.send_message.call_args
        self.assertEqual(sent.kwargs["chat_id"], self.operator)
        self.assertIn("F17", sent.args[0])
        request = self.w.cgv._request.call_args
        self.assertIn("searchIfSeatData", request.args[0])
        self.assertEqual(request.kwargs["attempts"], 1)
        self.assertEqual(request.kwargs["headers"]["User-Agent"], "YongamBot/1.0")
        self.assertNotIn("Referer", request.kwargs["headers"])
        self.assertEqual(self.w.state.data["subscribers"][self.operator]["alert_mode"], "open")

    def test_worker_and_restored_retries_exclude_other_destinations(self):
        self.w._delivery_worker_running = Mock(return_value=True)
        for target in ("222", self.cfg.opening_channel_id):
            self.w.state.queue_pending_delivery(target, "old seat", ALERT_SEATS_SWEET,
                movie_no=self.movie, show_date=self.day.isoformat(), show_time="14:30")
        self.w._broadcast_message("new seat", category=ALERT_SEATS_SWEET, movie_no=self.movie,
                                  show_date=self.day.isoformat(), show_time="14:30")
        self.w._broadcast_message("normal opening", category=ALERT_OPEN, movie_no=self.movie,
                                  show_date=self.day.isoformat())
        self.w.state.save()
        self.make_watcher()
        self.w._retry_pending_deliveries()
        actual = [(call.args[0], call.kwargs["chat_id"]) for call in self.w.telegram.send_message.call_args_list]
        self.assertCountEqual(actual, [("new seat", self.operator), ("normal opening", "222"),
                                       ("normal opening", self.operator)])

    def test_other_subscribers_cannot_trigger_lookups_after_operator_unsubscribes(self):
        self.w.state.remove_subscriber(self.operator)
        self.assertFalse(self.w.state.has_seat_audience(self.movie, self.day.isoformat(), "14:30"))
        self.assertEqual(self.w.state.subscriber_ids_for(ALERT_SEATS_SWEET, movie_no=self.movie), ())
        self.assertEqual(self.w.state.subscriber_ids_for(ALERT_OPEN, movie_no=self.movie), ("222",))

    def test_group_and_global_shutdown_configs_are_rejected(self):
        path = self.cfg.project_dir / ".env"
        original = path.read_text() + "\nOPERATOR_SEAT_ALERTS=true\n"
        for override in ("TELEGRAM_CHAT_ID=-100123", "OPEN_ONLY_MODE=true"):
            path.write_text(original + override + "\n")
            with self.assertRaises(ConfigurationError):
                Config.from_env_file(path)
        path.write_text(original)
        self.assertTrue(Config.from_env_file(path).operator_seat_alerts)
