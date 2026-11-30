import dataclasses
import datetime as dt
import logging
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock

from test_watcher import make_config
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
