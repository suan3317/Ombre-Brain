"""
========================================
tools/breath/search.py — 有 query 的检索模式
========================================

走 breath(query=...) 时进入这里。一次向量查询与 bucket_manager 的
关键词/BM25 检索融合，命中后逐字返回桶正文并套 token 预算。

关键行为：
- domain/valence/arousal 作为过滤参数传给 bucket_mgr.search
- embedding 未配置/未启用/调用失败时明确提示并继续关键词/BM25 检索
- 向量通道阈值 sim>=0.65；domain/tags/type 过滤与关键词通道完全一致
- 命中正文不经过 LLM 摘要、改写或压缩，直接返回当前存储的 content
- 命中后调 touch()，但不修改本次返回的正文或元数据
- 只返回搜到的：结果再少也不随机带别的
- 已被取代的照样搜得到，抬头标出新桶的 id
- 命中 0 条时回 webhook 报空，并给出可操作的引导文案

不做什么（边界）：
- 不返回 feel/plan/letter（专用通道有自己的入口）
- pinned/protected/permanent 仍可被检索（也是记忆，只是同时在浮现模式置顶）
- I 写的自我认知搜得到，抬头标"自我认知"；它不进默认浮现、翻页和偶遇
- dont_surface=True 在检索中保留——主动遗忘只限制无参浮现

对外暴露：surface_search(query, max_results, max_tokens, domain, valence,
                          arousal, tag_filter) → str
========================================
"""

import asyncio

from ombrebrain.policy.surfacing import SurfacePolicyVM
from .. import _runtime as rt
from ombrebrain.policy.surfacing import superseded_by
from surface_pool import superseded_tag
from utils import t as _t
from ._verbatim import render_stored_bucket, stored_data_notice

_SURFACE_POLICY = SurfacePolicyVM.default()

_VECTOR_QUERY_TOPK = 50


def _semantic_disabled_note() -> str:
    # 工单 D-4 三期：不能写成模块级常量——那样 _t() 只在模块 import 时算一次，
    # 生产环境 OMBRE_LANG 在进程启动前就定了没问题，但测试里 monkeypatch 动态
    # 切换 env 时常量早就冻在旧值上了，见 utils.t() 的用法说明。
    return _t(
        "[检索降级：语义索引暂不可用，本次仅使用关键词/BM25。]",
        "[Search degraded: semantic index unavailable, using keyword/BM25 only this time.]",
    )


# 返修单一号改动六:病句清理——"未被截断或摘要"是双重否定式的费解表述，
# 且这条记忆本来就是整条省略(不是截断出一半)，照实说清楚；同时按 wake
# 段(_wake_render.py)已立的"显式留痕"规则补上省略条数，不再是模糊的
# "下一条"，全段自查后跟 feel.py/importance.py/surface.py 口径统一。
def _budget_notice(remaining: int) -> str:
    # remaining<=0：按 id 直取的那一条自己就放不下，不硬凑数字，给通用措辞。
    if remaining > 0:
        return _t(
            f"[token 预算不足：还有 {remaining} 条命中的记忆未返回"
            f"(整条省略，不是截断)，请提高 max_tokens 后重试。]",
            f"[Token budget too low: {remaining} more matched memories not returned "
            "(skipped whole, not truncated) — raise max_tokens and retry.]",
        )
    return _t(
        "[token 预算不足：部分内容未返回(整条省略，不是截断)，请提高 max_tokens 后重试。]",
        "[Token budget too low: some content not returned (skipped whole, not truncated) "
        "— raise max_tokens and retry.]",
    )


def _bucket_has_tags(meta: dict, tag_filter: list) -> bool:
    if not tag_filter:
        return True
    bucket_tags = set(meta.get("tags", []) or [])
    return all(t in bucket_tags for t in tag_filter)


def _can_surface_search(bucket: dict) -> bool:
    return _SURFACE_POLICY.evaluate_bucket(bucket, mode="search").allowed


def _self_tag(bucket: dict) -> str:
    """自己写的自我认知（I）搜得到，但要让人一眼看出它是哪一类。"""
    if bucket.get("metadata", {}).get("type") != "i":
        return ""
    return f" [{_t('自我认知', 'self-knowledge')}]"


def _resolved_tag(bucket: dict) -> str:
    """已结案的不自己浮上来，但搜得到；标一下，别当成还没了的事。"""
    if not bucket.get("metadata", {}).get("resolved"):
        return ""
    return f" [{_t('已结案', 'resolved')}]"


def _searchable(bucket: dict) -> bool:
    return _can_surface_search(bucket) and bucket["metadata"].get("type") not in (
        "feel", "plan", "letter", "archived"
    )


async def _newer_first(matches: list, limit: int, fits) -> list:
    """被取代的不许排在取代它的前面：新的在前，旧的紧跟，都算在 limit 里。

    连着取代的（A→B→C）找最新的那条。取代者找不到、搜不出来，或不合这次的
    domain/tags（fits），旧的就留在原位，靠抬头说明。
    """
    found = {b["id"]: b for b in matches}
    groups: dict[str, list] = {}  # 领头的 id → [(离最新的有几步, 名次, 桶)]
    for place, bucket in enumerate(matches[:limit]):
        chain, seen = [bucket], {bucket["id"]}
        while target := superseded_by(chain[-1]["metadata"]):
            if target in seen:  # 互相取代，分不出新旧
                chain = [bucket]
                break
            seen.add(target)
            newer = found.get(target) or await rt.bucket_mgr.get(target)
            if not newer:
                break
            chain.append(newer)
        last = next(
            (n for n in range(len(chain) - 1, 0, -1)
             if chain[n]["id"] in found or (_searchable(chain[n]) and fits(chain[n]))), 0,
        )
        group = groups.setdefault(chain[last]["id"], [(0, -1, chain[last])])
        if last:
            group.append((last, place, bucket))
    return [b for g in groups.values() for _, _, b in sorted(g, key=lambda x: x[:2])][:limit]


async def _record_semantic_recall_streaks(bucket_ids: list, mark: int | None = None) -> None:
    """v3 Commit B：后台记负反馈 streak，逐条失败不影响其他/不影响响应。"""
    for bucket_id in bucket_ids:
        try:
            await rt.bucket_mgr.record_semantic_recall_without_use(bucket_id, mark)
        except Exception as e:
            rt.logger.warning(f"负反馈 streak 记录失败(不影响浮现) bucket={bucket_id}: {e}")


async def _semantic_scores(query: str, top_k: int) -> tuple[dict[str, float], str]:
    """Run the vector query once and return scores plus an optional notice."""
    engine = rt.embedding_engine
    if not engine or not getattr(engine, "enabled", False):
        rt.logger.warning("breath semantic search unavailable; using keyword/BM25 only")
        return {}, _semantic_disabled_note()

    try:
        strict_search = getattr(engine, "search_similar_strict", None)
        if callable(strict_search):
            pairs = await strict_search(query, top_k=top_k)
        else:
            pairs = await engine.search_similar(query, top_k=top_k)
        return {bucket_id: float(score) for bucket_id, score in pairs}, ""
    except Exception as exc:
        rt.logger.warning(
            f"breath semantic search failed; using keyword/BM25 only: "
            f"{type(exc).__name__}: {exc}"
        )
        return {}, _semantic_disabled_note()


async def surface_search(
    query: str,
    max_results: int,
    max_tokens: int,
    domain: str,
    valence: float,
    arousal: float,
    tag_filter: list,
) -> str:
    domain_filter = [d.strip() for d in domain.split(",") if d.strip()] or None
    q_valence = valence if 0 <= valence <= 1 else None
    q_arousal = arousal if 0 <= arousal <= 1 else None

    # A full bucket id is an address, not a semantic query.  Resolve it before
    # embedding/BM25 work so callers can reliably read the on-disk source text
    # immediately before trace(content=...) without an LLM or derived index in
    # the path.  Archived/deleted and dedicated bucket types keep the same
    # visibility boundary as ordinary search.
    exact_id = query.strip()
    try:
        exact_bucket = await rt.bucket_mgr.get(exact_id)
    except Exception as exc:
        rt.logger.warning(
            f"breath exact bucket lookup failed; continuing with search: "
            f"{type(exc).__name__}: {exc}"
        )
        exact_bucket = None
    if exact_bucket:
        meta = exact_bucket.get("metadata", {}) or {}
        is_archived = meta.get("type") == "archived" or bool(meta.get("deleted_at"))
        if (
            not is_archived
            and meta.get("type") not in ("feel", "plan", "letter")
            and _can_surface_search(exact_bucket)
            and _bucket_has_tags(meta, tag_filter)
        ):
            rendered, entry_tokens = render_stored_bucket(
                exact_bucket,
                f"[exact_bucket_id:true] [bucket_id:{exact_bucket['id']}]{_self_tag(exact_bucket)}{_resolved_tag(exact_bucket)}{superseded_tag(exact_bucket)}",
            )
            if entry_tokens > max_tokens:
                return _budget_notice(0)
            asyncio.create_task(
                rt.bucket_mgr.touch_many([exact_bucket["id"]], ripple=False)
            )
            if rt.fire_webhook:
                await rt.fire_webhook(
                    "breath",
                    {"mode": "exact_id", "matches": 1, "chars": len(rendered)},
                )
            return stored_data_notice() + "\n\n" + rendered

    vector_scores, semantic_notice = await _semantic_scores(
        query, top_k=max(max_results, _VECTOR_QUERY_TOPK)
    )

    try:
        matches = await rt.bucket_mgr.search(
            query,
            limit=max(max_results, 20),
            domain_filter=domain_filter,
            query_valence=q_valence,
            query_arousal=q_arousal,
            vector_scores=vector_scores,
            explicit=True,
        )
    except Exception as e:
        rt.logger.error(f"Search failed / 检索失败: {e}")
        return _t("检索过程出错，请稍后重试。", "Search failed — please try again shortly.")

    matches = [b for b in matches if _searchable(b) and _bucket_has_tags(b["metadata"], tag_filter)]
    # 显式检索只按对不对题排，允许跨档；重要度只在同分时定先后（在 search() 里）。
    # 预算不够从最后一条往前省，第一名任何时候都在。
    wanted = {d.lower() for d in domain_filter or []}

    def fits(bucket: dict) -> bool:
        domains = {str(d).lower() for d in bucket["metadata"].get("domain") or []}
        return _bucket_has_tags(bucket["metadata"], tag_filter) and (not wanted or bool(domains & wanted))

    matches = await _newer_first(matches, max_results, fits)

    results = []
    token_used = 0
    budget_blocked = False
    budget_blocked_count = 0
    touched_ids: list = []   # 性能 P2：浮现后统一在后台 touch，不在响应路径逐条 await
    semantic_recall_ids: list = []  # v3 Commit B：纯语义命中(vector_match)才计负反馈 streak，靠保底进来的不计
    for i, bucket in enumerate(matches):
        meta = bucket["metadata"]
        bucket_id = bucket["id"]
        is_core = meta.get("pinned") or meta.get("protected") or meta.get("type") == "permanent"
        if is_core:
            header = f"📌 [{_t('核心准则', 'core principle')}] [bucket_id:{bucket_id}]"
        elif bucket.get("vector_match"):
            header = f"[{_t('语义关联', 'semantic match')}] [bucket_id:{bucket_id}]"
        else:
            header = f"[bucket_id:{bucket_id}]"
        header += _self_tag(bucket) + _resolved_tag(bucket)
        rendered, entry_tokens = render_stored_bucket(bucket, header + superseded_tag(bucket))
        if i and token_used + entry_tokens > max_tokens:
            budget_blocked = True
            budget_blocked_count = len(matches) - i
            break
        results.append(rendered)
        token_used += entry_tokens
        touched_ids.append(bucket_id)
        if bucket.get("vector_match") and not bucket.get("lifted_in"):
            semantic_recall_ids.append(bucket_id)

    # 性能 P2：把 touch 移出响应路径 —— 浮现完的桶在后台一次性更新激活，
    # ripple=False 跳过读全库的时间涟漪。响应不再等这些写盘/涟漪。
    if touched_ids:
        asyncio.create_task(rt.bucket_mgr.touch_many(touched_ids, ripple=False))
    # v3 Commit B：负反馈只计 semantic 召回(vector_match)，random/rotation/
    # 关键词命中不算——这里只对纯语义命中的子集记 streak，不影响上面的
    # touch_many（那个是"最近活跃"时间戳，跟负反馈计数是两件事）。只加计数，
    # 不改排序/不影响 breath_search 本身的可达性。
    if semantic_recall_ids:
        asyncio.create_task(_record_semantic_recall_streaks(semantic_recall_ids, rt.bucket_mgr.recall_mark()))

    if not results:
        if budget_blocked:
            notice = _budget_notice(budget_blocked_count)
            return f"{semantic_notice}\n{notice}" if semantic_notice else notice
        if rt.fire_webhook:
            await rt.fire_webhook("breath", {"mode": "empty", "matches": 0})
        empty_text = _t(
            f"没有匹配到「{query}」相关的记忆。\n"
            "可以换个关键词试试，或用 breath() 看看现在浮上来的；feel 用 breath_advanced(domain=\"feel\")，信件用 letter_read。",
            f"No memories matched \"{query}\".\n"
            "Try a different keyword, or use breath() to see what is surfacing now; "
            "feel uses breath_advanced(domain=\"feel\"), letters use letter_read.",
        )
        return f"{semantic_notice}\n{empty_text}" if semantic_notice else empty_text

    final_text = "\n---\n".join(results)
    notices = [stored_data_notice()]
    if semantic_notice:
        notices.append(semantic_notice)
    if budget_blocked:
        notices.append(_budget_notice(budget_blocked_count))
    final_text = "\n".join(notices + [final_text])
    if rt.fire_webhook:
        await rt.fire_webhook("breath", {"mode": "ok", "matches": len(matches), "chars": len(final_text)})
    return final_text
