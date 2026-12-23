"""
========================================
tools/_plan_hints.py — "这条计划看着完成了"，只提示，不代判
========================================

hold / grow 写完以后看一眼：新写的内容是不是说明某条 active plan 已经了结。
看着像，就在这次的回执末尾加一句，附上新内容里的那句原话。结不结由住户自己用
trace 定，这里不改 plan 的任何字段。

关键行为：
- 先用向量筛。没筛中立刻返回，不耽误回执；没有向量也不硬拿几条 plan 去问。
- 筛中了才问小模型，从头到尾最多等 WAIT_SECONDS 秒；没等到的记下来，挂在下一次回执上。
- 依据必须能在新写的内容里逐字找到，找不到就不提示。
- 同一句依据对同一条 plan 只提示一次；挂账期间 plan 已经结了就不再提。
- 任何一步出错都只记日志，不影响已经写好的记忆。

提示过什么、还欠着什么，存在 <buckets_dir>/_plan_hints.json，重启不丢。

对外暴露：plan_hints(new_text) → str（空串 = 没什么可提示的）
========================================
"""

import asyncio
import hashlib
import json
import os

from utils import atomic_write_text, t as _t

from . import _runtime as rt

FILE_NAME = "_plan_hints.json"
WAIT_SECONDS = 8.0
_VECTOR_THRESHOLD = 0.7      # 超过才去问小模型
_CONFIDENCE_MIN = 0.7
_MAX_JUDGED = 5              # 一次最多问几条，最像的在前
_QUOTE_MIN_CHARS = 4         # 太短的依据等于没有
_QUOTE_MAX_CHARS = 200
_MAX_PENDING = 20
_tasks: set = set()          # 拿住引用，不然没等到的那次会被回收掉


def _path() -> str:
    return os.path.join(str(rt.bucket_mgr.base_dir), FILE_NAME)


def _load() -> dict:
    try:
        with open(_path(), "r", encoding="utf-8") as handle:
            data = json.load(handle)
        if isinstance(data.get("seen"), dict) and isinstance(data.get("pending"), list):
            return data
        raise ValueError("结构不对")
    except FileNotFoundError:
        pass
    except (OSError, ValueError, AttributeError) as exc:
        # 丢的只是"提示过没有"，最坏是同一句再提示一次。
        rt.logger.warning(f"plan hints state unreadable, starting over: {exc}")
    return {"seen": {}, "pending": []}


def _save(data: dict) -> None:
    atomic_write_text(_path(), json.dumps(data, ensure_ascii=False, indent=1))


def _key(quote: str) -> str:
    return hashlib.sha256(quote.encode("utf-8")).hexdigest()[:16]


async def _active_plans() -> dict[str, dict]:
    return {
        b["id"]: b for b in await rt.bucket_mgr.list_all(include_archive=False)
        if b["metadata"].get("type") == "plan" and b["metadata"].get("status", "active") == "active"
    }


async def _find(new_text: str) -> list[dict]:
    engine = rt.embedding_engine
    if not engine or not getattr(engine, "enabled", False):
        return []
    plans = await _active_plans()
    if not plans:
        return []
    sims = await engine.search_similar(new_text, top_k=_MAX_JUDGED, allowed_bucket_ids=set(plans))
    near = [plans[bid] for bid, score in sims if score > _VECTOR_THRESHOLD and bid in plans]

    async def judge(plan: dict) -> dict | None:
        try:
            verdict = await rt.dehydrator.judge_plan_resolution(plan["content"], new_text)
        except Exception as exc:
            rt.logger.warning(f"plan hint judgement failed for {plan['id']}: {exc}")
            return None
        quote = str(verdict.get("quote") or "").strip()
        if not verdict.get("resolved") or verdict.get("confidence", 0.0) < _CONFIDENCE_MIN:
            return None
        if len(quote) < _QUOTE_MIN_CHARS or quote not in new_text:
            rt.logger.info(f"plan hint dropped, quote not found verbatim: {plan['id']}")
            return None
        return {"plan": plan["id"], "about": " ".join(plan["content"].split())[:40], "quote": quote[:_QUOTE_MAX_CHARS]}

    return [hint for hint in await asyncio.gather(*(judge(p) for p in near)) if hint]


def _park(task: asyncio.Task) -> None:
    """没等到的那次后来有了结果：记下来，下一次回执带上。"""
    if task.cancelled() or task.exception() is not None:
        if not task.cancelled():
            rt.logger.warning(f"plan hints failed: {task.exception()}")
        return
    try:
        if task.result():
            data = _load()
            data["pending"] = (data["pending"] + task.result())[-_MAX_PENDING:]
            _save(data)
    except Exception as exc:
        rt.logger.warning(f"plan hints could not be parked: {exc}")


async def plan_hints(new_text: str) -> str:
    try:
        task = asyncio.create_task(_find(new_text))
        _tasks.add(task)
        task.add_done_callback(_tasks.discard)
        done, _ = await asyncio.wait({task}, timeout=WAIT_SECONDS)
        if done:
            try:
                fresh = task.result()
            except Exception as exc:
                rt.logger.warning(f"plan hints failed: {exc}")
                fresh = []
        else:
            fresh = []
            task.add_done_callback(_park)

        if not fresh and not _load()["pending"]:
            return ""
        plans = await _active_plans()
        # 从这里到存盘没有 await：两次写入同时走到这儿，也不会把同一句提示两遍。
        data = _load()
        lines = []
        for hint in data["pending"] + fresh:
            seen = data["seen"].setdefault(hint["plan"], [])
            if hint["plan"] not in plans or _key(hint["quote"]) in seen:
                continue
            seen.append(_key(hint["quote"]))
            lines.append(_t(
                f"💡 plan {hint['plan']}「{hint['about']}」看着完成了，依据：“{hint['quote']}”。"
                f"我没有动它；真完成了请 trace(\"{hint['plan']}\", changes={{\"status\": \"resolved\"}})。",
                f"💡 plan {hint['plan']} \"{hint['about']}\" looks finished, because: \"{hint['quote']}\". "
                f"It was left untouched; if it is done, trace(\"{hint['plan']}\", changes={{\"status\": \"resolved\"}}).",
            ))
        data["pending"] = []
        data["seen"] = {plan: keys for plan, keys in data["seen"].items() if plan in plans and keys}
        _save(data)
        return "".join(f"\n{line}" for line in lines)
    except Exception as exc:
        rt.logger.warning(f"plan hints failed: {exc}")
        return ""
