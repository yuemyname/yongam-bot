import dataclasses
import datetime as dt
import logging
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

from format_channels import FormatStore, FormatWorker, DedicatedSenders, formats
from test_movies import row
from test_watcher import make_config, _kst
from watcher import Config, Watcher, _CycleTally, TelegramError


class FormatChannelTests(unittest.TestCase):
    day = dt.date(2026, 12, 16)

    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.root = Path(t.name)
        cfg = dataclasses.replace(make_config(self.root), site_no="0013", multi_movie_enabled=True,
            open_only_mode=True, opening_channel_id="-10055", channel_4dx="-10011", channel_screenx="-10022",
            format_channel_mode="dedicated", telegram_broadcast_rate_per_second=25)
        self.logger = logging.getLogger("special-shows")
        self.w = Watcher(cfg, logger=self.logger)
        self.w.cgv = Mock()
        self.w.telegram = Mock()
        self.w._format_senders = Mock(clients={"4DX":Mock(), "SCREENX":Mock()})
        clock = patch.object(Config, "local_now", return_value=_kst(self.day))
        clock.start()
        self.addCleanup(clock.stop)
        # Use the same instant for queue expiry and the screening fixture.
        queue_clock = patch("format_channels.time", wraps=time)
        queue_clock.start().time.return_value = _kst(self.day).timestamp()
        self.addCleanup(queue_clock.stop)

    def show(self, hall, fmt="", at="1930", **fields):
        return row("30009999", "4DX SCREENX in the title", time=at,
                   **dict({"scnYmd":"20261216", "scnsNm":hall, "movkndDsplNm":fmt}, **fields))

    def test_only_confirmed_rooms_at_exact_site_and_date(self):
        rows = [self.show("4DX관", "SCREENX 2D"), self.show("SCREEN X"), self.show("IMAX", "4DX"),
                self.show("1관","2D"), self.show("4DX",siteNo="P013"), self.show("SCREENX",scnYmd="20261217")]
        self.assertEqual([f for f,_ in self.w._format_shows(self.day, rows)], ["4DX", "SCREENX"])
        self.assertEqual(formats(self.show("4DX with SCREENX")), ("4DX","SCREENX"))
        self.assertEqual(formats(self.show("", "스크린엑스 2D")), ("SCREENX",))

    def test_initial_sweep_and_restart_quiet_grouping_and_no_resend_for_seat_counts(self):
        path = self.root/"special.db"
        st = FormatStore(path, self.day.isoformat())
        def observe(rows):
            return st.observe(self.day.isoformat(), self.w._format_shows(self.day, rows), self.w._format_messages, 42)
        self.assertEqual(observe([self.show("4DX관")]), (True, {"4DX":1,"SCREENX":0},0))
        st.db.close()
        st = FormatStore(path, "2099-01-01")
        self.addCleanup(st.db.close)
        self.assertEqual(observe([self.show("4DX관",frSeatCnt=99)] + [self.show("SCREENX",at=t) for t in ("1930","2200")])[2],1)
        key, kind, text, attempts = st.next_post(42)
        self.assertEqual((kind,attempts),("SCREENX",0))
        for piece in ("용산 SCREENX", "19:30", "22:00", "movNo=30009999", "scnYmd=20261216"):
            self.assertIn(piece,text)
        st.finish(key)
        self.assertEqual(observe([self.show("SCREENX",at="1930",frSeatCnt=0)])[2],0)
        self.assertIsNone(st.next_post(42))
        future = self.day + dt.timedelta(days=1)
        self.assertEqual(st.observe(future.isoformat(),self.w._format_shows(future,[
            self.show("4DX관",scnYmd="20261217")]), self.w._format_messages, 42)[2],1)

    def test_one_schedule_request_with_imax_published_before_handoff(self):
        self.w._format_worker = Mock()
        self.w._delivery_worker_running = Mock(return_value=True)
        payload = {"data":[self.show("IMAX관","IMAX"),self.show("SCREENX"),self.show("4DX관")]}
        self.w.cgv.fetch_date.return_value = payload
        def submitted(day,rows):
            self.assertIs(rows,payload["data"])
            pending = [r for _,r in self.w.state.pending_deliveries()]
            self.assertTrue(any(r["category"]=="channel_open" and r["chat_id"]=="-10055" for r in pending))
            self.assertFalse(any(r["chat_id"] in {"-10011","-10022"} for r in pending))
        self.w._format_worker.submit.side_effect = submitted
        self.w._scan_and_alert((self.day,),{},_CycleTally())
        self.w._format_worker.submit.assert_called_once()
        self.w.cgv.fetch_date.assert_called_once_with(self.day)
        self.w.cgv.fetch_seat_snapshot.assert_not_called()

    def test_separate_senders_never_touch_imax_client_limiter_or_pause(self):
        self.assertTrue(self.w._send_format_post("4DX","x",0)[0])
        fx,sx = (self.w._format_senders.clients[k] for k in ("4DX","SCREENX"))
        fx.send_message.assert_called_once_with("x",chat_id="-10011")
        sx.send_message.side_effect = TelegramError("limit",status_code=429,retry_after_seconds=17)
        self.w._telegram_broadcast_limiter = Mock()
        sent, delay, flood = self.w._send_format_post("SCREENX","y",0)
        self.assertFalse(sent)
        self.assertTrue(flood)
        self.assertGreaterEqual(delay,17)
        sx.send_message.assert_called_once_with("y",chat_id="-10022")
        self.w.telegram.send_message.assert_not_called()
        self.assertFalse(self.w._telegram_broadcast_limiter.mock_calls)
        self.assertIsNone(self.w._telegram_pause_until())

    def test_paused_format_channels_do_not_send_existing_posts(self):
        (self.w.config.project_dir / "public-channels.paused").touch()
        for kind in ("4DX", "SCREENX"):
            self.assertEqual(self.w._send_format_post(kind, "queued", 1), (False, 0, False))
            self.w._format_senders.clients[kind].send_message.assert_not_called()
        self.w.telegram.send_message.assert_not_called()

    def test_recovery_result_is_recorded_without_posts_even_with_active_channels(self):
        path = self.root / "recovery.db"
        worker = FormatWorker(path, "2026-12-15", self.w._format_shows, self.w._format_messages,
                              Mock(), self.logger)
        old = [self.show("4DX", at="1500"), self.show("SCREENX", at="1500")]
        new = [self.show("4DX", at="2000"), self.show("SCREENX", at="2000")]
        worker.submit(self.day, old, quiet=True)
        worker.submit(self.day, old + new)
        worker.stop.set()  # Drain inputs to disk only; never publish a test message.
        worker.thread.start()
        worker.thread.join(3)
        self.assertFalse(worker.thread.is_alive())
        store = FormatStore(path, "2026-12-15")
        self.addCleanup(store.db.close)
        self.assertEqual(store.db.execute("SELECT count(*) FROM seen").fetchone(), (4,))
        posts = store.db.execute("SELECT kind, body FROM posts ORDER BY kind").fetchall()
        self.assertEqual([kind for kind, _ in posts], ["4DX", "SCREENX"])
        self.assertTrue(all("20:00" in body and "15:00" not in body for _, body in posts))

    def test_private_credentials_reload_and_reject_shared_ids(self):
        path = self.root/"format-channel-bots.json"
        ids = {"4DX":"-10011","SCREENX":"-10022"}
        senders = DedicatedSenders(path,"100",ids,lambda _:Mock(),self.logger)
        self.assertFalse(senders.refresh())
        def put(bot1,bot2):
            path.write_text(json.dumps({k:{"token":i+":"+"x"*40,"channel_id":ids[k]}
                                        for k,i in zip(ids,(bot1,bot2))}))
            path.chmod(0o600)
        put("201","202")
        self.assertEqual(senders.refresh(),("4DX","SCREENX"))
        put("100","202")
        self.assertFalse(senders.refresh())
        put("201","201")
        self.assertFalse(senders.refresh())
        put("201","202")
        path.chmod(0o644)
        self.assertFalse(senders.refresh())

    def test_baseline_before_tokens_and_flood_is_per_destination_across_restart(self):
        path = self.root/"s.db"
        st = FormatStore(path,"2026-12-15")
        shows = lambda t: self.w._format_shows(self.day,[self.show("4DX",at=t),self.show("SCREENX",at=t)])
        self.assertEqual(st.observe(str(self.day),shows("1900"),self.w._format_messages,42,active=())[2],0)
        self.assertEqual(st.observe(str(self.day),shows("1900"),self.w._format_messages,43)[2],0)
        self.assertEqual(st.observe(str(self.day),shows("1930"),self.w._format_messages,44)[2],2)
        first = st.next_post(44)
        st.finish(first[0],92,flood=True)
        st.db.close()
        st = FormatStore(path,"2026-12-15")
        self.addCleanup(st.db.close)
        self.assertNotEqual(st.next_post(45)[1],first[1])

    def test_blocking_channel_send_cannot_hold_schedule_producer(self):
        entered, release = threading.Event(), threading.Event()
        def send(*args):
            entered.set()
            release.wait(4)
            return True, 3, False
        worker = FormatWorker(self.root/"worker.db", "2026-12-15", self.w._format_shows,
                              self.w._format_messages, send, self.logger)
        worker.thread.start()
        try:
            worker.submit(self.day, [self.show("4DX관")])
            self.assertTrue(entered.wait(2))
            started = time.monotonic()
            worker.submit(self.day,[self.show("SCREENX")])
            self.assertLess(time.monotonic()-started,.2)
        finally:
            release.set()
            worker.close()
