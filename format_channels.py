"""Side-channel opening detection. No CGV client, no subscriber list, no IMAX outbox."""
from __future__ import annotations

import datetime as dt
import json
import os
import queue
import re
import sqlite3
import stat
import threading
import time


FORMATS = ("4DX", "SCREENX")
_FX = re.compile(r"4\s*DX|포디엑스", re.I)
_SX = re.compile(r"SCREEN[\s_-]*X|스크린[\s_-]*(?:X|엑스)", re.I)


def formats(row):
    # Auditorium, not movie title or the request's rtctlScopCd. Never route
    # an IMAX room on the strength of a film label mentioning another format.
    hall = " ".join(str(row.get(k) or "") for k in ("scnsNm", "expoScnsNm"))
    if re.search(r"IMAX|아이맥스", hall, re.I):
        return ()
    def matches(label):
        return tuple(f for f, pat in zip(FORMATS, (_FX, _SX)) if pat.search(label))
    return matches(hall) or matches(str(row.get("movkndDsplNm") or ""))


class FormatStore:
    def __init__(self, path, initial_end):
        self.db = sqlite3.connect(path)
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY,v TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS observed(day TEXT PRIMARY KEY);
            CREATE TABLE IF NOT EXISTS seen(day TEXT, kind TEXT, film TEXT, room TEXT, clock TEXT,
                PRIMARY KEY(day,kind,film,room,clock));
            CREATE TABLE IF NOT EXISTS posts(id INTEGER PRIMARY KEY, kind TEXT, body TEXT,
                due REAL, expires REAL, attempts INTEGER DEFAULT 0);
        """)
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO meta VALUES ('initial_end',?)", (initial_end,))
        self.initial_end = self.db.execute("SELECT v FROM meta WHERE k='initial_end'").fetchone()[0]

    def observe(self, day, shows, render, now, active=FORMATS):
        counts = dict.fromkeys(FORMATS, 0)
        posts = 0
        with self.db:
            first = self.db.execute("INSERT OR IGNORE INTO observed VALUES (?)", (day,)).rowcount
            baseline = bool(first and day <= self.initial_end)
            groups = {}
            for kind, s in shows:
                counts[kind] += 1
                fresh = self.db.execute("INSERT OR IGNORE INTO seen VALUES (?,?,?,?,?)",
                    (day, kind, s.movie_no, s.screen_no or s.screen_name, s.start_time)).rowcount
                if fresh and not baseline and kind in active:
                    groups.setdefault((kind, s.movie_no), []).append(s)
            for (kind, _), sessions in groups.items():
                for body, expiry in render(kind, sessions):
                    self.db.execute("INSERT INTO posts(kind,body,due,expires) VALUES (?,?,?,?)",
                                    (kind, body, now, min(now+3600, expiry)))
                    posts += 1
            self.db.execute("DELETE FROM posts WHERE expires<=?", (now,))
            cutoff = (dt.date.fromisoformat(day) - dt.timedelta(days=65)).isoformat()
            self.db.execute("DELETE FROM seen WHERE day<?", (cutoff,))
            self.db.execute("DELETE FROM observed WHERE day<?", (cutoff,))
        return baseline, counts, posts

    def next_post(self, now):
        return self.db.execute("""SELECT id,kind,body,attempts FROM posts WHERE due<=? AND expires>?
            AND NOT EXISTS (SELECT 1 FROM meta WHERE k='pause:'||posts.kind AND CAST(v AS REAL)>?) ORDER BY id LIMIT 1""",
                               (now, now, now)).fetchone()

    def finish(self, post_id, retry_at=None, flood=False):
        with self.db:
            if retry_at is None:
                self.db.execute("DELETE FROM posts WHERE id=?", (post_id,))
            else:
                self.db.execute("UPDATE posts SET due=?,attempts=attempts+1 WHERE id=?", (retry_at, post_id))
                if flood:
                    self.db.execute("INSERT OR REPLACE INTO meta SELECT 'pause:'||kind,? FROM posts WHERE id=?",(str(retry_at),post_id))


class FormatWorker:
    """The IMAX scanner only passes a reference. All parsing, storage and network I/O are off-thread."""
    def __init__(self, path, initial_end, extract, render, send_one, logger, active=lambda: FORMATS):
        self.path, self.initial_end = path, initial_end
        self.extract, self.render, self.send_one, self.log = extract, render, send_one, logger
        self.active = active
        self.inbox = queue.SimpleQueue()
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._run, name="format-channel-worker", daemon=True)

    def submit(self, day, rows, *, quiet=False):
        self.inbox.put((day, rows, quiet))

    def close(self):
        self.stop.set()
        self.inbox.put(None)
        self.thread.join(timeout=15)

    def _run(self):
        item = None
        while True:
            store = None
            try:
                store = FormatStore(self.path, self.initial_end)
                next_send = 0.
                while True:
                    if item is None:
                        try:
                            item = self.inbox.get(timeout=.5)
                        except queue.Empty:
                            pass
                    if item is not None:
                        day, rows, quiet = item
                        baseline, counts, n = store.observe(day.isoformat(), self.extract(day, rows), self.render,
                                                            time.time(), () if quiet else self.active())
                        if baseline or n:
                            self.log.info("특별관 %s %s: 4DX %d회차, SCREENX %d회차, 신규 게시 대기 %d건",
                                          "최초 기록" if baseline else "신규 감지", day, counts["4DX"], counts["SCREENX"], n)
                        item = None
                    if self.stop.is_set():
                        if self.inbox.empty():
                            return
                        continue  # Drain received dates; leave unsent durable posts for the next launch.
                    now = time.time()
                    if now >= next_send and (post := store.next_post(now)):
                        key, kind, body, attempts = post
                        self.active()
                        sent, delay, flood = self.send_one(kind, body, attempts)
                        next_send = time.time() + (max(1, delay) if sent else 1)
                        if sent:
                            store.finish(key)
                            self.log.info("특별관 채널 게시 성공: %s", kind)
                        elif delay:
                            store.finish(key, time.time()+delay, flood=flood)
                        else:
                            store.finish(key)  # suppressed by the public-channel pause
                            self.log.info("특별관 채널 게시 생략: %s", kind)
            except Exception as exc:
                self.log.error("특별관 작업 오류 (%s): IMAX 조회/발송은 계속합니다.", type(exc).__name__)
                if self.stop.wait(3):
                    return
            finally:
                if store is not None:
                    store.db.close()


class DedicatedSenders:
    """Hot-load owner-only credentials. Never fall back to the IMAX bot."""
    def __init__(self, path, imax_bot_id, targets, make_client, log):
        self.path, self.imax, self.targets = path, imax_bot_id, targets
        self.make_client, self.log = make_client, log
        self.stamp, self.clients = None, {}

    def refresh(self):
        try:
            s = self.path.lstat()
        except FileNotFoundError:
            self.stamp, self.clients = None, {}
            return ()
        stamp = (s.st_ino,s.st_mtime_ns,s.st_mode,s.st_uid)
        if self.stamp != stamp:
            self.stamp, self.clients = stamp, {}
            try:
                if not stat.S_ISREG(s.st_mode) or s.st_uid != os.getuid() or s.st_mode & 0o077:
                    raise ValueError("permissions")
                data = json.loads(self.path.read_bytes())
                ids = {self.imax}
                clients = {}
                for kind in FORMATS:
                    if kind not in data:
                        continue
                    entry = data[kind]
                    token = entry["token"]
                    bot_id = token.partition(":")[0]
                    if (not re.fullmatch(r"[1-9]\d*:[\w-]{20,}", token, re.ASCII) or bot_id in ids
                            or entry["channel_id"] != self.targets[kind]):
                        raise ValueError("wrong bot or channel")
                    ids.add(bot_id)
                    clients[kind] = self.make_client(token)
                self.clients = clients
                self.log.info("특별관 독립 발송 준비: %s", ", ".join(clients) or "미등록")
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                self.log.error("특별관 발송 설정 확인 필요: IMAX 봇으로 대체 발송하지 않습니다.")
        return tuple(self.clients)
