"""
========================================
surface_pool.py — 哪些记忆能自己冒出来，排第几，怎么写给人看
========================================

默认浮现、/breath-hook、pulse、后台都从这里拿同一份答案，规则只写一遍。

- 浮现池：没被挡住（dont_surface / anchor / 私有类型 / 已删 / 已被取代，见
  ombrebrain/policy/surfacing.py），也不是核心准则、种子、已放下的。
- 核心准则：钉选 / protected / permanent。已被取代但还钉着的照样给，由户主自己决定摘不摘。
- 偶遇池：没被挡住、已放下的，不含核心准则和种子。

对外暴露：in_pool / is_core / in_chance_pool / describe / label / last_strong_or_created。
========================================
"""

from __future__ import annotations

from ombrebrain.policy.surfacing import SurfacePolicyVM, superseded_by
from utils import parse_bool, parse_iso_datetime, t as _t
from visit_clock import visit_day

_POLICY = SurfacePolicyVM.default()
_BAND_ZH = {"high": "高", "mid": "中", "low": "低"}
_SUPERSEDE_ZH = {
    "contradiction": "被推翻",
    "state_transition": "状态已变化",
    "plan_completed": "计划已完成",
    "plan_abandoned": "计划已放弃",
}


def _meta(bucket: dict) -> dict:
    return bucket.get("metadata") or {}


def _blocked(bucket: dict) -> set[str]:
    return set(_POLICY.evaluate_bucket(bucket, mode="spontaneous").reasons)


def _pinned_like(meta: dict) -> bool:
    return bool(meta.get("pinned") or meta.get("protected") or meta.get("type") == "permanent")


def _seed(meta: dict) -> bool:
    return parse_bool(meta.get("seed"), default=False)


def is_core(bucket: dict) -> bool:
    """核心准则段。只放过"已被取代"这一条：不替户主处置，标出来给户主看。"""
    return _pinned_like(_meta(bucket)) and not _blocked(bucket) - {"superseded"}


def in_pool(bucket: dict) -> bool:
    """浮现池：主段和翻页都只从这里挑。"""
    meta = _meta(bucket)
    return not (_blocked(bucket) or _pinned_like(meta) or _seed(meta) or meta.get("resolved"))


def in_chance_pool(bucket: dict) -> bool:
    """3% 偶遇：已放下的那些。"""
    meta = _meta(bucket)
    return bool(meta.get("resolved")) and not (_blocked(bucket) or _pinned_like(meta) or _seed(meta))


def last_strong_or_created(meta: dict) -> float:
    """同重要度时谁在前：上次强信号，没有就看创建日。"""
    for key in ("last_meaningful_at", "created"):
        try:
            return parse_iso_datetime(meta.get(key) or "").timestamp()
        except (ValueError, TypeError, OSError):
            continue
    return 0.0


def _strong_day(meta: dict) -> str:
    try:
        return visit_day(str(meta["last_meaningful_at"])).isoformat() if meta.get("last_meaningful_at") else ""
    except ValueError:
        return ""


def describe(bucket: dict, state=None) -> dict:
    """给人看的几样。rank / band_size / tied 只有排过序的（在浮现池里的）才有。"""
    from decay_engine import band_of

    meta = _meta(bucket)
    return {
        "band": bucket.get("_band") or band_of(meta.get("importance")),
        "rank": bucket.get("_rank"),
        "band_size": bucket.get("_band_size"),
        "tied": bool(bucket.get("_rank_tied")),
        "last_strong": _strong_day(meta),
        "last_shown": state.last_shown(str(bucket.get("id") or "")) if state is not None else "",
        "superseded_by": superseded_by(meta),
    }


def _short(day: str, this_year: str) -> str:
    return day[5:] if day[:4] == this_year else day


def label(info: dict) -> str:
    """高 · 第 3/50 · 上次强信号 12-20 · 上次露面 12-21。没有的那段不写。"""
    from datetime import datetime

    year = str(visit_day(datetime.now().astimezone()).year)
    parts = [_t(_BAND_ZH[info["band"]], info["band"])]
    if info.get("rank"):
        parts.append(
            _t(f"第 {info['rank']}/{info['band_size']}", f"#{info['rank']}/{info['band_size']}")
            + (_t("（并列）", " (tied)") if info.get("tied") else "")
        )
    if info.get("last_strong"):
        day = _short(info["last_strong"], year)
        parts.append(_t(f"上次强信号 {day}", f"last strong signal {day}"))
    if info.get("last_shown"):
        day = _short(info["last_shown"], year)
        parts.append(_t(f"上次露面 {day}", f"last shown {day}"))
    return " · ".join(parts)


def superseded_tag(bucket: dict) -> str:
    """' [已被 <新桶 id> 取代：状态已变化]'；没记种类就不写冒号后面那段，没被取代（或还没生效）是空串。"""
    meta = _meta(bucket)
    target = superseded_by(meta)
    if not target:
        return ""
    kind = str(meta.get("supersede_type") or "").strip()
    zh = f"：{_SUPERSEDE_ZH.get(kind, kind)}" if kind else ""
    en = f": {kind}" if kind else ""
    return _t(f" [已被 {target} 取代{zh}]", f" [superseded by {target}{en}]")
