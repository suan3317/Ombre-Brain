"""
========================================
visit_clock.py — 她"来过的日子"这口钟
========================================

衰减修订 v1 第一节(2026-12-22):记忆变老不再按日历走,按她来过几天走。这里只管
"哪几天来过"和"两个时刻之间隔了几个来过的日子",不碰任何排序。

- 存在 <buckets_dir>/_visit_days.json,一天一行:日期、来源、从哪报来的、记下的时间。
- 来源三种,永久可区分:confirmed(确证)/ approx(近似,只在历史回填时用)/ manual(后台补记)。
  同一天只有一行;更可信的来源可以顶掉不那么可信的,反过来不行。天数不因此变。
- 一天从洛杉矶时间早上 7 点切。先换成洛杉矶时间再划日,不靠容器的时区设置。
- 钟数一律现算,不写进桶:补记历史日立刻对所有桶生效。
- 文件读坏了:沿用内存里上一份;没有上一份就抛 VisitClockError。绝不当成 0 天,也不覆盖坏文件。
========================================
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
from bisect import bisect_right
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

try:
    from utils import atomic_write_text  # type: ignore
except ImportError:  # pragma: no cover
    from .utils import atomic_write_text  # type: ignore

try:
    import fcntl
except ImportError:  # Windows(本机测试):只有进程内的锁
    fcntl = None  # type: ignore

logger = logging.getLogger("ombre_brain.visit_clock")

LA = ZoneInfo("America/Los_Angeles")
DAY_STARTS_AT_HOUR = 7
FILE_NAME = "_visit_days.json"

CONFIRMED = "confirmed"
MANUAL = "manual"
APPROX = "approx"
KINDS = (CONFIRMED, MANUAL, APPROX)
_TRUST = {APPROX: 0, MANUAL: 1, CONFIRMED: 2}

# 留言板和信上,哪些署名算她本人。认不准的不记。
_HER_SIGNATURES = frozenset({"user", "silv", "silvia"})
_DAY_RE = re.compile(r"\d{4}-\d{2}-\d{2}")


class VisitClockError(RuntimeError):
    """日子表读不出来。调用方不许把它当成 0 天。"""


def is_her_signature(name: object) -> bool:
    return str(name or "").strip().lower() in _HER_SIGNATURES


def visit_day(moment: datetime | str) -> date:
    """一个时刻属于哪个"来过的日子"。没带时区的时间按洛杉矶时间算(桶里存的就是这种)。"""
    if isinstance(moment, str):
        moment = datetime.fromisoformat(moment.strip().replace("Z", "+00:00"))
    local = moment.astimezone(LA) if moment.tzinfo else moment
    return local.date() if local.hour >= DAY_STARTS_AT_HOUR else local.date() - timedelta(days=1)


def parse_day(value: object) -> date:
    text = str(value or "").strip()
    if not _DAY_RE.fullmatch(text):
        raise ValueError("日期要写成 2026-12-22 这样")
    try:
        return date.fromisoformat(text)
    except ValueError:
        raise ValueError(f"没有这一天: {text}") from None


class VisitClock:
    def __init__(self, buckets_dir: str) -> None:
        self.path = os.path.join(str(buckets_dir), FILE_NAME)
        self._lock = threading.RLock()
        self._stamp: tuple | None = None
        self._days: dict[str, dict] | None = None
        self._ordered: list[str] = []

    # ---------------------------------------------------------- 读

    def _read_file(self) -> dict[str, dict]:
        with open(self.path, "r", encoding="utf-8") as handle:
            days = json.load(handle)["days"]
        if not isinstance(days, dict):
            raise ValueError("days 不是对象")
        for day, row in days.items():
            parse_day(day)
            if not isinstance(row, dict) or row.get("kind") not in KINDS:
                raise ValueError(f"{day} 的来源不认识")
        return days

    def _load(self, *, strict: bool = False) -> dict[str, dict]:
        """当前的日子表。strict=True(要写之前):坏了就抛,不拿旧的顶。"""
        with self._lock:
            try:
                st = os.stat(self.path)
                stamp = (st.st_mtime_ns, st.st_size, st.st_ino)
            except FileNotFoundError:
                if self._days:
                    # 有过日子、文件却没了:不当成 0 天。
                    if strict:
                        raise VisitClockError("来过的日子表不见了,先从备份找回来")
                    logger.error("visit days file disappeared; keeping the last good copy")
                    return self._days
                self._set({}, None)
                return self._days or {}
            if stamp == self._stamp and self._days is not None:
                return self._days
            try:
                self._set(self._read_file(), stamp)
            except (OSError, ValueError, KeyError, TypeError) as exc:
                logger.error("visit days file unreadable (%s)", exc)
                if strict or self._days is None or self._stamp is None:
                    raise VisitClockError("来过的日子表读不出来,没有动它") from exc
            return self._days or {}

    def _set(self, days: dict[str, dict], stamp: tuple | None) -> None:
        self._days, self._stamp, self._ordered = days, stamp, sorted(days)

    def total(self) -> int:
        return len(self._load())

    def days_after(self, moment: datetime | str) -> int:
        """这个时刻所在那天**之后**有几个来过的日子(当天不算;F 裁定 1)。"""
        with self._lock:
            self._load()
            return len(self._ordered) - bisect_right(self._ordered, visit_day(moment).isoformat())

    def summary(self, recent: int = 14) -> dict:
        with self._lock:
            days = dict(self._load())
            ordered = list(self._ordered)
        counts = {kind: 0 for kind in KINDS}
        for row in days.values():
            counts[row["kind"]] += 1
        return {
            "total": len(days),
            "counts": counts,
            "first": ordered[0] if ordered else None,
            "manual": [d for d in reversed(ordered) if days[d]["kind"] == MANUAL],
            "recent": [{"day": d, **days[d]} for d in reversed(ordered[-recent:])],
            "today": visit_day(datetime.now(timezone.utc)).isoformat(),
        }

    # ---------------------------------------------------------- 写

    @contextmanager
    def _exclusive(self):
        """进程内一把锁,加一把文件锁(回填脚本是另一个进程)。"""
        with self._lock:
            if fcntl is None:
                yield
                return
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            with open(self.path + ".lock", "a", encoding="utf-8") as handle:
                fcntl.flock(handle, fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    fcntl.flock(handle, fcntl.LOCK_UN)

    def record_days(self, days: list[date | str], kind: str, via: str) -> list[str]:
        """记下这些日子,返回真正新增的那几天。重复的不加;来源更可信时只换来源。全有或全无。"""
        if kind not in KINDS:
            raise ValueError(f"来源只能是 {KINDS}")
        now = datetime.now(timezone.utc)
        today = visit_day(now)
        wanted = []
        for value in days:
            day = value if isinstance(value, date) else parse_day(value)
            if day > today:
                raise ValueError(f"{day} 还没到")
            wanted.append(day.isoformat())
        with self._exclusive():
            table = dict(self._load(strict=True))
            added, changed = [], False
            for day in dict.fromkeys(wanted):
                old = table.get(day)
                if old is not None and _TRUST[old["kind"]] >= _TRUST[kind]:
                    continue
                table[day] = {"kind": kind, "via": str(via or "")[:40],
                              "at": now.isoformat(timespec="seconds")}
                if old is not None and kind == MANUAL:
                    table[day]["was"] = old  # 盖在近似上的补记,撤回时还得还回去
                changed = True
                if old is None:
                    added.append(day)
            if changed:
                self._save(table)
        return added

    def _save(self, table: dict[str, dict]) -> None:
        body = {"version": 1, "days": {d: table[d] for d in sorted(table)}}
        atomic_write_text(self.path, json.dumps(body, ensure_ascii=False, indent=1) + "\n")
        self._stamp = None
        self._load()

    def undo_manual(self, day: date | str) -> bool:
        """撤回一天补记。只动来源是"补记"的:确证、近似的不碰,返回 False。"""
        key = (day if isinstance(day, date) else parse_day(day)).isoformat()
        with self._exclusive():
            table = dict(self._load(strict=True))
            row = table.get(key)
            if row is None or row["kind"] != MANUAL:
                return False
            if row.get("was"):
                table[key] = row["was"]
            else:
                del table[key]
            self._save(table)
        return True

    def record_now(self, via: str) -> bool:
        """她此刻来过(留言板、信)。出错只记日志,不连累她正在做的事。"""
        try:
            return bool(self.record_days([visit_day(datetime.now(timezone.utc))], CONFIRMED, via))
        except Exception:
            logger.exception("visit not recorded via=%s", via)
            return False
