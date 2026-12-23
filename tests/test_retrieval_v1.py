"""衰减修订 v1 段 3：检索不看搜到过几次、上次什么时候搜到；变老不影响搜不搜得到；迟到的旧召回盖不掉清零。"""
import asyncio
import math
from datetime import datetime, timedelta

import frontmatter
import pytest

from decay_engine import DecayEngine
from tests.conftest import came_every_day


def _write(bucket_mgr, bucket_id, **fields):
    path = bucket_mgr._find_bucket_file(bucket_id)
    post = frontmatter.load(path)
    post.metadata.update(fields)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(frontmatter.dumps(post))


def _ago(days):
    return (datetime.now() - timedelta(days=days)).isoformat(timespec="seconds")


async def _three(bucket_mgr):
    return [
        await bucket_mgr.create(content=text, name=text[:6], importance=imp, domain=["测试"])
        for text, imp in (("海边散步聊到搬家的事", 7), ("搬家清单和纸箱", 6), ("海边那家咖啡店", 4))
    ]


async def _ranked(bucket_mgr, query="海边搬家", **kwargs):
    return [(b["id"], b["score"]) for b in await bucket_mgr.search(query, limit=50, **kwargs)]


@pytest.mark.asyncio
async def test_searching_and_touching_never_changes_the_ranking(bucket_mgr):
    bucket_mgr.pass_score = 0
    came_every_day(bucket_mgr)
    ids = await _three(bucket_mgr)
    before = await _ranked(bucket_mgr)
    assert len(before) == 3
    for _ in range(12):
        await bucket_mgr.touch(ids[2])
    assert (await bucket_mgr.get(ids[2]))["metadata"]["activation_count"] >= 12
    assert await _ranked(bucket_mgr) == before


@pytest.mark.asyncio
async def test_last_active_and_activation_count_are_ignored(bucket_mgr):
    came_every_day(bucket_mgr)
    meta = {"created": _ago(40)}
    base = bucket_mgr._calc_time_score(meta)
    assert bucket_mgr._calc_time_score({**meta, "last_active": _ago(0), "activation_count": 99}) == base
    assert base == pytest.approx(math.exp(-0.02 * 40))


@pytest.mark.asyncio
async def test_time_counts_from_the_nearer_of_birth_and_last_strong_signal(bucket_mgr):
    came_every_day(bucket_mgr)
    assert bucket_mgr._calc_time_score(
        {"created": _ago(40), "last_meaningful_at": _ago(5)}
    ) == pytest.approx(math.exp(-0.02 * 5))


def test_days_she_did_not_come_do_not_count(bucket_mgr):
    # 日子表是空的：再老的记忆也没变老。
    assert bucket_mgr._calc_time_score({"created": _ago(400)}) == 1.0


def test_unreadable_dates_get_the_default_age(bucket_mgr):
    came_every_day(bucket_mgr)
    assert bucket_mgr._calc_time_score({}) == pytest.approx(math.exp(-0.02 * 30))
    assert bucket_mgr._calc_time_score({"created": "不是日期"}) == pytest.approx(math.exp(-0.02 * 30))


@pytest.mark.asyncio
async def test_growing_old_reorders_but_never_drops_a_hit(bucket_mgr):
    """G 硬项：只改年龄、没用上的次数、露面记录，搜到的集合不变。"""
    bucket_mgr.external_change_poll_seconds = 0  # 直接改文件后马上看得到
    ids = await _three(bucket_mgr)
    all_scores = dict(await _ranked(bucket_mgr))
    hits = set(all_scores)
    # 把线卡在最低那条自己的过线分上，差一点就会掉出去。
    lo, hi = 0.0, 100.0
    for _ in range(40):
        mid = (lo + hi) / 2
        bucket_mgr.pass_score = mid
        lo, hi = (mid, hi) if len(await _ranked(bucket_mgr)) >= 2 else (lo, mid)
    bucket_mgr.pass_score = lo
    tight = {i for i, _ in await _ranked(bucket_mgr)}
    assert 2 <= len(tight) <= 3 and tight <= set(ids) | hits

    came_every_day(bucket_mgr)
    for i in ids:
        _write(bucket_mgr, i, created=_ago(900), semantic_unused_streak=10)
    bucket_mgr.surface_state.record_shown(ids)
    after = await _ranked(bucket_mgr)
    metas = {b["id"]: b["metadata"] for b in await bucket_mgr.list_all()}
    assert all(bucket_mgr._calc_time_score(metas[i]) < 0.001 for i in ids)  # 真的变老了
    assert {i for i, _ in after} == tight


@pytest.mark.asyncio
async def test_broken_visit_days_do_not_break_search(bucket_mgr):
    bucket_mgr.pass_score = 0
    await _three(bucket_mgr)
    with open(bucket_mgr.visit_clock.path, "w", encoding="utf-8") as handle:
        handle.write("{坏的")
    assert len(await _ranked(bucket_mgr)) == 3


def test_old_threshold_in_the_live_config_is_not_read(test_config):
    from bucket_manager import BucketManager

    test_config["matching"] = {"fuzzy_threshold": 50}
    assert BucketManager(test_config).pass_score == 44


# ---------- 没用上的次数：先后不乱 ----------
async def _streak(bucket_mgr, bucket_id):
    return (await bucket_mgr.get(bucket_id))["metadata"].get("semantic_unused_streak") or 0


@pytest.mark.asyncio
@pytest.mark.parametrize("clear", ["strong", "inferred"])
async def test_late_recall_does_not_undo_a_reset(bucket_mgr, clear):
    bid = await bucket_mgr.create(content="低档的一条", importance=3, domain=["测试"])
    for _ in range(4):
        await bucket_mgr.record_semantic_recall_without_use(bid)
    late = bucket_mgr.recall_mark()  # 先被搜到，记账的后台任务还没跑
    if clear == "strong":
        await bucket_mgr.record_strong_signal(bid, kind="citation_credit")
    else:
        await bucket_mgr.mark_used_inferred(bid)
    await bucket_mgr.record_semantic_recall_without_use(bid, late)
    assert await _streak(bucket_mgr, bid) == 0
    # 清零之后真的又被搜到一次，照常记。
    await bucket_mgr.record_semantic_recall_without_use(bid)
    assert await _streak(bucket_mgr, bid) == 1


@pytest.mark.asyncio
async def test_concurrent_recalls_all_count_and_a_reset_among_them_holds(bucket_mgr):
    bid = await bucket_mgr.create(content="低档的一条", importance=3, domain=["测试"])
    await asyncio.gather(*(bucket_mgr.record_semantic_recall_without_use(bid) for _ in range(10)))
    assert await _streak(bucket_mgr, bid) == 10

    marks = [bucket_mgr.recall_mark() for _ in range(6)]
    jobs = [bucket_mgr.record_semantic_recall_without_use(bid, m) for m in marks]
    jobs.insert(3, bucket_mgr.record_strong_signal(bid, kind="citation_credit"))
    await asyncio.gather(*jobs)
    assert await _streak(bucket_mgr, bid) == 0


@pytest.mark.asyncio
async def test_streak_steps_4_5_9_10(bucket_mgr, test_config):
    """G 硬项：低档四个台阶。宽限到第 5 次结束，第 10 次再打 7/8；中间不变。"""
    came_every_day(bucket_mgr)
    engine = DecayEngine(test_config, bucket_mgr)
    value = {
        n: engine.retention({"importance": 4, "created": _ago(20), "semantic_unused_streak": n})
        for n in (4, 5, 9, 10)
    }
    assert value[4] == pytest.approx(4 * math.exp(-0.025 * 20))
    assert value[5] == value[9] == pytest.approx(4 * math.exp(-0.05 * 20))
    assert value[10] == pytest.approx(value[9] * 7 / 8)
