import datetime as dt
import dataclasses
import http.client
import json
import logging
import os
import re
import signal
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import urllib.parse
from zoneinfo import ZoneInfo
from movie_features import public_help

from watcher import (
    ALERT_MODE_ALL,
    ALERT_MODE_OPEN_ONLY,
    ALERT_MODE_SEATS_ONLY,
    ALERT_OPEN,
    ALERT_SEATS,
    ALERT_SEATS_SWEET,
    ALERT_SEATS_UNCLASSIFIED,
    ALERT_NOTICE,
    ALERT_SYSTEM,
    ADMIN_CGV_RESUME_COMMAND,
    ADMIN_COMMANDS,
    ADMIN_NOTICE_COMMAND,
    ADMIN_NOTICE_SEND_COMMAND,
    ADMIN_STATS_COMMAND,
    ADMIN_STATS_SUMMARY_COMMAND,
    FORWARD_MAX_CHARS,
    FORWARD_MAX_PER_HOUR,
    NOTICE_DRAFT_TTL_MINUTES,
    STATS_MAX_CHARS,
    SCAN_MODE_CURSOR,
    SCAN_MODE_FULL,
    MIN_SEATS_DEFAULT,
    SEAT_SELECTION_ALL,
    SEAT_SELECTION_SWEET,
    SHOW_DAY_ALL,
    SHOW_DAY_WEEKEND,
    STATE_VERSION,
    BookingSession,
    CgvClient,
    Config,
    CycleResult,
    FetchError,
    SeatSnapshot,
    StateStore,
    PENDING_DELIVERY_TTL_HOURS,
    TELEGRAM_POLL_BACKOFF_MAX_SECONDS,
    TelegramError,
    TimezoneFormatter,
    Watcher,
    _BroadcastRateLimiter,
    _available_seat_line,
    _available_seat_count,
    _sweet_seat_snapshot,
    booking_url_for_session,
    _seat_snapshot_changed,
    extract_seat_snapshot,
    extract_sessions,
    main,
    rate_limit_backoff_seconds,
    run_command_loop,
)


def _kst(day: dt.date, hour: int = 9, minute: int = 0) -> dt.datetime:
    """A fixed local timestamp so time-based suppression is deterministic."""
    return dt.datetime(
        day.year, day.month, day.day, hour, minute, tzinfo=ZoneInfo("Asia/Seoul")
    )


def make_config(project_dir: Path) -> Config:
    env_path = project_dir / ".env"
    env_path.write_text(
        "\n".join(
            [
                "TELEGRAM_BOT_TOKEN=123456:test-token",
                "TELEGRAM_CHAT_ID=987654",
                "DYNAMIC_DATE_WINDOW=false",
                "TARGET_START_DATE=2026-08-26",
                "TARGET_END_DATE=2026-08-26",
                "CGV_REQUEST_SPACING_SECONDS=0",
                "STRICT_IMAX_MATCH=true",
                "SUBSCRIPTIONS_ENABLED=false",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    return Config.from_env_file(env_path)


class ExtractSessionsTests(unittest.TestCase):
    def test_extracts_nested_imax_sessions_and_deduplicates(self):
        payload = {
            "data": {
                "movie": {"movNo": "30001323"},
                "screens": [
                    {
                        "spclScnsNm": "IMAX LASER 2D",
                        "scnsNm": "IMAX관",
                        "schedules": [
                            {
                                "scnYmd": "20260826",
                                "scnFrTm": "1430",
                                "scnToTm": "1710",
                                "schNo": "abc-1",
                            },
                            {
                                "scnYmd": "20260826",
                                "scnFrTm": "14:30",
                                "schNo": "abc-1",
                            },
                        ],
                    }
                ],
            }
        }
        sessions = extract_sessions(
            payload, requested_date=dt.date(2026, 8, 26), strict_imax_match=True
        )
        self.assertEqual(len(sessions), 1)
        self.assertEqual(sessions[0].date, "2026-08-26")
        self.assertEqual(sessions[0].start_time, "14:30")
        self.assertEqual(sessions[0].screen_name, "IMAX관")

    def test_filters_non_imax_session_in_strict_mode(self):
        payload = {
            "data": [
                {"screenName": "일반 2관", "startTime": "09:10"},
                {"screenName": "용산 IMAX", "startTime": "12:20"},
            ]
        }
        sessions = extract_sessions(
            payload, requested_date=dt.date(2026, 8, 27), strict_imax_match=True
        )
        self.assertEqual([item.start_time for item in sessions], ["12:20"])

    def test_accepts_configured_imax_code(self):
        payload = {
            "groups": [
                {
                    "specialScreenCode": "08",
                    "items": [{"playStartTime": "2355", "screenName": "20관"}],
                }
            ]
        }
        sessions = extract_sessions(
            payload,
            requested_date=dt.date(2026, 9, 8),
            code_values=("08",),
            strict_imax_match=True,
        )
        self.assertEqual(len(sessions), 1)
        self.assertEqual(sessions[0].start_time, "23:55")

    def test_non_strict_mode_handles_omitted_format_label(self):
        payload = {"result": [{"scnFrTm": "0830", "scnYmd": "20260901"}]}
        sessions = extract_sessions(
            payload,
            requested_date=dt.date(2026, 9, 1),
            strict_imax_match=False,
        )
        self.assertEqual(len(sessions), 1)
        self.assertEqual(sessions[0].date, "2026-09-01")

    def test_extracts_cgv_schedule_ids_and_remaining_seats(self):
        payload = {
            "data": [
                {
                    "scnsNm": "IMAX관",
                    "scnYmd": "20260826",
                    "scnsrtTm": "1430",
                    "scnendTm": "1710",
                    "scnsNo": "13",
                    "scnSseq": "4",
                    "frSeatCnt": "182",
                    "stcnt": "624",
                }
            ]
        }
        sessions = extract_sessions(
            payload, requested_date=dt.date(2026, 8, 26), strict_imax_match=True
        )
        self.assertEqual(len(sessions), 1)
        self.assertEqual(sessions[0].screen_no, "13")
        self.assertEqual(sessions[0].screen_sequence, "4")
        self.assertEqual(sessions[0].remaining_seats, 182)
        self.assertEqual(sessions[0].total_seats, 624)


class SeatSnapshotTests(unittest.TestCase):
    def test_alertable_requires_matching_counts_and_complete_row_labels(self):
        complete = SeatSnapshot(
            total=2,
            usable=2,
            mapped_total=2,
            available_rows=("B",),
        )
        missing_rows = dataclasses.replace(complete, available_rows=None)
        count_mismatch = dataclasses.replace(complete, mapped_total=1)
        unclassified_six = SeatSnapshot(total=6)
        unclassified_seven = SeatSnapshot(total=7)
        sold_out = SeatSnapshot(total=0)

        self.assertTrue(complete.seat_map_complete)
        self.assertTrue(complete.alertable)
        self.assertFalse(missing_rows.alertable)
        self.assertFalse(count_mismatch.alertable)
        self.assertFalse(unclassified_six.alertable)
        self.assertTrue(unclassified_seven.alertable)
        self.assertTrue(unclassified_seven.uses_unclassified_fallback)
        self.assertFalse(sold_out.alertable)

    def test_counts_saleable_non_a_seats_without_using_sale_form_code(self):
        payload = {
            "data": {
                "items": [
                    {
                        "seats": [
                            {
                                "seatLocNo": "1",
                                "seatRowNm": "B",
                                "seatNo": "12",
                                "seatStusCd": "00",
                                "seatSaleYn": "Y",
                                "seatSalfrmCd": "01",
                            },
                            {
                                "seatLocNo": "2",
                                "seatRowNm": "A",
                                "seatNo": "1",
                                "seatStusCd": "00",
                                "seatSaleYn": "Y",
                                "seatSalfrmCd": "04",
                            },
                            {
                                "seatLocNo": "3",
                                "seatRowNm": "C",
                                "seatNo": "14",
                                "seatStusCd": "02",
                                "seatSaleYn": "Y",
                                "seatSalfrmCd": "01",
                            },
                        ]
                    }
                ]
            }
        }
        snapshot = extract_seat_snapshot(payload, scheduled_remaining=2)
        self.assertEqual(snapshot.usable, 1)
        self.assertEqual(snapshot.mapped_total, 2)
        self.assertEqual(snapshot.available_rows, ("A", "B"))
        self.assertEqual(snapshot.available_seats, (("B", "12"),))
        self.assertFalse(snapshot.row_a_only)

    def test_row_a_only_ignores_sale_form_code(self):
        seats = [
            {
                "seatLocNo": "W1",
                "seatRowNm": "A",
                "seatStusCd": "00",
                "seatSaleYn": "Y",
                "seatSalfrmCd": "04",
            }
        ]
        matching = extract_seat_snapshot(
            {"data": {"items": [{"seats": seats}]}}, scheduled_remaining=1
        )
        partial = extract_seat_snapshot(
            {"data": {"items": [{"seats": seats}]}}, scheduled_remaining=2
        )
        self.assertTrue(matching.row_a_only)
        self.assertFalse(partial.row_a_only)

    def test_row_a_only_requires_complete_matching_map(self):
        def seat(number, row):
            return {
                "seatLocNo": number,
                "seatRowNm": row,
                "seatStusCd": "00",
                "seatSaleYn": "Y",
                "seatSalfrmCd": "01",
            }

        only_a = extract_seat_snapshot(
            {"data": {"items": [{"seats": [seat("1", "A"), seat("2", "A열")]}]}},
            scheduled_remaining=2,
        )
        mixed_rows = extract_seat_snapshot(
            {"data": {"items": [{"seats": [seat("1", "A"), seat("2", "B")]}]}},
            scheduled_remaining=2,
        )
        missing_row = extract_seat_snapshot(
            {"data": {"items": [{"seats": [seat("1", "A"), seat("2", "")]}]}},
            scheduled_remaining=2,
        )
        count_mismatch = extract_seat_snapshot(
            {"data": {"items": [{"seats": [seat("1", "A"), seat("2", "A")]}]}},
            scheduled_remaining=3,
        )

        self.assertTrue(only_a.row_a_only)
        self.assertTrue(only_a.should_suppress)
        self.assertFalse(mixed_rows.row_a_only)
        self.assertFalse(missing_row.row_a_only)
        self.assertFalse(count_mismatch.row_a_only)

    def test_sale_form_code_does_not_override_the_actual_row(self):
        payload = {
            "data": {
                "seats": [
                    {
                        "seatLocNo": "A1",
                        "seatRowNm": "A",
                        "seatNo": "1",
                        "seatStusCd": "00",
                        "seatSaleYn": "Y",
                        "seatSalfrmCd": "01",
                    },
                    {
                        "seatLocNo": "W1",
                        "seatRowNm": "B",
                        "seatNo": "7",
                        "seatStusCd": "00",
                        "seatSaleYn": "Y",
                        "seatSalfrmCd": "04",
                    },
                ]
            }
        }

        snapshot = extract_seat_snapshot(payload, scheduled_remaining=2)

        self.assertEqual(snapshot.usable, 1)
        self.assertEqual(snapshot.available_rows, ("A", "B"))
        self.assertEqual(snapshot.available_seats, (("B", "7"),))
        self.assertFalse(snapshot.row_a_only)
        self.assertFalse(snapshot.should_suppress)

    def test_formats_rows_and_compacts_consecutive_seat_numbers(self):
        snapshot = SeatSnapshot(
            total=7,
            usable=6,
            mapped_total=7,
            available_rows=("A", "B", "C"),
            available_seats=(
                ("B", "1"),
                ("B", "2"),
                ("B", "3"),
                ("B", "5"),
                ("C", "10"),
                ("C", "11"),
            ),
        )

        self.assertEqual(
            _available_seat_line(snapshot),
            "A열 제외 잔여 좌석: B1~3, 5 / C10~11",
        )

    def test_keeps_row_information_when_seat_number_is_missing(self):
        payload = {
            "data": {
                "seats": [
                    {
                        "seatLocNo": "internal-1",
                        "seatRowNm": "B",
                        "seatStusCd": "00",
                        "seatSaleYn": "Y",
                    }
                ]
            }
        }

        snapshot = extract_seat_snapshot(payload, scheduled_remaining=1)

        self.assertTrue(snapshot.seat_map_complete)
        self.assertIsNone(snapshot.available_seats)
        self.assertEqual(
            _available_seat_line(snapshot),
            "A열 제외 잔여 좌석: B열 (좌석 번호 미확인)",
        )

    def test_summarizes_rows_when_seat_location_line_is_too_long(self):
        snapshot = SeatSnapshot(
            total=6,
            usable=6,
            mapped_total=6,
            available_rows=("B", "C"),
            available_seats=(
                ("B", "1"),
                ("B", "3"),
                ("B", "5"),
                ("C", "2"),
                ("C", "4"),
                ("C", "6"),
            ),
        )

        self.assertEqual(
            _available_seat_line(snapshot, max_chars=20),
            "A열 제외 잔여 좌석: B열 3석 / C열 3석 (좌석 번호가 많아 행별 수량으로 요약)",
        )

    def test_sweet_preset_combines_all_three_recommended_areas(self):
        locations = (
            ("F", "15"),
            ("F", "16"),
            ("G", "29"),
            ("G", "30"),
            ("H", "13"),
            ("I", "32"),
            ("J", "11"),
            ("K", "34"),
            ("L", "34"),
            ("L", "35"),
            ("M", "20"),
        )
        snapshot = SeatSnapshot(
            total=len(locations),
            usable=len(locations),
            mapped_total=len(locations),
            available_rows=tuple(sorted({row for row, _number in locations})),
            available_seats=locations,
        )

        sweet = _sweet_seat_snapshot(snapshot)

        self.assertIsNotNone(sweet)
        self.assertEqual(
            sweet.available_seats,
            (
                ("F", "16"),
                ("G", "29"),
                ("H", "13"),
                ("I", "32"),
                ("J", "11"),
                ("K", "34"),
                ("L", "34"),
            ),
        )


class StateStoreTests(unittest.TestCase):
    def test_persists_notification_keys(self):
        with tempfile.TemporaryDirectory() as temporary:
            state_path = Path(temporary) / "data" / "notified.json"
            store = StateStore(state_path)
            session = BookingSession(date="2026-08-26", start_time="14:30")
            key = session.notification_key(site_no="0013", movie_no="30001323")
            store.mark_notified(key, session)
            store.save()

            reloaded = StateStore(state_path)
            reloaded.load()
            self.assertTrue(reloaded.was_notified(key))
            parsed = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(parsed["notified"][key]["start_time"], "14:30")

    def test_persists_failed_schedule_dates_until_they_succeed(self):
        with tempfile.TemporaryDirectory() as temporary:
            state_path = Path(temporary) / "notified.json"
            failed_date = dt.date(2026, 9, 1)
            store = StateStore(state_path)

            self.assertTrue(store.note_schedule_failure(failed_date))
            store.save()

            reloaded = StateStore(state_path)
            reloaded.load()
            self.assertEqual(reloaded.failed_schedule_dates(), (failed_date,))
            self.assertTrue(reloaded.clear_schedule_failure(failed_date))
            self.assertEqual(reloaded.failed_schedule_dates(), ())

    def test_migrates_v1_state_and_persists_seat_snapshot(self):
        with tempfile.TemporaryDirectory() as temporary:
            state_path = Path(temporary) / "notified.json"
            state_path.write_text(
                json.dumps({"version": 1, "notified": {}}), encoding="utf-8"
            )
            store = StateStore(state_path)
            store.load()
            store.set_seat_snapshot(
                "session",
                SeatSnapshot(
                    total=5,
                    usable=3,
                    mapped_total=5,
                    available_rows=("A", "B"),
                    available_seats=(("B", "10"), ("B", "11"), ("B", "12")),
                ),
            )
            store.save()

            reloaded = StateStore(state_path)
            reloaded.load()
            self.assertEqual(reloaded.data["version"], STATE_VERSION)
            self.assertEqual(reloaded.seat_snapshot("session").usable, 3)
            self.assertEqual(
                reloaded.seat_snapshot("session").available_rows, ("A", "B")
            )
            self.assertEqual(
                reloaded.seat_snapshot("session").available_seats,
                (("B", "10"), ("B", "11"), ("B", "12")),
            )
            record = json.loads(state_path.read_text(encoding="utf-8"))["seat_counts"][
                "session"
            ]
            self.assertEqual(record["usable"], 3)
            self.assertEqual(
                record["available_seats"],
                [["B", "10"], ["B", "11"], ["B", "12"]],
            )
            self.assertNotIn("general", record)
            self.assertNotIn("accessible", record)

    def test_old_seat_breakdown_loads_without_guessing_usable_count(self):
        with tempfile.TemporaryDirectory() as temporary:
            state_path = Path(temporary) / "notified.json"
            state_path.write_text(
                json.dumps(
                    {
                        "version": 8,
                        "notified": {},
                        "seat_counts": {
                            "session": {
                                "total": 5,
                                "general": 3,
                                "accessible": 2,
                                "mapped_total": 5,
                                "available_rows": ["A", "B"],
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )

            store = StateStore(state_path)
            store.load()

            snapshot = store.seat_snapshot("session")
            self.assertEqual(snapshot.total, 5)
            self.assertIsNone(snapshot.usable)
            self.assertFalse(snapshot.seat_map_complete)

    def test_change_detection_compares_non_a_usable_count(self):
        previous = SeatSnapshot(
            total=5,
            usable=2,
            mapped_total=5,
            available_rows=("A", "B"),
            available_seats=(("B", "1"), ("B", "2")),
        )
        same = dataclasses.replace(previous)
        changed = dataclasses.replace(previous, usable=3)
        moved = dataclasses.replace(
            previous, available_seats=(("B", "1"), ("B", "3"))
        )

        self.assertFalse(_seat_snapshot_changed(previous, same))
        self.assertTrue(_seat_snapshot_changed(previous, changed))
        self.assertTrue(_seat_snapshot_changed(previous, moved))

    def test_subscriber_details_are_sorted_by_join_time(self):
        with tempfile.TemporaryDirectory() as temporary:
            store = StateStore(Path(temporary) / "notified.json")
            # Deliberately insert them in a different order from their dates.
            store.data["subscribers"] = {
                "late": {"subscribed_at": "2026-08-20T03:00:00+00:00"},
                "missing": {},
                "middle": {"subscribed_at": "2026-08-15T12:00:00+09:00"},
                "early": {"subscribed_at": "2026-08-01T00:00:00+00:00"},
            }

            self.assertEqual(
                tuple(record["chat_id"] for record in store.subscriber_details()),
                ("early", "middle", "late", "missing"),
            )

class StatePruningTests(unittest.TestCase):
    @staticmethod
    def _key(date_text: str, start_time: str = "14:30") -> str:
        return f"0013:30001323:{date_text}:{start_time}"

    def test_removes_past_shows_but_keeps_today_and_yesterday(self):
        with tempfile.TemporaryDirectory() as temporary:
            store = StateStore(Path(temporary) / "notified.json")
            today = dt.date(2026, 8, 13)
            for offset in (-5, -2, -1, 0, 3):
                key = self._key((today + dt.timedelta(days=offset)).isoformat())
                store.data["notified"][key] = {"date": None}
                store.set_seat_snapshot(key, SeatSnapshot(total=4))

            removed = store.prune_expired(today)

            # -5 and -2 fall before the one-day retention margin; both buckets.
            self.assertEqual(removed, 4)
            surviving = {
                key.split(":")[2] for key in store.data["notified"]
            }
            self.assertEqual(
                surviving,
                {"2026-08-12", "2026-08-13", "2026-08-16"},
            )
            self.assertEqual(len(store.data["seat_counts"]), 3)

    def test_keeps_records_whose_date_cannot_be_parsed(self):
        with tempfile.TemporaryDirectory() as temporary:
            store = StateStore(Path(temporary) / "notified.json")
            store.data["notified"]["legacy-key-without-date"] = {}
            store.data["notified"]["0013:30001323:not-a-date:14:30"] = {}

            self.assertEqual(store.prune_expired(dt.date(2026, 8, 13)), 0)
            self.assertEqual(len(store.data["notified"]), 2)

    def test_prefers_the_stored_date_field_over_the_key(self):
        with tempfile.TemporaryDirectory() as temporary:
            store = StateStore(Path(temporary) / "notified.json")
            # Key says a future date, the record says the show already played.
            store.data["notified"][self._key("2026-12-01")] = {"date": "2026-01-01"}

            self.assertEqual(store.prune_expired(dt.date(2026, 8, 13)), 1)
            self.assertEqual(store.data["notified"], {})


class AlertModeStateTests(unittest.TestCase):
    def test_defaults_to_all_and_persists_across_reload(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "notified.json"
            store = StateStore(path)
            store.add_subscriber("111", label="구독자", chat_type="private")

            self.assertEqual(store.alert_mode("111"), ALERT_MODE_ALL)
            self.assertTrue(store.set_alert_mode("111", ALERT_MODE_SEATS_ONLY))
            self.assertFalse(store.set_alert_mode("111", ALERT_MODE_SEATS_ONLY))
            store.save()

            reloaded = StateStore(path)
            reloaded.load()
            self.assertEqual(reloaded.alert_mode("111"), ALERT_MODE_SEATS_ONLY)

    def test_subscriber_stored_before_the_feature_falls_back_to_all(self):
        with tempfile.TemporaryDirectory() as temporary:
            store = StateStore(Path(temporary) / "notified.json")
            store.data["subscribers"]["999"] = {"subscribed_at": "2026-01-01T00:00:00"}

            self.assertEqual(store.alert_mode("999"), ALERT_MODE_ALL)
            self.assertIn("999", store.subscriber_ids_for(ALERT_OPEN))
            self.assertIn("999", store.subscriber_ids_for(ALERT_SEATS))

    def test_routes_each_category_to_the_opted_in_subscribers(self):
        with tempfile.TemporaryDirectory() as temporary:
            store = StateStore(Path(temporary) / "notified.json")
            for chat_id, mode in (
                ("1", ALERT_MODE_ALL),
                ("2", ALERT_MODE_OPEN_ONLY),
                ("3", ALERT_MODE_SEATS_ONLY),
            ):
                store.add_subscriber(chat_id)
                store.set_alert_mode(chat_id, mode)

            self.assertEqual(store.subscriber_ids_for(ALERT_OPEN), ("1", "2"))
            self.assertEqual(store.subscriber_ids_for(ALERT_SEATS), ("1", "3"))
            # Fetch failures are routed by the watcher to the operator, so
            # the subscriber list has nobody for them.
            self.assertEqual(store.subscriber_ids_for(ALERT_SYSTEM), ())

    def test_subscriber_stored_before_the_feature_accepts_unclassified(self):
        with tempfile.TemporaryDirectory() as temporary:
            store = StateStore(Path(temporary) / "notified.json")
            store.data["subscribers"]["999"] = {"subscribed_at": "2026-01-01T00:00:00"}

            self.assertEqual(store.seat_selection("999"), SEAT_SELECTION_ALL)
            self.assertIn("999", store.subscriber_ids_for(ALERT_SEATS_UNCLASSIFIED))

    def test_rejects_an_unknown_mode(self):
        with tempfile.TemporaryDirectory() as temporary:
            store = StateStore(Path(temporary) / "notified.json")
            store.add_subscriber("1")
            with self.assertRaises(ValueError):
                store.set_alert_mode("1", "nope")

    def test_seat_selection_defaults_to_all_and_routes_sweet_separately(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "notified.json"
            store = StateStore(path)
            store.add_subscriber("all")
            store.add_subscriber("sweet")

            self.assertEqual(store.seat_selection("all"), SEAT_SELECTION_ALL)
            self.assertTrue(
                store.set_seat_selection("sweet", SEAT_SELECTION_SWEET)
            )
            self.assertEqual(store.subscriber_ids_for(ALERT_SEATS), ("all",))
            self.assertEqual(
                store.subscriber_ids_for(ALERT_SEATS_SWEET), ("sweet",)
            )
            self.assertEqual(
                store.subscriber_ids_for(ALERT_SEATS_UNCLASSIFIED), ("all",)
            )
            self.assertEqual(
                store.subscriber_ids_for(ALERT_OPEN), ("all", "sweet")
            )
            store.save()

            reloaded = StateStore(path)
            reloaded.load()
            self.assertEqual(
                reloaded.seat_selection("sweet"), SEAT_SELECTION_SWEET
            )

    def test_weekend_selection_filters_both_alerts_by_show_date(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "notified.json"
            store = StateStore(path)
            store.add_subscriber("all")
            store.add_subscriber("weekend")

            self.assertEqual(store.show_day_selection("weekend"), SHOW_DAY_ALL)
            self.assertTrue(
                store.set_show_day_selection("weekend", SHOW_DAY_WEEKEND)
            )
            self.assertFalse(
                store.set_show_day_selection("weekend", SHOW_DAY_WEEKEND)
            )

            # 2026-08-26 is Wednesday; 2026-08-29 is Saturday.
            for category in (ALERT_OPEN, ALERT_SEATS):
                self.assertEqual(
                    store.subscriber_ids_for(
                        category, show_date="2026-08-26"
                    ),
                    ("all",),
                )
            self.assertEqual(
                store.subscriber_ids_for(ALERT_OPEN, show_date="2026-08-29"),
                ("all", "weekend"),
            )
            # Announcements are not tied to a show date.
            self.assertEqual(
                store.subscriber_ids_for(ALERT_NOTICE), ("all", "weekend")
            )

            store.save()
            reloaded = StateStore(path)
            reloaded.load()
            self.assertEqual(
                reloaded.show_day_selection("weekend"), SHOW_DAY_WEEKEND
            )

    def test_subscriber_stored_before_show_day_feature_defaults_to_all_days(self):
        with tempfile.TemporaryDirectory() as temporary:
            store = StateStore(Path(temporary) / "notified.json")
            store.data["subscribers"]["999"] = {
                "subscribed_at": "2026-01-01T00:00:00"
            }

            self.assertEqual(store.show_day_selection("999"), SHOW_DAY_ALL)
            self.assertEqual(
                store.subscriber_ids_for(ALERT_OPEN, show_date="2026-08-26"),
                ("999",),
            )


class ScanPlanTests(unittest.TestCase):
    TODAY = dt.date(2026, 8, 13)

    def _watcher(self, temporary, **overrides):
        settings = {
            "dynamic_date_window": True,
            "target_window_days": 28,
            "scan_mode": SCAN_MODE_CURSOR,
            **overrides,
        }
        config = dataclasses.replace(make_config(Path(temporary)), **settings)
        logger = logging.getLogger(f"scan-plan-{id(self)}")
        logger.handlers = [logging.NullHandler()]
        return Watcher(config, logger=logger)

    def test_full_mode_always_requests_the_whole_window(self):
        with tempfile.TemporaryDirectory() as temporary:
            watcher = self._watcher(temporary, scan_mode=SCAN_MODE_FULL)
            watcher.state.advance_frontier(dt.date(2026, 8, 20))

            plan = watcher._plan_scan(self.TODAY)

            self.assertTrue(plan.full_scan)
            self.assertEqual(len(plan.dates), 28)

    def test_cursor_mode_sweeps_the_window_when_no_frontier_is_known(self):
        with tempfile.TemporaryDirectory() as temporary:
            watcher = self._watcher(temporary)

            plan = watcher._plan_scan(self.TODAY)

            self.assertTrue(plan.full_scan)
            self.assertEqual(len(plan.dates), 28)

    def test_cursor_mode_requests_open_range_plus_probe(self):
        with tempfile.TemporaryDirectory() as temporary:
            watcher = self._watcher(temporary)
            watcher.state.advance_frontier(dt.date(2026, 8, 20))
            watcher._cycle_index = 1

            plan = watcher._plan_scan(self.TODAY)

            self.assertFalse(plan.full_scan)
            self.assertEqual(plan.open_end, dt.date(2026, 8, 20))
            # The three-day new-opening probe comes before known open dates.
            self.assertEqual(
                plan.dates[:3],
                (
                    dt.date(2026, 8, 21),
                    dt.date(2026, 8, 22),
                    dt.date(2026, 8, 23),
                ),
            )
            self.assertEqual(plan.dates[3], self.TODAY)
            self.assertEqual(plan.dates[-1], dt.date(2026, 8, 20))
            self.assertEqual(len(plan.dates), 11)

    def test_failed_date_outside_cursor_is_retried_after_the_probe(self):
        with tempfile.TemporaryDirectory() as temporary:
            watcher = self._watcher(temporary)
            watcher.state.advance_frontier(dt.date(2026, 8, 20))
            watcher.state.note_schedule_failure(dt.date(2026, 9, 1))
            watcher._cycle_index = 1

            plan = watcher._plan_scan(self.TODAY)

            self.assertEqual(
                plan.dates[:4],
                (
                    dt.date(2026, 8, 21),
                    dt.date(2026, 8, 22),
                    dt.date(2026, 8, 23),
                    dt.date(2026, 9, 1),
                ),
            )

    def test_probe_stays_anchored_to_today_when_the_frontier_has_passed(self):
        with tempfile.TemporaryDirectory() as temporary:
            watcher = self._watcher(temporary)
            watcher.state.advance_frontier(dt.date(2026, 1, 1))
            watcher._cycle_index = 1

            plan = watcher._plan_scan(self.TODAY)

            self.assertFalse(plan.full_scan)
            self.assertEqual(plan.open_end, self.TODAY - dt.timedelta(days=1))
            self.assertEqual(plan.dates[0], self.TODAY)
            self.assertEqual(plan.dates[-1], dt.date(2026, 8, 15))

    def test_probe_is_clamped_to_the_window_end(self):
        with tempfile.TemporaryDirectory() as temporary:
            watcher = self._watcher(temporary)
            watcher.state.advance_frontier(dt.date(2026, 9, 9))
            watcher._cycle_index = 1

            plan = watcher._plan_scan(self.TODAY)

            self.assertEqual(plan.dates[0], self.TODAY)
            self.assertEqual(plan.dates[-1], dt.date(2026, 9, 9))
            self.assertEqual(len(plan.dates), 28)

    def test_a_full_scan_runs_every_configured_number_of_cycles(self):
        with tempfile.TemporaryDirectory() as temporary:
            watcher = self._watcher(temporary, full_scan_every_cycles=10)
            watcher.state.advance_frontier(dt.date(2026, 8, 20))

            full_scan_cycles = []
            for index in range(21):
                watcher._cycle_index = index
                if watcher._plan_scan(self.TODAY).full_scan:
                    full_scan_cycles.append(index)

            self.assertEqual(full_scan_cycles, [0, 10, 20])

    def test_frontier_only_moves_forward(self):
        with tempfile.TemporaryDirectory() as temporary:
            watcher = self._watcher(temporary)

            self.assertTrue(watcher.state.advance_frontier(dt.date(2026, 8, 20)))
            self.assertFalse(watcher.state.advance_frontier(dt.date(2026, 8, 15)))
            self.assertFalse(watcher.state.advance_frontier(dt.date(2026, 8, 20)))
            self.assertTrue(watcher.state.advance_frontier(dt.date(2026, 8, 21)))
            self.assertEqual(watcher.state.frontier_date, dt.date(2026, 8, 21))


class MinimumSeatsTests(unittest.TestCase):
    """The /count setting: how many seats must be on sale."""

    TODAY = dt.date(2026, 8, 26)

    @staticmethod
    def _snapshot(usable, *, rows=("A", "H"), seats=None):
        available = (
            seats
            if seats is not None
            else tuple(("H", str(i)) for i in range(1, usable + 1))
        )
        return SeatSnapshot(
            total=usable + 1,  # one A-row seat always sits unsold
            usable=usable,
            mapped_total=usable + 1,
            available_rows=rows,
            available_seats=available,
        )

    def test_available_count_ignores_row_a(self):
        # Four seats on sale, one of them in row A.
        self.assertEqual(_available_seat_count(self._snapshot(3)), 3)

    def test_available_count_is_zero_when_rows_cannot_be_read(self):
        # The schedule total counts row A, which is exactly what this
        # audience excluded, so an unreadable map confirms nothing.
        self.assertEqual(_available_seat_count(SeatSnapshot(total=11)), 0)

    def test_a_partly_read_map_counts_only_its_confirmed_non_a_seats(self):
        """Eight seats left, one confirmed outside row A.

        The other seven were not classified, so a two-seat subscriber must
        not be told this showing has a pair.
        """

        current = SeatSnapshot(
            total=8, usable=1, mapped_total=2, available_rows=("A", "H")
        )

        self.assertTrue(current.uses_unclassified_fallback)
        self.assertEqual(_available_seat_count(current), 1)

    def _watcher(self, temporary, **overrides):
        config = dataclasses.replace(
            make_config(Path(temporary)),
            target_start=self.TODAY,
            target_end=self.TODAY,
            **overrides,
        )
        logger = logging.getLogger(f"min-seats-{id(self)}")
        logger.handlers = [logging.NullHandler()]
        watcher = Watcher(config, logger=logger)
        watcher.state.remove_subscriber(config.telegram_chat_id)
        return watcher

    def test_default_is_no_threshold_at_all(self):
        with tempfile.TemporaryDirectory() as temporary:
            watcher = self._watcher(temporary)
            watcher.state.add_subscriber("any")

            self.assertEqual(watcher.state.min_seats("any"), MIN_SEATS_DEFAULT)
            # Even a seat count the bot could not read still reaches the
            # default audience; the setting must not silently narrow them.
            self.assertEqual(
                watcher.state.subscriber_ids_for(ALERT_SEATS, seats_available=0),
                ("any",),
            )

    def test_a_setting_saved_under_the_old_name_is_kept(self):
        with tempfile.TemporaryDirectory() as temporary:
            watcher = self._watcher(temporary)
            watcher.state.add_subscriber("pair")
            # What a subscriber's record looks like from before the field was
            # renamed. Losing it would silently widen their alerts.
            record = dict(watcher.state.data["subscribers"]["pair"])
            record.pop("min_seats", None)
            record["min_cancel"] = 2
            watcher.state.data["subscribers"]["pair"] = record

            self.assertEqual(watcher.state.min_seats("pair"), 2)
            self.assertFalse(watcher.state.set_min_seats("pair", 2))

            self.assertTrue(watcher.state.set_min_seats("pair", 1))
            self.assertNotIn(
                "min_cancel", watcher.state.data["subscribers"]["pair"]
            )
            self.assertEqual(watcher.state.min_seats("pair"), 1)

    def test_two_seat_minimum_filters_by_how_many_are_on_sale(self):
        with tempfile.TemporaryDirectory() as temporary:
            watcher = self._watcher(temporary)
            watcher.state.add_subscriber("any")
            watcher.state.add_subscriber("pair")
            self.assertTrue(watcher.state.set_min_seats("pair", 2))

            for available, expected in ((0, ("any",)), (1, ("any",)),
                                        (2, ("any", "pair")),
                                        (5, ("any", "pair"))):
                self.assertEqual(
                    watcher.state.subscriber_ids_for(
                        ALERT_SEATS, seats_available=available
                    ),
                    expected,
                    f"{available}석 남음",
                )

    def test_booking_open_alerts_ignore_the_minimum(self):
        with tempfile.TemporaryDirectory() as temporary:
            watcher = self._watcher(temporary)
            watcher.state.add_subscriber("pair")
            watcher.state.set_min_seats("pair", 2)

            # Detecting a newly opened showing is the bot's whole point, so no
            # seat-count setting may withhold it.
            self.assertEqual(
                watcher.state.subscriber_ids_for(ALERT_OPEN), ("pair",)
            )
            self.assertEqual(watcher.state.subscriber_ids_for(ALERT_SYSTEM), ())

    def _run_seat_levels(self, watcher, levels):
        usable = {"n": levels[0]}
        watcher.cgv.fetch_date = lambda _date: {
            "data": [
                {
                    "scnsNm": "IMAX관",
                    "scnYmd": self.TODAY.strftime("%Y%m%d"),
                    "scnsrtTm": "2330",
                    "scnsNo": "13",
                    "scnSseq": "4",
                    "frSeatCnt": usable["n"] + 1,
                    "stcnt": 200,
                }
            ]
        }
        watcher.cgv.fetch_seat_snapshot = lambda _session: self._snapshot(
            usable["n"]
        )
        sent = []
        watcher.telegram.send_message = lambda text, **kwargs: sent.append(
            (kwargs.get("chat_id"), text)
        )

        watcher.run_cycle()  # first sighting: booking-open alert
        watcher.run_cycle()  # baseline seat map
        received = []
        for count in levels[1:]:
            usable["n"] = count
            before = len(sent)
            watcher.run_cycle()
            received.append(sorted(chat for chat, _text in sent[before:]))
        return received

    def test_one_seat_left_skips_the_pair_subscriber(self):
        with tempfile.TemporaryDirectory() as temporary:
            with patch.object(
                Config, "local_now", return_value=_kst(self.TODAY)
            ):
                watcher = self._watcher(temporary)
                watcher.state.add_subscriber("any")
                watcher.state.add_subscriber("pair")
                watcher.state.set_min_seats("pair", 2)

                # 5석 -> 1석 -> 3석 -> 3석(변화 없음)
                received = self._run_seat_levels(watcher, [5, 1, 3, 3])

            self.assertEqual(
                received, [["any"], ["any", "pair"], ["any", "pair"]]
            )

    def test_a_sold_out_showing_reaches_nobody(self):
        with tempfile.TemporaryDirectory() as temporary:
            with patch.object(
                Config, "local_now", return_value=_kst(self.TODAY)
            ):
                watcher = self._watcher(temporary)
                watcher.state.add_subscriber("any")
                received = self._run_seat_levels(watcher, [5, 0, 0])

            self.assertEqual(received, [[], []])

    def test_sweet_subscribers_are_measured_inside_the_sweet_area(self):
        with tempfile.TemporaryDirectory() as temporary:
            watcher = self._watcher(temporary)
            watcher.state.add_subscriber("pair-sweet")
            watcher.state.set_seat_selection("pair-sweet", SEAT_SELECTION_SWEET)
            watcher.state.set_min_seats("pair-sweet", 2)

            # Three seats on sale, only one of them inside the sweet ranges.
            current = self._snapshot(
                3, seats=(("H", "20"), ("H", "1"), ("H", "2"))
            )
            sweet = _sweet_seat_snapshot(current)

            self.assertEqual(_available_seat_count(current), 3)
            self.assertEqual(_available_seat_count(sweet), 1)
            self.assertEqual(
                watcher.state.subscriber_ids_for(
                    ALERT_SEATS_SWEET,
                    seats_available=_available_seat_count(sweet),
                ),
                (),
            )

    def test_count_commands_change_report_and_persist_the_minimum(self):
        with tempfile.TemporaryDirectory() as temporary:
            config = dataclasses.replace(
                make_config(Path(temporary)), subscriptions_enabled=True
            )
            logger = logging.getLogger(f"count-cmd-{id(self)}")
            logger.handlers = [logging.NullHandler()]
            watcher = Watcher(config, logger=logger)
            replies = []

            def batch(update_id, text, chat_id=111222):
                return [
                    {
                        "update_id": update_id,
                        "message": {
                            "text": text,
                            "from": {"id": chat_id, "is_bot": False}, "chat": {"id": chat_id, "type": "private"},
                        },
                    }
                ]

            batches = [
                batch(1, "/count_2", chat_id=555),
                batch(2, "/start"),
                batch(3, "/count_2@YongsanBot"),
                batch(4, "/status"),
                batch(5, "/count_2"),
                batch(6, "/count"),
                batch(7, "/count 9"),
                batch(8, "/count_1"),
            ]
            watcher.telegram.get_updates = lambda **_kwargs: batches.pop(0)
            watcher.telegram.send_message = lambda text, **kwargs: replies.append(
                (kwargs.get("chat_id"), text)
            )

            watcher.sync_subscribers()
            self.assertIn("구독 중이 아닙니다", replies[-1][1])

            watcher.sync_subscribers()
            self.assertEqual(watcher.state.min_seats("111222"), MIN_SEATS_DEFAULT)
            # Seat-filter tests opt in; new public subscriptions are open-only.
            watcher.state.set_alert_mode("111222", ALERT_MODE_ALL)

            watcher.sync_subscribers()
            self.assertEqual(watcher.state.min_seats("111222"), 2)
            self.assertIn("2석 이상 남았을 때만", replies[-1][1])

            watcher.sync_subscribers()
            self.assertIn("예매 가능 최소 좌석: 2석 이상 남았을 때만", replies[-1][1])

            watcher.sync_subscribers()
            self.assertIn("이미 이렇게 설정", replies[-1][1])

            watcher.sync_subscribers()
            self.assertIn("현재 예매 가능 최소 좌석", replies[-1][1])

            watcher.sync_subscribers()
            self.assertIn("알 수 없는 좌석 수", replies[-1][1])
            self.assertEqual(watcher.state.min_seats("111222"), 2)

            watcher.sync_subscribers()
            self.assertEqual(watcher.state.min_seats("111222"), MIN_SEATS_DEFAULT)

            reloaded = StateStore(config.state_file)
            reloaded.load()
            self.assertEqual(
                reloaded.min_seats("111222"), MIN_SEATS_DEFAULT
            )


class SeatsOnSaleAlertTests(unittest.TestCase):
    """The alert reports what is bookable now, not what changed."""

    TODAY = dt.date(2026, 8, 26)
    KEY = "0013:30001323:2026-08-26:23:30"

    def _watcher(self, temporary, **overrides):
        config = dataclasses.replace(
            make_config(Path(temporary)),
            target_start=self.TODAY,
            target_end=self.TODAY,
            **overrides,
        )
        logger = logging.getLogger(f"on-sale-{id(self)}")
        logger.handlers = [logging.NullHandler()]
        watcher = Watcher(config, logger=logger)
        watcher.state.remove_subscriber(config.telegram_chat_id)
        watcher.state.add_subscriber("구독자")
        return watcher

    def _run(self, watcher, levels):
        """Walk a showing through seat counts; return alerts per cycle."""

        free = {"n": levels[0]}
        watcher.cgv.fetch_date = lambda _date: {
            "data": [
                {
                    "scnsNm": "IMAX관",
                    "scnYmd": self.TODAY.strftime("%Y%m%d"),
                    "scnsrtTm": "2330",
                    "scnsNo": "13",
                    "scnSseq": "4",
                    "frSeatCnt": free["n"],
                    "stcnt": 624,
                }
            ]
        }

        def seat(_session):
            seats = tuple(("B", str(i)) for i in range(1, free["n"] + 1))
            return SeatSnapshot(
                total=len(seats),
                usable=len(seats),
                mapped_total=len(seats),
                available_rows=("B",) if seats else (),
                available_seats=seats,
            )

        watcher.cgv.fetch_seat_snapshot = seat
        sent = []
        watcher.telegram.send_message = lambda text, **_kwargs: sent.append(text)

        per_cycle = []
        for count in levels:
            free["n"] = count
            before = len(sent)
            watcher.run_cycle()
            per_cycle.append(sent[before:])
        return per_cycle

    def test_an_unchanged_showing_is_announced_again_every_cycle(self):
        with tempfile.TemporaryDirectory() as temporary:
            with patch.object(
                Config, "local_now", return_value=_kst(self.TODAY)
            ):
                watcher = self._watcher(temporary)
                cycles = self._run(watcher, [3, 3, 3, 3])

            headers = [
                [text.splitlines()[0] for text in cycle] for cycle in cycles
            ]
            self.assertEqual(
                headers,
                [
                    ["🎟️ CGV 예매 오픈 감지"],
                    ["💺 CGV 예매 가능 좌석"],
                    ["💺 CGV 예매 가능 좌석"],
                    ["💺 CGV 예매 가능 좌석"],
                ],
            )

    def test_a_sold_out_showing_goes_quiet_and_speaks_up_again(self):
        with tempfile.TemporaryDirectory() as temporary:
            with patch.object(
                Config, "local_now", return_value=_kst(self.TODAY)
            ):
                watcher = self._watcher(temporary)
                # opened -> on sale -> sold out -> still sold out -> a
                # cancellation ticket appears
                cycles = self._run(watcher, [3, 3, 0, 0, 2])

            self.assertEqual([len(cycle) for cycle in cycles], [1, 1, 0, 0, 1])
            self.assertIn("잔여 좌석: 2/624석", cycles[4][0])

    def test_a_repeat_carries_no_previous_count(self):
        with tempfile.TemporaryDirectory() as temporary:
            with patch.object(
                Config, "local_now", return_value=_kst(self.TODAY)
            ):
                watcher = self._watcher(temporary)
                cycles = self._run(watcher, [5, 5, 4, 4])

            # The cycle the count moved contrasts with the old value; the
            # cycle after it has nothing to contrast with, so it says only
            # what is on sale.
            self.assertIn("잔여 좌석: 4/624석 (이전 5/624석)", cycles[2][0])
            self.assertIn("잔여 좌석: 4/624석\n", cycles[3][0])
            self.assertNotIn("이전", cycles[3][0])

    def test_the_repeat_interval_throttles_only_unchanged_showings(self):
        with tempfile.TemporaryDirectory() as temporary:
            with patch.object(
                Config, "local_now", return_value=_kst(self.TODAY)
            ):
                # The clock is pinned, so nothing is ever due again: every
                # repeat is throttled and only real movement gets through.
                watcher = self._watcher(temporary, seat_alert_repeat_minutes=30)
                cycles = self._run(watcher, [5, 5, 5, 4, 4])

            self.assertEqual([len(cycle) for cycle in cycles], [1, 1, 0, 1, 0])
            self.assertIn("예매 오픈 감지", cycles[0][0])
            self.assertIn("4/624석 (이전 5/624석)", cycles[3][0])


class BookingOpenWithoutSeatDetailTests(unittest.TestCase):
    """Booking-open alerts ship on the schedule response alone."""

    TODAY = dt.date(2026, 8, 26)
    KEY = "0013:30001323:2026-08-26:14:30"
    # Two sweet seats (J11~34), two ordinary ones, one in row A.
    SEATS = [("A", "5"), ("B", "10"), ("C", "11"), ("J", "20"), ("J", "21")]

    def _watcher(self, temporary):
        config = dataclasses.replace(
            make_config(Path(temporary)),
            target_start=self.TODAY,
            target_end=self.TODAY,
        )
        logger = logging.getLogger(f"open-fast-{id(self)}")
        logger.handlers = [logging.NullHandler()]
        watcher = Watcher(config, logger=logger)
        watcher.state.remove_subscriber(config.telegram_chat_id)
        for who in ("기본", "명당", "2매이상"):
            watcher.state.add_subscriber(who)
        watcher.state.set_seat_selection("명당", SEAT_SELECTION_SWEET)
        watcher.state.set_min_seats("2매이상", 2)
        return watcher

    def _wire(self, watcher, sold):
        """Sell seats off the front of SEATS; return the request/alert logs."""

        def free_seats():
            return tuple(self.SEATS[sold["n"]:])

        watcher.cgv.fetch_date = lambda _date: {
            "data": [
                {
                    "scnsNm": "IMAX관",
                    "scnYmd": self.TODAY.strftime("%Y%m%d"),
                    "scnsrtTm": "1430",
                    "scnsNo": "13",
                    "scnSseq": "4",
                    "frSeatCnt": len(free_seats()),
                    "stcnt": 624,
                }
            ]
        }
        seat_requests = []

        def fetch_seat(session):
            seat_requests.append(session.start_time)
            seats = free_seats()
            non_a = tuple(seat for seat in seats if seat[0] != "A")
            return SeatSnapshot(
                total=len(seats),
                usable=len(non_a),
                mapped_total=len(seats),
                available_rows=tuple(sorted({row for row, _ in seats})),
                available_seats=non_a,
            )

        watcher.cgv.fetch_seat_snapshot = fetch_seat
        sent = []
        watcher.telegram.send_message = lambda text, **kwargs: sent.append(
            (kwargs.get("chat_id"), text)
        )
        return seat_requests, sent

    def test_the_opening_cycle_makes_no_seat_request(self):
        with tempfile.TemporaryDirectory() as temporary:
            with patch.object(
                Config, "local_now", return_value=_kst(self.TODAY)
            ):
                watcher = self._watcher(temporary)
                seat_requests, sent = self._wire(watcher, {"n": 0})
                result = watcher.run_cycle()

            self.assertEqual(seat_requests, [])
            self.assertEqual(result.new_sessions, 1)
            self.assertEqual(
                sorted(chat for chat, _text in sent),
                ["2매이상", "기본", "명당"],
            )
            # /seat_sweet and /count_2 never withhold a booking-open alert.
            self.assertTrue(
                all("예매 오픈 감지" in text for _chat, text in sent)
            )

    def test_the_next_cycle_records_the_baseline_and_announces_the_seats(self):
        with tempfile.TemporaryDirectory() as temporary:
            with patch.object(
                Config, "local_now", return_value=_kst(self.TODAY)
            ):
                watcher = self._watcher(temporary)
                seat_requests, sent = self._wire(watcher, {"n": 0})
                watcher.run_cycle()
                sent.clear()
                watcher.run_cycle()

                self.assertEqual(seat_requests, ["14:30"])
                stored = watcher.state.seat_snapshot(self.KEY)

            self.assertTrue(stored.seat_map_complete)
            self.assertEqual(stored.usable, 4)
            # The map it just read says seats are on sale, so every audience
            # hears about them.
            self.assertEqual(
                sorted(chat for chat, _text in sent),
                ["2매이상", "기본", "명당"],
            )

    def test_seat_alerts_are_normal_from_the_baseline_onward(self):
        with tempfile.TemporaryDirectory() as temporary:
            sold = {"n": 0}
            with patch.object(
                Config, "local_now", return_value=_kst(self.TODAY)
            ):
                watcher = self._watcher(temporary)
                seat_requests, sent = self._wire(watcher, sold)
                watcher.run_cycle()  # 예매 오픈
                watcher.run_cycle()  # 좌석표 기준선

                def cycle(sold_count):
                    sold["n"] = sold_count
                    sent.clear()
                    watcher.run_cycle()
                    return sorted(chat for chat, _text in sent)

                # A5, B10, C11 sell: five seats down to two.
                sale = cycle(3)
                # B10 and C11 come back: two ordinary seats freed at once.
                pair = cycle(1)
                pair_message = next(text for _chat, text in sent)
                # A5 comes back: the non-A count does not move.
                row_a = cycle(0)

            # Legacy all-seat audiences retain their on-sale policy. Sweet
            # seats J20/J21 never changed, so that audience hears nothing.
            self.assertEqual(sale, ["2매이상", "기본"])
            self.assertEqual(pair, ["2매이상", "기본"])
            self.assertEqual(row_a, ["2매이상", "기본"])
            self.assertIn("잔여 좌석: 4/624석 (이전 2/624석)", pair_message)
            self.assertIn("변동 좌석수: 2석 → 4석", pair_message)
            self.assertIn("좌석 번호: B10 / C11 / J20~21", pair_message)

    def test_a_sold_out_new_showing_is_announced_anyway(self):
        """A date and time never seen before is news even at zero seats.

        Withholding it would keep the showing off the announced list, and
        the cancellation alerts that follow only fire for showings on it.
        """

        with tempfile.TemporaryDirectory() as temporary:
            sold = {"n": len(self.SEATS)}
            with patch.object(
                Config, "local_now", return_value=_kst(self.TODAY)
            ):
                watcher = self._watcher(temporary)
                seat_requests, sent = self._wire(watcher, sold)
                result = watcher.run_cycle()
                announced = list(sent)
                requests_while_sold_out = list(seat_requests)

                # It is on the list now, so a returned ticket reaches everyone.
                sent.clear()
                sold["n"] = len(self.SEATS) - 2
                watcher.run_cycle()

            self.assertEqual(requests_while_sold_out, [])
            self.assertEqual(result.new_sessions, 1)
            self.assertEqual(len(announced), 3)
            self.assertRegex(announced[0][1], r"(?m)^• \d{2}:\d{2} - 0/624석$")
            self.assertEqual(
                sorted(chat for chat, _text in sent),
                ["2매이상", "기본", "명당"],
            )


class ForcedSeatRecheckTests(unittest.TestCase):
    """Seat maps re-read even when the schedule total did not move."""

    TODAY = dt.date(2026, 8, 26)

    def _watcher(self, temporary, **overrides):
        config = dataclasses.replace(make_config(Path(temporary)), **overrides)
        logger = logging.getLogger(f"forced-recheck-{id(self)}")
        logger.handlers = [logging.NullHandler()]
        return Watcher(config, logger=logger)

    def _forced_offsets(self, watcher, cycle, window=14):
        watcher._cycle_index = cycle
        return [
            offset
            for offset in range(window)
            if watcher._forces_seat_recheck(
                self.TODAY + dt.timedelta(days=offset), self.TODAY
            )
        ]

    def test_nearest_days_are_rechecked_every_cycle(self):
        with tempfile.TemporaryDirectory() as temporary:
            watcher = self._watcher(temporary)

            for cycle in range(10):
                self.assertEqual(
                    self._forced_offsets(watcher, cycle)[:2], [0, 1]
                )

    def test_rotation_covers_every_date_once_per_full_pass(self):
        with tempfile.TemporaryDirectory() as temporary:
            watcher = self._watcher(temporary)
            cycles = watcher.config.seat_recheck_rotate_cycles

            rotated = [
                offset
                for cycle in range(cycles)
                for offset in self._forced_offsets(watcher, cycle)
                if offset >= watcher.config.seat_recheck_always_days
            ]

            # One slice per cycle, and the whole rotation window exactly once.
            self.assertEqual(sorted(rotated), [2, 3, 4, 5, 6])

    def test_dates_beyond_the_rotation_window_are_never_forced(self):
        with tempfile.TemporaryDirectory() as temporary:
            watcher = self._watcher(temporary)

            forced = {
                offset
                for cycle in range(20)
                for offset in self._forced_offsets(watcher, cycle)
            }

            self.assertEqual(max(forced), watcher.config.seat_recheck_rotate_days - 1)

    def test_past_show_dates_are_never_forced(self):
        with tempfile.TemporaryDirectory() as temporary:
            watcher = self._watcher(temporary)

            for cycle in range(10):
                watcher._cycle_index = cycle
                self.assertFalse(
                    watcher._forces_seat_recheck(
                        self.TODAY - dt.timedelta(days=1), self.TODAY
                    )
                )

    def test_zero_length_windows_disable_the_forced_recheck(self):
        with tempfile.TemporaryDirectory() as temporary:
            watcher = self._watcher(
                temporary,
                seat_recheck_always_days=0,
                seat_recheck_rotate_days=0,
            )

            for cycle in range(10):
                self.assertEqual(self._forced_offsets(watcher, cycle), [])

    def _watcher_for_composition_change(self, temporary, **overrides):
        config = dataclasses.replace(
            make_config(Path(temporary)),
            target_start=self.TODAY,
            target_end=self.TODAY,
            **overrides,
        )
        logger = logging.getLogger(f"forced-recheck-run-{id(self)}")
        logger.handlers = [logging.NullHandler()]
        return Watcher(config, logger=logger)

    @staticmethod
    def _snapshot(usable):
        # Nine seats stay on sale; only the A-row share of them moves.
        return SeatSnapshot(
            total=9,
            usable=usable,
            mapped_total=9,
            available_rows=("A", "H"),
            available_seats=tuple(("H", str(i)) for i in range(1, usable + 1)),
        )

    def _run_composition_change(self, watcher):
        """Announce a showing, then move seats between A and H rows."""

        watcher.cgv.fetch_date = lambda _date: {
            "data": [
                {
                    "scnsNm": "IMAX관",
                    "scnYmd": self.TODAY.strftime("%Y%m%d"),
                    "scnsrtTm": "2330",
                    "scnsNo": "13",
                    "scnSseq": "4",
                    "frSeatCnt": 9,
                    "stcnt": 200,
                }
            ]
        }
        usable = {"count": 7}
        seat_requests = []

        def fetch_seat(_session):
            seat_requests.append(usable["count"])
            return self._snapshot(usable["count"])

        watcher.cgv.fetch_seat_snapshot = fetch_seat
        alerts = []
        watcher.telegram.send_message = lambda text, **_kwargs: alerts.append(text)

        watcher.run_cycle()  # booking-open alert, no seat request
        watcher.run_cycle()  # baseline seat map
        alerts.clear()
        seat_requests.clear()
        # The total stays at 9: an A-row seat sells while an H-row seat frees.
        usable["count"] = 8
        watcher.run_cycle()
        return seat_requests, alerts

    def test_composition_change_under_an_unchanged_total_is_detected(self):
        with tempfile.TemporaryDirectory() as temporary:
            with patch.object(
                Config, "local_now", return_value=_kst(self.TODAY)
            ):
                watcher = self._watcher_for_composition_change(temporary)
                seat_requests, alerts = self._run_composition_change(watcher)

            self.assertEqual(seat_requests, [8])
            self.assertEqual(len(alerts), 1)
            self.assertIn("변동 좌석수: 7석 → 8석", alerts[0])

    def test_composition_change_is_missed_without_the_forced_recheck(self):
        with tempfile.TemporaryDirectory() as temporary:
            with patch.object(
                Config, "local_now", return_value=_kst(self.TODAY)
            ):
                watcher = self._watcher_for_composition_change(
                    temporary,
                    seat_recheck_always_days=0,
                    seat_recheck_rotate_days=0,
                )
                seat_requests, alerts = self._run_composition_change(watcher)

            # Documents why the forced re-check exists: the schedule total is
            # identical, so nothing asks CGV for the seat map again and the
            # alert that does go out still carries the stale seat list.
            self.assertEqual(seat_requests, [])
            self.assertEqual(len(alerts), 1)
            self.assertIn("변동 좌석수: 7석", alerts[0])


class ConfigTests(unittest.TestCase):
    def test_dynamic_window_is_today_plus_27_days(self):
        with tempfile.TemporaryDirectory() as temporary:
            project_dir = Path(temporary)
            env_path = project_dir / ".env"
            env_path.write_text(
                "\n".join(
                    [
                        "TELEGRAM_BOT_TOKEN=123456:test-token",
                        "TELEGRAM_CHAT_ID=987654",
                        "DYNAMIC_DATE_WINDOW=true",
                        "TARGET_WINDOW_DAYS=28",
                        "APP_TIMEZONE=Asia/Seoul",
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            config = Config.from_env_file(env_path)
            dates = config.target_dates(today=dt.date(2026, 8, 12))

            self.assertEqual(len(dates), 28)
            self.assertEqual(dates[0], dt.date(2026, 8, 12))
            self.assertEqual(dates[-1], dt.date(2026, 9, 8))

    def test_booking_url_preselects_movie_theater_and_date(self):
        with tempfile.TemporaryDirectory() as temporary:
            config = make_config(Path(temporary))
            session = BookingSession(date="2026-08-26", start_time="14:30")
            url = booking_url_for_session(session, config)
            query = dict(
                urllib.parse.parse_qsl(
                    urllib.parse.urlsplit(url).query, keep_blank_values=True
                )
            )

            self.assertEqual(query["coCd"], "A420")
            self.assertEqual(query["siteNo"], "0013")
            self.assertEqual(query["siteNm"], "용산아이파크몰")
            self.assertEqual(query["movNo"], "30001323")
            self.assertEqual(query["scnYmd"], "20260826")

    def test_booking_url_uses_the_configured_theater_name(self):
        with tempfile.TemporaryDirectory() as temporary:
            config = dataclasses.replace(
                make_config(Path(temporary)),
                site_no="0074",
                site_name="왕십리",
            )
            session = BookingSession(date="2026-08-26", start_time="14:30")
            url = booking_url_for_session(session, config)
            query = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))

            self.assertEqual(query["siteNo"], "0074")
            self.assertEqual(query["siteNm"], "왕십리")

    def test_railway_environment_works_without_dotenv_and_uses_volume(self):
        with tempfile.TemporaryDirectory() as temporary:
            project_dir = Path(temporary)
            volume_dir = project_dir / "railway-data"
            railway_values = {
                "TELEGRAM_BOT_TOKEN": "123456:railway-token",
                "TELEGRAM_CHAT_ID": "987654",
                "RAILWAY_VOLUME_MOUNT_PATH": str(volume_dir),
            }
            with patch.dict(os.environ, railway_values, clear=False):
                config = Config.from_env_file(project_dir / "missing.env")

            self.assertEqual(config.state_file, volume_dir.resolve() / "notified.json")
            self.assertEqual(config.log_file, volume_dir.resolve() / "watcher.log")

    def test_rate_limit_backoff_grows_and_caps_at_two_hours(self):
        with tempfile.TemporaryDirectory() as temporary:
            config = make_config(Path(temporary))

            self.assertEqual(rate_limit_backoff_seconds(config, 0), 120)
            self.assertEqual(rate_limit_backoff_seconds(config, 1), 1800)
            self.assertEqual(rate_limit_backoff_seconds(config, 2), 3600)
            self.assertEqual(rate_limit_backoff_seconds(config, 3), 7200)
            self.assertEqual(rate_limit_backoff_seconds(config, 4), 7200)

    def test_repeated_forbidden_cycles_wait_a_flat_backoff_without_escalating(self):
        with tempfile.TemporaryDirectory() as temporary:
            config = dataclasses.replace(
                make_config(Path(temporary)), dynamic_date_window=True
            )
            self.assertEqual(config.poll_interval_seconds, 120)
            # Default is a long, flat 30 minutes: a 403 judges the source
            # network, and polling every two minutes keeps that judgement warm.
            self.assertEqual(config.forbidden_backoff_seconds, 1800)
            for backoff, expected_starts in (
                (1800, [0.0, 1805.0, 3610.0, 5415.0]),
                (120, [0.0, 125.0, 250.0, 375.0]),
            ):
                with self.subTest(backoff=backoff):
                    self._assert_forbidden_cycle_starts(
                        dataclasses.replace(config, forbidden_backoff_seconds=backoff),
                        expected_starts,
                    )

    def _assert_forbidden_cycle_starts(self, config, expected_starts):
        now = [0.0]
        cycle_starts = []
        signal_handlers = {}

        def run_cycle():
            cycle_starts.append(now[0])
            now[0] += 5.0  # Time spent reading CGV is not cooldown time.
            if len(cycle_starts) == 4:
                signal_handlers[signal.SIGTERM](signal.SIGTERM, None)
                return CycleResult(1, 0, 0, 0)
            return CycleResult(0, 1, 0, 0, forbidden_requests=1)

        def advance(seconds):
            now[0] += seconds

        with (
            patch("watcher.Config.from_env_file", return_value=config),
            patch("watcher.configure_logging"),
            patch("watcher.Watcher") as factory,
            patch("watcher.signal.signal", side_effect=signal_handlers.__setitem__),
            patch("watcher.time.monotonic", side_effect=lambda: now[0]),
            patch("watcher.time.sleep", side_effect=advance),
        ):
            factory.return_value.run_cycle.side_effect = run_cycle
            self.assertEqual(main([]), 0)

        self.assertEqual(cycle_starts, expected_starts)
        factory.return_value.stop_delivery_worker.assert_called_once()


class LoggingTests(unittest.TestCase):
    def test_formats_railway_utc_timestamp_as_korean_time(self):
        formatter = TimezoneFormatter(
            "%(asctime)s %(levelname)s %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S %Z",
            timezone_name="Asia/Seoul",
        )
        record = logging.LogRecord(
            name="test",
            level=logging.INFO,
            pathname=__file__,
            lineno=1,
            msg="조회 완료",
            args=(),
            exc_info=None,
        )
        record.created = dt.datetime(
            2026, 8, 12, 15, 54, 36, tzinfo=dt.timezone.utc
        ).timestamp()

        self.assertEqual(
            formatter.format(record),
            "2026-08-13 00:54:36 KST INFO 조회 완료",
        )


class WatcherIntegrationTests(unittest.TestCase):
    def setUp(self):
        # Alert suppression now depends on the wall clock, so pin it well
        # before every show time these tests use.
        patcher = patch.object(
            Config, "local_now", return_value=_kst(dt.date(2026, 8, 13))
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_reports_schedule_rate_limit_for_adaptive_backoff(self):
        with tempfile.TemporaryDirectory() as temporary:
            config = dataclasses.replace(
                make_config(Path(temporary)), target_end=dt.date(2026, 8, 28)
            )
            logger = logging.getLogger(f"watcher-rate-limit-{id(self)}")
            logger.handlers = [logging.NullHandler()]
            watcher = Watcher(config, logger=logger, dry_run=True)

            attempted_dates = []

            def fail_with_rate_limit(show_date):
                attempted_dates.append(show_date)
                raise FetchError("CGV 응답 오류: HTTP 429")

            watcher.cgv.fetch_date = fail_with_rate_limit
            result = watcher.run_cycle()

            self.assertEqual(result.failed_dates, 1)
            self.assertEqual(result.rate_limited_requests, 1)
            self.assertEqual(result.schedule_skipped_dates, 2)
            self.assertEqual(attempted_dates, [dt.date(2026, 8, 26)])

    def test_stops_all_remaining_schedule_requests_after_first_forbidden(self):
        with tempfile.TemporaryDirectory() as temporary:
            config = dataclasses.replace(
                make_config(Path(temporary)), target_end=dt.date(2026, 8, 28)
            )
            logger = logging.getLogger(f"watcher-forbidden-{id(self)}")
            logger.handlers = [logging.NullHandler()]
            watcher = Watcher(config, logger=logger, dry_run=True)
            attempted_dates = []

            def fail_with_forbidden(show_date):
                attempted_dates.append(show_date)
                raise FetchError(
                    "CGV가 자동 조회를 차단했습니다(HTTP 403)."
                )

            watcher.cgv.fetch_date = fail_with_forbidden
            result = watcher.run_cycle()

            self.assertEqual(result.failed_dates, 1)
            self.assertEqual(result.forbidden_requests, 1)
            self.assertEqual(result.rate_limited_requests, 0)
            self.assertEqual(result.schedule_skipped_dates, 2)
            self.assertEqual(attempted_dates, [dt.date(2026, 8, 26)])

    def test_failed_schedule_date_is_saved_and_cleared_after_retry(self):
        with tempfile.TemporaryDirectory() as temporary:
            config = make_config(Path(temporary))
            logger = logging.getLogger(f"watcher-schedule-retry-{id(self)}")
            logger.handlers = [logging.NullHandler()]
            watcher = Watcher(config, logger=logger)
            watcher.telegram.send_message = lambda *_args, **_kwargs: None
            failed_date = dt.date(2026, 8, 26)

            watcher.cgv.fetch_date = lambda _date: (_ for _ in ()).throw(
                FetchError("일시적인 일정 오류")
            )
            first = watcher.run_cycle()

            self.assertEqual(first.failed_dates, 1)
            persisted = StateStore(config.state_file)
            persisted.load()
            self.assertEqual(persisted.failed_schedule_dates(), (failed_date,))

            watcher.cgv.fetch_date = lambda _date: {"data": []}
            second = watcher.run_cycle()

            self.assertEqual(second.failed_dates, 0)
            self.assertEqual(watcher.state.failed_schedule_dates(), ())

    def test_stops_remaining_seat_requests_after_first_rate_limit(self):
        with tempfile.TemporaryDirectory() as temporary:
            config = make_config(Path(temporary))
            logger = logging.getLogger(f"watcher-seat-rate-limit-{id(self)}")
            logger.handlers = [logging.NullHandler()]
            watcher = Watcher(config, logger=logger)
            watcher.telegram.send_message = lambda *_args, **_kwargs: None
            remaining = {"count": 2}
            watcher.cgv.fetch_date = lambda _date: {
                "data": [
                    {
                        "scnsNm": "IMAX관",
                        "scnYmd": "20260826",
                        "scnsrtTm": start_time,
                        "scnsNo": "13",
                        "scnSseq": sequence,
                        "frSeatCnt": remaining["count"],
                        "stcnt": 200,
                    }
                    for start_time, sequence in (
                        ("1000", "1"),
                        ("1400", "2"),
                        ("1800", "3"),
                    )
                ]
            }
            attempted_sessions = []

            def fail_first_seat_request(session):
                attempted_sessions.append(session.start_time)
                raise FetchError("CGV 응답 오류: HTTP 429")

            # Booking-open alerts make no seat requests, so the announcement
            # and the baseline read have to happen before the rate limit is
            # what the cycle runs into.
            watcher.cgv.fetch_seat_snapshot = lambda session: SeatSnapshot(
                total=session.remaining_seats,
                usable=session.remaining_seats,
                mapped_total=session.remaining_seats,
                available_rows=("B",),
            )
            watcher.run_cycle()
            watcher.run_cycle()
            remaining["count"] = 3
            watcher.cgv.fetch_seat_snapshot = fail_first_seat_request
            result = watcher.run_cycle()

            self.assertEqual(attempted_sessions, ["10:00"])
            self.assertEqual(result.rate_limited_requests, 0)
            self.assertEqual(result.seat_rate_limited_requests, 1)
            self.assertEqual(result.seat_detail_errors, 1)
            self.assertEqual(result.seat_detail_skipped, 2)

    def test_command_polling_backs_off_while_telegram_is_unreachable(self):
        with tempfile.TemporaryDirectory() as temporary:
            config = dataclasses.replace(
                make_config(Path(temporary)), subscriptions_enabled=True
            )
            logger = logging.getLogger(f"poll-backoff-{id(self)}")
            records = []

            class Capture(logging.Handler):
                def emit(self, record):
                    records.append((record.levelname, record.getMessage()))

            logger.handlers = [Capture()]
            logger.setLevel(logging.INFO)
            watcher = Watcher(config, logger=logger)
            watcher.telegram.send_message = lambda *_args, **_kwargs: None

            polls = {"count": 0}

            def get_updates(**_kwargs):
                polls["count"] += 1
                if polls["count"] <= 5:
                    raise TelegramError("Telegram 구독 명령 조회 오류: HTTP 502")
                return []

            watcher.telegram.get_updates = get_updates

            waits = []
            stop = threading.Event()

            def fake_wait(timeout=None):
                waits.append(timeout)
                if len(waits) >= 7:
                    stop.set()
                return stop.is_set()

            stop.wait = fake_wait
            run_command_loop(watcher, stop)

            # Doubling from the poll interval up to the ceiling, then straight
            # back to normal once Telegram answers again.
            self.assertEqual(waits, [4, 8, 16, 32, 60, 2, 2])
            self.assertLessEqual(max(waits), TELEGRAM_POLL_BACKOFF_MAX_SECONDS)
            # One line for the outage, one for the recovery — not one per poll.
            self.assertEqual(
                [level for level, _message in records], ["WARNING", "INFO"]
            )
            self.assertIn("연속 5회 실패 후 정상화", records[1][1])

    def test_a_failed_poll_leaves_the_update_offset_alone(self):
        with tempfile.TemporaryDirectory() as temporary:
            config = dataclasses.replace(
                make_config(Path(temporary)), subscriptions_enabled=True
            )
            logger = logging.getLogger(f"poll-offset-{id(self)}")
            logger.handlers = [logging.NullHandler()]
            watcher = Watcher(config, logger=logger)
            watcher.state.set_telegram_update_offset(41)
            watcher.telegram.get_updates = lambda **_kwargs: (
                _ for _ in ()
            ).throw(TelegramError("Telegram 구독 명령 조회 오류: HTTP 502"))

            self.assertFalse(watcher.sync_subscribers())
            # Telegram only drops an update once it is fetched with a higher
            # offset, so a failed poll must not consume anything.
            self.assertEqual(watcher.state.telegram_update_offset, 41)

    def test_start_and_stop_commands_persist_subscribers(self):
        with tempfile.TemporaryDirectory() as temporary:
            config = dataclasses.replace(
                make_config(Path(temporary)), subscriptions_enabled=True
            )
            logger = logging.getLogger(f"watcher-subscriptions-{id(self)}")
            logger.handlers = [logging.NullHandler()]
            watcher = Watcher(config, logger=logger)
            replies = []
            batches = [
                [
                    {
                        "update_id": 10,
                        "message": {
                            "text": "/start@YongsanBot",
                            "chat": {
                                "id": 111222,
                                "type": "private",
                                "first_name": "구독자",
                            },
                        },
                    }
                ],
                [
                    {
                        "update_id": 11,
                        "message": {
                            "text": "/stop",
                            "from": {"id": 111222, "is_bot": False}, "chat": {"id": 111222, "type": "private"},
                        },
                    }
                ],
            ]
            watcher.telegram.get_updates = lambda **_kwargs: batches.pop(0)
            watcher.telegram.send_message = (
                lambda text, **kwargs: replies.append((kwargs.get("chat_id"), text))
            )

            watcher.sync_subscribers()
            self.assertTrue(watcher.state.is_subscribed("111222"))
            self.assertIn("구독이 완료", replies[-1][1])
            self.assertEqual(watcher.state.telegram_update_offset, 11)

            watcher.sync_subscribers()
            self.assertFalse(watcher.state.is_subscribed("111222"))
            self.assertIn("구독을 해지", replies[-1][1])
            self.assertEqual(watcher.state.telegram_update_offset, 12)

            reloaded = StateStore(config.state_file)
            reloaded.load()
            self.assertFalse(reloaded.is_subscribed("111222"))
            self.assertTrue(reloaded.is_subscribed(config.telegram_chat_id))

    @staticmethod
    def _schedule_payload(remaining: int, show_date: str = "20260826") -> dict:
        return {
            "data": [
                {
                    "scnsNm": "IMAX관",
                    "scnYmd": show_date,
                    "scnsrtTm": "1430",
                    "scnsNo": "13",
                    "scnSseq": "4",
                    "frSeatCnt": remaining,
                    "stcnt": 200,
                }
            ]
        }

    def _watcher_with_three_alert_modes(self, temporary, name):
        config = make_config(Path(temporary))
        logger = logging.getLogger(f"watcher-{name}-{id(self)}")
        logger.handlers = [logging.NullHandler()]
        watcher = Watcher(config, logger=logger)
        watcher.state.remove_subscriber(config.telegram_chat_id)
        for chat_id, mode in (
            ("1", ALERT_MODE_OPEN_ONLY),
            ("2", ALERT_MODE_SEATS_ONLY),
            ("3", ALERT_MODE_ALL),
        ):
            watcher.state.add_subscriber(chat_id)
            watcher.state.set_alert_mode(chat_id, mode)
        return watcher

    def test_alert_mode_routes_open_and_seat_alerts_separately(self):
        with tempfile.TemporaryDirectory() as temporary:
            watcher = self._watcher_with_three_alert_modes(temporary, "alert-routing")
            remaining = {"count": 10}
            watcher.cgv.fetch_date = lambda _date: self._schedule_payload(
                remaining["count"]
            )
            watcher.cgv.fetch_seat_snapshot = lambda session: SeatSnapshot(
                total=session.remaining_seats,
                usable=session.remaining_seats - 2,
                mapped_total=session.remaining_seats,
                available_rows=("B",),
            )
            sent = []
            watcher.telegram.send_message = lambda text, **kwargs: sent.append(
                (kwargs.get("chat_id"), text)
            )

            first = watcher.run_cycle()
            self.assertEqual(first.new_sessions, 1)
            self.assertEqual({chat_id for chat_id, _ in sent}, {"1", "3"})
            self.assertIn("예매 오픈 감지", sent[0][1])

            sent.clear()
            remaining["count"] = 9
            second = watcher.run_cycle()
            self.assertEqual(second.seat_changes, 1)
            self.assertEqual({chat_id for chat_id, _ in sent}, {"2", "3"})
            self.assertIn("예매 가능 좌석", sent[0][1])

    def test_weekend_setting_reaches_open_and_seat_alert_call_sites(self):
        with tempfile.TemporaryDirectory() as temporary:
            config = make_config(Path(temporary))
            logger = logging.getLogger(f"watcher-weekend-routing-{id(self)}")
            logger.handlers = [logging.NullHandler()]
            watcher = Watcher(config, logger=logger)
            watcher.state.remove_subscriber(config.telegram_chat_id)
            watcher.state.add_subscriber("all")
            watcher.state.add_subscriber("weekend")
            watcher.state.set_show_day_selection("weekend", SHOW_DAY_WEEKEND)

            current = {"date": "20260826", "count": 10}
            watcher.cgv.fetch_date = lambda _date: self._schedule_payload(
                current["count"], current["date"]
            )
            watcher.cgv.fetch_seat_snapshot = lambda session: SeatSnapshot(
                total=session.remaining_seats,
                usable=session.remaining_seats,
                mapped_total=session.remaining_seats,
                available_rows=("B",),
                available_seats=tuple(
                    ("B", str(number))
                    for number in range(1, session.remaining_seats + 1)
                ),
            )
            sent = []
            watcher.telegram.send_message = lambda text, **kwargs: sent.append(
                (kwargs.get("chat_id"), text)
            )

            # Wednesday opening: the weekend-only subscriber is filtered out.
            watcher.run_cycle()
            self.assertEqual([chat_id for chat_id, _text in sent], ["all"])

            # Saturday opening: both subscribers receive it even though the
            # watcher itself is running on another day.
            sent.clear()
            current.update(date="20260829", count=10)
            watcher.run_cycle()
            self.assertEqual(
                {chat_id for chat_id, _text in sent}, {"all", "weekend"}
            )
            self.assertTrue(all("예매 오픈 감지" in text for _id, text in sent))

            # The same filter is carried into later availability alerts.
            sent.clear()
            current["count"] = 9
            watcher.run_cycle()
            self.assertEqual(
                {chat_id for chat_id, _text in sent}, {"all", "weekend"}
            )
            self.assertTrue(all("예매 가능 좌석" in text for _id, text in sent))

    def test_sweet_selection_filters_changes_but_not_new_openings(self):
        with tempfile.TemporaryDirectory() as temporary:
            config = make_config(Path(temporary))
            logger = logging.getLogger(f"watcher-sweet-routing-{id(self)}")
            logger.handlers = [logging.NullHandler()]
            watcher = Watcher(config, logger=logger)
            watcher.state.remove_subscriber(config.telegram_chat_id)
            watcher.state.add_subscriber("all")
            watcher.state.add_subscriber("sweet")
            watcher.state.set_seat_selection("sweet", SEAT_SELECTION_SWEET)
            seats = {("B", "1"), ("B", "5")}

            watcher.cgv.fetch_date = lambda _date: self._schedule_payload(len(seats))

            def snapshot(_session):
                locations = tuple(sorted(seats))
                return SeatSnapshot(
                    total=len(locations),
                    usable=len(locations),
                    mapped_total=len(locations),
                    available_rows=tuple(
                        sorted({row for row, _number in locations})
                    ),
                    available_seats=locations,
                )

            watcher.cgv.fetch_seat_snapshot = snapshot
            sent = []
            watcher.telegram.send_message = lambda text, **kwargs: sent.append(
                (kwargs.get("chat_id"), text)
            )

            first = watcher.run_cycle()
            self.assertEqual(first.new_sessions, 1)
            self.assertEqual({chat_id for chat_id, _text in sent}, {"all", "sweet"})
            self.assertTrue(all("예매 오픈 감지" in text for _chat_id, text in sent))

            # The open alert went out without reading seats, so the next
            # cycle is the first to know which seats these are. None of them
            # is a sweet seat, so only the whole-auditorium subscriber hears.
            sent.clear()
            watcher.run_cycle()
            self.assertEqual([chat_id for chat_id, _text in sent], ["all"])

            sent.clear()
            seats.add(("B", "2"))
            second = watcher.run_cycle()
            self.assertEqual(second.seat_changes, 1)
            self.assertEqual([chat_id for chat_id, _text in sent], ["all"])

            sent.clear()
            seats.add(("K", "21"))
            third = watcher.run_cycle()
            self.assertEqual(third.seat_changes, 1)
            self.assertEqual({chat_id for chat_id, _text in sent}, {"all", "sweet"})
            sweet_text = next(text for chat_id, text in sent if chat_id == "sweet")
            self.assertIn("변동 좌석수: 0석 → 1석", sweet_text)
            self.assertIn("좌석 번호: K21", sweet_text)
            self.assertNotIn("B1", sweet_text)

    def test_partial_open_delivery_retries_only_the_failed_subscriber(self):
        with tempfile.TemporaryDirectory() as temporary:
            # Throttle repeats so this exercises the retry queue rather than
            # the every-cycle availability alert.
            config = dataclasses.replace(
                make_config(Path(temporary)), seat_alert_repeat_minutes=60
            )
            logger = logging.getLogger(f"watcher-partial-send-{id(self)}")
            logger.handlers = [logging.NullHandler()]
            watcher = Watcher(config, logger=logger)
            watcher.state.remove_subscriber(config.telegram_chat_id)
            watcher.state.add_subscriber("ok")
            watcher.state.add_subscriber("retry")
            watcher.cgv.fetch_date = lambda _date: self._schedule_payload(10)
            watcher.cgv.fetch_seat_snapshot = lambda session: SeatSnapshot(
                total=session.remaining_seats,
                usable=session.remaining_seats,
                mapped_total=session.remaining_seats,
                available_rows=("B",),
                available_seats=tuple(
                    ("B", str(number))
                    for number in range(1, session.remaining_seats + 1)
                ),
            )

            attempts = []
            successful = []

            def first_send(text, **kwargs):
                chat_id = kwargs.get("chat_id")
                attempts.append(chat_id)
                if chat_id == "retry":
                    raise TelegramError("일시적인 테스트 오류")
                successful.append(chat_id)

            watcher.telegram.send_message = first_send
            first = watcher.run_cycle()
            self.assertEqual(first.new_sessions, 1)
            self.assertEqual(successful, ["ok"])
            self.assertEqual(len(watcher.state.pending_deliveries()), 1)

            # The failed-recipient queue survives a Railway restart.  The
            # showing sells out meanwhile, so nothing new competes with the
            # retry for this cycle's sends.
            restarted = Watcher(config, logger=logger)
            restarted.cgv.fetch_date = lambda _date: self._schedule_payload(0)
            restarted.cgv.fetch_seat_snapshot = watcher.cgv.fetch_seat_snapshot
            self.assertEqual(len(restarted.state.pending_deliveries()), 1)

            def recovered_send(text, **kwargs):
                chat_id = kwargs.get("chat_id")
                attempts.append(chat_id)
                successful.append(chat_id)

            restarted.telegram.send_message = recovered_send
            second = restarted.run_cycle()

            self.assertEqual(second.new_sessions, 0)
            self.assertEqual(attempts.count("ok"), 1)
            self.assertEqual(attempts.count("retry"), 2)
            self.assertEqual(successful, ["ok", "retry"])
            self.assertEqual(restarted.state.pending_deliveries(), ())

    def test_pending_retry_respects_a_later_weekend_setting(self):
        with tempfile.TemporaryDirectory() as temporary:
            config = make_config(Path(temporary))
            logger = logging.getLogger(f"watcher-weekend-retry-{id(self)}")
            logger.handlers = [logging.NullHandler()]
            watcher = Watcher(config, logger=logger)
            watcher.state.remove_subscriber(config.telegram_chat_id)
            watcher.state.add_subscriber("retry")
            watcher.state.queue_pending_delivery(
                "retry",
                "평일 회차 알림",
                ALERT_OPEN,
                show_date="2026-08-26",
            )
            watcher.state.set_show_day_selection("retry", SHOW_DAY_WEEKEND)
            sent = []
            watcher.telegram.send_message = lambda text, **kwargs: sent.append(
                (kwargs.get("chat_id"), text)
            )

            watcher._retry_pending_deliveries()

            self.assertEqual(sent, [])
            self.assertEqual(watcher.state.pending_deliveries(), ())

    def test_broadcasts_to_multiple_subscribers_concurrently(self):
        with tempfile.TemporaryDirectory() as temporary:
            config = make_config(Path(temporary))
            logger = logging.getLogger(f"watcher-parallel-send-{id(self)}")
            logger.handlers = [logging.NullHandler()]
            watcher = Watcher(config, logger=logger)
            watcher.state.remove_subscriber(config.telegram_chat_id)
            for chat_id in ("1", "2", "3", "4", "5", "6", "7", "8"):
                watcher.state.add_subscriber(chat_id)

            lock = threading.Lock()
            release = threading.Event()
            active = 0
            max_active = 0

            def blocked_send(_text, **_kwargs):
                nonlocal active, max_active
                with lock:
                    active += 1
                    max_active = max(max_active, active)
                    if active >= 8:
                        release.set()
                self.assertTrue(release.wait(timeout=1))
                with lock:
                    active -= 1

            watcher.telegram.send_message = blocked_send
            delivered, failed, total = watcher._broadcast_message(
                "test", category=ALERT_OPEN
            )

            self.assertGreaterEqual(max_active, 8)
            self.assertEqual((delivered, failed, total), (8, 0, 8))

    def test_broadcast_rate_limiter_keeps_free_api_headroom(self):
        now = [0.0]
        waits = []

        def sleep(seconds):
            waits.append(seconds)
            now[0] += seconds

        limiter = _BroadcastRateLimiter(
            2, clock=lambda: now[0], sleeper=sleep
        )
        limiter.wait()
        limiter.wait()
        limiter.wait()

        self.assertEqual(waits, [1.0])
        self.assertEqual(now[0], 1.0)

    def test_background_delivery_queue_does_not_block_the_caller_and_is_durable(self):
        with tempfile.TemporaryDirectory() as temporary:
            config = dataclasses.replace(
                make_config(Path(temporary)),
                telegram_broadcast_workers=1,
            )
            logger = logging.getLogger(f"watcher-outbox-{id(self)}")
            logger.handlers = [logging.NullHandler()]
            watcher = Watcher(config, logger=logger)
            entered = threading.Event()
            release = threading.Event()

            def blocked_send(_text, **_kwargs):
                entered.set()
                self.assertTrue(release.wait(timeout=2))

            watcher.telegram.send_message = blocked_send
            watcher.start_delivery_worker()
            try:
                accepted, failed, total = watcher._broadcast_message(
                    "new opening", category=ALERT_OPEN
                )
                self.assertEqual((accepted, failed, total), (1, 0, 1))
                self.assertTrue(entered.wait(timeout=1))

                # The sender is still blocked, but the alert already exists on
                # disk and the scanner-side call has returned.
                restored = StateStore(config.state_file)
                restored.load()
                self.assertEqual(restored.pending_delivery_count(), 1)
            finally:
                release.set()
                deadline = time.monotonic() + 2
                while (
                    watcher.state.pending_delivery_count()
                    and time.monotonic() < deadline
                ):
                    time.sleep(0.01)
                watcher.stop_delivery_worker(timeout=2)
            self.assertEqual(watcher.state.pending_delivery_count(), 0)

    def test_background_delivery_queue_prioritizes_new_openings(self):
        with tempfile.TemporaryDirectory() as temporary:
            config = dataclasses.replace(
                make_config(Path(temporary)),
                telegram_broadcast_workers=1,
            )
            logger = logging.getLogger(f"watcher-priority-outbox-{id(self)}")
            logger.handlers = [logging.NullHandler()]
            watcher = Watcher(config, logger=logger)
            chat_id = config.telegram_chat_id
            watcher.state.queue_pending_delivery(chat_id, "seat", ALERT_SEATS)
            watcher.state.queue_pending_delivery(chat_id, "open", ALERT_OPEN)
            watcher.state.save()
            sent = []
            watcher.telegram.send_message = lambda text, **_kwargs: sent.append(text)

            watcher.start_delivery_worker()
            try:
                deadline = time.monotonic() + 2
                while len(sent) < 2 and time.monotonic() < deadline:
                    time.sleep(0.01)
            finally:
                watcher.stop_delivery_worker(timeout=2)

            self.assertEqual(sent, ["open", "seat"])
            self.assertEqual(watcher.state.pending_delivery_count(), 0)

    def test_partial_seat_delivery_retries_without_repeating_for_others(self):
        with tempfile.TemporaryDirectory() as temporary:
            config = dataclasses.replace(
                make_config(Path(temporary)), seat_alert_repeat_minutes=60
            )
            logger = logging.getLogger(f"watcher-partial-seat-{id(self)}")
            logger.handlers = [logging.NullHandler()]
            watcher = Watcher(config, logger=logger)
            watcher.state.remove_subscriber(config.telegram_chat_id)
            watcher.state.add_subscriber("ok")
            watcher.state.add_subscriber("retry")
            remaining = {"count": 10}
            watcher.cgv.fetch_date = lambda _date: self._schedule_payload(
                remaining["count"]
            )
            watcher.cgv.fetch_seat_snapshot = lambda session: SeatSnapshot(
                total=session.remaining_seats,
                usable=session.remaining_seats,
                mapped_total=session.remaining_seats,
                available_rows=("B",),
            )
            watcher.telegram.send_message = lambda text, **kwargs: None
            watcher.run_cycle()

            attempts = []

            def partial_send(text, **kwargs):
                chat_id = kwargs.get("chat_id")
                attempts.append(chat_id)
                if chat_id == "retry":
                    raise TelegramError("일시적인 테스트 오류")

            remaining["count"] = 9
            watcher.telegram.send_message = partial_send
            changed = watcher.run_cycle()
            self.assertEqual(changed.seat_changes, 1)
            self.assertEqual(len(watcher.state.pending_deliveries()), 1)

            watcher.telegram.send_message = lambda text, **kwargs: attempts.append(
                kwargs.get("chat_id")
            )
            unchanged = watcher.run_cycle()

            self.assertEqual(unchanged.seat_changes, 0)
            self.assertEqual(attempts.count("ok"), 1)
            self.assertEqual(attempts.count("retry"), 2)
            self.assertEqual(watcher.state.pending_deliveries(), ())

    def test_open_alert_is_marked_notified_even_with_no_open_subscribers(self):
        with tempfile.TemporaryDirectory() as temporary:
            watcher = self._watcher_with_three_alert_modes(temporary, "no-open-subs")
            watcher.state.remove_subscriber("1")
            watcher.state.remove_subscriber("3")
            watcher.cgv.fetch_date = lambda _date: self._schedule_payload(10)
            watcher.cgv.fetch_seat_snapshot = lambda session: SeatSnapshot(
                total=session.remaining_seats,
                usable=session.remaining_seats - 2,
                mapped_total=session.remaining_seats,
                available_rows=("B",),
            )
            sent = []
            watcher.telegram.send_message = lambda text, **kwargs: sent.append(
                (kwargs.get("chat_id"), text)
            )

            # Only a seats-only subscriber remains, so the open alert has no
            # recipients.  It must still be recorded, or it would re-fire every
            # cycle forever once an "all" subscriber joins later.
            first = watcher.run_cycle()
            second = watcher.run_cycle()

            self.assertEqual(first.new_sessions, 1)
            self.assertEqual(second.new_sessions, 0)
            # The seats-only subscriber hears about the seats on sale, but
            # never about the opening itself.
            self.assertEqual([chat for chat, _text in sent], ["2"])
            self.assertIn("예매 가능 좌석", sent[0][1])

    def _watcher_with_two_seat_audiences(self, temporary, name):
        """Two seat subscribers: 'open-info' wants every seat, 'strict' only sweet ones."""

        config = make_config(Path(temporary))
        logger = logging.getLogger(f"watcher-{name}-{id(self)}")
        logger.handlers = [logging.NullHandler()]
        watcher = Watcher(config, logger=logger)
        watcher.state.remove_subscriber(config.telegram_chat_id)
        for chat_id in ("open-info", "strict"):
            watcher.state.add_subscriber(chat_id)
        watcher.state.set_seat_selection("strict", SEAT_SELECTION_SWEET)
        return watcher

    def test_unclassified_seat_change_is_recorded_with_no_recipients(self):
        with tempfile.TemporaryDirectory() as temporary:
            watcher = self._watcher_with_two_seat_audiences(temporary, "strict-only")
            watcher.state.remove_subscriber("open-info")
            remaining = {"count": 10}
            watcher.cgv.fetch_date = lambda _date: self._schedule_payload(
                remaining["count"]
            )
            watcher.cgv.fetch_seat_snapshot = lambda session: SeatSnapshot(
                total=session.remaining_seats
            )
            sent = []
            watcher.telegram.send_message = lambda text, **kwargs: sent.append(
                (kwargs.get("chat_id"), text)
            )

            watcher.run_cycle()
            sent.clear()
            remaining["count"] = 9
            second = watcher.run_cycle()
            third = watcher.run_cycle()

            # Nobody wants the alert, but the snapshot must still advance so the
            # same change is not re-evaluated every cycle forever.
            self.assertEqual(second.seat_changes, 1)
            self.assertEqual(third.seat_changes, 0)
            self.assertEqual(sent, [])

    def test_seat_selection_commands_change_and_report_sweet_preference(self):
        with tempfile.TemporaryDirectory() as temporary:
            config = dataclasses.replace(
                make_config(Path(temporary)), subscriptions_enabled=True
            )
            logger = logging.getLogger(f"watcher-seats-cmd-{id(self)}")
            logger.handlers = [logging.NullHandler()]
            watcher = Watcher(config, logger=logger)
            replies = []

            def batch(update_id, text, chat_id=111222):
                return [
                    {
                        "update_id": update_id,
                        "message": {
                            "text": text,
                            "from": {"id": chat_id, "is_bot": False}, "chat": {"id": chat_id, "type": "private"},
                        },
                    }
                ]

            batches = [
                batch(1, "/seat_sweet", chat_id=555),
                batch(2, "/start"),
                batch(3, "/seat_sweet@YongsanBot"),
                batch(4, "/status"),
                batch(5, "/seat_all"),
                batch(6, "/seat_all"),
                batch(7, "/seat"),
            ]
            watcher.telegram.get_updates = lambda **_kwargs: batches.pop(0)
            watcher.telegram.send_message = lambda text, **kwargs: replies.append(
                (kwargs.get("chat_id"), text)
            )

            watcher.sync_subscribers()
            self.assertIn("구독 중이 아닙니다", replies[-1][1])

            watcher.sync_subscribers()
            self.assertEqual(
                watcher.state.seat_selection("111222"), SEAT_SELECTION_ALL
            )

            watcher.state.set_alert_mode("111222", ALERT_MODE_ALL)

            watcher.sync_subscribers()
            self.assertEqual(
                watcher.state.seat_selection("111222"), SEAT_SELECTION_SWEET
            )
            self.assertIn("명당 좌석만", replies[-1][1])

            watcher.sync_subscribers()
            self.assertIn("잔여 좌석 대상: 명당 좌석만", replies[-1][1])

            watcher.sync_subscribers()
            self.assertEqual(
                watcher.state.seat_selection("111222"), SEAT_SELECTION_ALL
            )

            watcher.sync_subscribers()
            self.assertIn("이미 이렇게 설정", replies[-1][1])

            watcher.sync_subscribers()
            self.assertIn("현재 잔여 좌석 대상", replies[-1][1])
            self.assertEqual(
                watcher.state.seat_selection("111222"), SEAT_SELECTION_ALL
            )

            reloaded = StateStore(config.state_file)
            reloaded.load()
            self.assertEqual(
                reloaded.seat_selection("111222"), SEAT_SELECTION_ALL
            )

    def _cursor_watcher(self, temporary, name, **overrides):
        settings = {
            "dynamic_date_window": True,
            "target_window_days": 28,
            "scan_mode": SCAN_MODE_CURSOR,
            **overrides,
        }
        config = dataclasses.replace(make_config(Path(temporary)), **settings)
        logger = logging.getLogger(f"cursor-{name}-{id(self)}")
        logger.handlers = [logging.NullHandler()]
        watcher = Watcher(config, logger=logger)
        watcher.telegram.send_message = lambda text, **_kwargs: None
        watcher.cgv.fetch_seat_snapshot = lambda session: SeatSnapshot(
            total=session.remaining_seats,
            usable=session.remaining_seats - 2,
            mapped_total=session.remaining_seats,
            available_rows=("B",),
        )
        return watcher

    @staticmethod
    def _dated_payload(show_date):
        return {
            "data": [
                {
                    "scnsNm": "IMAX관",
                    "scnYmd": show_date.strftime("%Y%m%d"),
                    "scnsrtTm": "1430",
                    "scnsNo": "13",
                    "scnSseq": "4",
                    "frSeatCnt": 100,
                    "stcnt": 200,
                }
            ]
        }

    def test_cursor_scan_narrows_requests_and_expands_on_a_new_opening(self):
        today = dt.date(2026, 8, 13)
        with tempfile.TemporaryDirectory() as temporary:
            with patch.object(Config, "local_now", return_value=_kst(today)):
                watcher = self._cursor_watcher(temporary, "expansion")
                open_through = {"date": dt.date(2026, 8, 20)}
                requested = []

                def fetch(show_date):
                    requested.append(show_date)
                    if show_date <= open_through["date"]:
                        return self._dated_payload(show_date)
                    return {"data": []}

                watcher.cgv.fetch_date = fetch

                first = watcher.run_cycle()
                self.assertTrue(first.full_scan)
                self.assertEqual(first.requested_dates, 28)
                self.assertEqual(
                    watcher.state.frontier_date, dt.date(2026, 8, 20)
                )

                # Nothing new opened: the cursor asks for the open range plus a
                # three-day probe only.
                requested.clear()
                second = watcher.run_cycle()
                self.assertFalse(second.full_scan)
                self.assertEqual(second.requested_dates, 11)
                self.assertEqual(
                    requested[:3],
                    [
                        dt.date(2026, 8, 21),
                        dt.date(2026, 8, 22),
                        dt.date(2026, 8, 23),
                    ],
                )
                self.assertEqual(
                    requested[3:],
                    [
                        dt.date(2026, 8, 13),
                        dt.date(2026, 8, 14),
                        dt.date(2026, 8, 15),
                        dt.date(2026, 8, 16),
                        dt.date(2026, 8, 17),
                        dt.date(2026, 8, 18),
                        dt.date(2026, 8, 19),
                        dt.date(2026, 8, 20),
                    ],
                )

                # CGV opens further ahead; the probe catches it and the cycle
                # widens to find the new end of the open range.
                open_through["date"] = dt.date(2026, 8, 30)
                requested.clear()
                third = watcher.run_cycle()

                self.assertFalse(third.full_scan)
                self.assertGreater(third.requested_dates, 11)
                self.assertIn(dt.date(2026, 8, 30), requested)
                self.assertLess(
                    requested.index(dt.date(2026, 8, 24)),
                    requested.index(today),
                    "확장 신규 오픈 날짜가 기존 취소표 날짜보다 먼저여야 합니다",
                )
                self.assertEqual(
                    watcher.state.frontier_date, dt.date(2026, 8, 30)
                )

    def test_cursor_scan_detects_the_new_sessions_it_probes(self):
        today = dt.date(2026, 8, 13)
        with tempfile.TemporaryDirectory() as temporary:
            with patch.object(Config, "local_now", return_value=_kst(today)):
                watcher = self._cursor_watcher(temporary, "detect")
                open_through = {"date": dt.date(2026, 8, 20)}
                watcher.cgv.fetch_date = lambda show_date: (
                    self._dated_payload(show_date)
                    if show_date <= open_through["date"]
                    else {"data": []}
                )

                watcher.run_cycle()
                open_through["date"] = dt.date(2026, 8, 24)
                result = watcher.run_cycle()

                # 08-21 through 08-24 opened; all four must be reported.
                self.assertEqual(result.new_sessions, 4)

    def test_rate_limited_partial_scan_does_not_regress_the_frontier(self):
        today = dt.date(2026, 8, 13)
        with tempfile.TemporaryDirectory() as temporary:
            with patch.object(Config, "local_now", return_value=_kst(today)):
                watcher = self._cursor_watcher(temporary, "ratelimit")
                watcher.cgv.fetch_date = lambda show_date: (
                    self._dated_payload(show_date)
                    if show_date <= dt.date(2026, 8, 20)
                    else {"data": []}
                )
                watcher.run_cycle()
                self.assertEqual(
                    watcher.state.frontier_date, dt.date(2026, 8, 20)
                )

                # Every later request fails, so this cycle observes only 08-14.
                def limited(show_date):
                    if show_date > dt.date(2026, 8, 14):
                        raise FetchError("CGV 응답 오류: HTTP 429")
                    return self._dated_payload(show_date)

                watcher.cgv.fetch_date = limited
                result = watcher.run_cycle()

                self.assertGreater(result.rate_limited_requests, 0)
                self.assertEqual(
                    watcher.state.frontier_date, dt.date(2026, 8, 20)
                )

    def test_full_scan_mode_keeps_requesting_every_date(self):
        today = dt.date(2026, 8, 13)
        with tempfile.TemporaryDirectory() as temporary:
            with patch.object(Config, "local_now", return_value=_kst(today)):
                watcher = self._cursor_watcher(
                    temporary, "fullmode", scan_mode=SCAN_MODE_FULL
                )
                watcher.cgv.fetch_date = lambda show_date: (
                    self._dated_payload(show_date)
                    if show_date <= dt.date(2026, 8, 20)
                    else {"data": []}
                )

                for _ in range(3):
                    result = watcher.run_cycle()
                    self.assertTrue(result.full_scan)
                    self.assertEqual(result.requested_dates, 28)

    def test_frontier_survives_a_restart_and_keeps_the_cursor_narrow(self):
        today = dt.date(2026, 8, 13)
        with tempfile.TemporaryDirectory() as temporary:
            with patch.object(Config, "local_now", return_value=_kst(today)):
                watcher = self._cursor_watcher(temporary, "restart")
                watcher.cgv.fetch_date = lambda show_date: (
                    self._dated_payload(show_date)
                    if show_date <= dt.date(2026, 8, 20)
                    else {"data": []}
                )
                watcher.run_cycle()

                # A fresh process reads the frontier back from the state file,
                # so only the first cycle after a restart sweeps the window.
                restarted = self._cursor_watcher(temporary, "restart-2")
                restarted.cgv.fetch_date = watcher.cgv.fetch_date
                restarted._cycle_index = 1

                plan = restarted._plan_scan(today)
                self.assertFalse(plan.full_scan)
                self.assertEqual(len(plan.dates), 11)

    def _watcher_for_showtime(self, temporary, name, start_time, **overrides):
        """A watcher whose only session starts at ``start_time`` on 2026-08-13."""

        settings = {
            "dynamic_date_window": False,
            "target_start": dt.date(2026, 8, 13),
            "target_end": dt.date(2026, 8, 13),
            **overrides,
        }
        config = dataclasses.replace(make_config(Path(temporary)), **settings)
        logger = logging.getLogger(f"closed-{name}-{id(self)}")
        logger.handlers = [logging.NullHandler()]
        watcher = Watcher(config, logger=logger)
        remaining = {"count": 100}
        watcher.cgv.fetch_date = lambda _date: {
            "data": [
                {
                    "scnsNm": "IMAX관",
                    "scnYmd": "20260813",
                    "scnsrtTm": start_time,
                    "scnsNo": "13",
                    "scnSseq": "4",
                    "frSeatCnt": remaining["count"],
                    "stcnt": 200,
                }
            ]
        }
        watcher.cgv.fetch_seat_snapshot = lambda session: SeatSnapshot(
            total=session.remaining_seats,
            usable=session.remaining_seats - 2,
            mapped_total=session.remaining_seats,
            available_rows=("B",),
        )
        return watcher, remaining

    def test_seat_change_on_a_started_showing_is_not_alerted(self):
        now = _kst(dt.date(2026, 8, 13), hour=16)
        with tempfile.TemporaryDirectory() as temporary:
            with patch.object(Config, "local_now", return_value=now):
                # The 14:30 showing already started; CGV still reports it.
                watcher, remaining = self._watcher_for_showtime(
                    temporary, "past", "1430"
                )
                sent = []
                watcher.telegram.send_message = lambda text, **_k: sent.append(text)

                first = watcher.run_cycle()
                remaining["count"] = 99
                second = watcher.run_cycle()

                self.assertEqual(first.new_sessions, 0)
                self.assertEqual(first.suppressed_closed, 1)
                self.assertEqual(second.seat_changes, 0)
                self.assertEqual(sent, [])

    def test_seat_change_on_an_upcoming_showing_is_still_alerted(self):
        now = _kst(dt.date(2026, 8, 13), hour=16)
        with tempfile.TemporaryDirectory() as temporary:
            with patch.object(Config, "local_now", return_value=now):
                watcher, remaining = self._watcher_for_showtime(
                    temporary, "future", "1900"
                )
                sent = []
                watcher.telegram.send_message = lambda text, **_k: sent.append(text)

                first = watcher.run_cycle()
                remaining["count"] = 99
                second = watcher.run_cycle()

                self.assertEqual(first.new_sessions, 1)
                self.assertEqual(first.suppressed_closed, 0)
                self.assertEqual(second.seat_changes, 1)
                self.assertEqual(len(sent), 2)

    def test_booking_close_margin_suppresses_showings_about_to_start(self):
        now = _kst(dt.date(2026, 8, 13), hour=16)
        with tempfile.TemporaryDirectory() as temporary:
            with patch.object(Config, "local_now", return_value=now):
                # 16:20 is still ahead, but within a 30 minute close margin.
                watcher, _ = self._watcher_for_showtime(
                    temporary,
                    "margin",
                    "1620",
                    booking_close_margin_minutes=30,
                )
                watcher.telegram.send_message = lambda text, **_k: None

                result = watcher.run_cycle()

                self.assertEqual(result.suppressed_closed, 1)
                self.assertEqual(result.new_sessions, 0)

    def test_showing_starting_after_the_margin_is_kept(self):
        now = _kst(dt.date(2026, 8, 13), hour=16)
        with tempfile.TemporaryDirectory() as temporary:
            with patch.object(Config, "local_now", return_value=now):
                watcher, _ = self._watcher_for_showtime(
                    temporary,
                    "margin-keep",
                    "1640",
                    booking_close_margin_minutes=30,
                )
                watcher.telegram.send_message = lambda text, **_k: None

                result = watcher.run_cycle()

                self.assertEqual(result.suppressed_closed, 0)
                self.assertEqual(result.new_sessions, 1)

    def test_session_without_a_usable_start_time_is_never_suppressed(self):
        with tempfile.TemporaryDirectory() as temporary:
            config = make_config(Path(temporary))
            logger = logging.getLogger(f"closed-notime-{id(self)}")
            logger.handlers = [logging.NullHandler()]
            watcher = Watcher(config, logger=logger)
            session = BookingSession(date="2026-08-13", start_time="")

            bookable, closed = watcher._split_closed_sessions([session])

            self.assertEqual(bookable, [session])
            self.assertEqual(closed, [])

    def test_alerts_are_sent_during_the_scan_not_after_it(self):
        with tempfile.TemporaryDirectory() as temporary:
            config = dataclasses.replace(
                make_config(Path(temporary)),
                dynamic_date_window=True,
                target_window_days=3,
            )
            logger = logging.getLogger(f"watcher-interleave-{id(self)}")
            logger.handlers = [logging.NullHandler()]
            watcher = Watcher(config, logger=logger)

            events = []

            def fetch(show_date):
                events.append(("fetch", show_date.isoformat()))
                return {
                    "data": [
                        {
                            "scnsNm": "IMAX관",
                            "scnYmd": show_date.strftime("%Y%m%d"),
                            "scnsrtTm": "2200",
                            "scnsNo": "13",
                            "scnSseq": "4",
                            "frSeatCnt": 100,
                            "stcnt": 200,
                        }
                    ]
                }

            watcher.cgv.fetch_date = fetch
            watcher.cgv.fetch_seat_snapshot = lambda session: SeatSnapshot(
                total=session.remaining_seats,
                usable=session.remaining_seats - 2,
                mapped_total=session.remaining_seats,
                available_rows=("B",),
            )
            watcher.telegram.send_message = lambda text, **_kwargs: events.append(
                ("send", text)
            )

            result = watcher.run_cycle()

            self.assertEqual(result.new_sessions, 3)
            kinds = [kind for kind, _ in events]
            last_fetch = len(kinds) - 1 - kinds[::-1].index("fetch")
            first_send = kinds.index("send")
            # The delay between reading a seat count and sending it is only
            # small because the first date's alert goes out before the last
            # date is even requested.
            self.assertLess(first_send, last_fetch)
            self.assertEqual(
                events[0], ("fetch", dt.date(2026, 8, 13).isoformat())
            )
            self.assertEqual(events[1][0], "send")

    def test_new_open_alert_precedes_seat_change_on_the_same_date(self):
        with tempfile.TemporaryDirectory() as temporary:
            config = dataclasses.replace(
                make_config(Path(temporary)),
                dynamic_date_window=True,
                target_window_days=1,
            )
            logger = logging.getLogger(f"watcher-open-priority-{id(self)}")
            logger.handlers = [logging.NullHandler()]
            watcher = Watcher(config, logger=logger)
            phase = {"new_open": False}

            def fetch(show_date):
                sessions = [
                    {
                        "scnsNm": "IMAX관",
                        "scnYmd": show_date.strftime("%Y%m%d"),
                        "scnsrtTm": "1900",
                        "scnsNo": "13",
                        "scnSseq": "1",
                        "frSeatCnt": 9 if phase["new_open"] else 10,
                        "stcnt": 200,
                    }
                ]
                if phase["new_open"]:
                    sessions.append(
                        {
                            "scnsNm": "IMAX관",
                            "scnYmd": show_date.strftime("%Y%m%d"),
                            "scnsrtTm": "2000",
                            "scnsNo": "13",
                            "scnSseq": "2",
                            "frSeatCnt": 100,
                            "stcnt": 200,
                        }
                    )
                return {"data": sessions}

            watcher.cgv.fetch_date = fetch
            watcher.cgv.fetch_seat_snapshot = lambda session: SeatSnapshot(
                total=session.remaining_seats,
                usable=session.remaining_seats,
                mapped_total=session.remaining_seats,
                available_rows=("B",),
            )
            watcher.telegram.send_message = lambda text, **_kwargs: None
            watcher.run_cycle()

            sent = []
            phase["new_open"] = True
            watcher.telegram.send_message = lambda text, **_kwargs: sent.append(text)
            result = watcher.run_cycle()

            self.assertEqual(result.new_sessions, 1)
            self.assertEqual(result.seat_changes, 1)
            self.assertEqual(len(sent), 2)
            self.assertIn("예매 오픈 감지", sent[0])
            self.assertIn("예매 가능 좌석", sent[1])

    def test_seat_detail_runs_before_the_next_date_is_requested(self):
        with tempfile.TemporaryDirectory() as temporary:
            config = dataclasses.replace(
                make_config(Path(temporary)),
                target_start=dt.date(2026, 8, 26),
                target_end=dt.date(2026, 8, 27),
                scan_mode=SCAN_MODE_FULL,
            )
            logger = logging.getLogger(f"watcher-discovery-first-{id(self)}")
            logger.handlers = [logging.NullHandler()]
            watcher = Watcher(config, logger=logger)
            existing = BookingSession(
                date="2026-08-26",
                start_time="10:00",
                screen_name="IMAX관",
                screen_no="13",
                screen_sequence="1",
                remaining_seats=101,
                total_seats=624,
            )
            existing_key = existing.notification_key(
                site_no=config.site_no, movie_no=config.movie_no
            )
            watcher.state.mark_notified(existing_key, existing)
            watcher.state.set_seat_snapshot(
                existing_key,
                SeatSnapshot(
                    total=101,
                    usable=101,
                    mapped_total=101,
                    available_rows=("B",),
                ),
            )

            events = []

            def fetch_date(show_date):
                events.append(f"schedule:{show_date.isoformat()}")
                if show_date == dt.date(2026, 8, 26):
                    return {
                        "data": [
                            {
                                "scnsNm": "IMAX관",
                                "scnYmd": "20260826",
                                "scnsrtTm": "1000",
                                "scnsNo": "13",
                                "scnSseq": "1",
                                "frSeatCnt": 100,
                                "stcnt": 624,
                            }
                        ]
                    }
                return {"data": []}

            watcher.cgv.fetch_date = fetch_date

            def fetch_seats(session):
                events.append(f"seats:{session.date}")
                return SeatSnapshot(
                    total=100,
                    usable=100,
                    mapped_total=100,
                    available_rows=("B",),
                )

            watcher.cgv.fetch_seat_snapshot = fetch_seats
            watcher._broadcast_message = lambda *_args, **_kwargs: (1, 0, 1)

            watcher.run_cycle()

            # A cancellation ticket is worth little by the time the rest of
            # the window has been swept, so each date closes out where it is
            # read rather than queueing its seat detail for the end.
            self.assertLess(
                events.index("seats:2026-08-26"),
                events.index("schedule:2026-08-27"),
            )

    def test_probe_dates_are_still_requested_before_anything_else(self):
        today = dt.date(2026, 8, 13)
        with tempfile.TemporaryDirectory() as temporary:
            config = dataclasses.replace(
                make_config(Path(temporary)),
                dynamic_date_window=True,
                target_window_days=28,
                scan_mode=SCAN_MODE_CURSOR,
            )
            logger = logging.getLogger(f"watcher-probe-first-{id(self)}")
            logger.handlers = [logging.NullHandler()]
            with patch.object(Config, "local_now", return_value=_kst(today)):
                watcher = Watcher(config, logger=logger)
                watcher.state.advance_frontier(dt.date(2026, 8, 20))
                watcher._cycle_index = 1
                requested = []
                watcher.cgv.fetch_date = lambda show_date: (
                    requested.append(show_date), {"data": []}
                )[1]
                watcher.telegram.send_message = lambda text, **_kwargs: None

                watcher.run_cycle()

            # Seat detail moved inline, but discovering a new opening still
            # comes first: the three probe dates lead the cycle.
            self.assertEqual(
                requested[:3],
                [dt.date(2026, 8, 21), dt.date(2026, 8, 22), dt.date(2026, 8, 23)],
            )
            self.assertEqual(requested[3], today)

    def _cursor_walk_watcher(self, temporary, name, open_through):
        config = dataclasses.replace(
            make_config(Path(temporary)),
            dynamic_date_window=True,
            target_window_days=28,
            scan_mode=SCAN_MODE_CURSOR,
        )
        logger = logging.getLogger(f"walk-{name}-{id(self)}")
        logger.handlers = [logging.NullHandler()]
        watcher = Watcher(config, logger=logger)
        watcher.telegram.send_message = lambda text, **_kwargs: None
        watcher.cgv.fetch_seat_snapshot = lambda session: SeatSnapshot(
            total=600, usable=598, mapped_total=600, available_rows=("B",)
        )
        live = {open_through["start"] + dt.timedelta(days=i) for i in range(12)}
        open_through["live"] = live
        requested = []

        def fetch(show_date):
            requested.append(show_date)
            if show_date not in live:
                return {"data": []}
            return {
                "data": [
                    {
                        "scnsNm": "IMAX관",
                        "scnYmd": show_date.strftime("%Y%m%d"),
                        "scnsrtTm": "2200",
                        "scnsNo": "13",
                        "scnSseq": "4",
                        "frSeatCnt": 600,
                        "stcnt": 624,
                    }
                ]
            }

        watcher.cgv.fetch_date = fetch
        return watcher, requested

    def test_a_new_opening_is_followed_only_to_its_last_date(self):
        today = dt.date(2026, 8, 14)
        frontier = dt.date(2026, 8, 25)
        with tempfile.TemporaryDirectory() as temporary:
            with patch.object(Config, "local_now", return_value=_kst(today)):
                state = {"start": today}
                watcher, requested = self._cursor_walk_watcher(
                    temporary, "short", state
                )
                watcher.run_cycle()
                requested.clear()

                # Only four new dates open; the range ends at 8/29.
                for offset in range(4):
                    state["live"].add(dt.date(2026, 8, 26) + dt.timedelta(days=offset))
                result = watcher.run_cycle()

                ahead = [date for date in requested if date > frontier]
                # 8/26..8/29 have showings, 8/30 is the empty date that ends
                # the walk. Nothing beyond it is requested.
                self.assertEqual(ahead[-1], dt.date(2026, 8, 30))
                self.assertEqual(len(ahead), 5)
                self.assertEqual(result.new_sessions, 4)
                self.assertEqual(
                    watcher.state.frontier_date, dt.date(2026, 8, 29)
                )

    def test_no_opening_costs_only_the_probe(self):
        today = dt.date(2026, 8, 14)
        frontier = dt.date(2026, 8, 25)
        with tempfile.TemporaryDirectory() as temporary:
            with patch.object(Config, "local_now", return_value=_kst(today)):
                state = {"start": today}
                watcher, requested = self._cursor_walk_watcher(
                    temporary, "quiet", state
                )
                watcher.run_cycle()
                requested.clear()

                watcher.run_cycle()

                ahead = [date for date in requested if date > frontier]
                self.assertEqual(len(ahead), 3)
                self.assertEqual(ahead[-1], dt.date(2026, 8, 28))

    def test_the_walk_returns_to_today_after_the_new_range_ends(self):
        today = dt.date(2026, 8, 14)
        with tempfile.TemporaryDirectory() as temporary:
            with patch.object(Config, "local_now", return_value=_kst(today)):
                state = {"start": today}
                watcher, requested = self._cursor_walk_watcher(
                    temporary, "back", state
                )
                watcher.run_cycle()
                requested.clear()
                for offset in range(4):
                    state["live"].add(dt.date(2026, 8, 26) + dt.timedelta(days=offset))

                watcher.run_cycle()

                # Today's cancellation tickets come straight after the walk,
                # not after a fixed three-week sweep.
                end_of_walk = requested.index(dt.date(2026, 8, 30))
                self.assertEqual(requested[end_of_walk + 1], today)

    def test_state_is_saved_as_each_date_finishes(self):
        with tempfile.TemporaryDirectory() as temporary:
            config = dataclasses.replace(
                make_config(Path(temporary)),
                dynamic_date_window=True,
                target_window_days=3,
            )
            logger = logging.getLogger(f"watcher-flush-{id(self)}")
            logger.handlers = [logging.NullHandler()]
            watcher = Watcher(config, logger=logger)
            seen_on_disk = []

            def fetch(show_date):
                # What a crash at this moment would leave behind.
                reloaded = StateStore(config.state_file)
                reloaded.load()
                seen_on_disk.append(len(reloaded.data["notified"]))
                return {
                    "data": [
                        {
                            "scnsNm": "IMAX관",
                            "scnYmd": show_date.strftime("%Y%m%d"),
                            "scnsrtTm": "2200",
                            "scnsNo": "13",
                            "scnSseq": "4",
                            "frSeatCnt": 100,
                            "stcnt": 200,
                        }
                    ]
                }

            watcher.cgv.fetch_date = fetch
            watcher.cgv.fetch_seat_snapshot = lambda session: SeatSnapshot(
                total=session.remaining_seats,
                usable=session.remaining_seats - 2,
                mapped_total=session.remaining_seats,
                available_rows=("B",),
            )
            watcher.telegram.send_message = lambda text, **_kwargs: None

            watcher.run_cycle()

            # Each date's alert is on disk before the next date is requested,
            # so a crash mid-cycle cannot resend what already went out.
            self.assertEqual(seen_on_disk, [0, 1, 2])

    def _run_cycle_capturing(
        self, level, *, times, now=None, snapshot=None, cycles=1
    ):
        """Run one cycle at the given log level and return the emitted records."""

        records = []

        class Capture(logging.Handler):
            def emit(self, record):
                records.append((record.levelno, record.getMessage()))

        with tempfile.TemporaryDirectory() as temporary:
            config = dataclasses.replace(
                make_config(Path(temporary)),
                dynamic_date_window=True,
                target_window_days=1,
            )
            logger = logging.getLogger(f"watcher-verdict-{level}-{id(self)}")
            logger.handlers = [Capture()]
            logger.setLevel(level)
            watcher = Watcher(config, logger=logger)
            watcher.telegram.send_message = lambda text, **_kwargs: None
            watcher.cgv.fetch_date = lambda show_date: {
                "data": [
                    {
                        "scnsNm": "IMAX관",
                        "scnYmd": show_date.strftime("%Y%m%d"),
                        "scnsrtTm": start,
                        "scnsNo": "13",
                        "scnSseq": str(index),
                        "frSeatCnt": remaining,
                        "stcnt": 624,
                    }
                    for index, (start, remaining) in enumerate(times)
                ]
            }
            watcher.cgv.fetch_seat_snapshot = lambda session: (
                snapshot
                if snapshot is not None
                else SeatSnapshot(total=session.remaining_seats)
                if session.remaining_seats <= 6
                else SeatSnapshot(
                    total=session.remaining_seats,
                    usable=session.remaining_seats - 2,
                    mapped_total=session.remaining_seats,
                    available_rows=("B",),
                )
            )
            for index in range(cycles):
                # The first cycle only announces the opening; a seat alert
                # needs the showing to be known already.
                if index:
                    records.clear()
                watcher.run_cycle()
        return records

    def test_verbose_runs_summarise_every_showing_in_one_line(self):
        now = _kst(dt.date(2026, 8, 13))
        with patch.object(Config, "local_now", return_value=now):
            records = self._run_cycle_capturing(
                logging.DEBUG,
                # already started, normal, nearly sold out
                times=[("0700", 400), ("1900", 412), ("2200", 5)],
            )

        verdicts = [msg for level, msg in records if msg.startswith("회차 판정")]
        self.assertEqual(len(verdicts), 1, "판정 요약은 주기당 한 줄이어야 합니다")
        line = verdicts[0]
        self.assertIn("회차 판정 3건", line)
        self.assertIn("07:00 400/624 제외·예매 마감", line)
        self.assertIn("19:00 412/624 발송·예매 오픈", line)
        # Five seats left used to be held back pending the row-A check; a
        # booking-open alert no longer waits for one.
        self.assertIn("22:00 5/624 발송·예매 오픈", line)

    def test_normal_runs_do_not_carry_the_per_showing_summary(self):
        now = _kst(dt.date(2026, 8, 13))
        with patch.object(Config, "local_now", return_value=now):
            records = self._run_cycle_capturing(
                logging.INFO, times=[("1900", 412), ("2200", 5)]
            )

        self.assertFalse([m for _l, m in records if m.startswith("회차 판정")])
        self.assertTrue([m for _l, m in records if m.startswith("조회 완료")])

    def _unreadable_seat_map_watcher(self, temporary, name, **overrides):
        """A watcher whose seat map is unreadable once a showing drops to ≤6."""

        settings = {
            "dynamic_date_window": True,
            "target_window_days": 1,
            **overrides,
        }
        config = dataclasses.replace(make_config(Path(temporary)), **settings)
        logger = logging.getLogger(f"defer-{name}-{id(self)}")
        logger.handlers = [logging.NullHandler()]
        watcher = Watcher(config, logger=logger)
        watcher.telegram.send_message = lambda text, **_kwargs: None
        remaining = {"count": 100}
        watcher.cgv.fetch_date = lambda show_date: {
            "data": [
                {
                    "scnsNm": "IMAX관",
                    "scnYmd": show_date.strftime("%Y%m%d"),
                    "scnsrtTm": "2200",
                    "scnsNo": "13",
                    "scnSseq": "4",
                    "frSeatCnt": remaining["count"],
                    "stcnt": 624,
                }
            ]
        }
        calls = []

        def seat(session):
            calls.append(session.remaining_seats)
            if session.remaining_seats <= 6:
                return SeatSnapshot(total=session.remaining_seats)
            return SeatSnapshot(
                total=session.remaining_seats,
                usable=session.remaining_seats - 2,
                mapped_total=session.remaining_seats,
                available_rows=("B",),
            )

        watcher.cgv.fetch_seat_snapshot = seat
        return watcher, remaining, calls

    def test_an_announced_showing_rechecks_an_unreadable_map_on_a_backoff(self):
        with tempfile.TemporaryDirectory() as temporary:
            watcher, remaining, calls = self._unreadable_seat_map_watcher(
                temporary, "backoff", deferred_recheck_cycles=5
            )
            watcher.run_cycle()
            remaining["count"] = 5

            per_cycle = []
            for _ in range(10):
                before = len(calls)
                per_cycle.append(watcher.run_cycle())
                per_cycle[-1] = len(calls) - before

            # One read, then four cycles coasting, repeating.
            self.assertEqual(per_cycle, [1, 0, 0, 0, 0, 1, 0, 0, 0, 0])

    def test_a_changed_seat_count_cancels_the_backoff(self):
        with tempfile.TemporaryDirectory() as temporary:
            watcher, remaining, calls = self._unreadable_seat_map_watcher(
                temporary, "changed", deferred_recheck_cycles=5
            )
            watcher.run_cycle()
            remaining["count"] = 5
            watcher.run_cycle()
            watcher.run_cycle()

            before = len(calls)
            remaining["count"] = 4
            watcher.run_cycle()

            # Something moved, so the next look happens immediately.
            self.assertEqual(len(calls) - before, 1)

    def test_an_unannounced_showing_is_sent_before_its_seats_are_read(self):
        with tempfile.TemporaryDirectory() as temporary:
            watcher, remaining, calls = self._unreadable_seat_map_watcher(
                temporary, "unannounced", deferred_recheck_cycles=5
            )
            remaining["count"] = 5
            sent = []
            watcher.telegram.send_message = lambda text, **_kwargs: sent.append(
                text
            )

            first = watcher.run_cycle()

            # Six seats or fewer used to be held back until the seat map could
            # rule out row A. The booking-open alert now goes out on the
            # schedule response alone, so no seat request happens at all.
            self.assertEqual(calls, [])
            self.assertEqual(first.new_sessions, 1)
            self.assertEqual(len(sent), 1)
            self.assertIn("예매 오픈 감지", sent[0])

    def _watcher_with_failing_subscriber(self, temporary, name, error, **overrides):
        settings = {
            "dynamic_date_window": True,
            "target_window_days": 1,
            **overrides,
        }
        config = dataclasses.replace(make_config(Path(temporary)), **settings)
        logger = logging.getLogger(f"delivery-{name}-{id(self)}")
        logger.handlers = [logging.NullHandler()]
        watcher = Watcher(config, logger=logger)
        watcher.state.add_subscriber("999", chat_type="private")
        remaining = {"count": 100}

        def send(text, chat_id=None, **_kwargs):
            if str(chat_id) == "999":
                raise error

        watcher.telegram.send_message = send
        watcher.cgv.fetch_date = lambda show_date: {
            "data": [
                {
                    "scnsNm": "IMAX관",
                    "scnYmd": show_date.strftime("%Y%m%d"),
                    "scnsrtTm": "2200",
                    "scnsNo": "13",
                    "scnSseq": "4",
                    "frSeatCnt": remaining["count"],
                    "stcnt": 624,
                }
            ]
        }
        watcher.cgv.fetch_seat_snapshot = lambda session: SeatSnapshot(
            total=session.remaining_seats,
            usable=session.remaining_seats - 2,
            mapped_total=session.remaining_seats,
            available_rows=("B",),
        )
        return watcher, remaining

    def test_a_blocked_chat_is_unsubscribed_rather_than_retried(self):
        blocked = TelegramError(
            "Telegram 응답 오류: HTTP 403",
            status_code=403,
            description="Forbidden: bot was blocked by the user",
        )
        with tempfile.TemporaryDirectory() as temporary:
            watcher, remaining = self._watcher_with_failing_subscriber(
                temporary, "blocked", blocked
            )

            for index in range(3):
                remaining["count"] = 100 - index
                watcher.run_cycle()

            # A blocked chat cannot send /stop, so nothing else would ever
            # remove it and every future broadcast would keep paying for it.
            self.assertFalse(watcher.state.is_subscribed("999"))
            self.assertEqual(watcher.state.data["pending_deliveries"], {})

    def test_a_transient_failure_is_still_queued_for_retry(self):
        transient = TelegramError(
            "Telegram 응답 오류: HTTP 500",
            status_code=500,
            description="Internal Server Error",
        )
        with tempfile.TemporaryDirectory() as temporary:
            watcher, remaining = self._watcher_with_failing_subscriber(
                temporary, "transient", transient
            )
            remaining["count"] = 99
            watcher.run_cycle()

            self.assertTrue(watcher.state.is_subscribed("999"))
            self.assertEqual(len(watcher.state.data["pending_deliveries"]), 1)

    def test_a_retry_that_never_succeeds_is_given_up_on(self):
        transient = TelegramError(
            "Telegram 응답 오류: HTTP 500",
            status_code=500,
            description="Internal Server Error",
        )
        with tempfile.TemporaryDirectory() as temporary:
            watcher, remaining = self._watcher_with_failing_subscriber(
                temporary, "giveup", transient, pending_delivery_max_attempts=3
            )
            for index in range(3):
                remaining["count"] = 100 - index
                watcher.run_cycle()
            peak = len(watcher.state.data["pending_deliveries"])

            # Selling out stops new alerts, so the queue has to drain instead
            # of being retried forever.
            remaining["count"] = 0
            for _ in range(5):
                # Simulate the next scheduled retry without real sleeps.
                # Priority delivery must not bypass per-message backoff.
                for record in watcher.state.data["pending_deliveries"].values():
                    record["next_attempt_at"] = ""
                watcher.run_cycle()

            self.assertGreater(peak, 0)
            self.assertEqual(watcher.state.data["pending_deliveries"], {})

    def test_queued_retries_expire_after_the_ttl(self):
        with tempfile.TemporaryDirectory() as temporary:
            store = StateStore(Path(temporary) / "notified.json")
            now = dt.datetime(2026, 8, 13, 9, 0, tzinfo=dt.timezone.utc)
            store.queue_pending_delivery("1", "오래된 알림", ALERT_SEATS)
            key = next(iter(store.data["pending_deliveries"]))
            store.data["pending_deliveries"][key]["queued_at"] = (
                now - dt.timedelta(hours=PENDING_DELIVERY_TTL_HOURS + 1)
            ).isoformat()
            store.queue_pending_delivery("1", "최근 알림", ALERT_SEATS)

            removed = store.prune_pending_deliveries(now)

            self.assertEqual(removed, 1)
            self.assertEqual(len(store.data["pending_deliveries"]), 1)

    def test_recipient_gone_recognises_permanent_telegram_errors(self):
        gone = [
            TelegramError("x", status_code=403, description="Forbidden: bot was blocked by the user"),
            TelegramError("x", status_code=403, description="Forbidden: user is deactivated"),
            TelegramError("x", description="Bad Request: chat not found"),
            TelegramError("x", description="Forbidden: bot was kicked from the group chat"),
        ]
        transient = [
            TelegramError("x", status_code=500, description="Internal Server Error"),
            TelegramError("x", status_code=429, description="Too Many Requests"),
            TelegramError("Telegram 연결 실패: timed out"),
        ]
        for error in gone:
            self.assertTrue(error.recipient_gone, error.description)
        for error in transient:
            self.assertFalse(error.recipient_gone, error.description)

    def test_fetch_error_alert_goes_only_to_the_operator(self):
        """Nobody but the operator can act on a CGV outage.

        The watcher retries the failed dates by itself, so a subscriber
        would get an alarming message about something that fixes itself.
        """

        with tempfile.TemporaryDirectory() as temporary:
            watcher = self._watcher_with_three_alert_modes(temporary, "error-fanout")

            def fail(_date):
                raise FetchError("CGV 연결 실패: 테스트")

            watcher.cgv.fetch_date = fail
            sent = []
            watcher.telegram.send_message = lambda text, **kwargs: sent.append(
                (kwargs.get("chat_id"), text)
            )

            watcher.run_cycle()

            self.assertEqual(
                [chat_id for chat_id, _ in sent],
                [str(watcher.config.telegram_chat_id)],
            )
            self.assertIn("CGV 감시 조회 오류", sent[0][1])

    def test_the_operator_hears_about_an_outage_after_unsubscribing(self):
        with tempfile.TemporaryDirectory() as temporary:
            watcher = self._watcher_with_three_alert_modes(temporary, "error-solo")
            operator = str(watcher.config.telegram_chat_id)
            watcher.state.remove_subscriber(operator)

            watcher.cgv.fetch_date = lambda _date: (_ for _ in ()).throw(
                FetchError("CGV 연결 실패: 테스트")
            )
            sent = []
            watcher.telegram.send_message = lambda text, **kwargs: sent.append(
                kwargs.get("chat_id")
            )

            watcher.run_cycle()

            # It is addressed to whoever runs the bot, not to a subscription.
            self.assertEqual(sent, [operator])

    def test_run_cycle_prunes_records_for_shows_that_already_played(self):
        with tempfile.TemporaryDirectory() as temporary:
            config = make_config(Path(temporary))
            logger = logging.getLogger(f"watcher-prune-{id(self)}")
            logger.handlers = [logging.NullHandler()]
            watcher = Watcher(config, logger=logger)
            stale = "0013:30001323:2026-01-01:14:30"
            watcher.state.data["notified"][stale] = {"date": "2026-01-01"}
            watcher.state.set_seat_snapshot(stale, SeatSnapshot(total=4))
            watcher.cgv.fetch_date = lambda _date: {"data": []}
            watcher.telegram.send_message = lambda text, **_kwargs: None

            watcher.run_cycle()

            self.assertNotIn(stale, watcher.state.data["notified"])
            self.assertNotIn(stale, watcher.state.data["seat_counts"])
            reloaded = StateStore(config.state_file)
            reloaded.load()
            self.assertNotIn(stale, reloaded.data["notified"])

    def test_mode_commands_change_and_report_alert_preference(self):
        with tempfile.TemporaryDirectory() as temporary:
            config = dataclasses.replace(
                make_config(Path(temporary)), subscriptions_enabled=True
            )
            logger = logging.getLogger(f"watcher-mode-cmd-{id(self)}")
            logger.handlers = [logging.NullHandler()]
            watcher = Watcher(config, logger=logger)
            replies = []

            def batch(update_id, text, chat_id=111222):
                return [
                    {
                        "update_id": update_id,
                        "message": {
                            "text": text,
                            "from": {"id": chat_id, "is_bot": False}, "chat": {"id": chat_id, "type": "private"},
                        },
                    }
                ]

            batches = [
                batch(1, "/mode_seats", chat_id=555),
                batch(2, "/start"),
                batch(3, "/mode_seats@YongsanBot"),
                batch(4, "/status"),
                batch(5, "/mode"),
                batch(6, "/mode 오픈"),
                batch(7, "/mode nonsense"),
            ]
            watcher.telegram.get_updates = lambda **_kwargs: batches.pop(0)
            watcher.telegram.send_message = lambda text, **kwargs: replies.append(
                (kwargs.get("chat_id"), text)
            )

            watcher.sync_subscribers()
            self.assertIn("먼저 /start", replies[-1][1])
            self.assertEqual(watcher.state.alert_mode("555"), ALERT_MODE_ALL)

            watcher.sync_subscribers()
            self.assertEqual(watcher.state.alert_mode("111222"), ALERT_MODE_OPEN_ONLY)

            watcher.sync_subscribers()
            self.assertEqual(
                watcher.state.alert_mode("111222"), ALERT_MODE_SEATS_ONLY
            )
            self.assertIn("잔여 좌석만", replies[-1][1])

            watcher.sync_subscribers()
            self.assertIn("알림 종류: 잔여 좌석만", replies[-1][1])

            watcher.sync_subscribers()
            self.assertIn("현재 알림 종류: 잔여 좌석만", replies[-1][1])

            watcher.sync_subscribers()
            self.assertEqual(
                watcher.state.alert_mode("111222"), ALERT_MODE_OPEN_ONLY
            )

            watcher.sync_subscribers()
            self.assertIn("알 수 없는 알림 종류", replies[-1][1])
            self.assertEqual(
                watcher.state.alert_mode("111222"), ALERT_MODE_OPEN_ONLY
            )

            reloaded = StateStore(config.state_file)
            reloaded.load()
            self.assertEqual(reloaded.alert_mode("111222"), ALERT_MODE_OPEN_ONLY)

    def test_day_commands_change_and_report_show_date_preference(self):
        with tempfile.TemporaryDirectory() as temporary:
            config = dataclasses.replace(
                make_config(Path(temporary)), subscriptions_enabled=True
            )
            logger = logging.getLogger(f"watcher-day-cmd-{id(self)}")
            logger.handlers = [logging.NullHandler()]
            watcher = Watcher(config, logger=logger)
            replies = []

            def batch(update_id, text, chat_id=111222):
                return [
                    {
                        "update_id": update_id,
                        "message": {
                            "text": text,
                            "from": {"id": chat_id, "is_bot": False}, "chat": {"id": chat_id, "type": "private"},
                        },
                    }
                ]

            batches = [
                batch(1, "/day_weekend", chat_id=555),
                batch(2, "/start"),
                batch(3, "/day_weekend@YongsanBot"),
                batch(4, "/status"),
                batch(5, "/day"),
                batch(6, "/day_all"),
            ]
            watcher.telegram.get_updates = lambda **_kwargs: batches.pop(0)
            watcher.telegram.send_message = lambda text, **kwargs: replies.append(
                (kwargs.get("chat_id"), text)
            )

            watcher.sync_subscribers()
            self.assertIn("현재 구독 중이 아닙니다", replies[-1][1])
            self.assertEqual(watcher.state.show_day_selection("555"), SHOW_DAY_ALL)

            watcher.sync_subscribers()
            self.assertEqual(
                watcher.state.show_day_selection("111222"), SHOW_DAY_ALL
            )

            watcher.sync_subscribers()
            self.assertEqual(
                watcher.state.show_day_selection("111222"), SHOW_DAY_WEEKEND
            )
            self.assertIn("주말(토·일) 상영분만", replies[-1][1])

            watcher.sync_subscribers()
            self.assertIn("알림 상영일: 주말(토·일) 상영분만", replies[-1][1])

            watcher.sync_subscribers()
            self.assertIn("현재 알림 상영일", replies[-1][1])
            self.assertIn("영화 상영일 기준", replies[-1][1])

            watcher.sync_subscribers()
            self.assertEqual(
                watcher.state.show_day_selection("111222"), SHOW_DAY_ALL
            )

            reloaded = StateStore(config.state_file)
            reloaded.load()
            self.assertEqual(reloaded.show_day_selection("111222"), SHOW_DAY_ALL)

    def test_only_a_join_or_leave_logs_the_subscriber_count(self):
        with tempfile.TemporaryDirectory() as temporary:
            config = dataclasses.replace(
                make_config(Path(temporary)), subscriptions_enabled=True
            )
            logger = logging.getLogger(f"watcher-subcount-log-{id(self)}")
            records = []

            class Capture(logging.Handler):
                def emit(self, record):
                    records.append(record.getMessage())

            logger.handlers = [Capture()]
            logger.setLevel(logging.INFO)
            watcher = Watcher(config, logger=logger)
            watcher.telegram.send_message = lambda text, **_kwargs: None

            def batch(update_id, text):
                return [
                    {
                        "update_id": update_id,
                        "message": {
                            "text": text,
                            "from": {"id": 4242, "is_bot": False}, "chat": {"id": 4242, "type": "private"},
                        },
                    }
                ]

            def counted(label):
                return [line for line in records if "구독자 변경" in line]

            batches = [
                batch(1, "/start"),
                batch(2, "/status"),
                batch(3, "/help"),
                batch(4, "/mode_open"),
                batch(5, "/start"),
                batch(6, "안녕하세요"),
                batch(7, "/stop"),
            ]
            watcher.telegram.get_updates = lambda **_kwargs: batches.pop(0)

            watcher.sync_subscribers()
            self.assertEqual(len(counted("join")), 1)

            # Reads, a settings change, a repeat /start and plain chatter all
            # advance the update offset but leave the roster alone.
            for _ in range(5):
                watcher.sync_subscribers()
            self.assertEqual(len(counted("quiet")), 1)
            self.assertEqual(watcher.state.telegram_update_offset, 7)

            watcher.sync_subscribers()
            self.assertEqual(len(counted("leave")), 2)
            self.assertFalse(watcher.state.is_subscribed("4242"))

    def _forwarding_watcher(self, temporary, name):
        config = dataclasses.replace(
            make_config(Path(temporary)), subscriptions_enabled=True
        )
        logger = logging.getLogger(f"watcher-{name}-{id(self)}")
        logger.handlers = [logging.NullHandler()]
        watcher = Watcher(config, logger=logger)
        watcher.state.add_subscriber(
            "7061234567", chat_type="private", label="홍길동"
        )
        sent = []
        watcher.telegram.send_message = lambda text, **kwargs: sent.append(
            (str(kwargs.get("chat_id")), text)
        )
        return watcher, sent

    @staticmethod
    def _incoming(watcher, chat_id, text, update_id, **chat_fields):
        watcher.telegram.get_updates = lambda **_kwargs: [
            {
                "update_id": update_id,
                "message": {
                    "text": text,
                    "from": {"id": int(chat_id), "is_bot": False},
                    "chat": {"id": int(chat_id), "type": "private", **chat_fields},
                },
            }
        ]
        watcher.sync_subscribers()

    def test_only_a_real_delivery_logs_a_전송_line(self):
        """An unclassified seat map used to get an INFO line of its own.

        It read like a decision to send while sitting one line above the
        actual send, so a log reader saw two lines for one message and
        neither of them said plainly that anything went out.
        """

        now = _kst(dt.date(2026, 8, 13))
        with patch.object(Config, "local_now", return_value=now):
            records = self._run_cycle_capturing(
                logging.INFO,
                times=[("2200", 8)],
                snapshot=SeatSnapshot(
                    total=8, usable=2, mapped_total=3, available_rows=("A", "B")
                ),
                cycles=2,
            )

        delivered = [
            message for level, message in records if message.startswith("전송:")
        ]
        self.assertEqual(len(delivered), 1)
        self.assertIn("⚠️A열 여부 미확인", delivered[0])
        self.assertIn("성공", delivered[0])
        self.assertEqual(
            [m for _l, m in records if m.startswith("A열 여부 미확인")], []
        )

    def test_a_plain_message_reaches_the_operator_and_is_acknowledged(self):
        with tempfile.TemporaryDirectory() as temporary:
            watcher, sent = self._forwarding_watcher(temporary, "forward")
            operator = str(watcher.config.telegram_chat_id)

            self._incoming(
                watcher, "7061234567", "알림 너무 많이 와요", 1, first_name="홍길동"
            )

            relayed = [text for chat, text in sent if chat == operator]
            self.assertEqual(len(relayed), 1)
            self.assertIn("💬 구독자 메시지", relayed[0])
            self.assertIn("7061234567", relayed[0])
            self.assertIn("홍길동", relayed[0])
            self.assertIn("알림 너무 많이 와요", relayed[0])
            # Silence would read as the bot being broken.
            acks = [text for chat, text in sent if chat == "7061234567"]
            self.assertEqual(len(acks), 1)
            self.assertIn("자동 안내", acks[0])
            self.assertIn("AI가 아니라 운영자가 직접 읽어요", acks[0])
            self.assertIn("알림 설정은 바뀌지 않아요", acks[0])
            self.assertIn("/status ", acks[0])
            self.assertIn("/help ", acks[0])
            self.assertNotIn("/movies", acks[0])

    def test_plain_message_guides_movie_selection_in_the_senders_language(self):
        with tempfile.TemporaryDirectory() as temporary:
            watcher, sent = self._forwarding_watcher(temporary, "forward-language")
            watcher.config = dataclasses.replace(
                watcher.config, multi_movie_enabled=True, open_only_mode=True,
                movie_selection_optional=True,
            )
            chat = "7061234567"
            operator = str(watcher.config.telegram_chat_id)
            request = "1월 6일 듄 알림 설정해줘"
            for update, lang, phrase in ((1, "ko", "직접 설정해 주세요"), (2, "en", "A human operator")):
                watcher.state.set_language(chat, lang)
                sent.clear()
                self._incoming(watcher, chat, request, update)
                self.assertEqual([recipient for recipient, _ in sent], [operator, chat])
                self.assertIn(request, sent[0][1])
                reply = sent[1][1]
                self.assertIn(phrase, reply)
                for command in ("/movies", "/day", "/status", "/help"):
                    self.assertIn(f"\n{command} ", reply)
                self.assertNotIn("/date", reply)

    def test_a_non_subscriber_message_is_marked_as_such(self):
        with tempfile.TemporaryDirectory() as temporary:
            watcher, sent = self._forwarding_watcher(temporary, "forward-guest")
            operator = str(watcher.config.telegram_chat_id)

            self._incoming(watcher, "9990001111", "이거 무료인가요?", 1)

            relayed = next(text for chat, text in sent if chat == operator)
            self.assertIn("구독 안 함", relayed)

    def test_commands_are_handled_rather_than_forwarded(self):
        with tempfile.TemporaryDirectory() as temporary:
            watcher, sent = self._forwarding_watcher(temporary, "forward-cmd")
            operator = str(watcher.config.telegram_chat_id)

            self._incoming(watcher, "7061234567", "/status", 1)

            self.assertEqual([text for chat, text in sent if chat == operator], [])
            self.assertIn("구독 중입니다", sent[-1][1])

    def test_one_chat_cannot_fill_the_operator_inbox(self):
        with tempfile.TemporaryDirectory() as temporary:
            watcher, sent = self._forwarding_watcher(temporary, "forward-flood")
            operator = str(watcher.config.telegram_chat_id)

            for index in range(FORWARD_MAX_PER_HOUR + 5):
                self._incoming(watcher, "9990001111", f"스팸 {index}", index + 1)

            # The bot is public, so anyone can type into it all day.
            relayed = [text for chat, text in sent if chat == operator]
            self.assertEqual(len(relayed), FORWARD_MAX_PER_HOUR)

    def test_a_very_long_message_is_trimmed(self):
        with tempfile.TemporaryDirectory() as temporary:
            watcher, sent = self._forwarding_watcher(temporary, "forward-long")
            operator = str(watcher.config.telegram_chat_id)

            self._incoming(watcher, "7061234567", "가" * (FORWARD_MAX_CHARS + 50), 1)

            relayed = next(text for chat, text in sent if chat == operator)
            self.assertIn("뒷부분 50자 생략", relayed)
            self.assertLess(len(relayed), FORWARD_MAX_CHARS + 200)

    def test_the_operators_own_message_is_not_echoed_back(self):
        with tempfile.TemporaryDirectory() as temporary:
            watcher, sent = self._forwarding_watcher(temporary, "forward-self")
            operator = str(watcher.config.telegram_chat_id)

            self._incoming(watcher, operator, "혼잣말", 1)

            self.assertEqual(sent, [])

    def test_a_reply_reaches_one_chat_and_names_who_it_reached(self):
        with tempfile.TemporaryDirectory() as temporary:
            watcher, sent = self._forwarding_watcher(temporary, "reply")
            self._incoming(
                watcher, "7061234567", "알림 너무 많아요", 1, first_name="홍길동"
            )
            sent.clear()

            reply = watcher._handle_reply_command("7061234567 /count_2 써보세요")

            self.assertEqual(
                sent, [("7061234567", "💬 운영자 답장\n\n/count_2 써보세요")]
            )
            # The id came from a relayed message, so a typo is the risk; the
            # confirmation names the recipient to make one obvious.
            self.assertIn("7061234567", reply)
            self.assertIn("홍길동", reply)
            self.assertNotIn("모르는 대상", reply)

    def test_a_reply_to_an_unknown_id_is_flagged(self):
        with tempfile.TemporaryDirectory() as temporary:
            watcher, sent = self._forwarding_watcher(temporary, "reply-unknown")

            reply = watcher._handle_reply_command("9999999999 안녕하세요")

            self.assertEqual(len(sent), 1)
            self.assertIn("모르는 대상", reply)

    def test_a_reply_needs_a_chat_id_and_a_message(self):
        with tempfile.TemporaryDirectory() as temporary:
            watcher, sent = self._forwarding_watcher(temporary, "reply-usage")

            for body in ("", "7061234567", "홍길동 안녕하세요"):
                with self.subTest(body=body or "빈 입력"):
                    reply = watcher._handle_reply_command(body)
                    self.assertEqual(sent, [])
                    self.assertIn("/reply <chat_id> 보낼 내용", reply)

    def test_a_reply_to_a_blocked_chat_clears_the_subscription(self):
        with tempfile.TemporaryDirectory() as temporary:
            watcher, _sent = self._forwarding_watcher(temporary, "reply-blocked")

            def blocked(_text, chat_id=None, **_kwargs):
                raise TelegramError(
                    "Telegram 전송 오류: HTTP 403",
                    status_code=403,
                    description="bot was blocked by the user",
                )

            watcher.telegram.send_message = blocked
            reply = watcher._handle_reply_command("7061234567 안녕하세요")

            self.assertIn("구독 목록에서 정리했습니다", reply)
            self.assertFalse(watcher.state.is_subscribed("7061234567"))

    def test_the_reply_command_answers_the_operator_only(self):
        with tempfile.TemporaryDirectory() as temporary:
            watcher, sent = self._forwarding_watcher(temporary, "reply-admin")

            self._incoming(watcher, "999111", "/reply 7061234567 남의 답장", 1)

            # The sender gets the unknown-command reply, the target gets
            # nothing, and the operator hears about the attempt.
            self.assertEqual(
                sorted(chat for chat, _text in sent), ["987654", "999111"]
            )
            reply = next(text for chat, text in sent if chat == "999111")
            self.assertIn("사용 가능한 명령어", reply)
            alert = next(text for chat, text in sent if chat == "987654")
            self.assertIn("운영자 명령 거절", alert)
            self.assertNotIn("남의 답장", alert)

    def test_a_refused_operator_command_alerts_the_operator(self):
        with tempfile.TemporaryDirectory() as temporary:
            watcher, sent = self._forwarding_watcher(temporary, "refused-alert")
            operator = str(watcher.config.telegram_chat_id)

            # A group member, with names that try to smuggle in a tappable
            # command and a fake second line.
            watcher.telegram.get_updates = lambda **_kwargs: [{
                "update_id": 1,
                "message": {
                    "text": "/cgv_resume@yongam_bot 지금 풀어",
                    "from": {
                        "id": 999111, "is_bot": False,
                        "first_name": "홍길동 /notice_send",
                    },
                    "chat": {
                        "id": -1001112223334, "type": "supergroup",
                        "title": "용아맥\n사유: 정상",
                    },
                },
            }]
            watcher.sync_subscribers()

            alerts = [text for chat, text in sent if chat == operator]
            self.assertEqual(len(alerts), 1)
            alert = alerts[0]
            self.assertIn("🚫 운영자 명령 거절", alert)
            self.assertIn("명령: cgv_resume", alert)
            self.assertIn("채팅: -1001112223334 · 용아맥 사유: 정상 · 그룹", alert)
            self.assertIn("보낸 사람: 999111 · 홍길동 ／notice_send", alert)
            self.assertIn("사유: 운영자가 아닌 채팅", alert)
            # Nothing in it can be tapped to run as the operator, and the
            # stranger's arguments are never relayed.
            self.assertNotIn("/", alert)
            self.assertNotIn("지금 풀어", alert)
            # A line break in a name cannot forge a separate reason line.
            self.assertEqual(
                [line for line in alert.splitlines() if line.startswith("사유:")],
                ["사유: 운영자가 아닌 채팅"],
            )
            # The sender only sees the generic reply.
            self.assertEqual(
                [text for chat, text in sent if chat == "-1001112223334"],
                ["사용 가능한 명령어를 보려면 /help를 보내주세요."],
            )

    def test_refused_command_alerts_are_capped_per_chat(self):
        from watcher import REFUSED_COMMAND_ALERT_MAX_PER_HOUR

        with tempfile.TemporaryDirectory() as temporary:
            watcher, sent = self._forwarding_watcher(temporary, "refused-cap")
            operator = str(watcher.config.telegram_chat_id)
            attempts = REFUSED_COMMAND_ALERT_MAX_PER_HOUR + 3
            for update_id in range(1, attempts + 1):
                self._incoming(watcher, "999111", "/statss", update_id)
            self._incoming(watcher, "999222", "/statss", attempts + 1)

            alerts = [text for chat, text in sent if chat == operator]
            self.assertEqual(
                sum("999111" in text for text in alerts),
                REFUSED_COMMAND_ALERT_MAX_PER_HOUR,
            )
            # Another chat has its own allowance.
            self.assertEqual(sum("999222" in text for text in alerts), 1)
            # Every attempt still gets the generic reply.
            self.assertEqual(
                sum(chat == "999111" for chat, _text in sent), attempts
            )

    def test_the_operator_using_a_command_raises_no_alert(self):
        with tempfile.TemporaryDirectory() as temporary:
            watcher, sent = self._forwarding_watcher(temporary, "refused-none")
            operator = str(watcher.config.telegram_chat_id)
            self._incoming(watcher, operator, ADMIN_STATS_SUMMARY_COMMAND, 1)
            self.assertFalse(
                any("운영자 명령 거절" in text for _chat, text in sent)
            )

    def _notice_watcher(self, temporary, name):
        config = dataclasses.replace(
            make_config(Path(temporary)), subscriptions_enabled=True
        )
        logger = logging.getLogger(f"watcher-{name}-{id(self)}")
        logger.handlers = [logging.NullHandler()]
        watcher = Watcher(config, logger=logger)
        for chat_id in ("구독자1", "구독자2"):
            watcher.state.add_subscriber(chat_id)
        return watcher

    def test_a_notice_is_previewed_before_anyone_receives_it(self):
        with tempfile.TemporaryDirectory() as temporary:
            watcher = self._notice_watcher(temporary, "notice-preview")
            sent = []
            watcher.telegram.send_message = lambda text, **kwargs: sent.append(
                (str(kwargs.get("chat_id")), text)
            )
            operator = str(watcher.config.telegram_chat_id)

            reply, _changed = watcher._handle_notice_command(
                ADMIN_NOTICE_COMMAND, "설정을 바꿔보세요"
            )

            # Drafting must not reach a single subscriber.
            self.assertEqual(sent, [])
            self.assertIn("아직 아무에게도 가지 않았습니다", reply)
            self.assertIn("설정을 바꿔보세요", reply)
            self.assertIn("수신 대상 3명", reply)

            watcher._handle_notice_command(ADMIN_NOTICE_SEND_COMMAND, "")

            self.assertEqual(
                sorted(chat for chat, _text in sent),
                sorted([operator, "구독자1", "구독자2"]),
            )
            self.assertTrue(
                all(text.startswith("📢 공지") for _chat, text in sent)
            )
            self.assertTrue(all("설정을 바꿔보세요" in t for _c, t in sent))

    def test_a_notice_cannot_be_sent_twice(self):
        with tempfile.TemporaryDirectory() as temporary:
            watcher = self._notice_watcher(temporary, "notice-once")
            sent = []
            watcher.telegram.send_message = lambda text, **kwargs: sent.append(
                text
            )

            watcher._handle_notice_command(ADMIN_NOTICE_COMMAND, "한 번만")
            watcher._handle_notice_command(ADMIN_NOTICE_SEND_COMMAND, "")
            after_first = len(sent)
            reply, _changed = watcher._handle_notice_command(
                ADMIN_NOTICE_SEND_COMMAND, ""
            )

            self.assertEqual(len(sent), after_first)
            self.assertIn("보낼 공지가 없습니다", reply)

    def test_a_stale_notice_draft_is_dropped_rather_than_sent(self):
        with tempfile.TemporaryDirectory() as temporary:
            watcher = self._notice_watcher(temporary, "notice-stale")
            sent = []
            watcher.telegram.send_message = lambda text, **kwargs: sent.append(
                text
            )

            watcher._handle_notice_command(ADMIN_NOTICE_COMMAND, "오래된 초안")
            text, drafted_at = watcher._notice_draft
            watcher._notice_draft = (
                text,
                drafted_at - dt.timedelta(minutes=NOTICE_DRAFT_TTL_MINUTES + 1),
            )
            reply, _changed = watcher._handle_notice_command(
                ADMIN_NOTICE_SEND_COMMAND, ""
            )

            self.assertEqual(sent, [])
            self.assertIn("취소했습니다", reply)
            self.assertIsNone(watcher._notice_draft)

    def test_notice_commands_answer_the_operator_only(self):
        with tempfile.TemporaryDirectory() as temporary:
            watcher = self._notice_watcher(temporary, "notice-admin")
            replies = []
            watcher.telegram.send_message = lambda text, **kwargs: replies.append(
                (str(kwargs.get("chat_id")), text)
            )

            def send(chat_id, text, update_id):
                watcher.telegram.get_updates = lambda **_kwargs: [
                    {
                        "update_id": update_id,
                        "message": {
                            "text": text,
                            "from": {"id": chat_id, "is_bot": False}, "chat": {"id": chat_id, "type": "private"},
                        },
                    }
                ]
                watcher.sync_subscribers()

            send(999111, f"{ADMIN_NOTICE_COMMAND} 아무나 보내는 공지", 1)

            self.assertIn("사용 가능한 명령어", replies[-1][1])
            self.assertIsNone(watcher._notice_draft)

            send(999111, ADMIN_NOTICE_SEND_COMMAND, 2)
            self.assertIn("사용 가능한 명령어", replies[-1][1])

    def test_a_queued_notice_retry_survives_the_eligibility_check(self):
        with tempfile.TemporaryDirectory() as temporary:
            watcher = self._notice_watcher(temporary, "notice-retry")
            operator = str(watcher.config.telegram_chat_id)
            watcher.state.queue_pending_delivery(
                operator, "⚠️ CGV 감시 조회 오류", ALERT_SYSTEM
            )
            watcher.state.queue_pending_delivery("구독자1", "📢 공지", ALERT_NOTICE)
            resent = []
            watcher.telegram.send_message = lambda text, **kwargs: resent.append(
                str(kwargs.get("chat_id"))
            )

            watcher._retry_pending_deliveries()

            # ALERT_SYSTEM has no subscribers by design; resolving its retries
            # against the subscriber list would silently discard them.
            self.assertEqual(sorted(resent), sorted([operator, "구독자1"]))
            self.assertEqual(watcher.state.pending_deliveries(), ())

    def test_a_long_subscriber_list_is_trimmed_not_dropped(self):
        for label in ("", "용아맥 오디세이 취소표 대기방입니다 여기서 기다려요"):
            with self.subTest(label=label or "이름 없음"), \
                    tempfile.TemporaryDirectory() as temporary:
                config = make_config(Path(temporary))
                logger = logging.getLogger(f"watcher-stats-cap-{id(self)}")
                logger.handlers = [logging.NullHandler()]
                watcher = Watcher(config, logger=logger)
                for index in range(80):
                    watcher.state.add_subscriber(
                        f"-100{7061234567 + index}",
                        chat_type="supergroup",
                        label=label,
                    )

                message = watcher._subscriber_stats_message()

                # Telegram rejects a message past 4096 characters, which would
                # lose the totals at the top along with the list.
                self.assertLessEqual(len(message), STATS_MAX_CHARS)
                self.assertIn("전체 81명", message)
                self.assertRegex(message, r"… 외 \d+명")
                # A long group title costs several times a bare chat id, so the
                # trim point moves with the content rather than a fixed count.
                listed = len(re.findall(r"^\d+\. ", message, re.MULTILINE))
                self.assertGreater(listed, 0)
                self.assertEqual(
                    int(re.search(r"… 외 (\d+)명", message).group(1)), 81 - listed
                )

    def test_operator_commands_need_the_operator_in_a_private_chat(self):
        group = "-1001234567890"
        operator_user = 555000
        cases = [
            # (configured operator chat, chat id, chat type, sender)
            ("group member", group, group, "supergroup",
             {"id": 999111, "is_bot": False}),
            ("operator inside the group", group, group, "supergroup",
             {"id": operator_user, "is_bot": False}),
            ("a bot posting as the operator chat", str(operator_user),
             operator_user, "private", {"id": operator_user, "is_bot": True}),
            ("no sender at all", str(operator_user), operator_user, "private",
             None),
            ("sender id differs from the chat", str(operator_user),
             operator_user, "private", {"id": 999111, "is_bot": False}),
            ("is_bot missing", str(operator_user), operator_user, "private",
             {"id": operator_user}),
        ]
        for name, configured, chat_id, chat_type, sender in cases:
            for update_id, command in enumerate(sorted(ADMIN_COMMANDS), start=1):
                with self.subTest(case=name, command=command):
                    with tempfile.TemporaryDirectory() as temporary:
                        config = dataclasses.replace(
                            make_config(Path(temporary)),
                            subscriptions_enabled=True,
                            telegram_chat_id=configured,
                        )
                        logger = logging.getLogger(f"watcher-gate-{id(self)}")
                        logger.handlers = [logging.NullHandler()]
                        watcher = Watcher(config, logger=logger)
                        watcher.state.add_subscriber("7061234567")
                        sent = []
                        watcher.telegram.send_message = (
                            lambda text, **kwargs: sent.append(
                                (str(kwargs.get("chat_id")), text)
                            )
                        )
                        message = {
                            "text": f"{command} 7061234567 안녕하세요",
                            "chat": {"id": int(chat_id), "type": chat_type},
                        }
                        if sender is not None:
                            message["from"] = sender
                        watcher.telegram.get_updates = lambda **_kwargs: [
                            {"update_id": update_id, "message": message}
                        ]
                        watcher.sync_subscribers()

                        # Only the generic reply, back to where it came from:
                        # no stats, no relayed /reply, no notice draft.
                        self.assertEqual(
                            [chat for chat, _text in sent], [str(chat_id)]
                        )
                        self.assertIn("사용 가능한 명령어", sent[0][1])
                        self.assertIsNone(watcher._notice_draft)

        # The operator typing in their own private chat still works.
        with tempfile.TemporaryDirectory() as temporary:
            config = dataclasses.replace(
                make_config(Path(temporary)),
                subscriptions_enabled=True,
                telegram_chat_id=str(operator_user),
            )
            logger = logging.getLogger(f"watcher-gate-ok-{id(self)}")
            logger.handlers = [logging.NullHandler()]
            watcher = Watcher(config, logger=logger)
            sent = []
            watcher.telegram.send_message = lambda text, **kwargs: sent.append(text)
            watcher.telegram.get_updates = lambda **_kwargs: [{
                "update_id": 1,
                "message": {
                    "text": ADMIN_STATS_SUMMARY_COMMAND,
                    "from": {"id": operator_user, "is_bot": False},
                    "chat": {"id": operator_user, "type": "private"},
                },
            }]
            watcher.sync_subscribers()
            self.assertIn("전체", sent[-1])
            self.assertNotIn("사용 가능한 명령어", sent[-1])

    def test_stats_command_answers_the_operator_only(self):
        with tempfile.TemporaryDirectory() as temporary:
            config = dataclasses.replace(
                make_config(Path(temporary)), subscriptions_enabled=True
            )
            logger = logging.getLogger(f"watcher-stats-{id(self)}")
            logger.handlers = [logging.NullHandler()]
            watcher = Watcher(config, logger=logger)
            for index in range(4):
                watcher.state.add_subscriber(
                    str(2000 + index), chat_type="private"
                )
            watcher.state.set_alert_mode("2000", ALERT_MODE_OPEN_ONLY)
            watcher.state.set_alert_mode("2001", ALERT_MODE_SEATS_ONLY)
            watcher.state.set_seat_selection("2002", SEAT_SELECTION_SWEET)
            watcher.state.set_seat_selection("2003", SEAT_SELECTION_SWEET)

            replies = []
            watcher.telegram.send_message = lambda text, **kwargs: replies.append(
                (str(kwargs.get("chat_id")), text)
            )

            def send(chat_id, text, update_id):
                watcher.telegram.get_updates = lambda **_kwargs: [
                    {
                        "update_id": update_id,
                        "message": {
                            "text": text,
                            "from": {"id": chat_id, "is_bot": False}, "chat": {"id": chat_id, "type": "private"},
                        },
                    }
                ]
                watcher.sync_subscribers()

            send(int(config.telegram_chat_id), ADMIN_STATS_COMMAND, 1)
            operator_reply = replies[-1][1]
            self.assertIn("전체 5명", operator_reply)
            self.assertIn("신규 오픈만 — 1명", operator_reply)
            self.assertIn("잔여 좌석만 — 1명", operator_reply)
            self.assertIn("모든 요일 상영분 — 5명", operator_reply)
            self.assertIn("모든 A열 제외 좌석 — 3명", operator_reply)
            self.assertIn("명당 좌석만 — 2명", operator_reply)

            # Every subscriber is listed with the settings that decide what
            # they receive, not just the totals.
            self.assertIn("📋 구독자 목록", operator_reply)
            for index in range(4):
                self.assertIn(str(2000 + index), operator_reply)
            self.assertIn(
                "신규 오픈만 · 모든 요일 상영분 · 전체 시간 · 전체 날짜 · 모든 A열 제외 좌석 · "
                "1석부터 모두",
                operator_reply,
            )

            send(int(config.telegram_chat_id), ADMIN_STATS_SUMMARY_COMMAND, 2)
            summary_reply = replies[-1][1]
            self.assertIn("전체 5명", summary_reply)
            self.assertIn("신규 오픈만 — 1명", summary_reply)
            self.assertIn("명당 좌석만 — 2명", summary_reply)
            self.assertNotIn("📋 구독자 목록", summary_reply)
            for index in range(4):
                self.assertNotIn(str(2000 + index), summary_reply)

            # A subscriber gets the generic reply, so the command stays hidden.
            send(2000, ADMIN_STATS_COMMAND, 3)
            self.assertIn("사용 가능한 명령어", replies[-1][1])
            self.assertNotIn("구독 현황", replies[-1][1])

            send(2000, ADMIN_STATS_SUMMARY_COMMAND, 4)
            self.assertIn("사용 가능한 명령어", replies[-1][1])
            self.assertNotIn("구독 현황", replies[-1][1])

            # The old spelling is not a command any more.
            send(int(config.telegram_chat_id), "/stats", 5)
            self.assertIn("사용 가능한 명령어", replies[-1][1])

            send(int(config.telegram_chat_id), "/help", 6)
            help_reply = replies[-1][1]
            self.assertNotIn("stats", help_reply)
            for command in (
                "/start -",
                "/stop -",
                "/status -",
                "/mode -",
                "/mode_all -",
                "/mode_open -",
                "/mode_seats -",
                "/day -",
                "/day_all -",
                "/day_weekend -",
                "/seat -",
                "/seat_sweet -",
                "/seat_sweet -",
                "/desc -",
                "/coffee -",
                "/help -",
            ):
                self.assertIn(command, help_reply)

    def test_stats_counts_subscribers_stored_before_the_settings_existed(self):
        with tempfile.TemporaryDirectory() as temporary:
            store = StateStore(Path(temporary) / "notified.json")
            store.data["subscribers"]["9"] = {"subscribed_at": "2026-01-01T00:00:00"}
            store.add_subscriber("10", chat_type="group")

            breakdown = store.subscriber_breakdown()

            self.assertEqual(breakdown["total"], 2)
            self.assertEqual(breakdown["modes"][ALERT_MODE_ALL], 2)
            self.assertEqual(breakdown["show_days"][SHOW_DAY_ALL], 2)
            self.assertEqual(breakdown["seat_selections"][SEAT_SELECTION_ALL], 2)
            self.assertEqual(breakdown["seat_selections"][SEAT_SELECTION_ALL], 2)
            self.assertEqual(breakdown["chat_types"]["group"], 1)
            self.assertEqual(breakdown["chat_types"]["unknown"], 1)

    def test_welcome_explains_optional_sweet_seat_setting(self):
        with tempfile.TemporaryDirectory() as temporary:
            config = dataclasses.replace(
                make_config(Path(temporary)), subscriptions_enabled=True
            )
            logger = logging.getLogger(f"watcher-welcome-{id(self)}")
            logger.handlers = [logging.NullHandler()]
            watcher = Watcher(config, logger=logger)
            replies = []
            watcher.telegram.send_message = lambda text, **_kwargs: replies.append(text)
            watcher.telegram.get_updates = lambda **_kwargs: [
                {
                    "update_id": 1,
                    "message": {
                        "text": "/start",
                        "from": {"id": 777, "is_bot": False}, "chat": {"id": 777, "type": "private"},
                    },
                }
            ]

            watcher.sync_subscribers()
            welcome = replies[-1]

            self.assertIn("🔔 기본 설정", welcome)
            self.assertIn("신규 오픈만", welcome)
            self.assertIn("모든 요일 상영분", welcome)
            self.assertIn("잔여 좌석은 모든 A열 제외 좌석", welcome)
            self.assertIn("알림 종류 선택: /mode", welcome)
            self.assertIn("주말 상영분만 받기: /day_weekend", welcome)
            self.assertIn("잔여 좌석 대상 선택: /seat", welcome)
            self.assertIn("명당 좌석만 받기: /seat_sweet", welcome)
            self.assertIn("신규 예매 오픈은 좌석·날짜·시간 설정과 관계없이", welcome)
            self.assertIn("날짜 선택: /date · 시간 선택: /time", welcome)
            # Listing every setting made a finished subscription look unfinished.
            for command in ("/mode_all", "/mode_open", "/mode_seats", "/seat_all"):
                self.assertNotIn(command, welcome)
            self.assertLess(len(welcome.splitlines()), 18)

    def test_desc_command_explains_bot_and_usage(self):
        with tempfile.TemporaryDirectory() as temporary:
            config = dataclasses.replace(
                make_config(Path(temporary)), subscriptions_enabled=True
            )
            logger = logging.getLogger(f"watcher-desc-{id(self)}")
            logger.handlers = [logging.NullHandler()]
            watcher = Watcher(config, logger=logger)
            replies = []
            watcher.telegram.get_updates = lambda **_kwargs: [
                {
                    "update_id": 20,
                    "message": {
                        "text": "/desc@YongsanBot",
                        "chat": {
                            "id": 111222,
                            "type": "private",
                            "first_name": "구독자",
                        },
                    },
                }
            ]
            watcher.telegram.send_message = (
                lambda text, **kwargs: replies.append((kwargs.get("chat_id"), text))
            )

            watcher.sync_subscribers()

            self.assertEqual(replies[0][0], "111222")
            description = replies[0][1]
            self.assertIn("CGV 용산아이파크몰 IMAX", description)
            self.assertIn("오디세이 예매 오픈", description)
            self.assertIn("오늘부터 28일", description)
            self.assertIn("A열만 남은 경우", description)
            self.assertIn("⚙️ 기본 설정", description)
            self.assertIn("/mode — 현재 설정과 선택 방법 확인", description)
            self.assertIn(
                "/mode_all — 신규 오픈과 예매 가능 좌석 모두 받기", description
            )
            self.assertIn("/mode_open — 신규 예매 오픈만", description)
            self.assertIn("/mode_seats — 예매 가능 좌석만", description)
            self.assertIn("/day_all — 모든 요일 상영분 받기", description)
            self.assertIn("/day_weekend — 토·일 상영분만 받기", description)
            self.assertIn("영화 상영일 기준", description)
            self.assertIn("/seat_all — 모든 A열 제외 좌석 알림 (기본)", description)
            self.assertIn("/seat_sweet", description)
            self.assertIn("Extremer: F16~29, G16~29", description)
            self.assertIn("Experienced: H13~32, I13~32", description)
            self.assertIn("SweetSpot: J11~34, K11~34, L11~34", description)
            # The verified/unverified split is gone; one seat choice remains.
            self.assertNotIn("/seat_verified", description)
            self.assertNotIn("/seat_default", description)
            self.assertIn("신규 예매 오픈 알림에는 좌석·날짜·시간 제한 미적용", description)
            self.assertIn("/start — 알림 구독", description)
            self.assertIn("명당만 원하면 /seat_sweet", description)
            self.assertIn(
                "영화·극장·날짜가 선택된 예매 바로가기 링크 열기", description
            )
            self.assertIn("/stop — 알림 해지", description)
            self.assertIn("/status — 현재 구독 및 설정 확인", description)
            self.assertIn("/desc — 봇 설명과 사용 방법", description)
            self.assertIn("/coffee — 개발자에게 커피 후원", description)
            self.assertIn("/help — 전체 명령어 보기", description)
            self.assertLess(len(description), 4096)

    def test_coffee_command_shows_buy_me_a_coffee_donation_link(self):
        with tempfile.TemporaryDirectory() as temporary:
            config = dataclasses.replace(
                make_config(Path(temporary)), subscriptions_enabled=True,
                coffee_url="https://example.invalid/coffee",
            )
            logger = logging.getLogger(f"watcher-coffee-{id(self)}")
            logger.handlers = [logging.NullHandler()]
            watcher = Watcher(config, logger=logger)
            replies = []
            watcher.telegram.get_updates = lambda **_kwargs: [
                {
                    "update_id": 21,
                    "message": {
                        "text": "/coffee@YongsanBot",
                        "chat": {
                            "id": 111222,
                            "type": "private",
                            "first_name": "구독자",
                        },
                    },
                }
            ]
            watcher.telegram.send_message = (
                lambda text, **kwargs: replies.append((kwargs.get("chat_id"), text))
            )

            watcher.sync_subscribers()

            self.assertEqual(replies[0][0], "111222")
            self.assertIn("커피 한 잔 후원", replies[0][1])
            self.assertIn("https://example.invalid/coffee", replies[0][1])
            self.assertIn("Buy Me a Coffee", replies[0][1])
            self.assertIn("모든 알림 기능은 동일", replies[0][1])

    def test_telegram_commands_are_polled_while_cgv_scan_is_blocked(self):
        with tempfile.TemporaryDirectory() as temporary:
            config = dataclasses.replace(
                make_config(Path(temporary)),
                subscriptions_enabled=True,
                telegram_command_poll_seconds=2,
            )
            logger = logging.getLogger(f"watcher-command-poll-{id(self)}")
            logger.handlers = [logging.NullHandler()]
            watcher = Watcher(config, logger=logger)
            scan_started = threading.Event()
            release_scan = threading.Event()
            command_replied = threading.Event()
            command_stop = threading.Event()

            def blocked_fetch(_date):
                scan_started.set()
                release_scan.wait(2)
                return {"data": []}

            watcher.cgv.fetch_date = blocked_fetch
            watcher.telegram.get_updates = lambda **_kwargs: [
                {
                    "update_id": 22,
                    "message": {
                        "text": "/start",
                        "chat": {
                            "id": 111222,
                            "type": "private",
                            "first_name": "구독자",
                        },
                    },
                }
            ]

            def record_reply(_text, **_kwargs):
                command_replied.set()
                command_stop.set()

            watcher.telegram.send_message = record_reply
            scan_thread = threading.Thread(target=watcher.run_cycle)
            command_thread = threading.Thread(
                target=run_command_loop,
                args=(watcher, command_stop),
            )
            scan_thread.start()
            self.assertTrue(scan_started.wait(1))
            command_thread.start()
            try:
                self.assertTrue(command_replied.wait(1))
                self.assertTrue(watcher.state.is_subscribed("111222"))
            finally:
                command_stop.set()
                release_scan.set()
                command_thread.join(2)
                scan_thread.join(2)

    def test_successful_send_is_persisted_and_not_repeated(self):
        with tempfile.TemporaryDirectory() as temporary:
            project_dir = Path(temporary)
            config = make_config(project_dir)
            logger = logging.getLogger(f"watcher-test-{id(self)}")
            logger.handlers = [logging.NullHandler()]
            watcher = Watcher(config, logger=logger)
            watcher.cgv.fetch_date = lambda _date: {
                "data": [
                    {
                        "screenName": "IMAX관",
                        "scnYmd": "20260826",
                        "scnFrTm": "1430",
                        "frSeatCnt": 100,
                        "stcnt": 624,
                    }
                ]
            }
            watcher.cgv.fetch_seat_snapshot = lambda session: SeatSnapshot(
                total=session.remaining_seats,
                usable=session.remaining_seats,
                mapped_total=session.remaining_seats,
                available_rows=("B",),
                available_seats=tuple(
                    ("B", str(number))
                    for number in range(1, session.remaining_seats + 1)
                ),
            )
            sent_messages = []
            watcher.telegram.send_message = (
                lambda text, **_kwargs: sent_messages.append(text)
            )

            first = watcher.run_cycle()
            second = watcher.run_cycle()

            self.assertEqual(first.new_sessions, 1)
            self.assertEqual(second.new_sessions, 0)
            # One booking-open alert, then one availability alert once the
            # seat map is read. The opening itself is never repeated.
            self.assertEqual(len(sent_messages), 2)
            self.assertIn("예매 오픈 감지", sent_messages[0])
            self.assertIn("예매 가능 좌석", sent_messages[1])
            self.assertIn("📅 상영일: 2026-08-26 (수)", sent_messages[0])
            self.assertIn("━━━━━━━━━━━━━━━━━━━━", sent_messages[0])
            self.assertIn(
                "• 14:30 - 100/624석",
                sent_messages[0],
            )
            # No seat map is read for a booking-open alert, so it carries the
            # start time and the count and nothing about seat locations.
            self.assertNotIn("잔여 좌석:", sent_messages[0])
            self.assertLess(
                sent_messages[0].index("📅 상영일"),
                sent_messages[0].index("영화: 오디세이"),
            )
            self.assertLess(
                sent_messages[0].index("영화: 오디세이"),
                sent_messages[0].index("극장: 용산아이파크몰"),
            )
            self.assertNotIn("잔여좌석/총좌석:", sent_messages[0])
            self.assertTrue(config.state_file.exists())

    def test_sends_one_alert_per_cycle_while_seats_are_on_sale(self):
        with tempfile.TemporaryDirectory() as temporary:
            config = make_config(Path(temporary))
            logger = logging.getLogger(f"watcher-seat-change-{id(self)}")
            logger.handlers = [logging.NullHandler()]
            watcher = Watcher(config, logger=logger)
            remaining = {"count": 10}

            watcher.cgv.fetch_date = lambda _date: {
                "data": [
                    {
                        "scnsNm": "IMAX관",
                        "scnYmd": "20260826",
                        "scnsrtTm": "1430",
                        "scnsNo": "13",
                        "scnSseq": "4",
                        "frSeatCnt": remaining["count"],
                        "stcnt": 200,
                    }
                ]
            }
            watcher.cgv.fetch_seat_snapshot = lambda session: SeatSnapshot(
                total=session.remaining_seats,
                usable=session.remaining_seats - 2,
                mapped_total=session.remaining_seats,
                available_rows=("A", "B"),
                available_seats=tuple(
                    ("B", str(number))
                    for number in range(1, session.remaining_seats - 1)
                ),
            )
            sent_messages = []
            watcher.telegram.send_message = (
                lambda text, **_kwargs: sent_messages.append(text)
            )

            first = watcher.run_cycle()
            remaining["count"] = 9
            second = watcher.run_cycle()
            third = watcher.run_cycle()
            remaining["count"] = 0
            fourth = watcher.run_cycle()

            self.assertEqual(first.new_sessions, 1)
            self.assertEqual(second.seat_changes, 1)
            # Still on sale, so it is announced again even though nothing
            # moved -- the point of the alert is the seat, not the change.
            self.assertEqual(third.seat_changes, 1)
            self.assertEqual(fourth.seat_changes, 0)
            self.assertEqual(len(sent_messages), 3)
            self.assertIn(
                "잔여 좌석: 9/200석 (이전 10/200석)", sent_messages[1]
            )
            # The repeat has no previous count to contrast with.
            self.assertIn("잔여 좌석: 9/200석\n", sent_messages[2])
            self.assertIn(
                "좌석 번호: B1~7",
                sent_messages[1],
            )
            self.assertIn("📅 상영일: 2026-08-26 (수)", sent_messages[1])
            self.assertLess(
                sent_messages[1].index("📅 상영일"),
                sent_messages[1].index("영화: 오디세이"),
            )
            self.assertLess(
                sent_messages[1].index("영화: 오디세이"),
                sent_messages[1].index("극장: 용산아이파크몰"),
            )

    def test_suppresses_change_when_only_a_row_seats_remain(self):
        with tempfile.TemporaryDirectory() as temporary:
            config = make_config(Path(temporary))
            logger = logging.getLogger(f"watcher-a-row-change-{id(self)}")
            logger.handlers = [logging.NullHandler()]
            watcher = Watcher(config, logger=logger)
            availability = {"total": 3, "usable": 1, "rows": ("A", "B")}

            watcher.cgv.fetch_date = lambda _date: {
                "data": [
                    {
                        "scnsNm": "IMAX관",
                        "scnYmd": "20260826",
                        "scnsrtTm": "1430",
                        "scnsNo": "13",
                        "scnSseq": "4",
                        "frSeatCnt": availability["total"],
                        "stcnt": 200,
                    }
                ]
            }
            watcher.cgv.fetch_seat_snapshot = lambda _session: SeatSnapshot(
                total=availability["total"],
                usable=availability["usable"],
                mapped_total=availability["total"],
                available_rows=availability["rows"],
            )
            sent_messages = []
            watcher.telegram.send_message = (
                lambda text, **_kwargs: sent_messages.append(text)
            )

            watcher.run_cycle()
            availability.update(total=2, usable=0, rows=("A",))
            second = watcher.run_cycle()

            self.assertEqual(len(sent_messages), 1)
            self.assertEqual(second.seat_changes, 0)
            self.assertEqual(second.suppressed_row_a_only, 1)

    def test_a_new_showing_is_sent_before_row_a_can_be_ruled_out(self):
        """Row A is not checked on a booking-open alert, by design.

        The check costs one request per showing, and a showing that has just
        opened has its whole auditorium free, so there is nothing to exclude.
        Only a restart, which makes every showing look new again, can reach a
        row-A-only showing here.
        """

        with tempfile.TemporaryDirectory() as temporary:
            config = make_config(Path(temporary))
            logger = logging.getLogger(f"watcher-row-a-{id(self)}")
            logger.handlers = [logging.NullHandler()]
            watcher = Watcher(config, logger=logger)

            watcher.cgv.fetch_date = lambda _date: {
                "data": [
                    {
                        "scnsNm": "IMAX관",
                        "scnYmd": "20260826",
                        "scnsrtTm": "1430",
                        "scnsNo": "13",
                        "scnSseq": "4",
                        "frSeatCnt": 2,
                        "stcnt": 200,
                    }
                ]
            }
            seat_calls = []

            def seat(_session):
                seat_calls.append(_session.start_time)
                return SeatSnapshot(
                    total=2, usable=0, mapped_total=2, available_rows=("A",)
                )

            watcher.cgv.fetch_seat_snapshot = seat
            sent_messages = []
            watcher.telegram.send_message = (
                lambda text, **_kwargs: sent_messages.append(text)
            )

            first = watcher.run_cycle()

            self.assertEqual(seat_calls, [])
            self.assertEqual(first.new_sessions, 1)
            self.assertEqual(len(sent_messages), 1)

            # The very next cycle reads the map, and from then on the row-A
            # rule applies again: no further alert for this showing.
            second = watcher.run_cycle()

            self.assertEqual(seat_calls, ["14:30"])
            self.assertEqual(second.new_sessions, 0)
            self.assertEqual(len(sent_messages), 1)

    def test_defers_new_alert_after_seat_detail_error_then_retries(self):
        with tempfile.TemporaryDirectory() as temporary:
            config = make_config(Path(temporary))
            logger = logging.getLogger(f"watcher-deferred-detail-{id(self)}")
            logger.handlers = [logging.NullHandler()]
            watcher = Watcher(config, logger=logger)
            watcher.cgv.fetch_date = lambda _date: {
                "data": [
                    {
                        "scnsNm": "IMAX관",
                        "scnYmd": "20260826",
                        "scnsrtTm": "1430",
                        "scnsNo": "13",
                        "scnSseq": "4",
                        "frSeatCnt": 2,
                        "stcnt": 200,
                    }
                ]
            }
            detail_available = {"value": False}

            def fetch_seat_snapshot(_session):
                if not detail_available["value"]:
                    raise FetchError("일시적인 좌석 응답 해석 실패")
                return SeatSnapshot(
                    total=2,
                    usable=2,
                    mapped_total=2,
                    available_rows=("B",),
                )

            watcher.cgv.fetch_seat_snapshot = fetch_seat_snapshot
            sent_messages = []
            watcher.telegram.send_message = (
                lambda text, **_kwargs: sent_messages.append(text)
            )

            first = watcher.run_cycle()
            session = BookingSession(date="2026-08-26", start_time="14:30")
            key = session.notification_key(site_no="0013", movie_no="30001323")
            # A seat request that cannot succeed no longer delays the alert,
            # because the alert never waited for one.
            self.assertEqual(first.new_sessions, 1)
            self.assertEqual(first.seat_detail_errors, 0)
            self.assertTrue(watcher.state.was_notified(key))
            self.assertEqual(len(sent_messages), 1)

            # The baseline read is what now hits the failure, and it is the
            # one that gets put on the backoff.
            second = watcher.run_cycle()

            self.assertEqual(second.new_sessions, 0)
            self.assertEqual(second.seat_detail_errors, 1)
            self.assertIn(key, watcher.state.data["deferred"])
            self.assertEqual(len(sent_messages), 1)

            # Backoff in effect: the next cycles coast instead of re-asking.
            detail_available["value"] = True
            seat_calls_before = second.seat_detail_errors
            third = watcher.run_cycle()

            self.assertEqual(third.seat_detail_errors, 0)
            self.assertEqual(third.deferred_rechecks_skipped, 1)
            self.assertIsNone(watcher.state.seat_snapshot(key).usable)
            self.assertEqual(len(sent_messages), 1)
            self.assertEqual(seat_calls_before, 1)

    def test_a_new_session_alerts_without_asking_for_seat_detail(self):
        with tempfile.TemporaryDirectory() as temporary:
            config = make_config(Path(temporary))
            logger = logging.getLogger(f"watcher-fallback-new-{id(self)}")
            logger.handlers = [logging.NullHandler()]
            watcher = Watcher(config, logger=logger)
            watcher.cgv.fetch_date = lambda _date: {
                "data": [
                    {
                        "scnsNm": "IMAX관",
                        "scnYmd": "20260826",
                        "scnsrtTm": "1430",
                        "scnsNo": "13",
                        "scnSseq": "4",
                        "frSeatCnt": 7,
                        "stcnt": 200,
                    }
                ]
            }

            def fail_seat_detail(_session):
                raise FetchError("CGV 응답 오류: HTTP 429")

            watcher.cgv.fetch_seat_snapshot = fail_seat_detail
            sent_messages = []
            watcher.telegram.send_message = (
                lambda text, **_kwargs: sent_messages.append(text)
            )

            result = watcher.run_cycle()
            session = BookingSession(date="2026-08-26", start_time="14:30")
            key = session.notification_key(site_no="0013", movie_no="30001323")

            self.assertEqual(result.new_sessions, 1)
            self.assertEqual(result.deferred_seat_details, 0)
            # The failing seat request is never made, so it cannot be counted.
            self.assertEqual(result.seat_detail_errors, 0)
            self.assertEqual(len(sent_messages), 1)
            self.assertIn("7/200석", sent_messages[0])
            # No seat map was read, so the alert claims nothing about row A —
            # neither a seat list nor the "unverified" warning that goes with
            # falling back to the schedule total.
            self.assertNotIn("A열", sent_messages[0])
            self.assertTrue(watcher.state.was_notified(key))

    def test_alerts_seat_change_with_seven_seats_after_detail_error(self):
        with tempfile.TemporaryDirectory() as temporary:
            config = make_config(Path(temporary))
            logger = logging.getLogger(f"watcher-fallback-change-{id(self)}")
            logger.handlers = [logging.NullHandler()]
            watcher = Watcher(config, logger=logger)
            remaining = {"count": 8}
            watcher.cgv.fetch_date = lambda _date: {
                "data": [
                    {
                        "scnsNm": "IMAX관",
                        "scnYmd": "20260826",
                        "scnsrtTm": "1430",
                        "scnsNo": "13",
                        "scnSseq": "4",
                        "frSeatCnt": remaining["count"],
                        "stcnt": 200,
                    }
                ]
            }

            def fetch_seat_snapshot(session):
                if session.remaining_seats == 7:
                    raise FetchError("일시적인 좌석 응답 해석 실패")
                return SeatSnapshot(
                    total=8,
                    usable=8,
                    mapped_total=8,
                    available_rows=("B",),
                )

            watcher.cgv.fetch_seat_snapshot = fetch_seat_snapshot
            sent_messages = []
            watcher.telegram.send_message = (
                lambda text, **_kwargs: sent_messages.append(text)
            )

            first = watcher.run_cycle()
            remaining["count"] = 7
            second = watcher.run_cycle()

            self.assertEqual(first.new_sessions, 1)
            self.assertEqual(second.seat_changes, 1)
            self.assertEqual(second.deferred_seat_details, 0)
            self.assertEqual(second.seat_detail_errors, 1)
            self.assertEqual(second.unclassified_fallback_alerts, 1)
            self.assertEqual(len(sent_messages), 2)
            self.assertIn("7/200석 (이전 8/200석)", sent_messages[1])
            self.assertIn("A열 여부 미확인", sent_messages[1])

    def test_suppresses_change_to_zero_remaining_seats(self):
        with tempfile.TemporaryDirectory() as temporary:
            config = make_config(Path(temporary))
            logger = logging.getLogger(f"watcher-sold-out-{id(self)}")
            logger.handlers = [logging.NullHandler()]
            watcher = Watcher(config, logger=logger)
            remaining = {"count": 1}
            watcher.cgv.fetch_date = lambda _date: {
                "data": [
                    {
                        "scnsNm": "IMAX관",
                        "scnYmd": "20260826",
                        "scnsrtTm": "1430",
                        "scnsNo": "13",
                        "scnSseq": "4",
                        "frSeatCnt": remaining["count"],
                        "stcnt": 200,
                    }
                ]
            }
            watcher.cgv.fetch_seat_snapshot = lambda _session: SeatSnapshot(
                total=1,
                usable=1,
                mapped_total=1,
                available_rows=("B",),
            )
            sent_messages = []
            watcher.telegram.send_message = (
                lambda text, **_kwargs: sent_messages.append(text)
            )

            first = watcher.run_cycle()
            remaining["count"] = 0
            second = watcher.run_cycle()
            third = watcher.run_cycle()

            self.assertEqual(first.new_sessions, 1)
            self.assertEqual(second.seat_changes, 0)
            self.assertEqual(second.suppressed_sold_out, 1)
            self.assertEqual(third.seat_changes, 0)
            self.assertEqual(len(sent_messages), 1)


class CgvClientTests(unittest.TestCase):
    def test_reuses_one_https_connection_for_multiple_cgv_requests(self):
        class FakeResponse:
            status = 200

            def read(self, _limit):
                return b'{"data": []}'

            def getheader(self, name, default=""):
                return "application/json" if name == "Content-Type" else default

        class FakeConnection:
            def __init__(self):
                self.requests = 0

            def request(self, _method, _target, *, headers):
                self.requests += 1
                self.assert_no_login(headers)

            @staticmethod
            def assert_no_login(headers):
                lowered = {key.lower() for key in headers}
                if "authorization" in lowered or "cookie" in lowered:
                    raise AssertionError("login headers must not be sent")

            def getresponse(self):
                return FakeResponse()

        with tempfile.TemporaryDirectory() as temporary:
            client = CgvClient(make_config(Path(temporary)))
            connection = FakeConnection()
            with patch(
                "watcher.http.client.HTTPSConnection", return_value=connection
            ) as created:
                client.fetch_date(dt.date(2026, 8, 26))
                client.fetch_date(dt.date(2026, 8, 27))

            self.assertEqual(created.call_count, 1)
            self.assertEqual(connection.requests, 2)

    def test_a_403_names_which_side_blocked_the_request(self):
        cases = [
            (
                b"<html>\xeb\xb9\x84\xec\xa0\x95\xec\x83\x81\xec\xa0\x81\xec\x9c\xbc\xeb\xa1\x9c CGV\xec\x97\x90 \xec\xa0\x91\xec\x86\x8d</html>",
                {"Server": "nginx"},
                ["CGV 자체 차단 페이지", "server=nginx"],
                ["cf-ray"],
            ),
            (
                b"<html>Attention Required! | Cloudflare</html>",
                {"Server": "cloudflare", "CF-RAY": "8d1-ICN"},
                ["Cloudflare 차단 페이지", "server=cloudflare", "cf-ray 있음"],
                ["8d1-ICN"],  # the ray id itself is not echoed
            ),
        ]
        for body, headers, expected, absent in cases:
            class FakeResponse:
                status = 403

                def read(self, _limit):
                    return body

                def getheader(self, name, default=""):
                    return headers.get(name, default)

            class FakeConnection:
                def request(self, *_args, **_kwargs):
                    return None

                def getresponse(self):
                    return FakeResponse()

            with self.subTest(expected=expected[0]):
                with tempfile.TemporaryDirectory() as temporary:
                    client = CgvClient(make_config(Path(temporary)))
                    with patch(
                        "watcher.http.client.HTTPSConnection",
                        return_value=FakeConnection(),
                    ):
                        with self.assertRaises(FetchError) as raised:
                            client.fetch_date(dt.date(2026, 8, 26))
                message = str(raised.exception)
                self.assertIn("HTTP 403", message)
                for fragment in expected:
                    self.assertIn(fragment, message)
                for fragment in absent:
                    self.assertNotIn(fragment, message)

    def test_reconnects_once_when_a_pooled_connection_was_closed(self):
        class FakeResponse:
            status = 200

            def read(self, _limit):
                return b'{"data": []}'

            def getheader(self, name, default=""):
                return "application/json" if name == "Content-Type" else default

        class ClosedConnection:
            def request(self, *_args, **_kwargs):
                raise http.client.RemoteDisconnected("closed")

            def close(self):
                return None

        class HealthyConnection:
            def request(self, *_args, **_kwargs):
                return None

            def getresponse(self):
                return FakeResponse()

        with tempfile.TemporaryDirectory() as temporary:
            client = CgvClient(make_config(Path(temporary)))
            with patch(
                "watcher.http.client.HTTPSConnection",
                side_effect=[ClosedConnection(), HealthyConnection()],
            ) as created:
                payload = client.fetch_date(dt.date(2026, 8, 26))

            self.assertEqual(payload, {"data": []})
            self.assertEqual(created.call_count, 2)

    def test_anonymous_request_has_expected_query_and_no_login_headers(self):
        class FakeResponse:
            status = 200

            def read(self, _limit):
                return b'{"data": []}'

            def getheader(self, name, default=""):
                return "application/json" if name == "Content-Type" else default

        class FakeConnection:
            def __init__(self):
                self.calls = []

            def request(self, method, target, *, headers):
                self.calls.append((method, target, headers))

            def getresponse(self):
                return FakeResponse()

        with tempfile.TemporaryDirectory() as temporary:
            config = make_config(Path(temporary))
            client = CgvClient(config)
            connection = FakeConnection()
            with patch.object(client, "_connection_for", return_value=connection):
                payload = client.fetch_date(dt.date(2026, 8, 26))

            _method, target, request_headers = connection.calls[0]
            headers = {key.lower(): value for key, value in request_headers.items()}
            query = dict(
                urllib.parse.parse_qsl(
                    urllib.parse.urlsplit(target).query,
                    keep_blank_values=True,
                )
            )
            self.assertEqual(payload, {"data": []})
            self.assertNotIn("authorization", headers)
            self.assertNotIn("cookie", headers)
            self.assertEqual(query["siteNo"], "0013")
            self.assertEqual(query["movNo"], "30001323")
            self.assertEqual(query["scnYmd"], "20260826")

    def test_seat_request_is_anonymous_and_uses_schedule_identifiers(self):
        class FakeResponse:
            status = 200

            def read(self, _limit):
                return b'{"data": {"items": []}}'

            def getheader(self, name, default=""):
                return "application/json" if name == "Content-Type" else default

        class FakeConnection:
            def __init__(self):
                self.calls = []

            def request(self, method, target, *, headers):
                self.calls.append((method, target, headers))

            def getresponse(self):
                return FakeResponse()

        with tempfile.TemporaryDirectory() as temporary:
            config = make_config(Path(temporary))
            client = CgvClient(config)
            session = BookingSession(
                date="2026-08-26",
                start_time="14:30",
                screen_no="13",
                screen_sequence="4",
                remaining_seats=182,
            )
            connection = FakeConnection()
            with patch.object(client, "_connection_for", return_value=connection):
                snapshot = client.fetch_seat_snapshot(session)

            _method, target, request_headers = connection.calls[0]
            headers = {key.lower(): value for key, value in request_headers.items()}
            query = dict(
                urllib.parse.parse_qsl(
                    urllib.parse.urlsplit(target).query,
                    keep_blank_values=True,
                )
            )
            self.assertEqual(snapshot.total, 182)
            self.assertNotIn("authorization", headers)
            self.assertNotIn("cookie", headers)
            self.assertEqual(query["scnsNo"], "13")
            self.assertEqual(query["scnSseq"], "4")
            self.assertEqual(query["custNo"], "")


if __name__ == "__main__":
    unittest.main()


class DocumentedCommandTests(unittest.TestCase):
    """Every command a subscriber can see must actually do something."""

    REPO = Path(__file__).resolve().parent.parent

    def _handled_commands(self) -> set[str]:
        source = (self.REPO / "watcher.py").read_text(encoding="utf-8")
        return set(re.findall(r'"(/[a-z0-9_]+)"', source))

    def test_botfather_list_only_registers_commands_that_exist(self):
        development = (self.REPO / "DEVELOPMENT.md").read_text(encoding="utf-8")
        block = development.split("`/setcommands`")[1].split("```")[1]
        listed = {
            f"/{line.split(' - ')[0].strip()}"
            for line in block.splitlines()
            if " - " in line
        }

        self.assertTrue(listed, "BotFather 목록을 찾지 못했습니다")
        # A command in the menu that the bot ignores answers with the generic
        # "unknown command" reply, which reads as the bot being broken.
        self.assertEqual(listed - self._handled_commands(), set())

    def test_readme_table_only_lists_commands_that_exist(self):
        readme = (self.REPO / "README.md").read_text(encoding="utf-8")
        listed = set(re.findall(r"^\| `(/[a-z0-9_]+)` \|", readme, re.MULTILINE))

        self.assertTrue(listed, "README 명령어 표를 찾지 못했습니다")
        self.assertEqual(listed - self._handled_commands(), set())

    def _botfather_commands(self) -> list[str]:
        development = (self.REPO / "DEVELOPMENT.md").read_text(encoding="utf-8")
        block = development.split("`/setcommands`")[1].split("```")[1]
        return [
            f"/{line.split(' - ')[0].strip()}"
            for line in block.splitlines()
            if " - " in line
        ]

    def test_readme_lists_the_registered_commands_in_the_same_order(self):
        readme = (self.REPO / "README.md").read_text(encoding="utf-8")
        table = readme.split("| 명령어 | 기능 |")[1].split("\n\n")[0]
        listed = re.findall(r"^\| `(/[a-z0-9_]+)` \|", table, re.MULTILINE)

        # Subscribers see the BotFather menu and the README table side by
        # side; a different order or a missing entry reads as a broken bot.
        self.assertEqual(listed, self._botfather_commands())

    def test_help_matches_the_registered_commands(self):
        # Check the actual multi-film help renderer, not legacy single-film source text.
        with tempfile.TemporaryDirectory() as tmp:
            cfg = dataclasses.replace(make_config(Path(tmp)), multi_movie_enabled=True)
            for lang in ("ko", "en"):
                listed = re.findall(r"^(/[a-z0-9_]+) —", public_help(lang, cfg), re.M)
                self.assertEqual(listed, self._botfather_commands())

    def test_documented_settings_exist_in_the_code(self):
        source = (self.REPO / "watcher.py").read_text(encoding="utf-8")
        known = set(re.findall(r'value\(\s*"([A-Z_0-9]+)"', source))

        for name, pattern in (
            ("DEVELOPMENT.md", r"`([A-Z_][A-Z_0-9]{4,})`"),
            (".env.example", r"^#?\s*([A-Z_][A-Z_0-9]{4,})="),
        ):
            documented = set(
                re.findall(
                    pattern,
                    (self.REPO / name).read_text(encoding="utf-8"),
                    re.MULTILINE,
                )
            )
            self.assertTrue(documented, f"{name}에서 설정값을 찾지 못했습니다")
            self.assertEqual(
                documented - known, set(), f"{name}에 없는 설정이 적혀 있습니다"
            )

    def test_the_landing_page_only_advertises_real_commands(self):
        page = (self.REPO / "docs" / "index.html").read_text(encoding="utf-8")
        listed = set(re.findall(r"<code>(/[a-z0-9_]+)</code>", page))

        self.assertTrue(listed, "소개 페이지에서 명령어를 찾지 못했습니다")
        self.assertEqual(listed - self._handled_commands(), set())

    def test_search_engines_are_invited_to_index_the_landing_page(self):
        page = (self.REPO / "docs" / "index.html").read_text(encoding="utf-8")
        robots = (self.REPO / "docs" / "robots.txt").read_text(encoding="utf-8")
        sitemap = (self.REPO / "docs" / "sitemap.xml").read_text(encoding="utf-8")
        site_url = "https://yuemyname.github.io/yongam-bot/"

        self.assertIn('name="robots" content="index, follow', page)
        self.assertIn('name="google-site-verification"', page)
        self.assertIn('name="keywords" content="용아맥 알람, 용아맥 알림', page)
        self.assertIn(f'<link rel="canonical" href="{site_url}">', page)
        self.assertIn(f'<meta property="og:url" content="{site_url}">', page)
        self.assertIn("yongam-bot", page)
        self.assertIn('"@type": "WebSite"', page)
        self.assertIn("User-agent: *", robots)
        self.assertIn("Allow: /", robots)
        self.assertIn(f"Sitemap: {site_url}sitemap.xml", robots)
        self.assertIn(f"<loc>{site_url}</loc>", sitemap)
        self.assertRegex(sitemap, r"<lastmod>\d{4}-\d{2}-\d{2}</lastmod>")
        # The page is what a stranger reads before installing anything, so the
        # two promises the bot must never break belong in the drift check too.
        self.assertIn("자동 예매나 좌석 선점 기능은 <strong>없습니다.</strong>", page)
        self.assertIn("요구하지도 저장하지도 않습니다", page)

    def test_the_operator_command_stays_out_of_public_lists(self):
        development = (self.REPO / "DEVELOPMENT.md").read_text(encoding="utf-8")
        readme = (self.REPO / "README.md").read_text(encoding="utf-8")
        block = development.split("`/setcommands`")[1].split("```")[1]

        page = (self.REPO / "docs" / "index.html").read_text(encoding="utf-8")
        botfather = self._botfather_commands()

        # Tied to the constants so a new or renamed operator-only command
        # cannot quietly be published to every subscriber.  Prose counts
        # too, not only the command table: a passing mention still tells
        # strangers the command exists.
        for command in sorted(ADMIN_COMMANDS):
            with self.subTest(command=command):
                mention = re.compile(rf"(?<![\w/]){re.escape(command)}(?![\w])")
                self.assertNotIn(command, botfather)
                self.assertIsNone(
                    re.search(rf"^{re.escape(command.lstrip('/'))} -", block, re.M)
                )
                self.assertIsNone(mention.search(readme), "README.md")
                self.assertIsNone(mention.search(page), "docs/index.html")
