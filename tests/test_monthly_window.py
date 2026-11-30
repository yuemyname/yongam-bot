"""Coverage and alert delivery without CGV or Telegram network access."""
import dataclasses
import datetime as dt
import logging
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from test_movies import row
from test_watcher import make_config, _kst
from watcher import BookingSession, Config, FetchError, SeatSnapshot, Watcher, _CycleTally


class MonthlyWindowTests(unittest.TestCase):
    today = dt.date(2026, 11, 24)

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.cfg = dataclasses.replace(make_config(Path(temp.name)), dynamic_date_window=True,
                                       scan_mode="monthly", multi_movie_enabled=True, movie_selection_required=True,
                                       subscriptions_enabled=True, open_only_mode=True)
        clock = patch.object(Config, "local_now", return_value=_kst(self.today))
        clock.start()
        self.addCleanup(clock.stop)
        self.restart()
        self.w.state.finish_movie_baseline()

    def restart(self):
        self.w = Watcher(self.cfg, logger=logging.getLogger("monthly-test"))
        self.w.cgv = Mock()
        self.w.telegram = Mock()
        self.w._delivery_worker_running = Mock(return_value=True)
        self.w.cgv.fetch_date.return_value = {"data": []}

    def test_calendar_month_inclusive(self):
        for start, end in [("2026-11-24", "2026-12-24"), ("2026-12-31", "2027-01-31"),
                           ("2027-01-31", "2027-02-28"), ("2028-01-31", "2028-02-29")]:
            start = dt.date.fromisoformat(start)
            self.assertEqual(self.cfg.target_range(today=start, frontier=dt.date(2030, 1, 1)),
                             (start, dt.date.fromisoformat(end)))
        fixed = dataclasses.replace(self.cfg, dynamic_date_window=False)
        self.assertEqual(fixed.target_range(), (fixed.target_start, fixed.target_end))

    def test_near_every_cycle_far_all_within_three_even_after_restart(self):
        seen = set()
        self.w.state.advance_frontier(self.today + dt.timedelta(days=5))
        near = [self.today + dt.timedelta(days=i) for i in range(7)]
        for _ in range(3):
            self.w.run_cycle()
            dates = [c.args[0] for c in self.w.cgv.fetch_date.call_args_list]
            self.assertEqual(dates[:7], near)
            self.assertEqual(len(dates), len(set(dates)))
            self.assertLessEqual(len(dates), 16)
            seen.update(dates)
            self.restart()
        self.assertEqual(seen, set(self.cfg.target_dates(today=self.today)))

    def test_dune_discovered_once_across_empty_gap_and_not_auto_selected(self):
        def schedules(day):
            rows = ([row("30001790", "듄: 파트 3", scnYmd=day.strftime("%Y%m%d"))]
                    if dt.date(2026, 12, 16) <= day <= dt.date(2026, 12, 20) else [])
            return {"data": rows}
        self.w.cgv.fetch_date.side_effect = schedules
        for _ in range(4):
            self.w.run_cycle()
        found = {day for day, val in self.w.state.data["movie_sessions"].items()
                 if any(s["movie_no"] == "30001790" for s in val["sessions"])}
        self.assertEqual(found, {f"2026-12-{i}" for i in range(16, 21)})
        alerts = [v for _, v in self.w.state.pending_deliveries() if v["category"] == "movie"]
        self.assertEqual([v["movie_no"] for v in alerts], ["30001790"])
        self.assertFalse(self.w.state.wants_movie(self.cfg.telegram_chat_id, "30001790"))
        self.w.cgv.fetch_seat_snapshot.assert_not_called()

    def test_throttle_does_not_advance_past_unattempted_dates(self):
        far = self.w._plan_scan(self.today).monthly_rotation
        def throttled(day):
            if day == far[1]:
                raise FetchError("HTTP 429")
            return {"data": []}
        self.w.cgv.fetch_date.side_effect = throttled
        self.w.run_cycle()
        self.restart()
        self.assertEqual(self.w._plan_scan(self.today).monthly_rotation[0], far[2])

    def test_seat_jobs_on_unvisited_day_kept_but_not_run(self):
        day = dt.date(2026, 12, 16)
        session = BookingSession(date=str(day), start_time="15:00")
        key = session.notification_key(site_no="0013", movie_no="30001790")
        self.w._seat_pending[key] = session
        self.w._seat_next_due[key] = 100
        def run(days):
            self.assertEqual(self.w._run_due_seat_checks(
                days, {}, _CycleTally(), deadline=0, retained_range=self.cfg.target_range()), 0)
        run([self.today])
        self.assertIn(key, self.w._seat_pending)
        self.assertIn(key, self.w._seat_next_due)
        run([day])  # Fresh successful schedule now has no such showing.
        self.assertNotIn(key, self.w._seat_pending)
        self.assertNotIn(key, self.w._seat_next_due)
        self.w.cgv.fetch_seat_snapshot.assert_not_called()

    def enable_priorities(self):
        self.pin = dt.date(2026, 12, 16)
        self.first = dt.date(2026, 12, 21)
        self.cfg = dataclasses.replace(self.cfg, monthly_priority_date=self.pin,
                                       monthly_priority_from=self.first)
        self.restart()
        self.w.state.finish_movie_baseline()

    def test_priority_request_order_every_cycle_and_no_gaps_in_remaining_month(self):
        self.enable_priorities()
        expected = [self.pin] + [self.first + dt.timedelta(days=n) for n in range(4)]
        seen = set()
        for _ in range(5):
            self.w.run_cycle()
            days = [call.args[0] for call in self.w.cgv.fetch_date.call_args_list]
            self.assertEqual(days[:5], expected)
            self.assertEqual(days[5:12], [self.today + dt.timedelta(days=n) for n in range(7)])
            self.assertEqual(len(days), len(set(days)))
            self.assertLessEqual(len(days), 16)
            seen.update(days)
            self.restart()
        self.assertEqual(seen, set(self.cfg.target_dates()))

    def test_all_six_target_dates_requested_in_order_each_cycle_after_restart(self):
        self.enable_priorities()
        day = dt.date(2026, 11, 25)
        # Start from a cursor written by the old release, already past both pins.
        self.w.state.set_monthly_last_date(self.dec(23), priority=True)
        self.w.state.save()
        self.restart()
        ordered = [self.dec(d) for d in (16, 21, 22, 23, 24, 25)]
        with patch.object(Config, "local_now", return_value=_kst(day)):
            for _ in range(3):
                self.w.run_cycle()
                days = [c.args[0] for c in self.w.cgv.fetch_date.call_args_list]
                self.assertEqual(days[:6], ordered)
                self.assertEqual(len(days), 16)
                self.assertEqual(len(set(days)), 16)
                self.restart()

    def test_longer_priority_range_wraps_only_between_cycles(self):
        self.enable_priorities()
        with patch.object(Config, "local_now", return_value=_kst(dt.date(2026, 11, 26))):
            for batch in [(16, 21, 22, 23, 24, 25), (16, 21, 26), (16, 21, 22, 23, 24, 25)]:
                plan = self.w._plan_scan(self.cfg.local_today())
                expected = tuple(self.dec(d) for d in batch)
                self.assertEqual(plan.priority_dates, expected)
                self.w.run_cycle()
                days = [c.args[0] for c in self.w.cgv.fetch_date.call_args_list]
                self.assertEqual(tuple(days[:len(batch)]), expected)
                self.assertEqual(len(days), len(set(days)))
                self.assertEqual(len(days), 16)
                self.restart()

    def test_growing_priority_range_rotates_and_recovers_after_restart_or_throttle(self):
        self.enable_priorities()
        day = dt.date(2026, 12, 1)
        with patch.object(Config, "local_now", return_value=_kst(day)):
            def throttle(d):
                if d == self.first:
                    raise FetchError("HTTP 429")
                return {"data": []}
            self.w.cgv.fetch_date.side_effect = throttle
            self.w.run_cycle()
            self.restart()
            self.assertEqual(self.w._plan_scan(day).dates[:3],
                             (self.pin, self.first, self.first + dt.timedelta(days=1)))
            self.assertIsNone(self.w.state.monthly_last_date(priority=True))
            self.assertIsNone(self.w.state.monthly_last_date())
            seen, focus = set(), set()
            for _ in range(7):
                plan = self.w._plan_scan(day)
                self.assertEqual(plan.dates[:2], (self.pin, self.first))
                self.assertEqual(len(plan.dates), len(set(plan.dates)))
                self.assertEqual(len(plan.dates), 16)
                self.assertGreaterEqual(len(plan.monthly_rotation), 3)
                self.assertEqual(plan.priority_dates, tuple(sorted(plan.priority_dates)))
                seen.update(plan.dates)
                focus.update(plan.priority_rotation)
                self.w.run_cycle()
                self.restart()
            month = set(self.cfg.target_dates())
            self.assertEqual(seen, month)
            self.assertEqual(focus, {d for d in month if d > self.first})

    def test_new_avengers_and_later_dune_notify_through_existing_filters(self):
        self.enable_priorities()
        dune, avengers = "30001790", "99999001"
        self.w._observe_movies(self.pin, list(self.w._extract_sessions({self.pin: {"data": [
            row(dune, "듄-파트 3", scnYmd="20261216")]}}).values()))
        self.w.state.select_movie(self.cfg.telegram_chat_id, dune, True)
        def schedules(day):
            rows = []
            if day == self.pin:
                rows = [row(avengers, "어벤져스: 둠스데이", scnYmd="20261216")]
            if day == self.first:
                rows = [row(dune, "듄-파트 3", scnYmd="20261221", frSeatCnt=0)]
            return {"data": rows}
        self.w.cgv.fetch_date.side_effect = schedules
        self.w.run_cycle()
        self.w.run_cycle()
        alerts = [(v["category"], v.get("movie_no")) for _, v in self.w.state.pending_deliveries()]
        self.assertEqual(alerts.count(("movie", avengers)), 1)
        self.assertFalse(self.w.state.wants_movie(self.cfg.telegram_chat_id, avengers))
        self.assertEqual(alerts.count(("open", dune)), 1)
        self.w.cgv.fetch_seat_snapshot.assert_not_called()

    def test_focus_does_not_extend_window_duplicate_near_dates_or_pin_in_the_past(self):
        self.enable_priorities()
        plan = self.w._plan_scan(dt.date(2026, 11, 1))
        self.assertFalse(plan.priority_dates)
        plan = self.w._plan_scan(dt.date(2026, 12, 15))
        self.assertEqual(plan.dates[:2], (self.pin, self.first))
        self.assertEqual(len(set(plan.dates)), len(plan.dates))
        plan = self.w._plan_scan(dt.date(2026, 12, 21))
        self.assertNotIn(self.pin, plan.dates)
        self.assertEqual(plan.priority_dates, (self.first,))  # Today is still checked once.
        self.assertEqual(plan.dates.count(self.first), 1)

    def enable_handoff(self):
        self.enable_priorities()
        self.dune, self.avengers = "30001790", "30001943"
        self.cfg = dataclasses.replace(self.cfg, monthly_pin_movie_no=self.avengers,
                                       monthly_follow_movies=(self.dune, self.avengers))
        self.restart()

    def dec(self, d):
        return dt.date(2026, 12, d)

    def observe(self, day, movies):
        day = self.dec(day)
        rows = [row(n, "test", scnYmd=day.strftime("%Y%m%d"), frSeatCnt=0, **extra)
                for n, extra in movies]
        sessions = self.w._extract_sessions({day: {"data": rows}})
        self.w._observe_movies(day, list(sessions.values()))

    def test_exact_movie_day_theater_and_imax_can_close_only_that_movies_gap(self):
        self.enable_handoff()
        self.observe(16, [(self.dune, {}),
                          (self.avengers, {"siteNo": "0001"}),
                          (self.avengers, {"scnsNm": "1관", "movkndDsplNm": "2D"})])
        self.observe(17, [(self.avengers, {})])
        self.observe(20, [(self.dune, {})])
        self.observe(24, [("777", {})])
        self.assertEqual(self.w._plan_scan(self.today).priority_dates[0], self.pin)
        self.assertFalse(self.w.state.opening_progress()[0])
        self.observe(16, [(self.avengers, {})])  # No follower, no available seats needed.
        self.assertEqual(self.w._plan_scan(self.today).priority_dates,
                         tuple(self.dec(i) for i in range(18, 25)))
        self.observe(21, [(self.dune, {})])
        self.assertIn(self.dec(21), self.w._plan_scan(self.today).priority_dates)
        self.observe(21, [(self.avengers, {})])
        self.assertNotIn(self.dec(21), self.w._plan_scan(self.today).priority_dates)

    def test_gaps_remain_priority_after_noncontiguous_openings_and_restart(self):
        self.enable_handoff()
        self.observe(20, [(self.dune, {})])
        def schedules(day):
            movies = [self.avengers] if day in (self.pin, self.dec(19)) else []
            return {"data": [row(n, "test", scnYmd=day.strftime("%Y%m%d"), frSeatCnt=0) for n in movies]}
        self.w.cgv.fetch_date.side_effect = schedules
        self.w.run_cycle()
        self.assertEqual(self.w.cgv.fetch_date.call_args_list[0].args[0], self.pin)
        self.observe(16, [])  # CGV removes the showing before restart.
        self.restart()
        self.w.run_cycle()
        calls = [c.args[0] for c in self.w.cgv.fetch_date.call_args_list]
        self.assertEqual(calls[:7], [self.dec(d) for d in (17, 18, 20, 21, 22, 23, 24)])
        self.assertEqual(len(set(calls)), len(calls))
        self.assertLessEqual(len(calls), 16)
        self.observe(22, [(self.dune, {})])
        self.assertIn(self.dec(22), self.w._plan_scan(self.today).priority_dates)
        self.observe(22, [(self.avengers, {})])
        self.assertNotIn(self.dec(22), self.w._plan_scan(self.today).priority_dates)
        self.observe(24, [(self.avengers, {}), (self.dune, {})])
        plan = self.w._plan_scan(self.today)
        self.assertEqual(plan.priority_dates, tuple(self.dec(d) for d in (17,18,20,21,23)))
        self.assertLessEqual(max(plan.dates), self.dec(24))
        self.assertEqual(self.w._plan_scan(self.today + dt.timedelta(days=1)).priority_dates,
                         plan.priority_dates + (self.dec(25),))
        self.w.cgv.fetch_seat_snapshot.assert_not_called()

    def test_legacy_record_migration_is_site_scoped_and_not_a_new_broadcast(self):
        self.enable_priorities()
        for site, movie, day in [("7777", "30001943", 16), ("0013", "30001790", 20)]:
            s = BookingSession(date=str(self.dec(day)), start_time="14:00", movie_no=movie)
            self.w.state.mark_notified(s.notification_key(site_no=site, movie_no=movie), s)
        self.w.state.save()
        self.enable_handoff()
        self.assertEqual(self.w.state.opening_progress(), (False, {self.dune: self.dec(20)}))
        self.assertFalse(self.w.state.pending_deliveries())

    def test_priority_gaps_and_full_month_sweep_without_pinning_near_seven(self):
        self.enable_handoff()
        self.observe(20, [(self.dune, {})])
        self.observe(16, [(self.avengers, {})])
        seen = set()
        for _ in range(7):
            self.w.run_cycle()
            days = [c.args[0] for c in self.w.cgv.fetch_date.call_args_list]
            self.assertEqual(days[:8], [self.dec(d) for d in range(17,25)])
            self.assertLessEqual(len(days), 16)
            self.assertEqual(len(set(days)), len(days))
            seen.update(days)
            self.restart()
        self.assertEqual(seen, set(self.cfg.target_dates()))

    def test_production_window_and_overflow_include_every_missing_date(self):
        self.enable_handoff()
        today = dt.date(2026, 11, 26)
        self.assertEqual(self.w._plan_scan(today).dates[:11], tuple(self.dec(d) for d in range(16,27)))
        today = self.dec(14)
        with patch.object(Config, "local_now", return_value=_kst(today)):
            priorities, covered = set(), set()
            for _ in range(6):
                plan = self.w._plan_scan(today)
                self.assertEqual(tuple(sorted(plan.priority_dates)), plan.priority_dates)
                self.assertIn(self.pin, plan.priority_dates)
                self.assertIn(self.first, plan.priority_dates)
                self.assertEqual(len(set(plan.dates)), len(plan.dates))
                self.assertLessEqual(len(plan.dates), 16)
                priorities.update(plan.priority_dates)
                covered.update(plan.dates)
                self.w.run_cycle()
                self.restart()
            window = set(self.cfg.target_dates())
            self.assertEqual(priorities, {d for d in window if d >= self.pin})
            self.assertEqual(covered, window)

    def test_seat_refresh_follows_actual_sold_out_imax_show_and_audience(self):
        self.enable_handoff()
        self.cfg = dataclasses.replace(self.cfg, open_only_mode=False, seat_poll_interval_seconds=120)
        self.restart()
        self.observe(10, [(self.dune, {})])  # sold out, well outside today's seven days
        self.observe(11, [("777", {})])  # no one wants this movie
        chat = self.cfg.telegram_chat_id
        self.w.state.select_movie(chat, self.dune, True)
        self.w.state.set_alert_mode(chat, "seats")
        plan = self.w._plan_scan(self.today)
        self.assertEqual(plan.seat_rotation, (self.dec(10),))
        self.assertTrue(self.w._forces_seat_recheck(self.dec(10), self.today))
        self.observe(10, [])
        self.assertFalse(self.w._plan_scan(self.today).seat_rotation)

    def test_interrupted_sorted_rotating_page_does_not_skip_unattempted_dates(self):
        self.enable_handoff()
        today = self.dec(14)
        previous = dt.date(2027, 1, 11)
        self.w.state.set_monthly_last_date(previous, priority=True)
        self.w.state.save()
        with patch.object(Config, "local_now", return_value=_kst(today)):
            plan = self.w._plan_scan(today)
            self.assertEqual(plan.priority_rotation[0], dt.date(2027, 1, 12))
            def throttle(day):
                if day == self.dec(18):
                    raise FetchError("HTTP 429")
                return {"data": []}
            self.w.cgv.fetch_date.side_effect = throttle
            self.w.run_cycle()
            self.restart()
            self.assertEqual(self.w.state.monthly_last_date(priority=True), previous)
            self.assertEqual(self.w._plan_scan(today).priority_dates, plan.priority_dates)

    def test_sold_out_distant_show_reopens_then_swaps_seats_at_equal_total(self):
        self.enable_handoff()
        self.cfg = dataclasses.replace(self.cfg, open_only_mode=False, seat_poll_interval_seconds=120,
                                       poll_interval_seconds=60, seat_alert_sweet_only=True)
        self.restart()
        day = self.dec(10)
        self.observe(10, [(self.dune, {})])
        chat = self.cfg.telegram_chat_id
        self.w.state.select_movie(chat, self.dune, True)
        self.w.state.set_alert_mode(chat, "seats")
        remaining = 0
        def schedules(d):
            return {"data": [row(self.dune, "듄", scnYmd="20261210", frSeatCnt=remaining)] if d == day else []}
        self.w.cgv.fetch_date.side_effect = schedules
        now = 1000
        def tick():
            self.w.run_cycle()
        def seat(number):
            return SeatSnapshot(total=1, usable=1, mapped_total=1, available_rows=("J",),
                                available_seats=(("J", number),))
        with patch("watcher.time.monotonic", side_effect=lambda: now):
            tick()  # known showing, sold out
            now += 60
            tick()
            self.w.cgv.fetch_seat_snapshot.assert_not_called()
            remaining = 1
            self.w.cgv.fetch_seat_snapshot.return_value = seat("20")
            now += 121
            tick()
            self.assertEqual(self.w.cgv.fetch_seat_snapshot.call_count, 1)
            self.w.cgv.fetch_seat_snapshot.return_value = seat("21")
            now += 121
            tick()
            self.assertEqual(self.w.cgv.fetch_seat_snapshot.call_count, 2)
            alerts = [r["text"] for _, r in self.w.state.pending_deliveries()
                      if r.get("category") in ("seats", "seats_sweet") and r.get("movie_no") == self.dune]
            self.assertTrue(any("J20" in text for text in alerts))
            self.assertTrue(any("J21" in text for text in alerts))
