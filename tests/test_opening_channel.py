import dataclasses
import datetime as dt
import logging
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock

from test_watcher import make_config
from test_movies import row
from movie_features import DOOMSDAY_MOVIE_NO, localize_alert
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

    def doomsday_rooms(self):
        day = dt.date(2026, 12, 16)
        def standard(room, **extra):
            fields = dict(scnsNm=f"{room}관 [LASER]", scnsNo=f"{room:03d}", movkndDsplNm="2D",
                          scnYmd="20261216", rtctlScopCd="08")
            return row(DOOMSDAY_MOVIE_NO, "어벤져스: 둠스데이", **(fields | extra))
        payload = [standard(1), standard(1), standard(2), standard(3, movNo=self.film),
                   standard(4, siteNo="P013"), standard(5, exposcnsNm="SCREENX"),
                   standard(6, scnsNm="GOLD CLASS"), standard(7, scnsNm="", exposcnsNm=""),
                   standard(8, movkndDsplNm="4DX 2D"), standard(9, scnsNm="IMAX관", movkndDsplNm="IMAX 2D")]
        return list(self.w._extract_sessions({day: {"data":payload}}).values())

    def test_standard_only_for_doomsday_and_distinct_rooms_at_same_time(self):
        rooms = self.doomsday_rooms()
        self.assertEqual({s.regular_room for s in rooms}, {"", "001", "002"})
        self.assertEqual(len(rooms), 3)
        self.assertTrue(all(s.movie_no == DOOMSDAY_MOVIE_NO for s in rooms))
        self.s.add_subscriber("11", initial_movies=[DOOMSDAY_MOVIE_NO], initial_alert_mode="open")
        self.alert(*rooms)
        posts = [r["text"] for _,r in self.s.pending_deliveries() if r["category"] == ALERT_CHANNEL_OPEN]
        self.assertEqual(len(posts), 1)
        self.assertIn("[IMAX]", posts[0])
        self.assertNotIn("[LASER]", posts[0])
        standard = next(r["text"] for _, r in self.s.pending_deliveries()
                        if r["chat_id"] == "11" and "[일반관]" in r["text"])
        self.assertEqual(standard.count("14:30"), 2)
        self.assertIn("1관 [LASER]", standard)
        self.assertIn("2관 [LASER]", standard)
        self.assertIn("[Standard]", localize_alert(standard, "en"))
        self.assertIn("movNo="+DOOMSDAY_MOVIE_NO, standard)
        old_key = f"0013:{DOOMSDAY_MOVIE_NO}:2026-12-16:14:30"
        self.assertEqual(set(self.s.data["notified"]), {old_key, old_key+":regular:001", old_key+":regular:002"})
        self.boot()
        count = self.s.pending_delivery_count()
        self.alert(*reversed(rooms))
        self.assertEqual(self.s.pending_delivery_count(), count)

    def test_standard_personal_only_and_recheck_after_unfollow(self):
        # After an earlier debut, the ordinary explicit-follower policy resumes.
        standard = next(s for s in self.doomsday_rooms() if s.regular_room)
        self.alert(dataclasses.replace(standard, date="2026-12-15"))
        self.step()
        self.step()
        self.w.telegram.reset_mock()
        for chat in ("11","12","13","14"):
            self.s.add_subscriber(chat, initial_movies=[], initial_alert_mode="open")
        for chat in ("11","13","14"):
            self.assertTrue(self.s.select_movie(chat, DOOMSDAY_MOVIE_NO, True))
        self.s.set_show_day_selection("13","weekend")  # 12/16 is a Wednesday
        self.s.add_subscriber("15", initial_movies=[DOOMSDAY_MOVIE_NO], initial_alert_mode="seats")
        self.alert(*[s for s in self.doomsday_rooms() if s.regular_room])
        self.assertEqual({r["chat_id"] for _,r in self.s.pending_deliveries()}, {"11","14"})
        self.boot()
        self.s.select_movie("14", DOOMSDAY_MOVIE_NO, False)
        self.step()
        self.assertEqual(self.targets(), ["11"])
        self.assertFalse(self.s.pending_deliveries())

    def test_standard_debut_survives_restart_and_movie_changes_but_respects_opt_out(self):
        rooms = [s for s in self.doomsday_rooms() if s.regular_room]
        for chat, movies in (("11", []), ("12", [self.film]), ("13", [self.film, DOOMSDAY_MOVIE_NO]),
                             ("14", []), ("15", []), ("16", []), ("17", [])):
            self.s.add_subscriber(chat, initial_movies=movies, initial_alert_mode="open")
        self.s.set_show_day_selection("14", "weekend")
        self.s.set_alert_mode("15", "seats")
        self.w._observe_movies(dt.date(2026,12,16), rooms)
        self.boot()  # restart after observation but before committing the outbox
        self.alert(*rooms)
        marked = [r["chat_id"] for _, r in self.s.pending_deliveries() if r.get("doomsday_debut")]
        self.assertCountEqual(marked, [self.cfg.telegram_chat_id,"11","12","13","16","17"])
        self.assertTrue(self.s.select_movie("13", DOOMSDAY_MOVIE_NO, False))
        self.s.set_alert_mode("16", "seats")
        self.s.remove_subscriber("17")
        self.s.save()
        self.boot()
        self.alert(*rooms)
        self.step()
        self.step()
        self.assertCountEqual(self.targets(), [self.cfg.telegram_chat_id, "11", "12", "13"])
        self.assertEqual(self.s.selected_movies("12"), (self.film,))
        self.s.add_subscriber("18", initial_movies=[], initial_alert_mode="open")
        self.alert(dataclasses.replace(rooms[0], date="2026-12-17"))
        self.assertFalse(self.s.pending_deliveries())

    def test_imax_debut_when_both_formats_arrive_only_one_movie_selection_exception(self):
        rooms = self.doomsday_rooms()
        imax = next(s for s in rooms if not s.regular_room)
        self.s.add_subscriber("11", initial_movies=[self.film], initial_alert_mode="open")
        self.alert(self.show)
        self.assertFalse(any(r.get("doomsday_debut") for _,r in self.s.pending_deliveries()))
        self.alert(imax, *rooms[:2])
        copies = [r for _,r in self.s.pending_deliveries() if r.get("movie_no") == DOOMSDAY_MOVIE_NO]
        channel_posts = [r["text"] for r in copies if r["chat_id"] == self.channel]
        self.assertEqual(len(channel_posts), 1)
        self.assertIn("[IMAX]", channel_posts[0])
        self.assertEqual([("[IMAX]" in r["text"], r.get("doomsday_debut")) for r in copies if r["chat_id"] == "11"],
                         [(True, True)])
        self.s.prune_expired(dt.date(2026,12,30))
        self.s.save()
        self.boot()
        self.alert(dataclasses.replace(imax, date="2027-01-01"))
        later = [r for _,r in self.s.pending_deliveries() if r.get("show_date") == "2027-01-01"]
        self.assertNotIn("11", [r["chat_id"] for r in later])
        self.assertFalse(any(r.get("doomsday_debut") for r in later))

    def test_legacy_history_does_not_replay_a_debut(self):
        first = next(s for s in self.doomsday_rooms() if s.regular_room)
        self.s.add_subscriber("11", initial_movies=[self.film], initial_alert_mode="open")
        del self.s.data["yongsan_doomsday_debut_handled"]
        self.s.mark_notified(first.notification_key(site_no=self.cfg.site_no,movie_no=self.cfg.movie_no), first)
        self.s.save()
        self.boot()
        self.alert(dataclasses.replace(first, date="2026-12-17"))
        self.assertTrue(self.s.data["yongsan_doomsday_debut_handled"])
        self.assertFalse(self.s.pending_deliveries())

    def test_scope_mute_cancels_debut_even_if_unmuted_before_send_and_all_follows_later_standard(self):
        standard = next(s for s in self.doomsday_rooms() if s.regular_room)
        for chat in ("11","12","13","14"):
            self.s.add_subscriber(chat, initial_movies=[], initial_alert_mode="open")
        for chat, scope in (("11","all"), ("12","none"), ("14","all")):
            self.s.set_movie_scope(chat, scope)
        self.s.set_show_day_selection("14","weekend")
        self.alert(standard)
        def queued():
            return {r["chat_id"] for _,r in self.s.pending_deliveries() if r["category"] in {"open",ALERT_CHANNEL_OPEN}}
        self.assertEqual(queued(), {self.cfg.telegram_chat_id,"11","13"})
        self.s.queue_pending_delivery("11","status reply","reply")
        self.s.set_movie_scope("11","none")
        self.assertTrue(any(r["category"]=="reply" for _,r in self.s.pending_deliveries()))
        self.s.set_movie_scope("11","all")
        self.s.save()
        self.boot()
        self.assertEqual(queued(), {self.cfg.telegram_chat_id,"13"})
        while self.s.pending_deliveries():
            self.step()
        self.alert(dataclasses.replace(standard, date="2026-12-17"))
        self.assertEqual(queued(), {"11"})
        self.assertEqual(self.s.subscriber_breakdown()["movie_scopes"], {"default":2,"all":2,"none":1})
        self.assertIn("수신 안 함 — 1명", self.w._subscriber_stats_message(include_subscribers=False))
        self.s.set_alert_mode("11","seats")
        self.step()
        self.step()
        self.assertFalse(self.s.pending_deliveries())

    def test_debut_with_no_channel_works_on_imax_and_does_not_require_any_follower(self):
        self.cfg = dataclasses.replace(self.cfg, opening_channel_id="")
        self.boot()
        self.s.add_subscriber("11", initial_movies=[self.film], initial_alert_mode="open")
        imax = next(s for s in self.doomsday_rooms() if not s.regular_room)
        self.alert(imax)
        self.boot()
        self.step()
        self.assertCountEqual(self.targets(), [self.cfg.telegram_chat_id, "11"])
        self.alert(imax)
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

    def test_restored_old_doomsday_standard_channel_post_is_never_sent(self):
        rooms = self.doomsday_rooms()
        self.s.add_subscriber("11", initial_movies=[DOOMSDAY_MOVIE_NO], initial_alert_mode="open")
        self.alert(*rooms)
        standard = next(r["text"] for _, r in self.s.pending_deliveries()
                        if r["chat_id"] == "11" and "[일반관]" in r["text"])
        self.s.queue_pending_delivery(self.channel, standard, ALERT_CHANNEL_OPEN,
                                      show_date=rooms[0].date, movie_no=DOOMSDAY_MOVIE_NO)
        self.s.save()
        self.boot()
        for _ in range(6):
            self.step()
        self.assertFalse(self.s.pending_deliveries())
        sends = self.w.telegram.send_message.call_args_list
        self.assertFalse(any(c.kwargs["chat_id"] == self.channel and c.args[0] == standard for c in sends))
        self.assertTrue(any(c.kwargs["chat_id"] == self.channel and "[IMAX]" in c.args[0] for c in sends))
        self.assertTrue(any(c.kwargs["chat_id"] == "11" and c.args[0] == standard for c in sends))
