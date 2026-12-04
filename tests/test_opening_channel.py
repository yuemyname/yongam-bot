import dataclasses
import datetime as dt
import logging
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from test_watcher import make_config, _kst
from test_movies import row
from movie_features import DOOMSDAY_MOVIE_NO
from watcher import (ALERT_CHANNEL_OPEN, BookingSession, TelegramError,
                     TelegramDeferred, Watcher, _CycleTally)


class OpeningChannelTests(unittest.TestCase):
    channel = "-1001234567890"
    film = "30001790"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cfg = dataclasses.replace(make_config(Path(tmp.name)), multi_movie_enabled=True,
                                       open_only_mode=True, opening_channel_id=self.channel)
        self.boot()
        self.show = BookingSession(date="2026-12-21", start_time="15:20", movie_no=self.film,
                                   movie_label="듄 3", remaining_seats=0)

    def boot(self):
        self.w = Watcher(self.cfg, logger=logging.getLogger("channel-test"))
        self.w.telegram = Mock()
        self.w._delivery_worker_running = Mock(return_value=True)
        self.s = self.w.state

    def alert(self, *sessions):
        self.w._alert_new_sessions_only(sessions or [self.show], _CycleTally())

    def targets(self):
        return [call.kwargs["chat_id"] for call in self.w.telegram.send_message.call_args_list]

    def step(self):
        due = self.w._ordered_delivery_candidates(self.s.pending_deliveries(), self.cfg.opening_channel_id)
        self.w._retry_pending_deliveries(due)

    def test_public_pause_skips_old_queue_keeps_personal_alerts_and_does_not_replay(self):
        self.s.add_subscriber("11", initial_movies=[self.film], initial_alert_mode="open")
        self.alert()
        self.assertIn(self.channel, [r["chat_id"] for _, r in self.s.pending_deliveries()])
        marker = self.cfg.project_dir / "public-channels.paused"
        marker.touch()
        self.boot()
        self.step()
        self.step()
        self.assertIn("11", self.targets())
        self.assertNotIn(self.channel, self.targets())
        later = dataclasses.replace(self.show, start_time="18:00")
        self.alert(later)
        self.assertNotIn(self.channel, [r["chat_id"] for _, r in self.s.pending_deliveries()])
        self.step()
        self.assertEqual(self.targets().count("11"), 2)
        marker.unlink()
        self.boot()
        self.alert(later)
        self.assertFalse(self.s.pending_deliveries())
        self.alert(dataclasses.replace(self.show, start_time="19:00"))
        self.step()
        self.assertEqual(self.targets(), [self.channel])

    def test_all_formats_match_other_films_and_standard_rooms_never_count(self):
        day = dt.date(2026, 12, 16)
        for number in (DOOMSDAY_MOVIE_NO, self.film):
            def show(room, fmt):
                return row(number, "영화", scnYmd="20261216", scnsNm=room, movkndDsplNm=fmt, rtctlScopCd="08")
            ordinary = show("1관 [LASER]", "2D")
            rows = [ordinary, show("IMAX관", "IMAX 2D"), show("4DX관", "4DX"), show("SCREENX LUX관", "SCREENX")]
            self.assertFalse(self.w._extract_sessions({day: {"data": [ordinary]}}))
            imax = list(self.w._extract_sessions({day: {"data": rows}}).values())
            self.assertEqual([(s.movie_no, s.screen_name) for s in imax], [(number, "IMAX관")])
            with patch.object(type(self.cfg), "local_now", return_value=_kst(day)):
                self.assertCountEqual([(kind, s.movie_no) for kind, s in self.w._format_shows(day, rows)],
                                      [("4DX", number), ("SCREENX", number)])
        self.s.add_subscriber("11", initial_movies=[DOOMSDAY_MOVIE_NO], initial_alert_mode="open")
        self.s.add_subscriber("12", initial_movies=[self.film], initial_alert_mode="open")
        self.s.add_subscriber("13", initial_movies=[], initial_alert_mode="open")
        self.s.set_movie_scope("13", "none")
        self.alert(dataclasses.replace(self.show, movie_no=DOOMSDAY_MOVIE_NO))
        self.step()
        self.step()
        self.assertCountEqual(self.targets(), [self.channel, self.cfg.telegram_chat_id, "11"])
        self.assertFalse(self.s.pending_deliveries())

    def test_channel_first_then_filtered_personal_and_no_replay_across_restart(self):
        self.s.add_subscriber("11", initial_movies=[self.film], initial_alert_mode="open")
        self.s.add_subscriber("12", initial_movies=["222"], initial_alert_mode="open")
        self.s.add_subscriber("13", initial_movies=[], initial_alert_mode="seats")
        self.s.add_subscriber("14", initial_movies=[], initial_alert_mode="open")
        self.s.set_show_day_selection("14", "weekend")
        self.alert(self.show, dataclasses.replace(self.show,start_time="18:20"))
        self.boot()
        self.alert(self.show, dataclasses.replace(self.show,start_time="18:20"))
        self.assertEqual([r["category"] for _,r in self.s.pending_deliveries()].count(ALERT_CHANNEL_OPEN), 1)
        self.step()
        self.assertEqual(self.targets(), [self.channel])
        text = self.w.telegram.send_message.call_args.args[0]
        self.assertIn("15:20",text)
        self.assertIn("18:20",text)
        self.step()
        self.assertEqual(self.targets()[1:], [self.cfg.telegram_chat_id, "11"])
        self.boot()
        self.alert()
        self.assertFalse(self.s.pending_deliveries())
        self.assertNotIn(self.channel, self.s.subscriber_ids())

    def test_no_personal_audience_channel_still_gets_opening_no_other_categories(self):
        self.s.set_alert_mode(self.cfg.telegram_chat_id, "seats")
        self.alert()
        self.w._broadcast_message("private notice", category="notice")
        self.assertEqual([(r["category"]) for _,r in self.s.pending_deliveries() if r["chat_id"]==self.channel],
                         [ALERT_CHANNEL_OPEN])
        self.s.queue_pending_delivery(self.channel,"private reply","reply")
        self.step()
        self.assertEqual(self.targets().count(self.channel),1)
        with self.assertRaises(TelegramError):
            self.w._send_or_queue_reply("direct", chat_id=self.channel)

    def test_compact_time_rows_in_channel_and_localized_dms(self):
        self.s.set_language(self.cfg.telegram_chat_id, "en")
        pairs = [("08:30",477), ("12:00",471), ("15:30",449), ("19:00",359), ("25:00",None)]
        self.alert(*(dataclasses.replace(self.show, date="2026-12-03", start_time=clock,
                     remaining_seats=count, total_seats=624) for clock,count in pairs))
        self.step()
        self.step()
        self.assertEqual(self.targets(), [self.channel, self.cfg.telegram_chat_id])
        for call, suffix in zip(self.w.telegram.send_message.call_args_list, ("석", " seats")):
            text = call.args[0]
            self.assertEqual([line for line in text.splitlines() if line.startswith("• ")],
                             [f"• {clock} - {count if count is not None else '?'}/624{suffix}" for clock,count in pairs])
            self.assertIn("scnYmd=20261203", text)

    def test_channel_permission_loss_keeps_dms_and_preferences(self):
        self.alert()
        self.w.telegram.send_message.side_effect = TelegramError("forbidden", status_code=403)
        self.step()
        self.w.telegram.send_message.side_effect = None
        self.step()
        self.assertEqual(self.targets(), [self.channel,self.cfg.telegram_chat_id])
        self.assertTrue(self.s.is_subscribed(self.cfg.telegram_chat_id))
        self.assertFalse(self.s.pending_deliveries())

    def test_enabling_channel_does_not_backfill_older_openings_even_in_once_mode(self):
        self.s.mark_notified(self.show.notification_key(site_no=self.cfg.site_no,movie_no=self.cfg.movie_no), self.show)
        self.s.save()
        self.boot()
        self.w._delivery_worker_running = Mock(return_value=False)
        self.alert(self.show, dataclasses.replace(self.show,start_time="20:30"))
        self.assertEqual(self.targets(),[self.channel,self.cfg.telegram_chat_id])
        self.assertNotIn("15:20", self.w.telegram.send_message.call_args_list[0].args[0])
        self.assertIn("20:30", self.w.telegram.send_message.call_args_list[0].args[0])

    def test_real_transient_failure_releases_dms_but_local_deferral_does_not(self):
        self.alert()
        later = dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=10)
        self.w.telegram.send_message.side_effect = TelegramDeferred(later)
        self.step()
        self.step()
        self.assertEqual(self.targets(),[self.channel])
        [(key,_)] = [(k,r) for k,r in self.s.pending_deliveries() if r["category"] == ALERT_CHANNEL_OPEN]
        self.s.defer_pending_delivery(key,later-dt.timedelta(seconds=20))
        self.w.telegram.send_message.side_effect = TelegramError("transient", status_code=503)
        self.step()
        self.w.telegram.send_message.side_effect = None
        self.step()
        self.assertEqual(self.targets(), [self.channel,self.channel,self.cfg.telegram_chat_id])
        self.assertEqual([r["category"] for _,r in self.s.pending_deliveries()],[ALERT_CHANNEL_OPEN])

    def test_disabling_destination_drops_old_channel_copy_not_personal_copy(self):
        self.alert()
        self.cfg = dataclasses.replace(self.cfg,opening_channel_id="")
        self.boot()
        self.step()
        self.assertEqual(self.targets(),[self.cfg.telegram_chat_id])
        self.assertFalse(self.s.pending_deliveries())

    def test_legacy_state_only_standard_days_and_pending_copies_are_retired(self):
        number = DOOMSDAY_MOVIE_NO
        pin, both = "2026-12-16", "2026-12-17"
        self.cfg = dataclasses.replace(self.cfg, scan_mode="monthly", monthly_priority_date=dt.date.fromisoformat(pin),
                                       monthly_pin_movie_no=number, monthly_follow_movies=(self.film,))
        key = f"0013:{number}:{pin}"
        self.s.data["opening_watches"] = {key: {"opened": True, "neighbors_complete": True,
            "days": {number: {pin:True, both:True}, self.film:{both:True}}, "latest": {number:both, self.film:both}}}
        for day in (pin, both):
            session = dataclasses.replace(self.show, date=day, movie_no=number, regular_room="001")
            shows = [session]
            if day == both:
                shows.append(dataclasses.replace(session, regular_room=""))
            self.s.data["movie_sessions"][day] = {"sessions": [dataclasses.asdict(s) for s in shows]}
            for s in shows:
                self.s.mark_notified(s.notification_key(site_no="0013", movie_no=number), s)
        self.s.add_subscriber("11", initial_movies=[number], initial_alert_mode="open")
        self.s.add_subscriber("22", initial_movies=[self.film], initial_alert_mode="open")
        standard = "🎟️ CGV 예매 오픈 감지 [일반관]\nold"
        for chat, cat in ((self.channel, ALERT_CHANNEL_OPEN), ("11", "open")):
            self.s.queue_pending_delivery(chat, standard, cat, movie_no=number)
        self.s.queue_pending_delivery("22", "old debut IMAX", "open", movie_no=number)
        for r in self.s.data["pending_deliveries"].values():
            if r["chat_id"] == "22":
                r["doomsday_debut"] = True
        self.s.queue_pending_delivery("11", "IMAX", "open", movie_no=number)
        self.s.save()
        for _ in range(2):
            self.boot()
            self.assertEqual(self.s.observed_movie_dates(), {number:{both}, self.film:{both}})
            self.assertFalse(self.s.opening_progress()[0])
            self.assertFalse(self.s.data["movie_sessions"][pin]["sessions"])
            self.assertEqual(len(self.s.data["movie_sessions"][both]["sessions"]), 1)
            self.assertEqual(self.s.selected_movies("11"), (number,))
            self.assertFalse(any(r["text"] == standard for _,r in self.s.pending_deliveries()))
        self.step()
        self.assertEqual(self.targets(), ["11"])
        self.assertFalse(self.s.pending_deliveries())
