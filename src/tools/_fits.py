"""
========================================
tools/_fits.py — 动手写之前，先看这次传的写不写得全
========================================

写入层有各种上限（标题多长、标签几个……），超了会悄悄截掉。规矩是：写不全就整次报错，
说清哪一项、上限多少、超了多少，这次一样都没写。各工具动手之前用这里的东西查一遍。

不做什么（边界）：
- 不写任何东西
- 不管 cited：引用没记上不拦正文，由 _common.cite 在回执里列出来

对外暴露：Refused / refusal / is_real_date / Fits / check_fits
========================================
"""

import math
import re

from bucket_manager import (
    _MAX_DOMAIN_CHARS, _MAX_DOMAINS, _MAX_TAG_CHARS, _MAX_TAGS,
    _MEANING_ITEM_MAX, _MEANING_LIST_MAX_ITEMS, _MEDIA_MAX_ITEMS, _WHY_REMEMBERED_MAX,
)
from utils import _BUCKET_NAME_MAX_LEN, parse_iso_datetime, t as _t

from . import _runtime as rt


class Refused(Exception):
    """这次不能全写。动手之前抛，工具入口接住后原样告诉调用方。"""


def refusal(message: str) -> str:
    return f"{message}\n" + _t("这次一样都没写。", "Nothing was written this time.")


def is_real_date(text: str) -> bool:
    """信按日期的文字排先后：写"去年冬天"会永远排成最新的一封。"""
    try:
        parse_iso_datetime(text)
    except (ValueError, TypeError):
        return False
    return bool(re.match(r"\d{4}-\d{2}-\d{2}", text))


class Fits:
    """一次把所有不合适的地方都记下来，免得改一处再撞一处。"""

    def __init__(self) -> None:
        self.problems: list[str] = []

    def add(self, zh: str, en: str) -> None:
        self.problems.append(_t(zh, en))

    def text(self, label: str, value, limit: int) -> str:
        """去掉首尾空白的原文；超长记一笔。"""
        text = "" if value is None else str(value).strip()
        if len(text) > limit:
            self.add(f"{label} 太长（{len(text)} 字，上限 {limit}，超了 {len(text) - limit}）",
                     f"{label} is too long ({len(text)} chars, max {limit}, {len(text) - limit} over)")
        return text

    def count(self, label: str, count: int, limit: int) -> None:
        if count > limit:
            self.add(f"{label} 太多（{count} 条，上限 {limit}，超了 {count - limit}）",
                     f"{label} has too many entries ({count}, max {limit}, {count - limit} over)")

    def number(self, label: str, value, cast, low, high, unset=-1):
        """unset = 没传。读不成数、不在范围里的记一笔，不当成"没传"。"""
        try:
            numeric = cast(value)
            if numeric == unset or (math.isfinite(numeric) and low <= numeric <= high):
                return numeric
        except (TypeError, ValueError, OverflowError):
            pass
        self.add(f"{label}={value!r} 不对（要在 {low}~{high}）", f"{label}={value!r} is invalid (must be {low}~{high})")
        return unset

    def message(self) -> str:
        return _t("；", "; ").join(dict.fromkeys(self.problems))

    def refusal(self) -> str | None:
        return refusal(self.message()) if self.problems else None


def _as_list(value) -> list:
    return value if isinstance(value, (list, tuple)) else ([value] if value else [])


def check_fits(updates: dict, meta: dict, fits: Fits | None = None) -> Fits:
    """这些字段写进一条现状是 meta 的桶（新桶传 {}），哪些会被截短或丢掉。"""
    fits = fits or Fits()
    clean = rt.bucket_mgr._sanitize_text

    if "name" in updates:
        fits.text("name", updates["name"], _BUCKET_NAME_MAX_LEN)
    for label, max_items, max_chars in (
        ("tags", _MAX_TAGS, _MAX_TAG_CHARS), ("domain", _MAX_DOMAINS, _MAX_DOMAIN_CHARS),
    ):
        fits.count(label, len(set(updates.get(label, []))), max_items)
        for value in updates.get(label, []):
            fits.text(label, value, max_chars)
    fits.text("why_remembered", updates.get("why_remembered"), _WHY_REMEMBERED_MAX)

    replaced = _as_list(updates.get("meaning"))
    appended = [updates["meaning_append"]] if "meaning_append" in updates else []
    for text in replaced + appended:
        fits.text("meaning", text, _MEANING_ITEM_MAX)
    if appended or replaced:
        kept = replaced if "meaning" in updates else _as_list(meta.get("meaning"))
        fits.count("meaning", len(kept) + len(appended), _MEANING_LIST_MAX_ITEMS)

    media: dict[str, list] = {}
    for key in ("media", "media_append"):
        given = _as_list(updates.get(key))
        fits.count("media", len(given), _MEDIA_MAX_ITEMS)
        media[key] = rt.bucket_mgr._normalize_media(given)
        for item in given[:_MEDIA_MAX_ITEMS]:
            wanted = {k: clean(str(v)).strip() for k, v in item.items() if v} if isinstance(item, dict) else item
            if wanted not in media[key]:
                fits.add(f"media 有一项存不全（要有 path，最长 500；另外只收 title 200、type 32、note 500）: {str(item)[:80]}",
                         "a media entry can't be stored in full (needs path, max 500; otherwise only title 200, "
                         f"type 32, note 500): {str(item)[:80]}")
    if media["media_append"]:
        kept_media = media["media"] if "media" in updates else _as_list(meta.get("media"))
        known = {m.get("path"): m for m in kept_media if isinstance(m, dict)}
        fresh = [m for m in media["media_append"] if m["path"] not in known]
        for m in media["media_append"]:
            if m["path"] in known and known[m["path"]] != m:
                fits.add(f"media 里已经有 {m['path']}，追加改不了它，请用 media_replace",
                         f"media already has {m['path']}; append can't change it, use media_replace")
        fits.count("media", len(kept_media) + len(fresh), _MEDIA_MAX_ITEMS)
    return fits
