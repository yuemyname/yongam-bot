"""Movie catalog, per-chat selections and localized Telegram controls.

Only the polling worker populates the catalog; commands never call CGV.
State and outbox updates share StateStore's re-entrant lock and atomic save.
"""
from __future__ import annotations

import copy
import dataclasses
import datetime as dt
import re

DOOMSDAY_MOVIE_NO = "30001943"
# Public links used by guides and keyboards, not alert delivery destinations.
YONGSAN_CHANNELS = (
    ("용아맥", "Yongsan IMAX", "https://t.me/cgvimax"),
    ("용포디", "Yongsan 4DX", "https://t.me/cgv4dx"),
    ("용스엑", "Yongsan SCREENX", "https://t.me/cgvscreenx"),
)


def channel_guide(lang, config, *, imax_in_intro=False):
    if config.site_no != "0013" or not config.opening_channel_id:
        return ""
    title = choose(lang, "📢 용산 특별관 채널", "📢 Yongsan cinema channels")
    channels = YONGSAN_CHANNELS[1:] if imax_in_intro else YONGSAN_CHANNELS
    links = [f"{choose(lang, ko, en)} · {url}" for ko, en, url in channels]
    if config.public_channels_paused:
        return "\n".join((title, *links, "", choose(lang,
            "현재 세 채널의 자동 알림은 잠시 쉬고 있어요. 개인 봇 알림은 그대로예요.",
            "Automatic alerts in all three channels are paused. Your personal bot alerts are unchanged.")))
    if imax_in_intro:
        return "\n".join((choose(lang, "📢 다른 용산 특별관 채널", "📢 Other Yongsan cinema channels"), *links))
    imax_note = choose(lang,
        "용아맥 채널에서는 영화를 따로 고를 수 없고, 용산 IMAX에서 예매가 열리는 모든 영화의 알림을 받아요. "
        "용아맥 채널에 먼저 게시하므로 개인 봇 알림보다 먼저 받아볼 수 있어요.",
        "The IMAX channel covers booking openings for every film at Yongsan IMAX. "
        "You can’t filter by film there. We post to the IMAX channel first, so its alerts may reach you before the bot’s personal alerts.")
    return "\n".join((title, *links, "", imax_note))




def choose(lang, ko, en):
    return en if lang == "en" else ko


def plain_message_reply(lang, config):
    notice = choose(lang,
        "💬 자동 안내\n\n"
        "보내주신 메시지는 AI가 아니라 운영자가 직접 읽어요. 답장이 늦을 수 있어요.\n\n"
        "메시지로 요청하셔도 알림 설정은 바뀌지 않아요. 아래 명령어를 눌러 직접 설정해 주세요 😊",
        "💬 Automatic reply\n\n"
        "A human operator reads your messages, not an AI chatbot. Replies may take a while.\n\n"
        "Sending a message won’t change your alerts. Tap a command below to set them up yourself.")
    commands = []
    if config.multi_movie_enabled and not config.all_imax_movies:
        commands.append(choose(lang, "/movies — 영화 선택", "/movies — Choose movies"))
    commands.extend((
        choose(lang, "/day — 상영 요일 설정", "/day — Choose show days"),
        choose(lang, "/status — 현재 설정 확인", "/status — Check your settings"),
        choose(lang, "/help — 전체 명령어 보기", "/help — See all commands"),
    ))
    return notice + "\n\n" + "\n".join(commands)


def signup_imax_channel_intro(lang):
    url = YONGSAN_CHANNELS[0][2]
    return choose(lang,
        f"📢 용아맥 예매 오픈을 더 빨리 알고 싶다면?\n\n용아맥 채널 바로가기: {url}\n"
        "채널에는 용산 IMAX 예매 오픈 소식을 먼저 올려서 봇보다 알림을 빨리 받을 수 있어요.\n\n"
        "채널은 모든 영화의 오픈 소식을 전해요. 원하는 영화만 골라 받고 싶다면 이 봇에서 아래 영화를 선택해 주세요. 🍿",
        f"📢 Want to hear about Yongsan IMAX openings sooner?\n\nJoin the Yongsan IMAX channel: {url}\n"
        "We post openings to the channel first, so its alerts may reach you before the bot’s.\n\n"
        "The channel covers every film. If you only want alerts for certain movies, choose them below. 🍿")


def developer_reply(lang, config):
    if not config.developer_url:
        return choose(lang, "현재 등록된 개발자 문의 링크가 없습니다.",
                      "No developer contact link is configured.")
    return choose(lang,
        f"💬 개발자에게 문의하기\n\n문의와 오류 제보는 아래 링크로 DM을 보내주세요.\n"
        f"{config.developer_url}\n\nCGV 공식 고객센터가 아닌, 용아맥 알림 봇 개발자의 계정입니다.",
        f"💬 Developer contact (not CGV support)\n{config.developer_url}")


def coffee_reply(lang, config):
    title = choose(lang, "☕ 개발자에게 커피 한 잔 후원하기", "☕ Buy the developer a coffee")
    kakao = choose(lang, "카카오페이", "Kakao Pay")
    note = choose(lang, "후원 여부와 관계없이 모든 알림 기능은 동일하게 제공됩니다.",
                  "All alerts are available regardless of donations.")
    links = []
    if config.kakao_pay_url:
        links.append(f"{kakao}: {config.kakao_pay_url}")
    if config.coffee_url:
        links.append(f"Buy Me a Coffee: {config.coffee_url}")
    if not links:
        return choose(lang, "현재 등록된 후원 링크가 없습니다.", "No donation links are configured.")
    return title + "\n\n" + "\n".join(links) + "\n\n" + note


def optional_movie_rule(lang):
    return choose(lang,
        "‘전체 영화’는 앞으로 추가될 영화도 포함해요. 원하는 영화만 받으려면 제목을 누르세요. ‘수신 안 함’은 구독을 유지하고 개인 영화 알림만 꺼요. 처음 구독하거나 마지막 개별 영화 선택을 해제하면 기본값은 ‘용산 IMAX 모든 영화’예요.",
        "All films includes future additions. Tap titles to follow specific films. No movie alerts keeps your subscription but mutes personal movie alerts. The default, also used after removing your last title, is all Yongsan IMAX films.")


def movie_scope_label(lang, scope):
    return choose(lang, *{
        "all": ("전체 영화", "All films"),
        "none": ("수신 안 함", "No movie alerts"),
        "default": ("기본 · 용산 IMAX 모든 영화", "Default · All Yongsan IMAX films"),
    }[scope])


def _movie_summary_chunks(header, blocks, limit=4000):
    """Keep dates together, except for a date exceeding Telegram's limit.

    An oversized date is split at line boundaries without losing any time
    rows or repeating its booking link. Count UTF-16 units for emoji titles.
    """
    def fits(text):
        return len(text.encode("utf-16-le")) // 2 <= limit

    chunk = header
    for block in blocks:
        if fits(chunk + "\n\n" + block):
            chunk += "\n\n" + block
            continue
        if chunk != header:
            yield chunk
            chunk = header
        if fits(header + "\n\n" + block):
            chunk += "\n\n" + block
            continue
        for line in block.splitlines():
            if not fits(header + "\n\n" + line):
                raise ValueError("Movie summary line exceeds Telegram message limit")
            separator = "\n\n" if chunk == header else "\n"
            if not fits(chunk + separator + line):
                yield chunk
                chunk = header
                separator = "\n\n"
            chunk += separator + line
    if chunk != header:
        yield chunk


class MovieStateMixin:
    all_imax_movies = False
    optional_movie_picker = False
    def configure_movies(self, movie_no, movie_label):
        with self._lock:
            self.default_movie_no = movie_no
            for name in ("movie_catalog", "movie_sessions", "languages"):
                if not isinstance(self.data.setdefault(name, {}), dict):
                    raise RuntimeError(f"Invalid persisted {name}")
            self.data.setdefault("movie_catalog_initialized", False)
            self.default_movie_label = movie_label

    def configure_opening_watch(self, config):
        """Seed from past, site-scoped showing records, never from a movie's mere catalog presence."""
        self._opening_watch = None
        self._prelisted_movies = {n for n, _ in config.opening_targets()}
        if not (config.multi_movie_enabled and config.scan_mode == "monthly"
                and config.monthly_priority_date and config.monthly_pin_movie_no and config.monthly_follow_movies):
            return
        pin = config.monthly_priority_date.isoformat()
        trigger = config.monthly_pin_movie_no
        key = f"{config.site_no}:{trigger}:{pin}"
        with self._lock:
            record = self.data.setdefault("opening_watches", {}).setdefault(key, {"opened": False, "latest": {}})
            record.setdefault("days", {})
            self._opening_watch = (record, pin, trigger, set(config.monthly_follow_movies) | {trigger})
            for saved in self.data["notified"]:
                parts = saved.split(":", 3)
                if len(parts) == 4 and parts[0] == config.site_no and ":regular:" not in parts[3]:
                    self.note_open_showing(parts[1], parts[2])

    def note_open_showing(self, number, day):
        """Latch the exact opening and keep per-film high-water marks after a sold-out/removed listing."""
        watch = getattr(self, "_opening_watch", None)
        if not watch or number not in watch[3]:
            return False
        try:
            day = dt.date.fromisoformat(day).isoformat()
        except (ValueError, TypeError):
            return False
        record, pin, trigger, _ = watch
        with self._lock:
            record["days"].setdefault(number, {})[day] = True
            latest = record["latest"]
            latest[number] = max(day, latest.get(number, day))
            if not record["opened"] and (number, day) == (trigger, pin):
                record["opened"] = True
                return True
        return False

    def retire_standard_openings(self):
        """Preserve old dedup keys and subscribers, but never use standard shows as IMAX evidence."""
        with self._lock:
            number = DOOMSDAY_MOVIE_NO
            regular, imax = set(), set()
            for key in self.data["notified"]:
                parts = key.split(":", 3)
                if len(parts) == 4 and parts[:2] == ["0013", number]:
                    _, _, day, suffix = parts
                    (regular if ":regular:" in suffix else imax).add(day)
            changed = False
            for day, cached in self.data["movie_sessions"].items():
                kept = []
                for show in cached.get("sessions", []):
                    if show.get("movie_no") == number:
                        if show.get("regular_room"):
                            regular.add(day)
                            changed = True
                            continue
                        imax.add(day)
                    kept.append(show)
                if len(kept) != len(cached.get("sessions", [])):
                    cached["sessions"] = kept
            # Drop only opens from the retired format, including unsent legacy channel copies.
            pending = self.data["pending_deliveries"]
            for key, item in list(pending.items()):
                if (item.get("movie_no") == number and item.get("category") in {"open", "channel_open"}
                        and (item.get("explicit_movie_only") or item.get("text", "").partition("\n")[0]
                             == "🎟️ CGV 예매 오픈 감지 [일반관]")):
                    del pending[key]
                    changed = True
            obsolete = regular - imax
            for key, watch in self.data.get("opening_watches", {}).items():
                if not key.startswith("0013:") or not obsolete:
                    continue
                days = watch.get("days", {}).get(number, {})
                for day in obsolete.intersection(days):
                    del days[day]
                    changed = True
                latest = watch.get("latest", {})
                if latest.get(number) in obsolete:
                    remaining = set(days) | imax
                    if remaining:
                        latest[number] = max(remaining)
                    else:
                        del latest[number]
                    changed = True
                if key.startswith(f"0013:{number}:") and key.rsplit(":", 1)[-1] in obsolete and watch.get("opened"):
                    watch["opened"] = False
                    for field in ("neighbors_complete", "neighbors_checked", "neighbor_errors"):
                        watch.pop(field, None)
                    changed = True
            return changed

    def observed_movie_dates(self):
        with self._lock:
            watch = getattr(self, "_opening_watch", None)
            if not watch:
                return {}
            return {n: set(days) for n, days in watch[0]["days"].items()}

    def cached_show_times(self, day):
        """Only the last successful Yongsan IMAX schedule supplies seat candidates."""
        with self._lock:
            rows = self.data.get("movie_sessions", {}).get(day, {}).get("sessions", ())
            return [(r["movie_no"], r["start_time"]) for r in rows
                    if r.get("date") == day and r.get("movie_no") and r.get("start_time")]

    def opening_progress(self):
        with self._lock:
            watch = getattr(self, "_opening_watch", None)
            if not watch:
                return False, {}
            return watch[0]["opened"], {n: dt.date.fromisoformat(d) for n, d in watch[0]["latest"].items()}

    def opening_scan_checkpoint(self):
        """Read the one-off sweep and per-movie gap cursors without mutating state."""
        with self._lock:
            record = self._opening_watch[0]
            return (record.get("neighbors_complete", False), set(record.get("neighbors_checked", ())),
                    dict(record.get("last_priority_gap", {})))

    def mark_opening_scan_step(self, day, *, neighbors=(), failed=False, movies=()):
        with self._lock:
            record = self._opening_watch[0]
            if day in neighbors:
                key = day.isoformat()
                checked = record.setdefault("neighbors_checked", {})
                if failed:
                    failures = record.setdefault("neighbor_errors", {})
                    failures[key] = failures.get(key, 0) + 1
                # Retry an ordinary error on the next pass, then return it to
                # regular monitoring. Access/rate-limit stops never reach here.
                if not failed or failures[key] >= 2:
                    checked[key] = True
                if all(d.isoformat() in checked for d in neighbors):
                    record["neighbors_complete"] = True
            for number in movies:
                record.setdefault("last_priority_gap", {})[number] = day.isoformat()

    def language(self, chat_id):
        with self._lock:
            return "en" if self.data.get("languages", {}).get(str(chat_id)) == "en" else "ko"

    def set_language(self, chat_id, language):
        if language not in {"ko", "en"}:
            raise ValueError("Invalid language")
        with self._lock:
            self.data.setdefault("languages", {})[str(chat_id)] = language

    def selected_movies(self, chat_id):
        with self._lock:
            record = self.data["subscribers"].get(str(chat_id), {})
            selected = record.get("movies")
            if selected is None:
                return () if self.optional_movie_picker else (getattr(self, "default_movie_no", "30001323"),)
            if not isinstance(selected, list):
                return ()  # Corrupt preferences must not broaden subscriptions.
            return tuple(x for x in selected if isinstance(x, str) and re.fullmatch(r"[0-9]{1,20}", x))

    def movie_scope(self, chat_id):
        """Old unconfigured chats stay IMAX-only until they explicitly choose All films."""
        with self._lock:
            record = self.data["subscribers"].get(str(chat_id))
            if self.optional_movie_picker and isinstance(record, dict):
                if "movie_scope" in record:
                    return "all" if record["movie_scope"] == "all" else "none"
                if record.get("movies", []) == []:
                    return "default"
            return "selected"

    def wants_movie(self, chat_id, movie_no):
        scope = self.movie_scope(chat_id)
        return scope != "none" and (self.all_imax_movies or not movie_no or scope in {"all", "default"}
                                    or movie_no in self.selected_movies(chat_id))

    def anyone_wants_movie(self, movie_no):
        return any(self.wants_movie(c, movie_no) for c in self.subscriber_ids())

    def movie_revision(self, chat_id):
        with self._lock:
            value = self.data["subscribers"].get(str(chat_id), {}).get("movie_revision", 0)
            return value if type(value) is int and value >= 0 else 0

    def set_movie_scope(self, chat_id, scope):
        if scope not in {"all", "none"} or not self.optional_movie_picker:
            return False
        with self._lock:
            chat = str(chat_id)
            record = self.data["subscribers"].get(chat)
            if not isinstance(record, dict) or record.get("movie_scope") == scope:
                return False
            record.update(movie_scope=scope, movies=[], movie_revision=self.movie_revision(chat) + 1)
            # Never clear commands, service notices, other chats or the channel.
            cancel = {"movie_summary"}
            if scope == "none":
                cancel.update({"open", "movie", "seats", "seats_sweet", "seats_unclassified"})
            pending = self.data["pending_deliveries"]
            for key, item in list(pending.items()):
                if item.get("chat_id") == chat and item.get("category") in cancel:
                    del pending[key]
            return True

    def select_movie(self, chat_id, movie_no, enabled):
        with self._lock:
            record = self.data["subscribers"].get(str(chat_id))
            if not isinstance(record, dict) or movie_no not in self.movie_catalog():
                return False
            selected = set(self.selected_movies(chat_id))
            if (movie_no in selected) == enabled:
                return False
            selected.add(movie_no) if enabled else selected.discard(movie_no)
            record.pop("movie_scope", None)
            record["movies"] = sorted(selected)
            record["movie_revision"] = self.movie_revision(chat_id) + 1
            if not enabled:
                pending = self.data["pending_deliveries"]
                for key, delivery in list(pending.items()):
                    if (delivery.get("chat_id") == str(chat_id)
                            and delivery.get("category") in {"open", "seats", "seats_sweet", "seats_unclassified", "movie_summary"}
                            and (delivery.get("category") == "movie_summary" or delivery.get("explicit_movie_only")
                                 or selected or not self.optional_movie_picker)
                            and (delivery.get("movie_no") or self.default_movie_no) == movie_no):
                        del pending[key]
            return True

    def movie_catalog(self):
        with self._lock:
            catalog = copy.deepcopy(self.data.get("movie_catalog", {}))
            default = getattr(self, "default_movie_no", "30001323")
            catalog.setdefault(default, {"title": getattr(self, "default_movie_label", "오디세이"), "first_seen": "", "last_seen": ""})
            if DOOMSDAY_MOVIE_NO in getattr(self, "_prelisted_movies", ()):
                catalog.setdefault(DOOMSDAY_MOVIE_NO, {"title": "어벤져스: 둠스데이", "first_seen": "", "last_seen": ""})
            return catalog

    def movie_catalog_ready(self):
        with self._lock:
            return self.data.get("movie_catalog_initialized") is True

    def finish_movie_baseline(self):
        with self._lock:
            if not self.movie_catalog_ready():
                self.data["movie_catalog_initialized"] = True
                self.save()


class MovieWatcherMixin:
    def _observe_movies(self, show_date, sessions, *, quiet=False):
        """An empty *successful* day replaces only that day's cached sessions."""
        now = self.config.local_now().isoformat()
        with self.state._lock:
            catalog = self.state.data["movie_catalog"]
            cache = self.state.data["movie_sessions"]
            for day in list(cache):
                if day < self.config.local_today().isoformat():
                    del cache[day]
            cache[show_date.isoformat()] = {"checked_at": now, "sessions": [dataclasses.asdict(s) for s in sessions]}
            for session in sessions:
                number = session.movie_no
                if not number:
                    continue
                if session.date == show_date.isoformat() and self.state.note_open_showing(number, session.date):
                    self.logger.info("지정 상영일 오픈 확인: %s (%s) %s.",
                                     session.movie_label, number, session.date)
                fresh = number not in catalog
                record = catalog.setdefault(number, {"first_seen": now})
                record.update(title=session.movie_label, last_seen=now)
                if fresh and not quiet and not self.config.sitewide_rotation and self.state.movie_catalog_ready():
                    for chat_id in self.state.rotate_broadcast_recipients("movie", self.state.subscriber_ids()):
                        lang = self.state.language(chat_id)
                        text = choose(lang,
                            f"🎬 용산 IMAX 새 영화 발견\n\n{session.movie_label}\n처음 확인한 상영일: {session.date}\n\n이 영화의 알림을 받으려면 아래 버튼을 누르세요. 자동 구독되지 않습니다.\n영화 선택: /movies",
                            f"🎬 New movie at Yongsan IMAX\n\n{session.movie_label}\nFirst observed show date: {session.date}\n\nTap below to receive alerts for this movie. You are not subscribed automatically.\nChoose movies: /movies")
                        self.state.queue_pending_delivery(chat_id, text, "movie", movie_no=number,
                            reply_markup={"inline_keyboard": [[{"text": choose(lang, "🔔 이 영화 알림 받기", "🔔 Follow this movie"), "callback_data": f"mv:{number}:1"}]]})
            # Discovery dedup and notifications are committed together, even
            # when there are no movie-alert subscribers yet.
            if not quiet:  # the caller commits the recovery snapshot and catalog together
                self.state.save()
        self._delivery_wake_event.set()

    def _movie_menu(self, chat_id, page=0, *, include_notes=True):
        lang = self.state.language(chat_id)
        catalog = self.state.movie_catalog()
        selected = set(self.state.selected_movies(chat_id))
        movies = sorted(catalog.items(), key=lambda item: (item[0] not in selected, item[1].get("title", ""), item[0]))
        page = max(0, min(page, max(0, (len(movies)-1)//8)))
        revision = self.state.movie_revision(chat_id)
        keyboard = [[{"text": ("✅ " if number in selected else "＋ ") + item.get("title", number)[:55],
                      "callback_data": f"mv:{number}:{int(number not in selected)}:{revision}"}]
                    for number, item in movies[page*8:page*8+8]]
        nav = []
        if page:
            nav.append({"text": "←", "callback_data": f"mp:{page-1}"})
        if (page+1)*8 < len(movies):
            nav.append({"text": "→", "callback_data": f"mp:{page+1}"})
        if nav:
            keyboard.append(nav)
        titles = ", ".join(catalog.get(n, {}).get("title", n) for n in sorted(selected)) or choose(lang, "없음", "None")
        if self.config.optional_movie_picker:
            scope = self.state.movie_scope(chat_id)
            keyboard.insert(0, [{"text": ("✅ " if scope == option else "") + movie_scope_label(lang, option),
                                 "callback_data": f"ms:{option}:{revision}"} for option in ("all", "none")])
            if scope != "selected":
                titles = movie_scope_label(lang, scope)
        text = choose(lang,
            f"🎬 알림 받을 영화 선택 ({page+1}/{max(1,(len(movies)+7)//8)})\n✅ 선택됨 · 버튼을 눌러 추가/해제 (복수 선택)\n\n현재: {titles}",
            f"🎬 Choose movies ({page+1}/{max(1,(len(movies)+7)//8)})\n✅ Selected · Tap to add/remove (multiple allowed)\n\nCurrent: {titles}")
        text += "\n\n" + (optional_movie_rule(lang) if self.config.optional_movie_picker else choose(lang,
            "새 영화는 발견 알림만 보내며 자동 선택되지 않습니다. 신규 오픈·잔여좌석 알림은 선택한 영화만 받습니다.\n목록은 조회 범위에서 한 번 이상 확인한 영화이며, 현재 상영 여부는 선택 후 안내를 확인하세요.",
            "New discoveries are announced but not selected automatically. Opening/seat alerts only cover selected movies.\nThe catalog includes previously observed movies. Select one to see cached upcoming showings."))
        if not self.state.movie_catalog_ready():
            text += choose(lang, "\n⏳ 최초 영화 목록 수집 중입니다.", "\n⏳ Building the initial catalog.")
        guide = channel_guide(lang, self.config)
        if guide:
            for ko, en, url in YONGSAN_CHANNELS:
                keyboard.append([{"text": choose(lang, f"📢 {ko} 채널 열기", f"📢 Open {en} channel"), "url": url}])
        notes = [guide] if include_notes else []
        suffix = "".join("\n\n" + note for note in notes if note)
        room = 3500 * 2 - len(suffix.encode("utf-16-le"))
        return text.encode("utf-16-le")[:room].decode("utf-16-le", errors="ignore") + suffix, {"inline_keyboard": keyboard}

    def _handle_movie_command(self, chat_id, chat_type, command, argument):
        lang = self.state.language(chat_id)
        markup = None
        if command == "/movies" and self.config.all_imax_movies:
            text = choose(lang, "영화를 선택할 필요가 없어요. 모든 용산 IMAX 영화가 대상입니다. /status — 알림 설정",
                          "No movie selection is needed. All Yongsan IMAX films are covered. /status — Alert settings")
        elif chat_type != "private":
            text = choose(lang, "영화·언어 선택은 봇과의 개인 채팅에서 이용해주세요.", "Please choose movies/language in a private chat with the bot.")
        elif command == "/language":
            if argument in {"ko", "en"}:
                self.state.set_language(chat_id, argument)
                self.state.save()
                lang = argument
            text = choose(lang, "🌐 언어: 한국어\n한국어 또는 English를 선택하세요.", "🌐 Language: English\nChoose 한국어 or English.")
            markup = {"inline_keyboard": [[{"text": "한국어", "callback_data": "lang:ko"}, {"text": "English", "callback_data": "lang:en"}]]}
        elif not self.config.multi_movie_enabled:
            text = choose(lang, "영화 선택 기능이 아직 활성화되지 않았습니다.", "Movie selection is not enabled yet.")
        elif not self.state.is_subscribed(chat_id):
            text = choose(lang, "먼저 /start로 구독해주세요.", "Please subscribe with /start first.")
        else:
            text, markup = self._movie_menu(chat_id)
        try:
            self._send_or_queue_reply(text, chat_id=chat_id, reply_markup=markup)
        except self._telegram_error as exc:
            self.logger.warning("영화/언어 명령 응답 실패: %s", exc)

    def _movie_start_reply(self, chat_id, chat_type, *, new_subscription=False):
        """Open the cached movie picker without changing existing preferences."""
        lang = self.state.language(chat_id)
        if chat_type != "private":
            if self.config.optional_movie_picker:
                return self._public_reply("/status", chat_id, "") + choose(lang,
                    "\n\n영화 선택 버튼은 봇과의 개인 채팅에서 사용할 수 있어요.",
                    "\n\nThe movie picker is available in private chats with the bot."), None
            return self._public_reply("/status", chat_id, "") + choose(lang,
                "\n\n영화 선택은 봇과의 개인 채팅에서만 가능합니다. 개인 채팅에서 /start 를 보내주세요. 이 채팅에 영화가 자동 선택되지는 않습니다.",
                "\n\nMovie selection is available only in a private chat with the bot. Send /start there. No movie is automatically selected for this chat."), None
        intro = choose(lang,
            "✅ 용산 IMAX 알림 구독 중\n",
            "✅ Subscribed to Yongsan IMAX alerts\n")
        if not self.config.optional_movie_picker:
            intro += choose(lang,
                "기존 영화 선택과 알림 설정은 유지했습니다. 아래에서 영화를 추가·해제할 수 있어요.\n\n",
                "Your movie choices and alert settings are unchanged. Add or remove movies below.\n\n") if self.state.selected_movies(chat_id) else choose(lang,
                "영화는 자동 선택되지 않습니다. 아래에서 원하는 영화를 하나 이상 선택해주세요.\n선택 전에는 영화별 신규 오픈·잔여좌석 알림을 받지 않습니다.\n\n",
                "No movie is selected automatically. Choose at least one movie below to receive its opening and seat alerts.\n\n")
        mode = self.state.alert_mode(chat_id)
        mode_labels = {"open": ("신규 오픈만", "Openings only"),
                       "all": ("신규 오픈 + 잔여좌석", "Openings + seats"),
                       "seats": ("잔여좌석만", "Seats only")}
        if self.config.optional_movie_picker and self.config.open_only_mode:
            mode_labels["all"] = mode_labels["open"]
            mode_labels["seats"] = ("받지 않음 (취소표 중단)", "Off (seat alerts disabled)")
        intro += choose(lang, f"🔔 알림 종류: {mode_labels[mode][0]}\n\n",
                        f"🔔 Alerts: {mode_labels[mode][1]}\n\n")
        promote_imax = bool(new_subscription and self.config.site_no == "0013"
                            and self.config.opening_channel_id and not self.config.public_channels_paused)
        if promote_imax:
            intro += signup_imax_channel_intro(lang) + "\n\n"
        menu, markup = self._movie_menu(chat_id, include_notes=False)  # footer includes the shared notes
        footer = choose(lang,
            "\n\n/movies — 영화 선택 다시 열기\n/status — 현재 설정\n/mode — 알림 종류 선택\n/desc — 자세한 사용법\n/language — 한국어 / English",
            "\n\n/movies — Reopen movie selection\n/status — Current settings\n/mode — Choose alert types\n/desc — Full guide\n/language — 한국어 / English")
        if notes := _public_service_notes(lang, self.config, imax_in_intro=promote_imax):
            footer += "\n\n" + notes
        if any((self.cgv_recovery_status_text(), self.seat_api_status_text(), self.telegram_send_status_text())):
            footer += choose(lang,
                "\n⚠️ 조회 또는 발송에 대기/중단 상태가 있습니다. 운영자에게 문의해주세요.",
                "\n⚠️ Lookups or delivery are paused/delayed. Contact the operator.")
        # Preserve buttons even with a long saved selection or emoji titles.
        room = 4096 - len((intro + footer).encode("utf-16-le")) // 2
        menu = menu.encode("utf-16-le")[:room * 2].decode("utf-16-le", errors="ignore")
        return intro + menu + footer, markup

    def _handle_movie_callback(self, query):
        message = query.get("message") or {}
        if not isinstance(message, dict):
            return
        chat = message.get("chat") or {}
        sender = query.get("from") or {}
        if not isinstance(chat, dict) or not isinstance(sender, dict):
            return
        chat_id = str(chat.get("id", ""))
        private_owner = (chat.get("type") == "private" and chat_id == str(sender.get("id")) and sender.get("is_bot") is False)
        try:
            self.telegram.answer_callback(str(query.get("id", "")), "" if private_owner else "Please use a private chat.")
        except self._telegram_error as exc:
            self.logger.warning("버튼 응답 실패: %s", exc)
        if not private_owner:
            return
        data = query.get("data", "")
        if not isinstance(data, str):
            return
        if data in {"lang:ko", "lang:en"}:
            self._handle_movie_command(chat_id, "private", "/language", data.split(":")[1])
            return
        if self.config.all_imax_movies:
            if data.startswith(("mv:", "mp:", "ms:")):
                self._handle_movie_command(chat_id, "private", "/movies", "")
            return
        if not self.config.multi_movie_enabled or not self.state.is_subscribed(chat_id):
            return
        match = re.fullmatch(r"mv:([0-9]{1,20}):([01])(?::([0-9]{1,12}))?", data)
        page_match = re.fullmatch(r"mp:([0-9]{1,5})", data)
        scope_match = self.config.optional_movie_picker and re.fullmatch(r"ms:(all|none):([0-9]{1,12})", data)
        if not match and not page_match and not scope_match:
            return
        with self.state._lock:
            selected = False
            revision = self.state.movie_revision(chat_id)
            if scope_match and int(scope_match[2]) == revision:
                self.state.set_movie_scope(chat_id, scope_match[1])
            if match and ((match[3] is None and (not self.config.optional_movie_picker or not revision))
                          or (match[3] is not None and int(match[3]) == revision)):
                changed = self.state.select_movie(chat_id, match[1], match[2] == "1")
                if changed and match[2] == "1":
                    self._queue_movie_selection_result(chat_id, match[1])
                    selected = True
            if not selected:
                text, markup = self._movie_menu(chat_id, int(page_match[1]) if page_match else 0)
                self.state.queue_pending_delivery(chat_id, text, "reply", reply_markup=markup)
            self.state.save()
        self._delivery_wake_event.set()

    def _queue_movie_selection_result(self, chat_id, movie_no):
        """Showings, actual /status, then a one-time intro for new subscribers."""
        self._queue_movie_summary(chat_id, movie_no)
        _, markup = self._movie_menu(chat_id)
        chunks = self._stats_reply_chunks(self._status_reply(chat_id), heading=choose(
            self.state.language(chat_id), "⚙️ 현재 설정", "⚙️ Current settings"))
        for index, chunk in enumerate(chunks):
            # Share the summary queue's ordering and deselection cancellation.
            # Keep the picker usable without sending a third menu message.
            self.state.queue_pending_delivery(chat_id, chunk, "movie_summary", movie_no=movie_no,
                reply_markup=markup if index == len(chunks) - 1 else None)
        with self.state._lock:
            subscriber = self.state.data["subscribers"].get(str(chat_id), {})
            # Absent on existing subscriptions: never mass-send an introduction
            # when deploying. Save this flag with the durable outbox below.
            if subscriber.get("welcome_pending") is True:
                self.state.queue_pending_delivery(chat_id,
                    public_welcome(self.state.language(chat_id), self.config), "movie_welcome")
                subscriber["welcome_pending"] = False

    def _queue_movie_summary(self, chat_id, movie_no):
        lang = self.state.language(chat_id)
        title = " ".join(self.state.movie_catalog()[movie_no]["title"].split())[:200]
        days = {}
        now = self.config.local_now()
        for record in self.state.data["movie_sessions"].values():
            for raw in record.get("sessions", []):
                if raw.get("movie_no") != movie_no or raw.get("regular_room"):
                    continue
                session = self._session_class(**raw)
                start = session.start_datetime(self.config.timezone_name)
                if start is not None and start > now + dt.timedelta(minutes=self.config.booking_close_margin_minutes):
                    days.setdefault(session.date, []).append(session)
        header = choose(lang, f"✅ 영화 알림 선택: {title}\n\n최근 조회한 열린 회차 (실시간 예매 가능 보장 아님)", f"✅ Following: {title}\n\nLast observed upcoming showings (availability may change)")
        blocks = []
        for day, sessions in sorted(days.items()):
            sessions.sort(key=lambda session: tuple(int(p) for p in session.start_time.split(":")))
            lines = [day]
            for session in sessions:
                remaining = (choose(lang, f"{session.remaining_seats}석", f"{session.remaining_seats} seats")
                             if session.remaining_seats is not None else choose(lang, "미확인", "Unknown"))
                lines.append(f"{session.start_time} - {remaining}")
            # All showings of this movie/date share the same booking URL.
            lines.append(self._booking_url(sessions[0], self.config))
            blocks.append("\n".join(lines))
        if not blocks:
            blocks = [choose(lang, "아직 조회된 예정 회차가 없습니다. 이후 새 회차를 발견하면 설정에 맞춰 알려드립니다.", "No upcoming showings are cached yet. Future openings will follow your alert settings.")]
        for chunk in _movie_summary_chunks(header, blocks):
            self.state.queue_pending_delivery(chat_id, chunk, "movie_summary", movie_no=movie_no)

    def _public_reply(self, command, chat_id, original):
        """Render built-in UI only. Operator-authored announcements are untouched."""
        lang = self.state.language(chat_id)
        if command in {"/status", "/start", "/subscribe"} and (self.config.multi_movie_enabled or lang == "en"):
            if not self.state.is_subscribed(chat_id):
                return choose(lang, "🔕 현재 구독 중이 아닙니다.\n/start — 구독\n/language — 언어 선택", "🔕 Not subscribed.\n/start — Subscribe\n/language — Language") + (choose(lang, "\n현재 신규 구독 중단 중입니다.", "\nNew subscriptions are currently closed.") if not self.config.new_subscriptions_enabled else "")
            catalog = self.state.movie_catalog()
            titles = ", ".join(catalog.get(n, {}).get("title", n) for n in self.state.selected_movies(chat_id)) or choose(lang, "없음", "None")
            all_films = self.config.all_imax_movies
            movie_line = choose(lang, "용산 IMAX 모든 영화", "All Yongsan IMAX films") if all_films else titles
            picker_link = "" if all_films else choose(lang, "/movies — 영화 선택\n", "/movies — Choose movies\n")
            scope_note = choose(lang, "신규 오픈은 알림 종류·요일만 적용합니다. 날짜·시간·좌석 조건은 취소표에만 적용합니다.", "Opening alerts use mode and show days only. Date, time and seat filters apply only to seat alerts.") if all_films else choose(lang, "새 영화는 발견 안내만 보내며 자동 구독되지 않습니다. 신규 오픈은 선택 영화·알림 종류·요일만 적용하고 좌석·날짜·시간 제한은 무시합니다.", "New movies are announced, not automatically selected. Opening alerts use movie, mode and weekday settings only; seat/date/time restrictions do not apply.")
            mode = self.state.alert_mode(chat_id)
            if self.config.optional_movie_picker:
                scope = self.state.movie_scope(chat_id)
                if scope != "selected":
                    movie_line = movie_scope_label(lang, scope)
                scope_note = optional_movie_rule(lang)
            days = self.state.show_day_selection(chat_id)
            if self.config.optional_movie_picker and self.config.open_only_mode:
                enabled = mode != "seats" and scope != "none"
                text = choose(lang,
                    f"✅ 용산 IMAX 알림 구독 중\n🎬 알림 대상: {movie_line}\n신규 오픈 알림: {'받음' if enabled else '받지 않음'}\n상영 요일: {'토·일' if days == 'weekend' else '모든 요일'}",
                    f"✅ Subscribed to Yongsan IMAX alerts\n🎬 Movies: {movie_line}\nOpening alerts: {'On' if enabled else 'Off'}\nShow days: {'Sat/Sun' if days == 'weekend' else 'Every day'}")
                text += "\n\n" + picker_link + choose(lang, "/day — 요일 설정\n/language — 한국어 / English\n/stop — 해지",
                                                        "/day — Show days\n/language — 한국어 / English\n/stop — Unsubscribe")
                text += "\n\n" + _public_service_notes(lang, self.config)
                if any((self.cgv_recovery_status_text(), self.seat_api_status_text(), self.telegram_send_status_text())):
                    text += choose(lang, "\n⚠️ 조회 또는 발송에 대기/중단 상태가 있습니다.", "\n⚠️ Lookups or delivery are paused/delayed.")
                return text
            dates = self.state.seat_date_range(chat_id)
            times = self.state.seat_time_range(chat_id)
            date_label = (dates[0] + " ~ " + (dates[1] or choose(lang, "이후", "onward"))) if dates else choose(lang, "제한 없음", "Any date")
            time_label = " ~ ".join(times) if times else choose(lang, "전체 시간", "Any time")
            mode_label = {"all": ("신규 오픈 + 잔여 좌석", "Openings + seats"), "open": ("신규 오픈만", "Openings only"), "seats": ("잔여 좌석만", "Seats only")}[mode]
            text = choose(lang,
                f"✅ 용산 IMAX 알림 구독 중\n\n🎬 {'알림 대상' if all_films else '선택한 영화'}: {movie_line}\n알림 종류: {mode_label[0]}\n상영 요일: {'토·일' if days == 'weekend' else '모든 요일'}\n잔여좌석 날짜: {date_label}\n잔여좌석 시간: {time_label} (한국시간)\n좌석 범위: {'명당' if self.state.seat_selection(chat_id) == 'sweet' else 'A열 제외'}\n최소 좌석: {self.state.min_seats(chat_id)}석\n\n{picker_link}/mode · /day · /date · /time · /seat · /count — 설정\n/language — 한국어 / English\n/desc — 사용 방법 · /stop — 해지\n\n{scope_note}",
                f"✅ Subscribed to Yongsan IMAX alerts\n\n🎬 Movies: {movie_line}\nAlerts: {mode_label[1]}\nShow days: {'Sat/Sun' if days == 'weekend' else 'Every day'}\nSeat-alert dates: {date_label}\nSeat-alert times: {time_label} (Korea time)\nSeats: {'Sweet spots' if self.state.seat_selection(chat_id) == 'sweet' else 'All except row A'}\nMinimum seats: {self.state.min_seats(chat_id)}\n\n{picker_link}/mode · /day · /date · /time · /seat · /count — Settings\n/language — 한국어 / English\n/desc — Guide · /stop — Unsubscribe\n\n{scope_note}")
            if self.config.open_only_mode:
                text += choose(lang, "\n⚠️ 현재 신규 오픈 전용 운영 중입니다. 좌석 조회는 중단되어 있습니다.", "\n⚠️ Openings-only operation: seat lookups are disabled.")
            elif mode == "open":
                text += choose(lang,
                    "\n\n💺 취소표 알림도 받고 싶다면 /mode 에서 알림 종류를 변경해주세요.",
                    "\n\n💺 Want cancellation-seat alerts too? Use /mode to change your alert types.")
            paused = any((self.cgv_recovery_status_text(), self.seat_api_status_text(), self.telegram_send_status_text()))
            if paused:
                text += choose(lang, "\n⚠️ 조회 또는 발송에 대기/중단 상태가 있습니다. 운영자에게 문의해주세요.", "\n⚠️ Lookups or delivery are paused/delayed. Contact the operator.")
            return text
        if command in {"/help", "/desc", "/description"} and (
            self.config.multi_movie_enabled or self.config.open_only_mode or lang == "en"
        ):
            # Help is a command index; description is a separate, detailed guide.
            renderer = public_help if command == "/help" else public_guide
            return renderer(lang, self.config)
        if lang != "en":
            return original
        if command in {"/stop", "/unsubscribe"}:
            return "🔕 Unsubscribed. /start to subscribe again.\n/language — Language" + ("\nNew subscriptions are currently closed." if not self.config.new_subscriptions_enabled else "")
        if command == "/developer":
            return developer_reply(lang, self.config)
        if command in {"/coffee", "/donate"}:
            return coffee_reply(lang, self.config)
        if re.fullmatch(r"/(mode.*|alert|day.*|date.*|time.*|seat.*|count.*)", command):
            if not self.state.is_subscribed(chat_id):
                return "Please subscribe with /start first."
            error = any(x in original for x in ("알 수 없는", "형식을", "입력해", "올바른", "이전일", "빠를", "잘못", "유효", "존재하지", "종료일은", "시작일이"))
            prefix = "⚠️ Invalid setting. See the formats below.\n\n" if error else "Settings (saved values shown below):\n\n"
            if self.config.seat_alert_sweet_only and command.startswith("/seat"):
                prefix += "Sweet spots only (operator policy). /seat_all cannot enable all seats.\nF/G 16–29 · H/I 13–32 · J/K/L 11–34\n\n"
            return prefix + self._public_reply("/status", chat_id, "") + "\n\n" + EN_SETTINGS
        # Admin commands contain user-authored labels/prose; don't translate
        # those. Unknown commands have an English help hint.
        if original == "사용 가능한 명령어를 보려면 /help를 보내주세요.":
            return "Send /help for available commands."
        return original


EN_SETTINGS = (
    "/mode_all · /mode_open · /mode_seats — Alert type\n"
    "/day_all · /day_weekend — Every day / Sat & Sun\n"
    "/date YYYYMMDD — From that date (inclusive)\n"
    "/date YYYYMMDD YYYYMMDD — Inclusive range\n/date_all — Clear date filter\n"
    "/time 18:00 23:59 — Start-time range, Korea time\n"
    "/time 22:00 02:00 — Overnight range\n/time_all — Clear time filter\n"
    "/seat · /seat_sweet · /seat_all — Seat scope\n"
    "/count_1 · /count_2 — At least 1 / 2 available seats\n"
    "Date/time/minimum/seat filters only affect seat alerts. Weekdays affect openings too."
)


def _public_service_notes(lang, config, *, imax_in_intro=False):
    notes = []
    if guide := channel_guide(lang, config, imax_in_intro=imax_in_intro):
        notes.append(guide)
    if config.open_only_mode:
        notes.append(choose(lang,
            "⚠️ 현재 신규 오픈 전용 운영 중입니다. 잔여좌석 조회·알림은 중단되어 있습니다. 기존 '잔여좌석만' 구독자의 신규 오픈 수신 설정: /mode_open",
            "⚠️ Openings-only operation: seat lookups/alerts are disabled. If you selected seats only, use /mode_open to receive opening alerts."))
    if not config.new_subscriptions_enabled:
        notes.append(choose(lang,
            "⏸ 신규 구독을 잠시 중단했습니다. 기존 구독자는 계속 이용할 수 있지만, 해지 후에는 재개될 때까지 재구독할 수 없습니다.",
            "⏸ New subscriptions are closed. Existing subscribers can continue, but cannot rejoin after unsubscribing until signups reopen."))
    return "\n\n".join(notes)


def public_help(lang, config):
    """A compact command index, not the detailed /desc walkthrough."""
    commands = [
        ("coffee", "개발자에게 커피 후원", "Buy the developer a coffee"),
        ("start", "알림 구독·영화 선택" if config.multi_movie_enabled and not config.all_imax_movies else "알림 구독",
         "Subscribe / choose movies" if config.multi_movie_enabled and not config.all_imax_movies else "Subscribe"),
        ("stop", "알림 해지", "Unsubscribe"),
        ("status", "현재 구독 및 설정", "Current settings"), ("movies", "알림 받을 영화 선택 (복수 선택)", "Choose movies (multiple)"),
        ("language", "한국어 / English 선택", "Choose 한국어 / English"),
        ("mode", "알림 종류 선택", "Choose alert type"), ("mode_all", "신규 오픈 + 잔여좌석", "Openings + seats"),
        ("mode_open", "신규 오픈만 (신규 구독 기본)", "Openings only (new subscriber default)"), ("mode_seats", "잔여좌석만", "Seats only"),
        ("day", "상영 요일 선택", "Show weekdays"), ("day_all", "모든 요일", "Every day"), ("day_weekend", "토·일 상영분", "Sat/Sun showings"),
        ("date", "잔여좌석 날짜 설정", "Seat-alert date range"), ("date_all", "날짜 제한 해제", "Clear date filter"),
        ("time", "잔여좌석 시간 설정", "Seat-alert time range"), ("time_all", "시간 제한 해제", "Clear time filter"),
        ("seat", "좌석 구역 확인", "Seat scope"),
        ("seat_all", "명당 전용 운영 안내" if config.seat_alert_sweet_only else "A열 제외 전체", "Sweet-only policy" if config.seat_alert_sweet_only else "All except row A"),
        ("seat_sweet", "명당 좌석", "Sweet spots"),
        ("count", "최소 좌석 수", "Minimum seats"), ("count_1", "1석 이상", "At least 1"), ("count_2", "2석 이상", "At least 2"),
        ("desc", "봇 설명과 사용법", "About and usage"), ("developer", "개발자 인스타그램 문의", "Contact developer"),
        ("help", "전체 명령어", "All commands")]
    if not config.multi_movie_enabled or config.all_imax_movies:
        commands = [entry for entry in commands if entry[0] != "movies"]
    if config.open_only_mode:
        inactive = {"mode_all", "mode_seats", "date", "date_all", "time", "time_all",
                    "seat", "seat_all", "seat_sweet", "count", "count_1", "count_2"}
        commands = [entry for entry in commands if entry[0] not in inactive]
    parts = [choose(lang, "📋 용아맥 봇 전체 명령어", "📋 Yongsan IMAX bot commands"),
             "\n".join(f"/{c} — {choose(lang, k, e)}" for c, k, e in commands)]
    if config.seat_alert_sweet_only and not config.open_only_mode:
        parts.append(choose(lang,
            "잔여좌석은 새 명당 좌석이 생길 때만 알리며, 신규 오픈에는 좌석 제한이 없습니다.",
            "Seat alerts require newly available sweet spots; opening alerts have no seat restriction."))
    if notes := _public_service_notes(lang, config):
        parts.append(notes)
    parts.append(choose(lang,
        "봇 소개·알림 기준·설정 예시·예매 방법 자세히 보기: /desc",
        "Use /desc for a detailed explanation of alerts, filters and booking."))
    return "\n\n".join(parts)


def public_welcome(lang, config):
    """Short first-subscription introduction, separate from /status and /desc."""
    parts = [choose(lang,
        "👋 용아맥 알리미에 오신 것을 환영해요!\n\nCGV 용산아이파크몰 IMAX의 예매 오픈과 예매 가능한 좌석을 알려주는 비공식 알림 봇입니다. 대화형 AI나 자동 예매 서비스가 아니므로 원하는 알림은 명령어로 직접 설정해주세요.",
        "👋 Welcome to the Yongsan IMAX alert bot!\n\nThis unofficial bot reports booking openings and available seats at CGV Yongsan I'Park Mall IMAX. It is not a conversational AI or an automatic booking service. Please use commands to set your alert preferences.")]
    parts.append(choose(lang,
        "🔔 신규 구독은 ‘신규 오픈만’으로 시작합니다.",
        "🔔 New subscriptions start with opening alerts only."))
    if not config.open_only_mode:
        parts.append(choose(lang,
            "취소표 알림도 받고 싶다면 /mode 에서 ‘신규 오픈 + 잔여좌석’을 선택해주세요.",
            "Want cancellation-seat alerts too? Use /mode and choose openings + seats."))
    settings = choose(lang,
        "필요할 때만 설정을 바꾸세요.\n/movies — 알림 받을 영화 추가·해제\n/day — 상영 요일 선택",
        "Adjust settings when needed.\n/movies — Add or remove movies\n/day — Choose show weekdays")
    if config.all_imax_movies:
        settings = choose(lang, "영화 선택 없이 모든 용산 IMAX 영화가 대상이에요. /day — 상영 요일 선택",
                          "All Yongsan IMAX films are covered automatically. /day — Choose show days")
    elif config.optional_movie_picker:
        settings += "\n" + optional_movie_rule(lang)
    if not config.open_only_mode:
        settings += choose(lang,
            "\n/date · /time — 잔여좌석 알림의 날짜·시간 설정\n/seat — 좌석 구역 확인\n/count — 최소 좌석 수 선택",
            "\n/date · /time — Dates and times for seat alerts\n/seat — Check seat scope\n/count — Minimum available seats")
    parts.append(settings)
    parts.append(choose(lang,
        "/status — 현재 설정\n/language — 한국어 / English\n/help — 전체 명령어\n/desc — 자세한 사용 방법\n/stop — 알림 해지",
        "/status — Current settings\n/language — 한국어 / English\n/help — All commands\n/desc — Detailed guide\n/stop — Unsubscribe"))
    if notes := _public_service_notes(lang, config):
        parts.append(notes)
    return "\n\n".join(parts)


def public_guide(lang, config):
    """Detailed /desc content. Keep commands separate from Korean particles."""
    today = config.local_today()
    date_start = today.strftime("%Y%m%d")
    date_end = (today + dt.timedelta(days=2)).strftime("%Y%m%d")
    parts = [choose(lang,
        f"🎬 용아맥 봇 소개와 사용 방법\n\nCGV {config.site_name} IMAX의 예매 오픈과 예매 가능한 좌석을 알려주는 비공식 봇입니다. 자동 예매·결제는 하지 않습니다.",
        f"🎬 About the Yongsan IMAX bot\n\nAn unofficial bot for booking openings and available seats at CGV {config.site_name} IMAX. It does not reserve seats or pay for tickets.")]
    if notes := _public_service_notes(lang, config):
        parts.append(notes)

    movies = choose(lang,
        "2. /start 답장의 버튼에서 영화를 선택합니다. 최초 구독 시 자동 선택되는 영화는 없으며, 선택 전에는 영화별 오픈·좌석 알림을 받지 않습니다.\n/movies — 영화 선택 다시 열기. ✅는 선택됨이며 여러 편을 고를 수 있고, 다시 누르면 해제됩니다. 기존 구독자의 선택은 유지합니다.\n새 영화 발견 안내가 와도 자동 선택되지는 않습니다. 선택하면 최근 조회한 예정 회차 → /status 와 같은 현재 설정 순서로 안내합니다. 신규 구독자의 첫 선택에는 짧은 봇 소개도 한 번 보냅니다. 실시간 좌석을 보장하지 않습니다.",
        "2. Choose films using the buttons in the /start reply. New subscribers start with no selected movies and receive no film-specific opening/seat alerts until choosing one.\n/movies — Reopen selection. ✅ means selected; tap again to remove. Multiple films are allowed. Existing choices are preserved.\nNew-film announcements do not automatically select the film. Selecting one shows cached upcoming showings, then the same settings as /status. New subscribers also receive a short introduction once. Live availability is not guaranteed.") if config.multi_movie_enabled else choose(lang,
        f"2. 현재 알림 영화: {config.movie_label}", f"2. Current film: {config.movie_label}")
    if config.all_imax_movies:
        movies = choose(lang, "2. 영화 선택 없이 모든 용산 IMAX 회차가 알림 대상입니다.",
                        "2. Every Yongsan IMAX film is included automatically.")
    elif config.optional_movie_picker:
        movies = choose(lang, "2. /movies — 알림 받을 영화 선택 (선택 사항). ",
                        "2. /movies — Optionally choose which films to follow. ") + optional_movie_rule(lang)
    default_mode_note = choose(lang,
        "신규 구독은 '신규 오픈만'으로 시작합니다.",
        "New subscriptions default to openings only.")
    if not config.open_only_mode:
        default_mode_note += choose(lang,
            " /mode — 취소표 알림도 원할 때 변경",
            " Use /mode to add cancellation-seat alerts.")
    parts.append(choose(lang,
        "📌 시작하기\n1. /start — 알림 구독\n", "📌 Getting started\n1. /start — Subscribe\n") + movies + choose(lang,
        f"\n3. /status — {'알림 설정 확인' if config.all_imax_movies else '선택 영화와 설정 확인'}\n{default_mode_note}\n/language — 한국어·English 선택",
        f"\n3. Check /status for your settings. {default_mode_note} Use /language to choose Korean or English."))

    parts.append(choose(lang,
        "🔔 신규 오픈 알림\n처음 발견한 상영 회차를 한 번 알립니다. 매진·좌석 수 미확인 회차도 안내하며, 알림 종류·상영 요일을 적용합니다. 좌석 번호는 조회하지 않습니다.\n/mode — 알림 종류 확인\n/mode_open — 신규 오픈 받기",
        "🔔 Opening alerts\nEach newly seen showing is announced once, including sold-out or unknown-count showings. Mode and show-day settings apply. Check /mode; use /mode_open to receive openings. Seat numbers are not queried.") if config.open_only_mode else choose(lang,
        "🔔 두 가지 알림\n• 신규 오픈: 처음 발견한 상영 회차를 한 번 알립니다. 매진이거나 좌석 수를 몰라도 신규 회차이면 안내합니다. 알림 종류·상영 요일을 적용하며 날짜·시간·좌석·최소 좌석 제한은 적용하지 않습니다.\n• 잔여좌석: 조건에 맞는 예매 가능 좌석(취소표 포함)을 알립니다. 명당 알림은 새 명당 좌석이 생길 때만 보냅니다. 같은 자리 유지·감소·명당 밖 변화는 생략하며, 좌석 수가 같아도 새 번호가 나타나면 알립니다. 처음 좌석 위치를 확인한 회차는 한 번 안내할 수 있습니다.\n/mode — 종류 확인·선택: /mode_all 둘 다 · /mode_open 신규만 · /mode_seats 좌석만",
        "🔔 Two alert types\n• Openings: each newly seen showing is announced once, even if sold out or its seat count is unknown. Mode and show-day settings apply; date/time/seat/minimum-count filters do not.\n• Seats: available seats, including cancellations, matching your filters. Sweet-spot alerts require a newly available seat. Unchanged seats, removals and changes outside sweet spots are skipped; a new seat number still alerts at the same count. The first verified seat map may trigger one alert.\n/mode: /mode_all both · /mode_open openings · /mode_seats seats"))

    parts.append(choose(lang,
        "📅 상영 요일\n/day_all 모든 요일 · /day_weekend 토·일 상영분. 영화 상영일 기준이며 알림 도착 요일과는 무관합니다.\n/day — 현재 요일 설정 확인\n잔여좌석 날짜·시간·좌석·최소 좌석 설정은 현재 적용되지 않습니다.",
        "📅 Show weekdays\n/day_all every day · /day_weekend Sat/Sun showings, based on the show day, not the delivery day. Check /day. Seat date/time/scope/minimum-count settings do not apply in openings-only operation.") if config.open_only_mode else choose(lang,
        "📅 요일·날짜·시간 설정\n/day_all 모든 요일 · /day_weekend 토·일 상영분. 알림이 도착하는 요일이 아니라 영화 상영일 기준이며 신규·좌석 알림에 모두 적용합니다.\n/day — 현재 요일 설정 확인\n"
        f"/date {date_start} — 입력한 날짜 포함 이후\n/date {date_start} {date_end} — 양 끝 날짜 포함\n"
        "날짜는 하이픈 없이 YYYYMMDD로 입력합니다. 기간이 지나도 자동 해제되지 않습니다. 날짜 제한 해제: /date_all\n"
        "/time 18:00 23:59 — 저녁 상영\n/time 22:00 02:00 — 자정을 넘는 심야 상영\n"
        "한국시간 상영 시작시각 기준, 양 끝 포함. 시간 제한 해제: /time_all\n날짜·시간 필터는 잔여좌석 알림에만 적용합니다.",
        "📅 Day, date and time filters\n/day_all every day · /day_weekend Sat/Sun showings. This is the film's show day, not the day you receive the alert; it applies to both alert types. Check with /day.\n"
        f"/date {date_start} — from this date, inclusive\n/date {date_start} {date_end} — inclusive range\n"
        "Enter YYYYMMDD without hyphens. Expired filters stay active; clear with /date_all.\n"
        "/time 18:00 23:59 — evening\n/time 22:00 02:00 — overnight\n"
        "Korea-time show starts, both endpoints included. Clear with /time_all. Date/time filters apply to seat alerts only."))

    policy = choose(lang,
        "현재 모든 구독자에게 명당만 알립니다. 위치 미확인 좌석은 제외합니다.\n/seat_all — 현재 명당 전용이므로 전체 좌석 전환은 불가합니다.",
        "All subscribers receive sweet-spot seats only. Unverified locations are excluded; /seat_all cannot override this.") if config.seat_alert_sweet_only else choose(lang,
        "/seat_all — A열 제외 전체 · /seat_sweet — 아래 명당만 선택",
        "/seat_all selects all except row A; /seat_sweet selects the zones below.")
    if not config.open_only_mode:
        parts.append(choose(lang, "💺 명당과 최소 좌석\n", "💺 Sweet spots and minimum seats\n") + policy + "\n"
            "SweetSpot: J11~34, K11~34, L11~34\nExperienced: H13~32, I13~32\nExtremer: F16~29, G16~29\n" + choose(lang,
            "/seat · /seat_sweet — 구역 확인\n/count_1 — 대상 좌석 1석 이상\n/count_2 — 대상 좌석 2석 이상. 2석이 서로 붙어 있다는 뜻은 아닙니다.\n/count — 현재 최소 좌석 설정 확인\nA열만 남은 경우·0석·이미 시작한 회차는 좌석 알림에서 제외합니다. 명당 설정은 명당이 없으면 제외합니다.",
            "Check with /seat or /seat_sweet. /count_1 needs at least 1 qualifying seat; /count_2 needs 2, not necessarily adjacent. Check with /count.\nNo seat alerts for row-A-only availability, zero seats or started showings; sweet mode also requires a sweet-spot seat."))

        parts.append(choose(lang,
            "✉️ 좌석 알림 읽기\n상영 시간 → 좌석 번호 → 잔여 좌석 → 변동 좌석수 순서입니다.\n'잔여 좌석'은 전체 잔여/총좌석, '변동 좌석수'는 알림 대상 구역의 이전→현재 수입니다. 이전 수를 모르거나 같으면 현재 수만 표시합니다.",
            "✉️ Reading seat alerts\nShowtime → seat numbers → remaining seats → available-seat count.\nRemaining seats means the auditorium total available/total capacity; available-seat count compares qualifying seats, previous → current. If unchanged or previously unknown, only the current count is shown."))
    parts.append(choose(lang,
        "🎟️ 예매와 주의사항\n링크에는 영화·극장·날짜가 선택되어 있습니다. CGV에서 IMAX·상영시간·좌석을 확인한 뒤 직접 예매·결제해주세요. 알림 후 좌석이 매진될 수 있으며, 통신 지연·CGV 차단·발송 대기로 알림이 늦거나 누락될 수 있습니다.\n\n/stop — 알림 해지 · /help — 전체 명령어\n/developer — 개발자 인스타그램 문의\n/coffee — 개발자 커피 후원 (후원 여부와 기능은 무관)",
        "🎟️ Booking and limitations\nLinks preselect movie, cinema and date. Confirm IMAX, showtime and seats in CGV, then book/pay yourself. Seats may sell out; network delays, CGV blocks or delivery queues can delay or prevent alerts.\n\n/stop — Unsubscribe · /help — All commands\n/developer — Contact developer on Instagram\n/coffee — Support developer; donations do not change features."))
    return "\n\n".join(parts)


def localize_alert(text, language):
    """Translate generated label lines, never arbitrary movie titles or prose."""
    if language != "en":
        return text
    prefixes = {
        "영화:": "Movie:", "극장:": "Cinema:", "상영 시간:": "Showtime:",
        "좌석 번호:": "Seat numbers:", "잔여 좌석:": "Remaining seats:", "변동 좌석수:": "Available-seat count:",
        "🎟️ 예매 바로가기 (영화·극장·날짜 선택됨):": "🎟️ Book (movie/cinema/date selected):",
    }
    result = []
    for line in text.splitlines():
        if line in ("🎟️ CGV 예매 오픈 감지", "🎟️ CGV 예매 오픈 감지 [IMAX]", "🎟️ CGV 예매 오픈 감지 [일반관]"):
            line = line.replace("CGV 예매 오픈 감지", "CGV booking opened").replace("[일반관]", "[Standard]")
        elif line == "💺 CGV 예매 가능 좌석": line = "💺 CGV available seats"
        elif re.fullmatch(r"• \d{1,2}:\d{2} - (?:\d+|\?)/(?:\d+|\?)석", line):
            line = line[:-1] + " seats"
        elif line.startswith("📅 상영일:"):
            line = line.replace("상영일:", "Show date:", 1)
            for ko,en in zip("월화수목금토일", ("Mon","Tue","Wed","Thu","Fri","Sat","Sun")):
                line = line.replace(f"({ko})", f"({en})")
        else:
            for ko,en in prefixes.items():
                if line.startswith(ko):
                    line = en + line[len(ko):]
                    if ko in {"잔여 좌석:", "변동 좌석수:"}:
                        line = line.replace("이전 ", "previous ").replace("석", " seats")
                    break
            if line.startswith("상영 시작시간") or line.startswith("• 상영"):
                line = line.replace("상영 시작시간", "Showtime").replace("상영 시간", "Showtime").replace("석", " seats")
                line = line.replace("매진 · 취소표 나오면 알림", "sold out · cancellation alerts enabled").replace("매진", "sold out")
                line = line.replace("A열 여부 미확인 · 전체 잔여 수 기준", "row A not verified · total remaining seats")
            if line.startswith("⚠️ A열 여부"):
                line = "⚠️ Row A not verified · based on total remaining seats"
        result.append(line)
    return "\n".join(result)
