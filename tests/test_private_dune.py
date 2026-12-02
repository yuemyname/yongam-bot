import dataclasses
import datetime as dt
import logging
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from test_movies import row
from test_watcher import _kst, make_config
from watcher import (ALERT_PRIVATE_DUNE, ALERT_SEATS_SWEET, CgvClient, Config, ConfigurationError,
                     FetchError, Watcher, _CycleTally, extract_sessions)


class PrivateDuneTests(unittest.TestCase):
    day = dt.date(2026, 12, 16)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cfg = dataclasses.replace(make_config(Path(tmp.name)), private_dune_sweet=True,
                                       open_only_mode=True, opening_channel_id="-100456", site_no="0013")
        self.restart()

    def restart(self):
        self.w = Watcher(self.cfg, logger=logging.getLogger("private-dune"))
        self.w.cgv = Mock()
        self.w.telegram = Mock()

    def show(self, time="1920", **fields):
        return row("30001790", "Dune 3", time, **dict({"scnYmd": "20261216", "frSeatCnt": 1}, **fields))

    def observe(self, *rows):
        payload = {"data": list(rows)}
        sessions = extract_sessions(payload, requested_date=self.day, expected_site="0013", require_movie=True)
        self.w._observe_private_dune(payload, sessions)
        self.assertFalse(self.w.cgv.mock_calls)

    def seats(self, *locations):
        return [dict(seatLocNo=f"{r}{n}", seatRowNm=r, seatNo=str(n), seatSaleYn="Y", seatStusCd="00")
                for r, n in locations]

    def test_confirm_only_new_identities_for_operator(self):
        self.w.state.add_subscriber("222")
        self.observe(self.show(seats=self.seats(("L", 11))))
        self.observe(self.show(frSeatCnt=9))  # no map: cannot replace the baseline
        self.observe(self.show(frSeatCnt=3, seats=self.seats(("K", 21))))  # inconsistent totals
        self.assertFalse(self.w.state.pending_deliveries())
        self.restart()
        self.observe(self.show(seats=self.seats(("K", 21))))  # same total, different seat
        self.observe(self.show(seats=self.seats(("K", 21))))
        records = self.w.state.pending_deliveries()
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0][1]["category"], ALERT_PRIVATE_DUNE)
        self.assertIn("K21", records[0][1]["text"])
        self.assertNotIn("L11", records[0][1]["text"])
        self.w._retry_pending_deliveries()
        self.w.telegram.send_message.assert_called_once()
        self.assertEqual(self.w.telegram.send_message.call_args.kwargs["chat_id"], self.cfg.telegram_chat_id)

    def test_time_and_screen_scope_and_zero_and_non_sweet(self):
        for time in ("1859", "1900", "2530"):
            self.observe(self.show(time, frSeatCnt=0))
            self.observe(self.show(time, seats=self.seats(("A", 1))))
            self.observe(self.show(time, seats=self.seats(("F", 16))))
        records = self.w.state.pending_deliveries()
        self.assertEqual({r["show_time"] for _, r in records}, {"19:00", "25:30"})
        for delta in ({"scnsNo":"012"}, {"scnYmd":"20261223"}, {"movNo":"123"}, {"siteNo":"P013"}):
            self.observe(self.show(frSeatCnt=0, **delta))
            self.observe(self.show(seats=self.seats(("J", 20)), **delta))
        self.assertEqual(self.w.state.pending_deliveries(), records)

    def test_persisted_wrong_destinations_and_unscoped_or_expired_records_are_dropped(self):
        for chat,day,time in [("222","2026-12-16","19:00"),("-100456","2026-12-16","19:00"),
                              (self.cfg.telegram_chat_id,"2026-12-23","19:00"),
                              (self.cfg.telegram_chat_id,"2026-12-16","18:59")]:
            self.w.state.queue_pending_delivery(chat,time,ALERT_PRIVATE_DUNE,show_date=day,
                                                show_time=time,movie_no="30001790")
        self.w.state.queue_pending_delivery(self.cfg.telegram_chat_id,"stale",ALERT_PRIVATE_DUNE,
                                           show_date="2026-12-16",show_time="19:00",movie_no="30001790")
        for r in self.w.state.data["pending_deliveries"].values():
            if r["text"] == "stale":
                r["queued_at"] = "2000-01-01T00:00:00+00:00"
        self.w._retry_pending_deliveries()
        self.assertFalse(self.w.state.pending_deliveries())
        self.w.telegram.send_message.assert_not_called()

    def test_both_private_modes_require_a_personal_chat(self):
        path = self.cfg.project_dir / ".env"
        old = path.read_text()
        for mode in ("false", "true"):
            path.write_text(old + f"\nOPERATOR_DUNE_SWEET=true\nOPEN_ONLY_MODE={mode}\n")
            config = Config.from_env_file(path)
            self.assertTrue(config.public_open_only)
            self.assertEqual(config.private_dune_detail, mode == "false")
            with path.open("a") as file:
                file.write("TELEGRAM_CHAT_ID=-100123\n")
            with self.assertRaises(ConfigurationError):
                Config.from_env_file(path)

    def detail_test_setup(self):
        self.cfg = dataclasses.replace(self.cfg, open_only_mode=False, multi_movie_enabled=True,
            scan_mode="full", target_start=self.day, target_end=self.day, seat_poll_interval_seconds=0)
        self.restart()
        self.w.cgv = CgvClient(self.cfg)
        self.w.cgv.fetch_date = Mock(return_value={"statusCode": 0, "data": [
            self.show(), self.show("1850"), self.show("2110", movNo="999"),
        ]})
        self.w.cgv._get_json = Mock()
        self.w.state.add_subscriber("222")
        clock = patch.object(Config, "local_now", return_value=_kst(self.day))
        clock.start()
        self.addCleanup(clock.stop)

    def test_operator_only_detail_from_schedule_to_telegram(self):
        self.detail_test_setup()
        self.w.state.queue_pending_delivery("222", "old seat alert", ALERT_SEATS_SWEET)
        self.w.cgv._get_json.side_effect = [
            {"data": self.seats(("K", 21))}, {"data": []}, {"data": self.seats(("K", 22))},
            {"data": self.seats(("K", 22))},
        ]
        self.w.run_cycle()
        opens = self.w.telegram.send_message.call_args_list
        self.assertIn(self.cfg.opening_channel_id, [call.kwargs["chat_id"] for call in opens])
        self.assertFalse(any("새로 풀린 명당" in call.args[0] or call.args[0] == "old seat alert" for call in opens))
        self.w.telegram.send_message.reset_mock()
        for _ in range(3):
            self.w.run_cycle()
        self.assertEqual(self.w.cgv._get_json.call_count, 4)  # one eligible showing per cycle
        self.w.telegram.send_message.assert_called_once()
        call = self.w.telegram.send_message.call_args
        self.assertEqual(call.kwargs["chat_id"], self.cfg.telegram_chat_id)
        self.assertIn("K22", call.args[0])

    def test_private_detail_backoff_preserves_baseline_and_new_openings(self):
        self.detail_test_setup()
        self.w.cgv._get_json.side_effect = [{"data": self.seats(("K", 21))}, FetchError("HTTP 429")]
        self.w.run_cycle()
        self.w.run_cycle()
        self.assertEqual(self.w.state.seat_api_backoff()["status_code"], 429)
        self.w.cgv.fetch_date.return_value["data"].append(self.show("2320"))
        self.w.run_cycle()
        self.assertEqual(self.w.cgv._get_json.call_count, 2)
        self.assertEqual(list(self.w.state.data["operator_dune_sweet_baselines"].values()), [["K21"]])
        self.assertTrue(any("23:20" in call.args[0] and call.kwargs["chat_id"] == self.cfg.opening_channel_id
                            for call in self.w.telegram.send_message.call_args_list))

    def test_seat_gone_before_delivery_drops_queued_alert(self):
        self.observe(self.show(frSeatCnt=0))
        self.observe(self.show(seats=self.seats(("L", 34))))
        self.assertTrue(self.w.state.pending_deliveries())
        self.observe(self.show(frSeatCnt=0))
        self.w._retry_pending_deliveries()
        self.assertFalse(self.w.state.pending_deliveries())
        self.w.telegram.send_message.assert_not_called()

    def test_normal_poll_with_counts_only_never_calls_seat_api_or_sends_private_alert(self):
        from unittest.mock import patch
        from test_watcher import _kst
        self.cfg = dataclasses.replace(self.cfg, multi_movie_enabled=True)
        self.restart()
        self.w._delivery_worker_running = Mock(return_value=True)
        self.w._wait_for_cgv_request_slot = Mock()
        with patch.object(Config, "local_now", return_value=_kst(self.day)):
            for count in (0, 7):
                self.w.cgv.fetch_date.return_value = {"statusCode":0, "data":[self.show(frSeatCnt=count)]}
                self.w._scan_and_alert((self.day,), {}, _CycleTally())
            self.assertFalse(any(r["category"] == ALERT_PRIVATE_DUNE for _,r in self.w.state.pending_deliveries()))
            self.w.cgv.fetch_date.return_value = {"statusCode":0, "data":[self.show(seats=self.seats(("J", 12)))]}
            self.w._scan_and_alert((self.day,), {}, _CycleTally())
        self.w.cgv.fetch_seat_snapshot.assert_not_called()
        categories = [r["category"] for _,r in self.w.state.pending_deliveries()]
        self.assertIn("channel_open", categories)
        self.assertEqual(categories.count(ALERT_PRIVATE_DUNE), 1)
