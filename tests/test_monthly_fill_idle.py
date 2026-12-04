import dataclasses
import datetime as dt
import logging
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from test_watcher import make_config, _kst
from test_movies import row
from watcher import Config, Watcher, FetchError, CgvClient


class FillIdleTests(unittest.TestCase):
    today = dt.date(2026, 11, 30)
    pins = (dt.date(2026, 12, 16), dt.date(2026, 12, 21))

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cfg = dataclasses.replace(make_config(Path(tmp.name)), monthly_fill_idle=True,
            multi_movie_enabled=True, open_only_mode=True, scan_mode="monthly", dynamic_date_window=True,
            monthly_priority_date=self.pins[0], monthly_priority_from=self.pins[1], poll_interval_seconds=60)
        self.now = 1000.
        self.base = _kst(self.today)
        for mocker in (patch("watcher.time.monotonic", side_effect=lambda: self.now),
                       patch("watcher.time.sleep", side_effect=self.advance),
                       patch.object(Config,"local_now",side_effect=lambda: self.base+dt.timedelta(seconds=self.now-1000))):
            mocker.start()
            self.addCleanup(mocker.stop)
        self.calls = []
        self.fault = None
        self.rows = {}
        self.latency = .2
        self.boot()

    def advance(self, seconds):
        assert seconds >= 0
        self.now += seconds

    def boot(self):
        self.w = Watcher(self.cfg,logger=logging.getLogger("idle-month-test"))
        self.w._delivery_worker_running = Mock(return_value=True)
        self.w.telegram = Mock()
        self.w.cgv = Mock()
        def fetch(day, **options):
            self.calls.append((day,self.now,options))
            self.advance(self.latency)
            if self.fault and self.fault[0] == day:
                raise FetchError("HTTP " + str(self.fault[1]))
            return {"data": self.rows.get(day, [])}
        self.w.cgv.fetch_date.side_effect = fetch

    def enable_movies(self):
        self.avengers, self.dune = "30001943", "30001790"
        self.cfg = dataclasses.replace(self.cfg, monthly_pin_movie_no=self.avengers,
                                       monthly_follow_movies=(self.dune, self.avengers))
        self.boot()

    def show(self, day, movie, **fields):
        self.rows.setdefault(self.dec(day), []).append(
            row(movie, movie, scnYmd=f"202612{day:02}", frSeatCnt=0, **fields))

    @staticmethod
    def dec(day):
        return dt.date(2026, 12, day)

    def cycle_days(self):
        self.calls.clear()
        self.w.run_cycle()
        self.w.cgv.fetch_seat_snapshot.assert_not_called()
        days = [d for d, _, _ in self.calls]
        self.assertEqual(len(days), len(set(days)))
        self.now = 1000. + (int((self.now - 1000.) // 60) + 1) * 60
        return days

    def test_exact_trigger_then_alternate_neighbors_in_same_cycle_next_days_then_hole(self):
        self.enable_movies()
        self.show(16, self.dune)
        self.show(16, self.avengers, siteNo="0001")
        self.show(16, self.avengers, scnsNm="4DX관", movkndDsplNm="4DX", scnsNo="001")
        self.show(20, self.dune)
        self.assertEqual(self.cycle_days()[:2], list(self.pins))
        self.assertFalse(self.w.state.opening_progress()[0])
        for d in (18, 19):
            self.show(d, self.avengers)
        self.show(16, self.avengers)
        expected = [16, 21, 17, 22, 18, 23, 19, 24, 20, 25]
        days = self.cycle_days()
        self.assertEqual(days[:10], [self.dec(d) for d in expected])
        self.assertGreater(len(days), 10)
        self.rows.clear()  # removing/selling out a previously observed day cannot undo it
        self.boot()
        self.assertEqual(self.w._plan_scan(self.today).priority_dates, tuple(self.dec(d) for d in (20, 21, 17)))
        self.assertEqual(self.cycle_days()[:3], [self.dec(d) for d in (20, 21, 17)])

    def test_429_in_sweep_resumes_only_unfinished_after_restart(self):
        self.enable_movies()
        self.show(16, self.avengers)
        self.fault = (self.dec(22), 429)
        self.assertEqual(self.cycle_days(), [self.dec(d) for d in (16, 21, 17, 22)])
        self.fault = None
        self.boot()
        self.assertEqual(self.w._plan_scan(self.today).neighbor_dates,
                         tuple(self.dec(d) for d in (22, 18, 23, 19, 24, 20, 25)))
        self.assertEqual(self.cycle_days()[:3], [self.dec(d) for d in (17, 21, 22)])
        self.assertEqual(self.w._plan_scan(self.today).opening_phase, "next")

    def test_oneoff_errors_get_another_pass_without_stalling_transition_forever(self):
        self.enable_movies()
        self.show(16, self.avengers)
        self.fault = (self.dec(17), 500)
        self.cycle_days()
        self.boot()
        self.assertEqual(self.w._plan_scan(self.today).neighbor_dates, (self.dec(17),))
        self.cycle_days()
        plan = self.w._plan_scan(self.today)
        self.assertEqual(plan.opening_phase, "next")
        self.assertIn(self.dec(17), plan.dates)

    def test_slow_sweep_respects_minute_and_picks_up_unattempted_neighbors(self):
        self.enable_movies()
        self.show(16, self.avengers)
        self.latency = 8
        days = self.cycle_days()
        ordered = [self.dec(d) for d in (16, 21, 17, 22, 18, 23, 19, 24, 20, 25)]
        self.assertEqual(days, ordered[:len(days)])
        self.assertLess(len(days), len(ordered))
        self.assertTrue(all(o.get("single_attempt") for _, _, o in self.calls[2:]))
        self.boot()
        remaining = self.w._plan_scan(self.today).neighbor_dates
        self.assertEqual(remaining, tuple(ordered[len(days):]))
        days = self.cycle_days()
        self.assertEqual(days[:2], [self.dec(17), self.dec(21)])
        self.assertEqual(days[2:], list(remaining[:len(days)-2]))
        self.assertNotIn(remaining[0], self.w._plan_scan(self.today).neighbor_dates)

    def test_dune_advances_without_avengers_and_survives_restart(self):
        self.enable_movies()
        self.assertEqual(self.w._plan_scan(self.today).core_dates, self.pins)
        for d in (20, 21, 23):
            self.show(d, self.dune)
        self.assertEqual(self.cycle_days()[:2], list(self.pins))
        self.rows.clear()
        self.boot()
        self.assertFalse(self.w.state.opening_progress()[0])
        self.assertEqual(self.cycle_days()[:3], [self.dec(d) for d in (16, 24, 22)])
        self.show(16, self.avengers)
        self.assertEqual(self.cycle_days()[:3], [self.dec(d) for d in (16, 24, 21)])
        self.assertEqual(self.cycle_days()[:2], [self.dec(17), self.dec(24)])

    def test_avengers_out_of_order_opening_advances_even_if_pin_has_not_opened(self):
        self.enable_movies()
        self.show(18, self.avengers)
        self.cycle_days()
        self.assertFalse(self.w.state.opening_progress()[0])
        self.show(16, self.avengers)  # discovered from a gap, not by the leading probe
        days = self.cycle_days()
        self.assertEqual(days[:5], [self.dec(d) for d in (19, 21, 16, 17, 22)])
        self.assertTrue(self.w.state.opening_progress()[0])
        self.assertEqual(self.w._plan_scan(self.today).opening_phase, "next")

    def test_only_dune_keeps_frontier_across_switch_and_does_not_prioritize_doomsday(self):
        self.enable_movies()
        for day in (21, 22):
            self.show(day, self.dune)
        self.cycle_days()
        self.cfg = dataclasses.replace(self.cfg, monthly_priority_movie_only=self.dune)
        self.boot()
        plan = self.w._plan_scan(self.today)
        self.assertEqual(plan.priority_dates, (self.dec(23),))
        self.assertIn(self.dec(16), plan.monthly_rotation)
        self.assertEqual(set(plan.dates), set(self.cfg.target_dates(today=self.today)))
        self.assertIn(self.avengers, self.w.state.movie_catalog())
        self.show(16, self.avengers)
        self.show(25, self.dune)
        for _ in range(2):  # allow all ordinary dates to be seen
            self.cycle_days()
        self.boot()
        self.assertTrue(self.w.state.opening_progress()[0])  # observed, not prioritized
        plan = self.w._plan_scan(self.today)
        self.assertEqual(plan.core_dates, (self.dec(26),))
        self.assertEqual(set(plan.gap_assignments), {(self.dune, self.dec(d)) for d in (23, 24)})
        self.assertFalse(plan.neighbor_dates)
        self.assertIn(self.dec(17), plan.monthly_rotation)

    def test_dune_only_without_observations_uses_dune_anchor(self):
        self.enable_movies()
        self.cfg = dataclasses.replace(self.cfg, monthly_priority_movie_only=self.dune)
        self.boot()
        self.assertEqual(self.w._plan_scan(self.today).priority_dates, (self.dec(21),))
        self.show(21, self.dune)
        self.assertEqual(self.cycle_days()[0], self.dec(21))
        self.assertEqual(self.w._plan_scan(self.today).priority_dates, (self.dec(22),))

    def test_shared_next_day_before_trigger_is_requested_once(self):
        self.enable_movies()
        for movie in (self.dune, self.avengers):
            self.show(20, movie)
        self.cycle_days()
        self.assertFalse(self.w.state.opening_progress()[0])
        self.assertEqual(self.w._plan_scan(self.today).core_dates, (self.dec(21),))
        self.show(21, self.dune)
        self.assertEqual(self.cycle_days()[0], self.dec(21))
        self.assertEqual(self.cycle_days()[:2], [self.dec(21), self.dec(22)])

    def test_extra_date_stays_third_through_trigger_and_subsequent_dune2_openings(self):
        self.enable_movies()
        fixed = self.dec(4)
        self.cfg = dataclasses.replace(self.cfg, monthly_extra_priority_date=fixed)
        self.boot()
        self.show(4, "30001992", scnsNm="1관", movkndDsplNm="2D", scnsNo="001")
        self.assertEqual(self.cycle_days()[:3], [*self.pins, fixed])
        prefix = "0013:30001992:2026-12-04:"
        self.assertFalse(any(k.startswith(prefix) for k in self.w.state.data["notified"]))
        self.show(4, "30001992", scnsrtTm="1930")
        self.show(16, self.avengers)
        self.assertEqual(self.cycle_days()[:5], [self.dec(d) for d in (16, 21, 4, 17, 22)])
        self.assertTrue(self.w.state.was_notified(prefix+"19:30"))
        self.boot()
        self.show(4, "30001992", scnsrtTm="2130")
        self.assertEqual(self.cycle_days()[:3], [self.dec(17), self.dec(21), fixed])
        self.assertTrue(self.w.state.was_notified(prefix+"21:30"))
        self.assertIn(fixed, self.w._plan_scan(fixed).priority_dates)
        self.assertNotIn(fixed, self.w._plan_scan(self.dec(5)).dates)

    def test_extra_date_coinciding_with_core_is_only_fetched_once(self):
        self.enable_movies()
        self.cfg = dataclasses.replace(self.cfg, monthly_extra_priority_date=self.pins[1])
        self.boot()
        days = self.cycle_days()
        self.assertEqual(days[:2], list(self.pins))
        self.assertEqual(days.count(self.pins[1]), 1)
        self.assertEqual(self.w._plan_scan(self.today).priority_dates, self.pins)

    def test_standard_doomsday_opening_does_not_advance_either_imax_frontier(self):
        self.enable_movies()
        self.show(16, self.avengers, scnsNm="1관", movkndDsplNm="2D", scnsNo="001")
        self.show(17, self.avengers, scnsNm="2관", movkndDsplNm="2D", scnsNo="002")
        self.show(23, self.dune, scnsNm="2관", movkndDsplNm="2D", scnsNo="002")
        self.cycle_days()
        self.assertFalse(self.w.state.opening_progress()[0])
        self.boot()
        self.assertEqual(self.cycle_days()[:2], [self.dec(16), self.dec(21)])
        self.show(16, self.avengers, scnsNm="IMAX관", movkndDsplNm="IMAX 2D", scnsNo="018")
        self.cycle_days()
        self.assertTrue(self.w.state.opening_progress()[0])
        self.assertEqual(self.cycle_days()[:2], [self.dec(17), self.dec(21)])

    def test_shared_frontier_queries_once_and_rotates_holes_without_starving_normal_dates(self):
        self.enable_movies()
        self.show(16, self.avengers)
        for movie in (self.avengers, self.dune):
            self.show(25, movie)
        self.cycle_days()
        seen, gaps = set(), set()
        for _ in range(7):
            self.boot()
            plan = self.w._plan_scan(self.today)
            self.assertEqual(plan.core_dates, (self.dec(26),))
            self.assertEqual(len(plan.gap_assignments), 2)
            self.assertEqual(set(n for n, _ in plan.gap_assignments), {self.avengers, self.dune})
            days = self.cycle_days()
            self.assertEqual(days[:3], list(plan.priority_dates))
            gaps.update(plan.priority_dates[1:])
            seen.update(days)
        self.assertTrue({self.dec(d) for d in (17, 18, 19, 20, 21, 22, 23, 24)} <= gaps)
        self.assertEqual(seen, set(self.cfg.target_dates(today=self.today)))
        self.w.state.note_open_showing(self.avengers, str(self.dec(30)))
        self.assertEqual(self.w._plan_scan(self.today).core_dates, (self.dec(26),))

    def test_pins_every_minute_and_stale_dates_fill_idle_time_without_bursts(self):
        window = set(self.cfg.target_dates(today=self.today))
        seen = []
        for n in range(4):
            self.now = 1000. + 60*n
            index = len(self.calls)
            result = self.w.run_cycle()
            calls = self.calls[index:]
            self.assertEqual([item[0] for item in calls[:2]],list(self.pins))
            self.assertAlmostEqual(calls[0][1],1000.+60*n)
            days = [item[0] for item in calls]
            self.assertEqual(len(set(days)),len(days))
            self.assertGreater(len(days),16)
            self.assertEqual(result.successful_dates,len(days))
            self.assertLess(1000.+60*(n+1)-self.now,7)
            self.assertGreaterEqual(1000.+60*(n+1)-self.now,2)
            self.assertEqual(result.failed_dates,0)
            self.assertEqual(result.schedule_skipped_dates,0)
            self.assertEqual(self.w.state.failed_schedule_dates(),())
            self.assertTrue(all(o["single_attempt"] for _,_,o in calls[2:]))
            seen.append(set(days))
            if n:
                self.assertEqual(seen[-1]|seen[-2],window)
            self.boot()  # persisted ordering, not just a process-local cursor
        for (_,start,_),(_,next_start,_) in zip(self.calls,self.calls[1:]):
            self.assertGreaterEqual(next_start-start+1e-8,2.2)

    def test_unchecked_first_then_oldest_real_attempt_even_after_errors(self):
        a,b,c,d = [self.today+dt.timedelta(days=i) for i in range(4)]
        self.w.state.data["movie_sessions"] = {
            b.isoformat(): {"checked_at": "2026-11-30T09:00:00+09:00"},
            c.isoformat(): {"checked_at": "2026-11-30T00:03:00+00:00"}}
        self.w.state.record_failed_schedule_attempt(d,dt.datetime.fromisoformat("2026-11-30T00:02:00+00:00"))
        self.assertEqual(self.w.state.least_recent_schedule_dates([d,c,b,a]),(a,b,d,c))

    def test_stops_on_first_throttle_even_during_filler(self):
        for code, priority in [(429, True), (429, False), (403, False)]:
            with self.subTest(code=code,priority=priority):
                self.calls.clear()
                self.boot()
                when = self.pins[0] if priority else self.w._plan_scan(self.today).monthly_rotation[0]
                self.fault = (when,code)
                result = self.w.run_cycle()
                self.assertEqual(self.calls[-1][0],when)
                self.assertEqual(result.rate_limited_requests, int(code==429))
                self.assertEqual(result.forbidden_requests,int(code==403))
                self.assertEqual(result.failed_dates,1)
                self.assertEqual(result.requested_dates,len(self.calls))
                self.w.cgv.fetch_seat_snapshot.assert_not_called()

    def test_legacy_seat_mode_or_opt_out_keeps_budget(self):
        for field in ("monthly_fill_idle","open_only_mode"):
            w = Watcher(dataclasses.replace(self.cfg,**{field:False}),logger=logging.getLogger("idle-off"))
            self.assertEqual(len(w._plan_scan(self.today).dates),16)

    def test_bounded_request_restores_timeout_on_pooled_connection(self):
        client = CgvClient(self.cfg)
        conn = Mock()
        conn.getresponse.return_value.status = 200
        conn.getresponse.return_value.getheader.return_value = ""
        with patch.object(client,"_connection_for",return_value=conn):
            client._request("https://example.invalid/path",headers={},deadline=self.now+3,attempts=1)
        self.assertEqual([c.args[0] for c in conn.sock.settimeout.call_args_list],[3,self.cfg.request_timeout_seconds])
        self.assertEqual(conn.timeout,self.cfg.request_timeout_seconds)
