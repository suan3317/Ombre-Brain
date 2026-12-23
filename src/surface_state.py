"""
========================================
surface_state.py — 翻页翻到哪了，谁哪天露过面
========================================

主段之外，每次默认浮现再翻至多 2 条旧的。规则（衰减与浮现修订 v1 第三节）：

- 两条道：高档一条；中低档一条，翻两条中档才翻一条低档。一条道没东西可翻，位子让给另一条。
- 每档各记各的一圈。开圈时冻结名单，次序就是本档排序次序；那一刻正在主段里的不进名单。
- 进过主段又掉出来、本圈名单里没有的，接本档本圈队尾；没进过主段的新桶等下一圈。
- 真的返回了才算露过面。预算放不下的不算翻过，也不挡后面放得下的；一条全文都放不下时，
  按次序给放得下首段的那条（不然特别长的几条会让这一圈永远翻不完）。
- 翻到不加分、不 touch，桶文件一个字不动。

存在 <buckets_dir>/_surface_state.json，先写临时文件再替换，重启接着翻。读坏了就从头开一圈
（丢的只是位置，不是记忆），坏文件另存一份备查。

等待次数记在这里：一条进了名单，等了几次睁眼才翻到。每圈翻完写一行日志，也留最近几圈的数。
========================================
"""

from __future__ import annotations

import json
import logging
import os
import threading
from datetime import datetime, timezone
from typing import Callable, Iterable

from utils import atomic_write_text
from visit_clock import visit_day

logger = logging.getLogger("ombre_brain.surface_state")

FILE_NAME = "_surface_state.json"
BANDS = ("high", "mid", "low")
MAX_TURNS = 2
_KEEP_CIRCLES = 10


def _new_lane() -> dict:
    # queue: 还没翻到的；members: 本圈见过的；since: 每条进队时是第几次睁眼；waits: 本圈各条等了几次
    return {"circle": 0, "opened_at": 0, "size": 0, "queue": [], "members": [], "since": {}, "waits": [], "done": []}


def _new_state() -> dict:
    return {"version": 1, "wakes": 0, "step": 0, "been_main": [], "shown": {}, "lanes": {b: _new_lane() for b in BANDS}}


def _check(data: object) -> dict:
    if not isinstance(data, dict) or not isinstance(data.get("shown"), dict) or not isinstance(data.get("been_main"), list):
        raise ValueError("结构不对")
    for key in ("wakes", "step"):
        if not isinstance(data.get(key), int):
            raise ValueError(f"{key} 不是整数")
    for band in BANDS:
        lane = data["lanes"][band]
        for key, value in _new_lane().items():
            if not isinstance(lane.get(key), type(value)):
                raise ValueError(f"{band}.{key} 不对")
    return data


def _wait_stats(waits: list[int]) -> dict:
    w = sorted(waits)
    if not w:
        return {"n": 0}
    return {"n": len(w), "p50": w[(len(w) - 1) // 2], "p90": w[(len(w) - 1) * 9 // 10], "max": w[-1]}


class SurfaceState:
    def __init__(self, buckets_dir: str) -> None:
        self.path = os.path.join(str(buckets_dir), FILE_NAME)
        self._lock = threading.RLock()
        self._data: dict | None = None

    def _load(self) -> dict:
        if self._data is None:
            try:
                with open(self.path, "r", encoding="utf-8") as handle:
                    self._data = _check(json.load(handle))
            except FileNotFoundError:
                self._data = _new_state()
            except (OSError, ValueError, KeyError, TypeError) as exc:
                logger.error("surface state unreadable (%s); starting a new circle", exc)
                try:
                    os.replace(self.path, self.path + ".bad")
                except OSError:
                    pass
                self._data = _new_state()
        return self._data

    def last_shown(self, bucket_id: str) -> str:
        """上次露面是哪天（'2026-12-21'），没露过是空串。"""
        with self._lock:
            return str(self._load()["shown"].get(bucket_id) or "")

    def snapshot(self) -> dict:
        with self._lock:
            return json.loads(json.dumps(self._load()))

    # ---------------------------------------------------------- 一次睁眼

    def wake(self, by_band: dict[str, list[str]], main_ids: Iterable[str], render: Callable[[str, bool], bool]) -> list[str]:
        """翻页。by_band：每档按排序次序的 id；main_ids：这次主段真的返回了的；
        render(id, short)：放得下就收下并返回 True，放不下返回 False；short=只给首段。返回翻到的 id。"""
        with self._lock:
            state = self._load()
            state["wakes"] += 1
            main = list(dict.fromkeys(main_ids))
            state["been_main"] = list(dict.fromkeys(state["been_main"] + main))
            busy = set(main)
            for band in BANDS:
                self._strike(state, band, busy)
            been_main = set(state["been_main"])
            got: list[str] = []

            def turn(lane: str) -> bool:
                order = ["high"] if lane == "high" else ["low", "mid"] if state["step"] % 3 == 2 else ["mid", "low"]
                for band in order:
                    picked = self._take(state, band, by_band.get(band, []), busy, been_main, render)
                    if picked is None:
                        continue
                    if lane != "high" and band == order[0]:
                        state["step"] += 1
                    busy.add(picked)
                    got.append(picked)
                    return True
                return False

            high, low = turn("high"), turn("midlow")
            if low and not high:
                turn("midlow")
            elif high and not low:
                turn("high")
            return got

    def record_shown(self, ids: Iterable[str]) -> None:
        """这些真的返回给他看了。连同翻页位置一起存盘。存不下只记日志，不耽误他看。"""
        with self._lock:
            state = self._load()
            today = visit_day(datetime.now(timezone.utc)).isoformat()
            for bucket_id in ids:
                state["shown"][bucket_id] = today
            try:
                atomic_write_text(self.path, json.dumps(state, ensure_ascii=False) + "\n")
            except OSError:
                logger.exception("surface state not saved")

    # ---------------------------------------------------------- 一档的一圈

    @staticmethod
    def _strike(state: dict, band: str, ids: set[str]) -> None:
        """露过面的从队里划掉，记下等了几次。"""
        lane = state["lanes"][band]
        for bucket_id in [i for i in lane["queue"] if i in ids]:
            lane["queue"].remove(bucket_id)
            lane["waits"].append(state["wakes"] - int(lane["since"].pop(bucket_id, state["wakes"])))

    def _take(self, state, band, pool, busy, been_main, render) -> str | None:
        lane = state["lanes"][band]
        alive = set(pool)
        for bucket_id in [i for i in lane["queue"] if i not in alive]:  # 放下了、被取代了、改档了
            lane["queue"].remove(bucket_id)
            lane["since"].pop(bucket_id, None)
        members = set(lane["members"])
        if members:
            self._enqueue(state, lane, [i for i in pool if i in been_main and i not in members and i not in busy])
        if not lane["queue"]:
            fresh = [i for i in pool if i not in busy]
            if not fresh:
                return None
            self._close(state, band)
            lane.update(circle=lane["circle"] + 1, opened_at=state["wakes"], size=len(fresh),
                        queue=[], members=[], since={}, waits=[])
            self._enqueue(state, lane, fresh)
        for short in (False, True):
            for bucket_id in list(lane["queue"]):
                if render(bucket_id, short):
                    self._strike(state, band, {bucket_id})
                    return bucket_id
        return None

    @staticmethod
    def _enqueue(state: dict, lane: dict, ids: list[str]) -> None:
        for bucket_id in ids:
            lane["queue"].append(bucket_id)
            lane["members"].append(bucket_id)
            lane["since"][bucket_id] = state["wakes"]

    @staticmethod
    def _close(state: dict, band: str) -> None:
        lane = state["lanes"][band]
        if not lane["circle"]:
            return
        row = {"circle": lane["circle"], "size": lane["size"], "wakes": state["wakes"] - lane["opened_at"],
               "wait": _wait_stats(lane["waits"])}
        lane["done"] = (lane["done"] + [row])[-_KEEP_CIRCLES:]
        logger.info("surface circle done band=%s %s", band, row)
