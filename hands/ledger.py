"""记账：一趟和一天的页数、谁在用浏览器（占用标记）、逛过的清单。

全放在 DATA_DIR 下的一个 SQLite 文件里，重启、重新部署都不清零。

规矩（数字都能用环境变量改，默认照方案）：

* 一趟：某个入口第一次动浏览器时开始。一趟最多开 8 页、最长 15 分钟，先到先收工。
* 10 分钟没动静，这一趟就算完了；之后再动就是下一趟。
* 因为到了上限收工的那个入口，要歇够 10 分钟才能开下一趟（别的入口不受影响）。
* 一天三个入口合起来最多开 24 页。"一天"和所有给人看的时间都按 HANDS_TIMEZONE 算，默认洛杉矶时间。
* 有一趟在进行时，浏览器归这一趟的入口用；别的入口来，告诉它"正在外面看东西，等一下"。
* 只有"开新网页"算页数；读字、翻页、截图不算，但算"有动静"。
* 清单只存时间、网站、标题、去掉问号后面部分的地址、停的原因，不存正文。
"""

from __future__ import annotations

import os
import sqlite3
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from typing import Callable, Iterator, Optional
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

CAP_CODES = ("pages", "minutes", "day")

SCHEMA = """
CREATE TABLE IF NOT EXISTS trips (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    entry TEXT NOT NULL,
    started_at REAL NOT NULL,
    last_active_at REAL NOT NULL,
    pages INTEGER NOT NULL DEFAULT 0,
    ended_at REAL,
    end_code TEXT
);
CREATE INDEX IF NOT EXISTS trips_open ON trips(ended_at);
CREATE INDEX IF NOT EXISTS trips_entry ON trips(entry, id);
CREATE TABLE IF NOT EXISTS visits (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    day TEXT NOT NULL,
    trip_id INTEGER,
    entry TEXT,
    kind TEXT NOT NULL,
    site TEXT,
    title TEXT,
    url TEXT,
    status TEXT,
    note TEXT
);
CREATE INDEX IF NOT EXISTS visits_day ON visits(day, kind);
CREATE INDEX IF NOT EXISTS visits_trip ON visits(trip_id);
"""


DEFAULT_TIMEZONE = "America/Los_Angeles"


def _load_zone(raw: Optional[str]) -> tuple[ZoneInfo, str]:
    """时区和它给人看的叫法。写错了就用默认的，不能因为这个让浏览器起不来。"""
    name = (raw or "").strip() or DEFAULT_TIMEZONE
    try:
        zone = ZoneInfo(name)
    except Exception:  # noqa: BLE001 - 名字不认得、格式不对都算写错
        print(f"[hands] HANDS_TIMEZONE 不认得，改用 {DEFAULT_TIMEZONE}", flush=True)
        name, zone = DEFAULT_TIMEZONE, ZoneInfo(DEFAULT_TIMEZONE)
    return zone, "洛杉矶时间" if name == DEFAULT_TIMEZONE else f"{name} 时间"


ZONE, ZONE_LABEL = _load_zone(os.environ.get("HANDS_TIMEZONE"))


def day_key(ts: float) -> str:
    return datetime.fromtimestamp(ts, ZONE).strftime("%Y-%m-%d")


def clock_text(ts: float) -> str:
    return datetime.fromtimestamp(ts, ZONE).strftime("%H:%M")


def hhmm(ts: float) -> str:
    return f"{ZONE_LABEL} {clock_text(ts)}"


def strip_query(url: str, limit: int = 300) -> str:
    """只留 scheme://host[:port]/path，问号和井号后面都去掉。"""
    try:
        parts = urlsplit(url)
    except ValueError:
        return ""
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return ""
    host = parts.hostname
    if ":" in host:
        host = f"[{host}]"
    try:
        port = parts.port
    except ValueError:
        port = None
    netloc = f"{host}:{port}" if port else host
    return f"{parts.scheme}://{netloc}{parts.path or '/'}"[:limit]


def site_of(url: str) -> str:
    try:
        return (urlsplit(url).hostname or "")[:120]
    except ValueError:
        return ""


@dataclass(frozen=True)
class Limits:
    trip_pages: int = 8
    trip_minutes: float = 15
    idle_minutes: float = 10
    day_pages: int = 24

    @property
    def trip_seconds(self) -> float:
        return self.trip_minutes * 60

    @property
    def idle_seconds(self) -> float:
        return self.idle_minutes * 60

    def reason_text(self, code: Optional[str]) -> str:
        return {
            "pages": f"这一趟 {self.trip_pages} 页到了",
            "minutes": f"这一趟 {self.trip_minutes:g} 分钟到了",
            "day": f"今天 {self.day_pages} 页到了",
            "idle": f"{self.idle_minutes:g} 分钟没动静",
            "released": "自由活动收工，当场让出来了",
        }.get(code or "", "")


@dataclass
class Trip:
    id: int
    entry: str
    started_at: float
    last_active_at: float
    pages: int
    ended_at: Optional[float] = None
    end_code: Optional[str] = None


class Refused(Exception):
    """被上限或占用拦下。message 是给他看的原话。"""

    def __init__(self, message: str, code: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass
class PageTicket:
    visit_id: int
    trip_id: int
    trip_page: int
    day_page: int


def connect(path: str, *, readonly: bool = False) -> sqlite3.Connection:
    if readonly:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5, check_same_thread=False)
    else:
        conn = sqlite3.connect(path, timeout=10, isolation_level=None, check_same_thread=False)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.executescript(SCHEMA)
    conn.row_factory = sqlite3.Row
    return conn


def _trip(row: Optional[sqlite3.Row]) -> Optional[Trip]:
    if row is None:
        return None
    return Trip(
        id=row["id"],
        entry=row["entry"],
        started_at=row["started_at"],
        last_active_at=row["last_active_at"],
        pages=row["pages"],
        ended_at=row["ended_at"],
        end_code=row["end_code"],
    )


class Ledger:
    def __init__(
        self,
        path: str,
        limits: Limits = Limits(),
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.path = path
        self.limits = limits
        self.clock = clock
        self._db = connect(path)
        self._lock = threading.Lock()

    # ── 事务 ──

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                yield self._db
            except Refused:
                # 被拦也要把"这一趟收工了"记下来，不能跟着回滚。
                self._db.execute("COMMIT")
                raise
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
            else:
                self._db.execute("COMMIT")

    # ── 查询 ──

    def _open_trip(self, db) -> Optional[Trip]:
        return _trip(
            db.execute(
                "SELECT * FROM trips WHERE ended_at IS NULL ORDER BY id DESC LIMIT 1"
            ).fetchone()
        )

    def _last_trip(self, db, entry: str) -> Optional[Trip]:
        return _trip(
            db.execute(
                "SELECT * FROM trips WHERE entry = ? ORDER BY id DESC LIMIT 1", (entry,)
            ).fetchone()
        )

    def _day_pages(self, db, now: float) -> int:
        return db.execute(
            "SELECT COUNT(*) FROM visits WHERE day = ? AND kind = 'page'", (day_key(now),)
        ).fetchone()[0]

    def _end(self, db, trip: Trip, at: float, code: str) -> None:
        db.execute(
            "UPDATE trips SET ended_at = ?, end_code = ? WHERE id = ? AND ended_at IS NULL",
            (at, code, trip.id),
        )
        trip.ended_at, trip.end_code = at, code

    def _expire(self, db, trip: Optional[Trip], now: float) -> Optional[Trip]:
        """没动静太久或超时的趟收掉。返回还开着的那趟（或 None）。"""
        if trip is None:
            return None
        lim = self.limits
        idle_end = trip.last_active_at + lim.idle_seconds
        time_end = trip.started_at + lim.trip_seconds
        if now >= idle_end and idle_end <= time_end:
            self._end(db, trip, idle_end, "idle")
            return None
        if now >= time_end:
            self._end(db, trip, time_end, "minutes")
            return None
        return trip

    # ── 对外 ──

    def admit(self, entry: str) -> Trip:
        """动浏览器之前先问一句。可以就返回这一趟；不行抛 Refused。"""
        now = self.clock()
        lim = self.limits
        with self._tx() as db:
            trip = self._expire(db, self._open_trip(db), now)
            if trip is not None and trip.entry != entry:
                free_at = min(trip.last_active_at + lim.idle_seconds, trip.started_at + lim.trip_seconds)
                raise Refused(
                    f"正在外面看东西：{trip.entry} 那边在用这个浏览器（这一趟 {hhmm(trip.started_at)} 开始，"
                    f"已看 {trip.pages} 页），等一下再来；最晚 {hhmm(free_at)} 空出来。",
                    "busy",
                )
            if trip is None:
                last = self._last_trip(db, entry)
                if (
                    last is not None
                    and last.end_code in CAP_CODES
                    and now < last.last_active_at + lim.idle_seconds
                ):
                    raise Refused(
                        f"上一趟已经收工（{lim.reason_text(last.end_code)}），"
                        f"歇够 {lim.idle_minutes:g} 分钟，{hhmm(last.last_active_at + lim.idle_seconds)} 以后再开下一趟。",
                        "cooldown",
                    )
                cur = db.execute(
                    "INSERT INTO trips(entry, started_at, last_active_at, pages) VALUES (?, ?, ?, 0)",
                    (entry, now, now),
                )
                trip = Trip(cur.lastrowid, entry, now, now, 0)
            else:
                db.execute("UPDATE trips SET last_active_at = ? WHERE id = ?", (now, trip.id))
                trip.last_active_at = now
            return trip

    def reserve_page(self, trip_id: int, entry: str, url: str) -> PageTicket:
        """要开一个新网页：先占一页的数。超了就收工并抛 Refused。"""
        now = self.clock()
        lim = self.limits
        with self._tx() as db:
            trip = _trip(db.execute("SELECT * FROM trips WHERE id = ?", (trip_id,)).fetchone())
            if trip is None or trip.ended_at is not None:
                raise Refused("这一趟已经结束了，重新来一次。", "ended")
            used_today = self._day_pages(db, now)
            if used_today >= lim.day_pages:
                self._end(db, trip, now, "day")
                raise Refused(
                    f"今天（{ZONE_LABEL}）已经看了 {used_today} 页，到上限 {lim.day_pages} 页了，先收工；"
                    "过了那边的半夜 12 点再来。",
                    "day",
                )
            if trip.pages >= lim.trip_pages:
                self._end(db, trip, now, "pages")
                raise Refused(
                    f"这一趟已经看了 {trip.pages} 页，到上限了，先收工；"
                    f"歇够 {lim.idle_minutes:g} 分钟（{hhmm(trip.last_active_at + lim.idle_seconds)} 以后）再开下一趟。",
                    "pages",
                )
            if now >= trip.started_at + lim.trip_seconds:
                self._end(db, trip, trip.started_at + lim.trip_seconds, "minutes")
                raise Refused(
                    f"这一趟已经 {lim.trip_minutes:g} 分钟了，到上限了，先收工；"
                    f"{hhmm(trip.last_active_at + lim.idle_seconds)} 以后再开下一趟。",
                    "minutes",
                )
            db.execute(
                "UPDATE trips SET pages = pages + 1, last_active_at = ? WHERE id = ?",
                (now, trip.id),
            )
            cur = db.execute(
                "INSERT INTO visits(ts, day, trip_id, entry, kind, site, title, url, status, note)"
                " VALUES (?, ?, ?, ?, 'page', ?, '', ?, '打开中', '')",
                (now, day_key(now), trip.id, entry, site_of(url), strip_query(url)),
            )
            return PageTicket(cur.lastrowid, trip.id, trip.pages + 1, used_today + 1)

    def finish_page(
        self, visit_id: int, *, url: str, title: str, status: str, note: str = ""
    ) -> None:
        with self._tx() as db:
            db.execute(
                "UPDATE visits SET site = ?, url = ?, title = ?, status = ?, note = ? WHERE id = ?",
                (site_of(url), strip_query(url), (title or "")[:200], status[:40], note[:300], visit_id),
            )

    def release(self, trip_id: int) -> bool:
        """这一趟当场收工、让出浏览器（K96：她来了、收工、出错都不等 10 分钟）。不算到了上限，不用歇。"""
        now = self.clock()
        with self._tx() as db:
            trip = _trip(db.execute("SELECT * FROM trips WHERE id = ?", (trip_id,)).fetchone())
            if trip is None or trip.ended_at is not None:
                return False
            self._end(db, trip, now, "released")
            return True

    def touch(self, trip_id: int) -> None:
        """读页、翻页这类不开新页的动作：算"有动静"。这一趟已经收了就抛 Refused。"""
        now = self.clock()
        with self._tx() as db:
            trip = _trip(db.execute("SELECT * FROM trips WHERE id = ?", (trip_id,)).fetchone())
            if trip is not None and trip.ended_at is None:
                trip = self._expire(db, trip, now)
            if trip is None or trip.ended_at is not None:
                raise Refused("这一趟已经结束了，重新来一次。", "ended")
            db.execute("UPDATE trips SET last_active_at = ? WHERE id = ?", (now, trip.id))

    def release_entry(self, entry: str) -> bool:
        """这个入口还开着的那一趟（比如网关重启前没来得及收的）当场收掉。"""
        now = self.clock()
        with self._tx() as db:
            trip = self._expire(db, self._open_trip(db), now)
            if trip is None or trip.entry != entry:
                return False
            self._end(db, trip, now, "released")
            return True

    def record_blocked(self, trip_id: Optional[int], entry: str, url: str, reason: str) -> None:
        now = self.clock()
        with self._tx() as db:
            db.execute(
                "INSERT INTO visits(ts, day, trip_id, entry, kind, site, title, url, status, note)"
                " VALUES (?, ?, ?, ?, 'blocked', ?, '', ?, '被挡', ?)",
                (now, day_key(now), trip_id, entry, site_of(url), strip_query(url), reason[:300]),
            )

    def status(self) -> dict:
        """当前的数，给 security_status 和工具回答用（不改状态）。"""
        now = self.clock()
        with self._lock:
            db = self._db
            trip = self._open_trip(db)
            used = self._day_pages(db, now)
        lim = self.limits
        out = {
            "today": day_key(now),
            "timezone": ZONE.key,
            "day_pages_used": used,
            "day_pages_max": lim.day_pages,
            "trip_pages_max": lim.trip_pages,
            "trip_minutes_max": lim.trip_minutes,
            "idle_minutes": lim.idle_minutes,
            "in_use_by": None,
        }
        if trip is not None:
            idle_end = trip.last_active_at + lim.idle_seconds
            time_end = trip.started_at + lim.trip_seconds
            if now < min(idle_end, time_end):
                out["in_use_by"] = trip.entry
                out["trip_pages_used"] = trip.pages
                out["trip_started"] = hhmm(trip.started_at)
        return out


# ── 给清单页用：只读连接上的查询 ──


def load_history(conn: sqlite3.Connection, limits: Limits, *, days: int = 30, now: Optional[float] = None) -> dict:
    now = time.time() if now is None else now
    cutoff = day_key(now - days * 86400)
    trips = {
        row["id"]: dict(row)
        for row in conn.execute(
            "SELECT * FROM trips WHERE started_at >= ? ORDER BY id", (now - (days + 1) * 86400,)
        )
    }
    visits = [
        dict(row)
        for row in conn.execute(
            "SELECT * FROM visits WHERE day >= ? ORDER BY ts, id", (cutoff,)
        )
    ]
    by_day: dict[str, dict] = {}
    for visit in visits:
        day = by_day.setdefault(visit["day"], {"day": visit["day"], "pages": 0, "blocked": 0, "trips": {}})
        if visit["kind"] == "page":
            day["pages"] += 1
        else:
            day["blocked"] += 1
        trip_id = visit["trip_id"]
        trip = trips.get(trip_id)
        bucket = day["trips"].setdefault(
            trip_id,
            {
                "id": trip_id,
                "entry": (trip or {}).get("entry") or visit.get("entry") or "",
                "started_at": (trip or {}).get("started_at") or visit["ts"],
                "ended_at": (trip or {}).get("ended_at"),
                "end_text": limits.reason_text((trip or {}).get("end_code")),
                "pages": (trip or {}).get("pages", 0),
                "visits": [],
            },
        )
        bucket["visits"].append(visit)
    for trip in trips.values():
        if trip["ended_at"] is None:
            idle_end = trip["last_active_at"] + limits.idle_seconds
            time_end = trip["started_at"] + limits.trip_seconds
            if now >= min(idle_end, time_end):
                # 还没被下一次动作收掉，但实际上已经结束了。
                code = "idle" if idle_end <= time_end else "minutes"
                for day in by_day.values():
                    if trip["id"] in day["trips"]:
                        day["trips"][trip["id"]]["end_text"] = limits.reason_text(code)
                        day["trips"][trip["id"]]["ended_at"] = min(idle_end, time_end)
    ordered = []
    for key in sorted(by_day, reverse=True):
        day = by_day[key]
        day["trips"] = sorted(day["trips"].values(), key=lambda t: t["started_at"])
        ordered.append(day)
    return {"days": ordered, "now": now}
