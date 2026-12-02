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
from watcher import Config, Watcher


class OptionalMoviesTests(unittest.TestCase):
    today = dt.date(2026, 11, 30)
    pins = (dt.date(2026, 12, 16), dt.date(2026, 12, 21))
    film, other = "30001992", "30001790"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cfg = dataclasses.replace(make_config(Path(tmp.name)), multi_movie_enabled=True,
            open_only_mode=True, subscriptions_enabled=True, dynamic_date_window=True,
            scan_mode="monthly", seat_poll_interval_seconds=120, poll_interval_seconds=60,
            monthly_priority_date=self.pins[0], monthly_priority_from=self.pins[1],
            monthly_pin_movie_no=self.film, monthly_follow_movies=(self.other,))
        clock = patch.object(Config, "local_now", return_value=_kst(self.today))
        clock.start()
        self.addCleanup(clock.stop)
        self.boot()

    def boot(self):
        self.w = Watcher(self.cfg, logger=logging.getLogger("optional-movies"))
        self.w.telegram = Mock()
        self.w.cgv = Mock()
        self.w._delivery_worker_running = Mock(return_value=True)
        self.s = self.w.state

    def test_queue_filter_existing_new_missing_mode_weekday_and_restart(self):
        for chat, movies, mode in [("11", [self.film], "all"), ("12", [self.other], "open"),
                ("13", [], "open"), ("14", None, "open"), ("15", [], "seats"), ("16", [], "open")]:
            self.s.add_subscriber(chat, initial_movies=movies, initial_alert_mode=mode)
        self.s.set_show_day_selection("16", "weekend")
        self.s.finish_movie_baseline()
        self.w.cgv.fetch_date.side_effect = lambda day: {"data": [
            row(self.film, "Test IMAX", "1400", scnYmd="20261216")] if day == self.pins[0] else []}
        self.w.run_cycle()
        pending = [r for _, r in self.s.pending_deliveries()]
        self.assertEqual({r["category"] for r in pending}, {"open"})
        self.assertEqual({r["chat_id"] for r in pending} & set(map(str, range(11, 17))), {"11", "13", "14"})
        self.w.cgv.fetch_seat_snapshot.assert_not_called()
        # Last deselection keeps the queued opening; restricting to another film drops it.
        self.s.data["movie_catalog"][self.other] = {"title": "Another movie"}
        self.assertTrue(self.s.select_movie("11", self.film, False))
        self.assertTrue(self.s.select_movie("13", self.other, True))
        self.s.save()
        self.boot()
        self.w._retry_pending_deliveries()
        sent = {c.kwargs["chat_id"] for c in self.w.telegram.send_message.call_args_list}
        self.assertEqual(sent & set(map(str, range(11, 17))), {"11", "14"})
        self.assertFalse(self.s.pending_deliveries())

    def test_cold_start_cadence_survives_optional_picker_and_restart(self):
        seen = set()
        for _ in range(3):
            self.w.cgv.fetch_date.return_value = {"data": []}
            self.w.run_cycle()
            dates = [c.args[0] for c in self.w.cgv.fetch_date.call_args_list]
            self.assertEqual(tuple(dates[:2]), self.pins)
            self.assertEqual(len(dates), 16)
            seen.update(dates)
            self.boot()
        self.assertEqual(seen, set(self.cfg.target_dates(today=self.today)))
        self.assertTrue(self.s.movie_catalog_ready())

    def test_picker_labels_and_round_trip_in_both_languages(self):
        chat = self.cfg.telegram_chat_id  # a legacy subscription without movies
        self.assertEqual(self.s.selected_movies(chat), ())
        self.s.data["movie_catalog"][self.film] = {"title": "영화 제목"}
        for lang, all_label in [("ko", "용산 IMAX 모든 영화"), ("en", "All Yongsan IMAX films")]:
            self.s.set_language(chat, lang)
            body, buttons = self.w._movie_start_reply(chat, "private")
            self.assertIn(all_label, body)
            self.assertTrue(buttons["inline_keyboard"])
            for body in (public_guide(lang, self.cfg), public_welcome(lang, self.cfg),
                         public_help(lang, self.cfg), self.w._status_reply(chat)):
                self.assertIn("/movies", body)
            self.assertIn(all_label, self.w._status_reply(chat))
            def tap():
                _, keyboard = self.w._movie_menu(chat)
                button = next(b for row in keyboard["inline_keyboard"] for b in row if self.film in b["callback_data"])
                self.w._handle_movie_callback({"id":"c", "data":button["callback_data"],
                    "from":{"id":chat,"is_bot":False}, "message":{"chat":{"id":chat,"type":"private"}}})
            tap()
            self.assertTrue(self.s.wants_movie(chat, self.film))
            self.assertFalse(self.s.wants_movie(chat, self.other))
            self.assertIn("영화 제목", self.w._status_reply(chat))
            tap()
            self.assertTrue(self.s.wants_movie(chat, self.other))
            self.assertIn(all_label, self.w._status_reply(chat))
        self.w.cgv.fetch_date.assert_not_called()

    def test_scope_buttons_are_explicit_localized_persistent_and_revision_checked(self):
        chat = self.cfg.telegram_chat_id
        self.s.data["movie_catalog"][self.film] = {"title": "Film"}
        def tap(data, sender=chat):
            self.w._handle_movie_callback({"id":"c","data":data,"from":{"id":sender,"is_bot":False},
                "message":{"chat":{"id":chat,"type":"private"}}})
        for lang, labels in (("ko", ["전체 영화","수신 안 함"]), ("en", ["All films","No movie alerts"])):
            self.s.set_language(chat, lang)
            body, markup = self.w._movie_start_reply(chat,"private")
            buttons = markup["inline_keyboard"][0]
            self.assertEqual([b["text"] for b in buttons], labels)
            self.assertIn(labels[1], body)
        all_data, off_data = [b["callback_data"] for b in buttons]
        tap(off_data, sender="999999")
        self.assertEqual(self.s.movie_scope(chat), "default")
        tap(off_data)
        tap(all_data)          # same old menu must not undo mute
        tap("ms:all:invalid")
        tap("mv:" + self.film + ":1")  # old unversioned selection cannot undo mute
        self.boot()
        self.assertTrue(self.s.is_subscribed(chat))
        self.assertEqual(self.s.movie_scope(chat), "none")
        self.assertIn("Opening alerts: Off", self.w._status_reply(chat))
        self.assertEqual(self.w._movie_menu(chat)[1]["inline_keyboard"][0][1]["text"], "✅ No movie alerts")
        tap("ms:all:1")
        self.assertEqual(self.s.movie_scope(chat), "all")
        self.assertTrue(self.s.wants_movie(chat, "999999"))
        self.assertIn("Opening alerts: On", self.w._status_reply(chat))
        tap("mv:" + self.film + ":1:2")
        self.assertEqual(self.s.movie_scope(chat), "selected")
        self.assertTrue(self.s.wants_movie(chat, self.film))
        self.assertFalse(self.s.wants_movie(chat, "999999"))
        tap("ms:none:3")
        tap("mv:" + self.film + ":1:4")
        self.assertEqual(self.s.selected_movies(chat), (self.film,))
        tap("mv:" + self.film + ":0:5")
        self.assertEqual(self.s.movie_scope(chat), "default")
        self.assertTrue(self.s.wants_movie(chat, "999999"))
        self.w.cgv.fetch_date.assert_not_called()

    def test_channel_link_on_start_picker_and_guides_is_localized_and_does_not_subscribe(self):
        urls = ["https://t.me/cgvimax", "https://t.me/cgv4dx", "https://t.me/cgvscreenx"]
        chat = self.cfg.telegram_chat_id
        for url in urls:
            self.assertNotIn(url, public_guide("ko", self.cfg))
            self.assertNotIn(url, public_help("en", dataclasses.replace(self.cfg, site_no="0001", opening_channel_id="-1001234567890")))
        self.assertNotIn("url", str(self.w._movie_menu(chat)[1]))
        self.cfg = dataclasses.replace(self.cfg, opening_channel_id="-1001234567890")
        self.boot()
        for lang, no_filter, speed, buttons in (
            ("ko", "영화를 따로 고를 수 없고", "먼저 받아볼 수 있어요", ["용아맥 채널 열기", "용포디 채널 열기", "용스엑 채널 열기"]),
            ("en", "can’t filter by film", "may reach you before", ["Open Yongsan IMAX channel", "Open Yongsan 4DX channel", "Open Yongsan SCREENX channel"]),
        ):
            self.s.set_language(chat, lang)
            for text, keys in (self.w._movie_start_reply(chat, "private"), self.w._movie_menu(chat)):
                for url in urls:
                    self.assertEqual(text.count(url), 1)
                self.assertIn(no_filter, text)
                self.assertIn(speed, text)
                links = [k for r in keys["inline_keyboard"] for k in r if "url" in k]
                self.assertEqual(links, [{"text": "📢 " + button, "url": url} for button, url in zip(buttons, urls)])
                self.assertTrue(any("callback_data" in k for r in keys["inline_keyboard"] for k in r))
            for text in (public_guide(lang, self.cfg), public_help(lang, self.cfg), public_welcome(lang, self.cfg), self.w._status_reply(chat)):
                for url in urls:
                    self.assertEqual(text.count(url), 1)
                self.assertIn(no_filter, text)
                self.assertIn(speed, text)
                self.assertLessEqual(len(text.encode("utf-16-le"))//2, 4096)
        self.assertEqual(self.s.selected_movies(chat), ())
        self.assertFalse(self.s.pending_deliveries())
