"""Compatibility mode with the picker disabled, and bounded month coverage."""
import dataclasses
import datetime as dt
import logging
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from movie_features import public_guide, public_help, public_welcome
from test_movies import row
from test_watcher import make_config, _kst
from watcher import Config, FetchError, SeatSnapshot, Watcher


class AllImaxTests(unittest.TestCase):
    today = dt.date(2026, 11, 30)
    day = dt.date(2026, 12, 2)
    pins = (dt.date(2026, 12, 16), dt.date(2026, 12, 21))
    film = "30001992"

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.cfg = dataclasses.replace(make_config(Path(temp.name)), multi_movie_enabled=True, movie_selection_optional=False,
            subscriptions_enabled=True, dynamic_date_window=True, scan_mode="monthly",
            monthly_priority_date=self.pins[0], monthly_priority_from=self.pins[1],
            seat_alert_sweet_only=True, seat_poll_interval_seconds=120, poll_interval_seconds=60)
        clock = patch.object(Config, "local_now", return_value=_kst(self.today))
        clock.start()
        self.addCleanup(clock.stop)
        self.assertTrue(self.cfg.all_imax_movies)
        self.boot()

    def boot(self):
        self.w = Watcher(self.cfg, logger=logging.getLogger("all-imax-test"))
        self.w.cgv = Mock()
        self.w.cgv.fetch_date.return_value = {"data": []}
        self.w.telegram = Mock()
        self.w._delivery_worker_running = Mock(return_value=True)

    def test_every_sliding_three_cycles_cover_month_even_after_restart(self):
        seen = []
        for _ in range(10):
            self.w.run_cycle()
            dates = [c.args[0] for c in self.w.cgv.fetch_date.call_args_list]
            self.assertEqual(tuple(dates[:2]), self.pins)
            self.assertEqual(len(dates), len(set(dates)))
            self.assertEqual(len(dates), 16)
            seen.append(set(dates))
            if len(seen) >= 3:
                self.assertEqual(set.union(*seen[-3:]), set(self.cfg.target_dates(today=self.today)))
            self.boot()
        self.assertTrue(self.w.state.movie_catalog_ready())

    def test_partial_cycle_does_not_skip_unattempted_page(self):
        page = self.w._plan_scan(self.today).monthly_rotation
        def fetch(d):
            if d == page[2]:
                raise FetchError("HTTP 429")
            return {"data": []}
        self.w.cgv.fetch_date.side_effect = fetch
        self.w.run_cycle()
        self.boot()
        self.assertEqual(self.w._plan_scan(self.today).monthly_rotation[0], page[3])

    def test_pins_leave_window_without_costing_slots(self):
        for today, pins in [(self.pins[0] + dt.timedelta(days=1), self.pins[1:]),
                            (self.pins[1] + dt.timedelta(days=1), ())]:
            plan = self.w._plan_scan(today)
            self.assertEqual(plan.priority_dates, pins)
            self.assertEqual(len(plan.monthly_rotation), 16 - len(pins))
            self.assertTrue(all(d >= today for d in plan.dates))

    def test_openings_ignore_empty_or_old_film_selection_and_deliver_once(self):
        state = self.w.state
        for cid, movies, mode in [("21", [], "open"), ("22", ["84945"], "all"),
                                  ("23", [], "seats"), ("24", [], "open")]:
            state.add_subscriber(cid, initial_movies=movies, initial_alert_mode=mode)
        state.set_show_day_selection("24", "weekend")  # Dec 2 is Wednesday.
        state.set_seat_date_range("21", ("2026-12-25", None))
        state.save()
        self.w.cgv.fetch_date.side_effect = lambda d: {"data": [
            row(self.film, "듄-파트 2 특별판", t, scnYmd="20261202", frSeatCnt=0)
            for t in ("1400", "1750")] if d == self.day else []}
        self.w.run_cycle()
        rows = [r for _,r in state.pending_deliveries() if r.get("movie_no") == self.film]
        self.assertEqual({r["category"] for r in rows}, {"open"})
        self.assertEqual({r["chat_id"] for r in rows} & {"21","22","23","24"}, {"21","22"})
        self.assertTrue(all("14:00" in r["text"] and "17:50" in r["text"] for r in rows))
        self.w.cgv.fetch_seat_snapshot.assert_not_called()
        state.save()
        self.boot()
        self.w._retry_pending_deliveries()
        self.assertIn("21", {c.kwargs.get("chat_id") for c in self.w.telegram.send_message.call_args_list})
        self.assertNotIn("open", [r["category"] for _,r in self.w.state.pending_deliveries()])
        self.assertTrue(any(k.startswith("0013:30001992:2026-12-02:") for k in self.w.state.data["notified"]))

    def test_cancellation_from_unselected_film_obeys_existing_filters(self):
        s = self.w.state
        s.add_subscriber("41", initial_movies=[], initial_alert_mode="seats")
        s.set_seat_selection("41", "sweet")
        s.set_min_seats("41", 2)
        s.set_seat_time_range("41", ("13:00", "15:00"))
        s.set_seat_date_range("41", ("2026-12-02", "2026-12-03"))
        base = dict(movie_no=self.film, show_date="2026-12-02", show_time="14:00", seats_available=2)
        self.assertIn("41", s.subscriber_ids_for("seats_sweet", **base))
        for field, value in [("show_time","17:50"), ("show_date","2026-12-04"), ("seats_available",1)]:
            self.assertNotIn("41", s.subscriber_ids_for("seats_sweet", **(base | {field:value})))
        self.assertTrue(s.has_seat_audience(self.film, "2026-12-02", "14:00"))

    def test_guides_and_stale_buttons_do_not_restore_film_selection(self):
        s = self.w.state
        chat = self.cfg.telegram_chat_id
        for lang in ("ko","en"):
            s.set_language(chat, lang)
            for body in (public_help(lang,self.cfg), public_welcome(lang,self.cfg),
                         public_guide(lang,self.cfg), self.w._public_reply("/status",chat,"")):
                self.assertNotIn("/movies", body)
                self.assertIn("/language", body)
            before = s.selected_movies(chat)
            self.w._handle_movie_callback({"id":"c","data":"mv:30001992:1",
                "from":{"id":chat,"is_bot":False},"message":{"chat":{"id":chat,"type":"private"}}})
            self.assertEqual(s.selected_movies(chat), before)
            self.assertFalse(any(r["category"] == "movie_summary" for _,r in s.pending_deliveries()))

    def test_new_subscription_and_language_without_picker(self):
        chat = "51"
        self.w._delivery_worker_running = Mock(return_value=False)
        def command(text):
            self.w.telegram.send_message.reset_mock()
            self.w.telegram.get_updates.return_value = [{
                "update_id": self.w.state.telegram_update_offset,
                "message": {"text": text, "from":{"id":chat,"is_bot":False},
                            "chat":{"id":chat,"type":"private"}}}]
            self.w.sync_subscribers()
            return self.w.telegram.send_message.call_args
        command("/language en")
        first = command("/start")
        self.assertIn("All Yongsan IMAX films",first.args[0])
        self.assertNotIn("/movies",first.args[0])
        self.assertNotIn("inline_keyboard", str(first.kwargs))
        self.assertEqual(self.w.state.alert_mode(chat),"open")
        self.assertIn(chat,self.w.state.subscriber_ids_for("open", movie_no=self.film))
        self.assertIn("All Yongsan IMAX films",command("/start").args[0])
        self.assertEqual(self.w.state.language(chat),"en")
        command("/stop")
        self.assertNotIn(chat,self.w.state.subscriber_ids_for("open", movie_no=self.film))

    def test_known_sold_out_show_then_new_sweet_seat_on_unselected_film(self):
        self.cfg = dataclasses.replace(self.cfg, dynamic_date_window=False,
                                       target_start=self.day, target_end=self.day)
        self.boot()
        chat = self.cfg.telegram_chat_id
        self.w.state.set_alert_mode(chat,"seats")
        remaining = 0
        self.w.cgv.fetch_date.side_effect = lambda d: {"data": [row(self.film,"듄 2","1400",
            scnYmd="20261202", frSeatCnt=remaining)] if d == self.day else []}
        now = 1000
        with patch("watcher.time.monotonic",side_effect=lambda: now):
            self.w.run_cycle()
            self.assertFalse(self.w.cgv.fetch_seat_snapshot.called)
            now += 121
            remaining = 1
            self.w.cgv.fetch_seat_snapshot.return_value = SeatSnapshot(total=1,usable=1,mapped_total=1,
                available_rows=("J",),available_seats=(("J","20"),))
            self.w.run_cycle()
        alerts = [r for _,r in self.w.state.pending_deliveries() if r["category"] == "seats_sweet"]
        self.assertTrue(any(r["chat_id"] == chat and "J20" in r["text"] for r in alerts))
