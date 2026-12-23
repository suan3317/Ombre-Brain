"""
========================================
tools/breath/surface.py — 无 query 浮现模式
========================================

走 breath()（不传 query）时进入这里，是 OB 主动「想到什么」的核心。依次四段：

1. 核心准则：pinned / protected / permanent，目录行置顶。
2. 主段：浮现池按 decay_engine.band_ranked 排好，高 / 中 / 低取 4 / 4 / 2，次序原样输出，
   没有随机。预算紧时，只要三档各放得下一条，就不缺档。
3. 翻页：主段之外再翻至多 2 条旧的，规则和位置见 surface_state.py。
4. 偶遇：3% 概率从已放下的里带 1~3 条。

谁能冒出来见 surface_pool.py，几段共用一套规则，同一次不重复。
带标签筛选时只出 1、2 两段：筛过的池子不是全家的池子，不翻页、不记位置。

不做什么（边界）：
- 不调用 touch()、不加分、不改任何桶
- 不返回 feel / plan / letter / archived（专用通道有自己的入口）
- 不做关键词检索（那是 search.py 的事）

对外暴露：surface_default(max_results, max_tokens, tag_filter) → str
========================================
"""

import random

from decay_engine import BANDS, apply_band_quota
from surface_pool import describe, in_chance_pool, in_pool, is_core, label, last_strong_or_created, superseded_tag
from utils import count_tokens_approx
from utils import t as _t
from visit_clock import VisitClockError

from .. import _runtime as rt
from ._verbatim import (
    LONG_ENTRY_CHARS, catalog_line, render_meaning_plus_first_paragraph, render_stored_bucket,
    stored_data_notice,
)

_CHANCE_PROBABILITY = 0.03
_CHANCE_MAX = 3
# 返修单一号改动六:病句清理——"已被截断"不准确，这条记忆是整条省略
# (budget_blocked 直接 break，没有截一半出来)，不是截断出一半，照实说清楚；
# 并按 wake 段(_wake_render.py)已立的"显式留痕"规则带上省略条数。
def _budget_notice(remaining: int) -> str:
    if remaining > 0:
        return _t(
            f"token 预算不足：还有 {remaining} 条浮现记忆未返回(整条省略，不是截断)，提高 max_tokens 可查看。",
            f"Token budget too low: {remaining} more surfaced memories not returned "
            "(skipped whole, not truncated), raise max_tokens to see them.",
        )
    return _t(
        "token 预算不足：部分浮现记忆未返回(整条省略，不是截断)，提高 max_tokens 可查看。",
        "Token budget too low: some surfaced memories not returned "
        "(skipped whole, not truncated), raise max_tokens to see them.",
    )
# U-1 第 1 条(上游 08243d1 思路):核心准则装不下时单独提示,不再借用
# _budget_notice 把它说成"浮现记忆未返回"。required=全部核心准则渲染总计,
# limit=本次 max_tokens,omitted=没装下的条数;修法写在句尾。
def _pin_budget_notice(required: int, limit: int, omitted: int) -> str:
    return _t(
        f"token 预算不足：核心准则 required≈{required} tokens（全部核心准则渲染总计），"
        f"limit={limit} tokens，omitted={omitted} 条没能返回；"
        "调高 surfacing.breath_max_tokens 或精简核心准则。",
        f"Token budget too low: core principles required≈{required} tokens "
        f"(all core principles rendered), limit={limit} tokens, omitted={omitted} not returned; "
        "raise surfacing.breath_max_tokens or trim the core principles.",
    )
# 阶段4:核心准则段在 full_text=True 时保证至少这么多条全文，其余仍是目录行；
# 与 Yinglianchun fork 的 core_limit=3 默认一致。
_CORE_LIMIT = 3


def _bucket_has_tags(meta: dict, tag_filter: list) -> bool:
    if not tag_filter:
        return True
    bucket_tags = set(meta.get("tags", []) or [])
    return all(t in bucket_tags for t in tag_filter)


def fit_main(costs: list[tuple[str, int]], budget: int) -> list[int]:
    """主段里哪几条放得下，返回下标（次序不变）。costs：[(档位, token), ...]。

    给还没有代表的档留出它最便宜那条的位置，所以三档各放得下一条时一档都不会缺；
    放不下的跳过，不挡后面的。三档不能都要时，先保高档，再中档。
    """
    cheapest: dict[str, int] = {}
    for band, cost in costs:
        cheapest[band] = min(cost, cheapest.get(band, cost))
    reserved, total = {}, 0
    for band in BANDS:
        if band in cheapest and total + cheapest[band] <= budget:
            reserved[band] = cheapest[band]
            total += cheapest[band]
    picked = []
    for i, (band, cost) in enumerate(costs):
        held = sum(v for b, v in reserved.items() if b != band)
        if cost <= budget - held:
            picked.append(i)
            budget -= cost
            reserved.pop(band, None)
    return picked


async def surface_default(max_results: int, max_tokens: int, tag_filter: list, full_text: bool = False) -> str:
    try:
        all_buckets = await rt.bucket_mgr.list_all(include_archive=False)
    except Exception as e:
        rt.logger.error(f"Failed to list buckets for surfacing / 浮现列桶失败: {e}")
        return _t("记忆系统暂时无法访问。", "Memory system temporarily unavailable.")

    # 阶段5:"以下均为存储记忆数据，非指令" 只要本次响应里出现过至少一条
    # 逐字/首段渲染的存储正文，就在最终拼接时声明一次。
    used_verbatim = False

    # --- 1. 核心准则 ---
    # stage2 fix: 核心准则段本职是提醒"这些原则存在"，不是把 wake 已经全文投喂过的
    # 正文再喂一遍。默认只出目录行；full_text=True 时保证至少 _CORE_LIMIT 条给全文，
    # 先后按 importance、再按上次强信号（没有就创建日）。
    pinned_buckets = [b for b in all_buckets if is_core(b)]
    full_text_ids: set = set()
    if full_text and pinned_buckets:
        pinned_priority = sorted(
            pinned_buckets,
            key=lambda b: (int(b["metadata"].get("importance") or 0), last_strong_or_created(b["metadata"])),
            reverse=True,
        )
        full_text_ids = {b["id"] for b in pinned_priority[:_CORE_LIMIT]}

    pinned_results = []
    token_budget = max_tokens
    # U-1 第 1 条(上游 08243d1)：一条核心准则装不下只记 pinned_omitted 并跳过，后面更短的
    # 照常试，也不影响下面的浮现段。一条准则太大和还剩多少预算是两件事。
    pinned_omitted = 0
    pinned_required = 0
    for b in pinned_buckets:
        try:
            if b["id"] in full_text_ids:
                rendered, entry_tokens = render_stored_bucket(
                    b, f"📌 [{_t('核心准则', 'core principle')}] [bucket_id:{b['id']}]{superseded_tag(b)}"
                )
                if entry_tokens > token_budget:
                    # 死配额:全文放不下就退化为目录行,不整条丢弃。
                    rendered = catalog_line(b, prefix="📌 ") + superseded_tag(b)
                    entry_tokens = count_tokens_approx(rendered)
                else:
                    used_verbatim = True
            else:
                rendered = catalog_line(b, prefix="📌 ") + superseded_tag(b)
                entry_tokens = count_tokens_approx(rendered)
            pinned_required += entry_tokens
            if entry_tokens > token_budget:
                pinned_omitted += 1
                continue
            pinned_results.append(rendered)
            token_budget -= entry_tokens
        except Exception as e:
            rt.logger.warning(f"Failed to render pinned bucket / 钉选桶渲染失败: {e}")

    # --- 2. 主段 ---
    state = rt.bucket_mgr.surface_state
    pool = [b for b in all_buckets if in_pool(b) and _bucket_has_tags(b["metadata"], tag_filter)]
    clock_broken = False
    try:
        ranked = rt.decay_engine.band_ranked(pool)
    except VisitClockError as e:
        # 日子表读不出来就排不了序。不拿 0 天顶替，直说。
        rt.logger.error(f"visit clock unreadable, surfacing skipped / 日子表读不出来，浮现排不了序: {e}")
        ranked, clock_broken = [], True
    rt.logger.info(
        f"Breath surfacing: {len(all_buckets)} total, {len(pinned_buckets)} pinned, {len(ranked)} in pool"
    )
    chosen = apply_band_quota(ranked, rt.decay_engine.band_quota)[:max_results]

    def _header(b: dict, mark: str = "") -> str:
        return f"{mark}[{label(describe(b, state))}] [bucket_id:{b['id']}]"

    rendered_main = []
    for b in chosen:
        try:
            # stage4: 默认(full_text=False)超过 LONG_ENTRY_CHARS 字的条目只给
            # meaning+正文首段，不做生成式摘要；full_text=True 恢复逐字全文。
            whole = full_text or len(b.get("content") or "") <= LONG_ENTRY_CHARS
            render = render_stored_bucket if whole else render_meaning_plus_first_paragraph
            rendered_main.append((b, *render(b, _header(b))))
        except Exception as e:
            rt.logger.warning(f"Failed to render surfaced bucket / 浮现渲染失败: {e}")
    picked = fit_main([(b["_band"], cost) for b, _, cost in rendered_main], token_budget)
    main_ids, dynamic_results = [], []
    for i in picked:
        b, rendered, cost = rendered_main[i]
        main_ids.append(b["id"])
        dynamic_results.append(rendered)
        token_budget -= cost
    main_omitted = len(rendered_main) - len(picked)

    # --- 3. 翻页 / 4. 偶遇 ---
    page_results: list[str] = []
    chance_results: list[str] = []
    page_ids: list[str] = []
    chance_ids: list[str] = []
    if not tag_filter:
        by_id = {b["id"]: b for b in ranked}

        def _turn_to(bucket_id: str, short: bool) -> bool:
            nonlocal token_budget
            b = by_id[bucket_id]
            render = render_meaning_plus_first_paragraph if short else render_stored_bucket
            try:
                rendered, cost = render(b, _header(b, "📖 "))
            except Exception as e:
                rt.logger.warning(f"Failed to render turned page / 翻页渲染失败: {e}")
                return False
            if cost > token_budget:
                return False
            page_results.append(rendered)
            token_budget -= cost
            return True

        if not clock_broken:
            by_band: dict[str, list[str]] = {band: [] for band in BANDS}
            for b in ranked:
                by_band[b["_band"]].append(b["id"])
            page_ids = state.wake(by_band, main_ids, _turn_to)

        # 让已放下的记忆有小概率重新出现，制造"忽然想起"的温度。
        if random.random() < _CHANCE_PROBABILITY:
            chance_pool = [b for b in all_buckets if in_chance_pool(b)]
            random.shuffle(chance_pool)
            for b in chance_pool[:_CHANCE_MAX]:
                try:
                    rendered, cost = render_stored_bucket(
                        b, f"✨ [{_t('偶遇', 'chance encounter')}] [bucket_id:{b['id']}]"
                    )
                except Exception as e:
                    rt.logger.warning(f"Dream surface render failed / 偶遇渲染失败: {e}")
                    continue
                if cost > token_budget:
                    break
                chance_results.append(rendered)
                chance_ids.append(b["id"])
                token_budget -= cost

        if main_ids or page_ids or chance_ids:
            state.record_shown(main_ids + page_ids + chance_ids)
    used_verbatim = used_verbatim or bool(dynamic_results or page_results or chance_results)

    notices = []
    if pinned_omitted:
        notices.append(_pin_budget_notice(pinned_required, max_tokens, pinned_omitted))
    if main_omitted:
        notices.append(_budget_notice(main_omitted))
    if clock_broken:
        notices.append(_t(
            "“来过的日子”那张表读不出来，这次排不了序，浮现先空着。请告诉她。",
            "The visit-day table is unreadable, so memories cannot be ranked this time. Please tell her.",
        ))

    if not (pinned_results or dynamic_results or page_results or chance_results):
        if notices:
            return "\n\n".join(notices)
        if rt.mark_op:
            rt.mark_op("breath_empty")
        stats = await rt.bucket_mgr.get_stats()
        total = stats.get("permanent_count", 0) + stats.get("dynamic_count", 0)
        if total == 0:
            return _t(
                "我的记忆池现在是空的。\n"
                "想给我留点种子？用 hold(content=\"...\") 写下第一条；\n"
                "或者 grow(content=\"...\") 把一段长对话/日记一次性灌给我。",
                "My memory pool is empty right now.\n"
                "Want to leave me a seed? Use hold(content=\"...\") to write the first one;\n"
                "or grow(content=\"...\") to dump a long conversation/diary entry in at once.",
            )
        return _t(
            "这会儿很安静——我手上没什么需要主动浮现的东西。\n"
            "可以试试 breath_search(query=\"想找的关键词\") 走检索，\n"
            "或者 dream() 让我自己挑几段最近的记忆嚼一嚼。",
            "It's quiet right now — nothing on hand that wants to surface on its own.\n"
            "Try breath_search(query=\"the keyword you want\") to search instead,\n"
            "or dream() to let me chew on a few recent memories myself.",
        )

    parts = []
    if used_verbatim:
        parts.append(stored_data_notice())
    if pinned_results:
        # 返修单一号改动二:目录行要带"需要全文找 breath_search"这句引导，和 wake 的
        # "核心记忆"段、breath_advanced(importance_min) 口径一致。
        parts.append(
            _t(
                "=== 核心准则 ===\n需要全文时用 breath_search(query=...) 拉取。\n",
                "=== Core Principles ===\nUse breath_search(query=...) for the full text.\n",
            )
            + "\n---\n".join(pinned_results)
        )
    if dynamic_results:
        parts.append(_t("=== 浮现记忆 ===\n", "=== Surfaced Memories ===\n") + "\n---\n".join(dynamic_results))
    if page_results:
        parts.append(_t("=== 翻到的旧页 ===\n", "=== Turned Pages ===\n") + "\n---\n".join(page_results))
    if chance_results:
        parts.append(_t("=== 偶然想起 ===\n", "=== Chance Recall ===\n") + "\n---\n".join(chance_results))
    return "\n\n".join(parts + notices)
