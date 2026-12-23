"""衰减修订 v1 段 3：检索不看搜到过几次、上次什么时候搜到；变老不影响搜不搜得到；迟到的旧召回盖不掉清零。"""
import itertools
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
    assert BucketManager(test_config).pass_score == 38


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


# ---------- 长期不变量：时间不参与准入；完整 id 和字面命中不受过线分影响 ----------
@pytest.mark.asyncio
async def test_exact_id_and_literal_hits_ignore_the_pass_score(bucket_mgr):
    ids = await _three(bucket_mgr)
    bucket_mgr.pass_score = 100
    assert [b["id"] for b in await bucket_mgr.search(ids[1])] == [ids[1]]
    assert [b["id"] for b in await bucket_mgr.search("纸箱")] == [ids[1]]
    assert await bucket_mgr.search("海边搬家") == []  # 不是原字，就真的被线挡住


@pytest.mark.asyncio
@pytest.mark.parametrize("score", [0, 42, 80, 100])
async def test_time_never_decides_who_gets_in_at_any_pass_score(bucket_mgr, score):
    bucket_mgr.external_change_poll_seconds = 0
    bucket_mgr.pass_score = score
    ids = await _three(bucket_mgr)
    fresh = {i for i, _ in await _ranked(bucket_mgr)}
    came_every_day(bucket_mgr)
    for i in ids:
        _write(bucket_mgr, i, created=_ago(900))
    assert {i for i, _ in await _ranked(bucket_mgr)} == fresh


@pytest.mark.asyncio
async def test_least_important_memory_is_found_by_its_own_words(bucket_mgr):
    bucket_mgr.external_change_poll_seconds = 0
    came_every_day(bucket_mgr)
    bid = await bucket_mgr.create(
        content="那天在旧书店门口等雨停，借了一把蓝格子伞", name="小事", importance=1, domain=["测试"]
    )
    _write(bucket_mgr, bid, created=_ago(900), semantic_unused_streak=10, resolved=True)
    bucket_mgr.pass_score = 100
    assert bid in {b["id"] for b in await bucket_mgr.search("蓝格子伞")}


# ---------- 设置页「过线分」 ----------
@pytest.mark.asyncio
async def test_pass_score_setting_takes_effect_at_once_and_zero_stays_zero(bucket_mgr, monkeypatch, tmp_path):
    import json

    import yaml

    import utils
    from web import config_api

    path = tmp_path / "config.yaml"
    path.write_text("matching:\n  fuzzy_threshold: 50\n", encoding="utf-8")
    monkeypatch.setattr(config_api.sh, "_require_auth", lambda _request: None)
    monkeypatch.setattr(config_api.sh, "config", {"matching": {"fuzzy_threshold": 50}})
    monkeypatch.setattr(config_api.sh, "bucket_mgr", bucket_mgr, raising=False)
    monkeypatch.setattr(utils, "config_file_path", lambda: str(path))
    routes = {}

    class Mcp:
        def custom_route(self, route, methods):
            return lambda fn: routes.update({(m, route): fn for m in methods}) or fn

    config_api.register(Mcp())

    class Req:
        headers: dict = {}
        query_params: dict = {}

        def __init__(self, body=None):
            self._body = body

        async def json(self):
            return self._body

    async def save(value):
        res = await routes[("POST", "/api/config")](Req({"matching": {"pass_score": value}, "persist": True}))
        assert res.status_code == 200
        shown = json.loads((await routes[("GET", "/api/config")](Req())).body)["matching"]["pass_score"]
        return shown, bucket_mgr.pass_score, yaml.safe_load(path.read_text(encoding="utf-8"))["matching"]

    await _three(bucket_mgr)
    assert await save(100) == (100, 100, {"fuzzy_threshold": 50, "pass_score": 100})
    assert await _ranked(bucket_mgr) == []
    assert await save(0) == (0, 0, {"fuzzy_threshold": 50, "pass_score": 0})
    assert len(await _ranked(bucket_mgr)) == 3
    for bad in (None, "", "abc", "nan"):
        assert (await save(bad))[1] == 0
    assert (await save(140))[1] == 100


# ---------- 重要度只管先后 ----------
@pytest.mark.asyncio
@pytest.mark.parametrize("score", [0, 30, 42, 60, 100])
async def test_importance_never_decides_who_gets_in(bucket_mgr, score):
    bucket_mgr.external_change_poll_seconds = 0
    bucket_mgr.pass_score = score
    ids = await _three(bucket_mgr)
    seen = []
    for importance in (1, 10):
        for i in ids:
            _write(bucket_mgr, i, importance=importance)
        seen.append(dict(await _ranked(bucket_mgr)))
    assert set(seen[0]) == set(seen[1])
    assert seen[0] == seen[1]  # 分数里也没有它，只在同分时定先后


@pytest.mark.asyncio
async def test_most_relevant_comes_first_across_bands_and_survives_any_budget(bucket_mgr, monkeypatch):
    """最相关的排第一，不管什么档；预算再紧也从后往前省，第一名不丢。"""
    import re

    from tools.breath import search as breath_search
    from tests.test_v3_signal_commit_b import install_runtime

    install_runtime(bucket_mgr)
    found = [
        {"id": f"b{n:02d}", "score": 90 - n, "content": f"正文{n}",
         "metadata": {"id": f"b{n:02d}", "name": f"n{n}", "type": "dynamic", "importance": 3 if n == 0 else 9}}
        for n in range(15)
    ]

    async def fake_search(*_args, **_kwargs):
        return [dict(b) for b in found]

    async def no_vectors(*_args, **_kwargs):
        return {}, ""

    async def no_touch(*_args, **_kwargs):
        return None

    monkeypatch.setattr(bucket_mgr, "search", fake_search)
    monkeypatch.setattr(bucket_mgr, "touch_many", no_touch)
    monkeypatch.setattr(breath_search, "_semantic_scores", no_vectors)
    for budget, count in ((20000, 10), (60, None), (1, 1)):
        out = await breath_search.surface_search("常见词", 10, budget, "", -1, -1, [])
        order = re.findall(r"\[bucket_id:(b\d\d)\]", out)
        assert order == [f"b{n:02d}" for n in range(len(order))] and order
        assert count is None or len(order) == count
        assert ("预算不足" in out) == (len(order) < 10)


def test_ties_go_to_importance_then_newer_then_id(bucket_mgr):
    rows = [("a", 60.0, 3, 0.9), ("b", 59.5, 9, 0.1), ("c", 59.2, 9, 0.8), ("e", 58.9, 10, 1.0), ("d", 58.9, 10, 1.0)]
    order = bucket_mgr._order_by_relevance(
        [{"id": i, "score": s} for i, s, _, _ in rows], {i: (-m, -t, i) for i, _, m, t in rows})
    # e、d 离第一名 1.1 分，不算同分：再重要也不越过去
    assert [b["id"] for b in order] == ["c", "b", "a", "d", "e"]


def test_tie_groups_do_not_depend_on_input_order(bucket_mgr):
    # 91.6、90.8、90 相邻都不到 1 分，首尾却不是同分：以组内最高分为准，90 另起一组
    rows = [("x", 90.0, 10), ("y", 90.8, 9), ("z", 91.6, 1), ("w", 90.0, 10), ("v", 89.5, 10)]
    ties = {i: (-m, 0.0, i) for i, _, m in rows}
    seen = {
        tuple(b["id"] for b in bucket_mgr._order_by_relevance([{"id": i, "score": s} for i, s, _ in p], ties))
        for p in itertools.permutations(rows)
    }
    assert seen == {("y", "z", "v", "w", "x")}


# ---------- 多个词：看稀有度，允许空手 ----------
async def _library(bucket_mgr):
    bucket_mgr.external_change_poll_seconds = 0
    ids = [await bucket_mgr.create(content=f"她今天回来以后说了第{n}件小事", importance=5, domain=["日常"]) for n in range(8)]
    ids.append(await bucket_mgr.create(content="她把钥匙藏在蓝色陶罐后面", importance=1, domain=["日常"]))
    bucket_mgr._bm25 = bucket_mgr._build_bm25_index(await bucket_mgr.list_all())
    bucket_mgr._bm25_dirty = False
    return ids


@pytest.mark.asyncio
async def test_rare_word_gets_in_common_word_does_not(bucket_mgr):
    ids = await _library(bucket_mgr)
    assert [i for i, _ in await _ranked(bucket_mgr, "蓝色陶罐 今天")] == [ids[-1]]


async def _filled(bucket_mgr, texts, total=60):
    """texts 之外用不相干的话补到 total 条，让词的稀有度像真库。"""
    bucket_mgr.external_change_poll_seconds = 0
    ids = [await bucket_mgr.create(content=t, importance=5, domain=["日常"]) for t in texts]
    for n in range(total - len(texts)):
        await bucket_mgr.create(content=f"窗外下雨，煮了第{n}壶茶", importance=5, domain=["日常"])
    bucket_mgr._bm25 = bucket_mgr._build_bm25_index(await bucket_mgr.list_all())
    bucket_mgr._bm25_dirty = False
    return ids


@pytest.mark.asyncio
async def test_a_word_going_from_three_buckets_to_four_keeps_what_was_found(bucket_mgr):
    query = "珊瑚胸针 下雨"
    ids = await _filled(bucket_mgr, [f"她把珊瑚胸针别在第{n}件外套上" for n in range(3)])
    before = dict(await _ranked(bucket_mgr, query))
    assert set(before) == set(ids)
    ids += await _filled(bucket_mgr, ["又提到一次珊瑚胸针"], total=1)
    after = dict(await _ranked(bucket_mgr, query))
    assert set(after) >= set(before)
    assert all(0 <= before[i] - after[i] < 6 for i in before)  # 只少一点，不是一下没了


@pytest.mark.asyncio
async def test_common_words_that_together_point_to_one_bucket_find_it(bucket_mgr):
    ids = await _filled(
        bucket_mgr,
        [f"火车开过第{n}座桥" for n in range(14)] + [f"第{n}顿吃的是面条" for n in range(14)] + ["在火车上泡了一碗面条"],
    )
    found = [i for i, _ in await _ranked(bucket_mgr, "火车 面条")]
    assert found[0] == ids[-1]


@pytest.mark.asyncio
async def test_two_common_words_do_not_let_half_the_library_in(bucket_mgr):
    await _filled(bucket_mgr, [f"第{n}次坐火车，路上吃面条，后来聊了很久别的事情，天黑才到家" for n in range(30)])
    bucket_mgr.pass_score = 60
    plain = await _ranked(bucket_mgr, "火车 量子力学")
    assert plain == []
    bonus = {i: s for i, s in await _ranked(bucket_mgr, "火车 面条")}
    bucket_mgr.pass_score = 0
    # 两个词都对上也几乎不加分：一半的库都这样，说明不了指的是哪条
    top = max(s for _, s in await _ranked(bucket_mgr, "火车 面条"))
    no_bonus = max(s for _, s in await _ranked(bucket_mgr, "火车面条"))
    assert len(bonus) < 30 and top < no_bonus + 5


@pytest.mark.asyncio
async def test_word_bonus_numbers_come_from_config(test_config, bucket_mgr):
    from bucket_manager import BucketManager

    query = "珊瑚胸针 下雨 量子力学"
    ids = await _filled(bucket_mgr, ["她把珊瑚胸针别在外套上"])

    async def score(**matching):
        mgr = BucketManager({**test_config, "matching": {"pass_score": 0, **matching}})
        mgr._bm25, mgr._bm25_dirty = bucket_mgr._bm25, False
        return dict(await _ranked(mgr, query))[ids[0]]

    none, first, root = await score(words_bonus=0), await score(), await score(words_bonus=20, words_share_power=0.5)
    share = (first - none) / 25
    assert 0 < share < 1 and root - none == pytest.approx(20 * share ** 0.5, abs=0.1)
    assert await score(words_bonus="乱写", words_share_power=None, words_pointing_power=-1) == first


@pytest.mark.asyncio
async def test_nothing_in_the_library_returns_nothing(bucket_mgr):
    await _library(bucket_mgr)
    assert await _ranked(bucket_mgr, "量子力学 潜水艇") == []


@pytest.mark.asyncio
async def test_touching_one_common_word_is_not_a_full_keyword_score(bucket_mgr):
    ids = await _library(bucket_mgr)
    scores = bucket_mgr._bm25.score("今天 量子力学 潜水艇")
    assert max(scores.values(), default=0) < 0.3
    assert bucket_mgr._bm25.score("蓝色陶罐")[ids[-1]] == pytest.approx(1.0)


@pytest.mark.asyncio
async def test_whole_phrase_beats_scattered_words(bucket_mgr):
    whole, apart = await _filled(
        bucket_mgr, ["那天门口写着 蓝色陶罐 旧钥匙 五个字", "旧钥匙放在桌上，旁边是蓝色陶罐"])
    await bucket_mgr.update(whole, importance=1)
    await bucket_mgr.update(apart, importance=10)
    assert [i for i, _ in await _ranked(bucket_mgr, "蓝色陶罐 旧钥匙")] == [whole, apart]


@pytest.mark.asyncio
async def test_debug_page_shows_the_same_order_as_the_real_search(bucket_mgr, monkeypatch):
    import json

    from web import search as web_search

    ids = await _library(bucket_mgr)
    _write(bucket_mgr, ids[0], resolved=True)
    monkeypatch.setattr(web_search.sh, "_require_auth", lambda _request: None)
    monkeypatch.setattr(web_search.sh, "bucket_mgr", bucket_mgr, raising=False)
    routes = {}

    class Mcp:
        def custom_route(self, route, methods):
            return lambda fn: routes.update({route: fn}) or fn

    web_search.register(Mcp())

    class Req:
        query_params = {"q": "今天 蓝色陶罐 小事"}

    data = json.loads((await routes["/api/breath-debug"](Req())).body)
    real = await _ranked(bucket_mgr, "今天 蓝色陶罐 小事")
    shown = [(r["id"], r["normalized"]) for r in data["results"] if r["passed_threshold"]]
    assert real and shown == real == [(r["id"], r["normalized"]) for r in data["results"]][:len(real)]
    assert data["passed_count"] == len(real)


# ---------- 已结案的：不自己浮上来，但搜得到 ----------
@pytest.mark.asyncio
async def test_resolved_is_found_by_relevance_and_only_yields_on_a_tie(bucket_mgr):
    near, far, twin = await _filled(
        bucket_mgr, ["蓝色陶罐 旧钥匙 门口", "旧钥匙放在桌上", "蓝色陶罐 旧钥匙 门口"])
    for bid in (near, twin, far):
        _write(bucket_mgr, bid, name="无题", importance=5, created=_ago(1))
    _write(bucket_mgr, near, resolved=True, importance=10)
    bucket_mgr.pass_score = 0
    assert [i for i, _ in await _ranked(bucket_mgr, "蓝色陶罐 旧钥匙", explicit=True)][:3] == [twin, near, far]


@pytest.mark.asyncio
async def test_merge_path_still_keeps_new_text_out_of_resolved_buckets(bucket_mgr):
    (bid,) = await _filled(bucket_mgr, ["蓝色陶罐和旧钥匙放在门口的鞋柜上"])
    text = "蓝色陶罐和旧钥匙放在门口的鞋柜上"
    before = (await bucket_mgr.search(text, limit=1))[0]["score"]
    _write(bucket_mgr, bid, resolved=True)
    after = await bucket_mgr.search(text, limit=1)
    assert before > 75 > after[0]["score"]
    assert (await bucket_mgr.search(text, limit=1, explicit=True))[0]["score"] == before


@pytest.mark.asyncio
async def test_resolved_is_labelled_in_search_results(bucket_mgr, monkeypatch):
    from tools import _runtime as rt
    from tools.breath import search as breath_search

    done, open_ = await _filled(bucket_mgr, ["蓝色陶罐已经送人了", "蓝色陶罐还在窗台"])
    _write(bucket_mgr, done, resolved=True)
    for name, value in (("bucket_mgr", bucket_mgr), ("embedding_engine", None), ("fire_webhook", None)):
        monkeypatch.setattr(rt, name, value, raising=False)

    async def heads(query):
        out = await breath_search.surface_search(
            query=query, max_results=10, max_tokens=9000, domain="", valence=-1, arousal=-1, tag_filter=[])
        return {b: next(line for line in out.splitlines() if b in line) for b in (done, open_) if b in out}

    found = await heads("蓝色陶罐")
    assert "已结案" in found[done] and "已结案" not in found[open_]
    assert "已结案" in (await heads(done))[done]


# ---------- 重启后第一次搜：等索引建好，不拿半套分数答 ----------
@pytest.mark.asyncio
async def test_first_search_waits_for_the_keyword_index(bucket_mgr, monkeypatch):
    import time

    await _filled(bucket_mgr, ["外婆的旧收音机", "阳台上的薄荷", "修好的自行车"])
    build = bucket_mgr._build_bm25_index
    built = []

    def slow(buckets):
        time.sleep(0.2)
        built.append(1)
        return build(buckets)

    monkeypatch.setattr(bucket_mgr, "_build_bm25_index", slow)
    bucket_mgr._bm25 = type(bucket_mgr._bm25)()
    bucket_mgr._bm25_dirty = True
    first, second = await asyncio.gather(_ranked(bucket_mgr, "旧收音机"), _ranked(bucket_mgr, "旧收音机"))
    assert bucket_mgr._bm25.ready and built == [1]  # 同时来两个，只建一次，都等
    assert first == second == await _ranked(bucket_mgr, "旧收音机")
    # 有上一版可用时不等：写完东西马上搜不该变慢
    bucket_mgr._bm25_dirty = True
    await _ranked(bucket_mgr, "旧收音机")
    assert built == [1]
    await bucket_mgr._bm25_task


# ---------- 语义保底：够高的一定搜得到，库里没有照样空手 ----------
async def _lift(bucket_mgr, query, scores, **kwargs):
    kwargs.setdefault("explicit", True)
    return await bucket_mgr.search(query, limit=50, vector_scores=scores, **kwargs)


@pytest.mark.asyncio
async def test_a_high_enough_top_semantic_hit_always_gets_in(bucket_mgr):
    ids = await _filled(bucket_mgr, ["外婆的旧收音机", "阳台上的薄荷", "修好的自行车", "晒干的橘子皮"])
    scores = {ids[0]: 0.60, ids[1]: 0.59, ids[2]: 0.569, ids[3]: 0.55}
    found = await _lift(bucket_mgr, "量子力学 潜水艇", scores)
    assert [b["id"] for b in found] == ids[:2]
    assert all(b["vector_match"] for b in found)  # 只靠意思进来的，照旧标"语义关联"
    # 线以下的一个都不硬端
    assert await _lift(bucket_mgr, "量子力学 潜水艇", {i: 0.56 for i in ids}) == []


@pytest.mark.asyncio
async def test_only_hits_over_the_semantic_line_are_charged_for_not_being_used(bucket_mgr, monkeypatch):
    """靠保底才进来的（0.57~0.65）不记"没用上"；到 0.65 的照旧记。"""
    from tools import _runtime as rt
    from tools.breath import search as breath_search
    ids = await _filled(bucket_mgr, ["外婆的旧收音机", "阳台上的薄荷", "修好的自行车"])

    class Engine:
        enabled = True

        async def search_similar(self, _query, top_k=10):
            return [(ids[0], 0.65), (ids[1], 0.6499), (ids[2], 0.57)]
    monkeypatch.setattr(rt, "bucket_mgr", bucket_mgr, raising=False)
    monkeypatch.setattr(rt, "embedding_engine", Engine(), raising=False)
    monkeypatch.setattr(rt, "fire_webhook", None, raising=False)
    out = await breath_search.surface_search("量子力学 潜水艇", 10, 20000, "", -1, -1, [])
    for _ in range(20):
        await asyncio.sleep(0.01)
    assert all(i in out for i in ids)
    assert [await _streak(bucket_mgr, i) for i in ids] == [1, 0, 0]


@pytest.mark.asyncio
async def test_only_the_top_three_get_the_semantic_floor_and_plans_do_not_take_a_seat(bucket_mgr):
    ids = await _filled(bucket_mgr, ["外婆的旧收音机", "阳台上的薄荷", "修好的自行车", "晒干的橘子皮"])
    plan = await bucket_mgr.create(content="下周把书架装好", bucket_type="plan", domain=["日常"])
    scores = {plan: 0.64, **{i: 0.62 - n / 100 for n, i in enumerate(ids)}}
    assert [b["id"] for b in await _lift(bucket_mgr, "量子力学 潜水艇", scores)] == ids[:3]


@pytest.mark.asyncio
async def test_semantic_first_beats_common_words(bucket_mgr):
    ids = await _filled(bucket_mgr, ["她小时候没人管，后来一直往家里寄钱", "离开的时候记得联系我"])
    query, scores = "母亲 离开 联系", {ids[0]: 0.66, ids[1]: 0.50}
    bucket_mgr.words_bonus, bucket_mgr.pass_score = 5, 0
    assert [b["id"] for b in await _lift(bucket_mgr, query, scores, explicit=False)][:2] == ids[::-1]
    assert [b["id"] for b in await _lift(bucket_mgr, query, scores)][:2] == ids


@pytest.mark.asyncio
async def test_exact_words_in_the_library_switch_the_semantic_floor_off(bucket_mgr):
    ids = await _filled(bucket_mgr, ["她说先忍住", "外婆的旧收音机"])
    assert [b["id"] for b in await _lift(bucket_mgr, "忍住", {ids[1]: 0.62})] == [ids[0]]


@pytest.mark.asyncio
async def test_merge_scores_never_see_the_semantic_floor(bucket_mgr):
    """并桶拿 search() 的分和 75 比；默认不开保底，分数一点不变。"""
    ids = await _filled(bucket_mgr, ["海边散步聊到搬家的事"])
    scores = {ids[0]: 0.72}
    plain = (await bucket_mgr.search("海边聊搬家", limit=1, vector_scores=scores))[0]["score"]
    lifted = (await _lift(bucket_mgr, "海边聊搬家", scores))[0]["score"]
    assert lifted == pytest.approx(min(100, plain + 120 * 0.18), abs=0.02)


@pytest.mark.asyncio
async def test_self_knowledge_is_searchable_and_labelled_but_never_surfaces(bucket_mgr, monkeypatch):
    from ombrebrain.policy.surfacing import SurfacePolicyVM
    from tools import _runtime as rt
    from tools.breath.search import surface_search

    ids = await _filled(bucket_mgr, ["外婆的旧收音机"])
    mine = await bucket_mgr.create(content="我读同事的工作记录时会觉得那也是我", bucket_type="i", tags=["__i__"], domain=["self"])
    await bucket_mgr.update(mine, dont_surface=True)

    class Engine:
        enabled = True

        async def search_similar_strict(self, query, top_k=10):
            return [(mine, 0.61), (ids[0], 0.40)]

    async def no_touch(*_args, **_kwargs):
        return None

    monkeypatch.setattr(rt, "bucket_mgr", bucket_mgr)
    monkeypatch.setattr(rt, "embedding_engine", Engine())
    monkeypatch.setattr(rt, "fire_webhook", None)
    monkeypatch.setattr(bucket_mgr, "touch_many", no_touch)
    for query in ("交接 切换 感受", mine):
        text = await surface_search(query, 10, 20000, "", -1, -1, [])
        line = next(x for x in text.splitlines() if mine in x)
        assert "[自我认知]" in line and "[自我认知]" not in text.replace(line, "")
    bucket = await bucket_mgr.get(mine)
    for mode in ("spontaneous", "dream", "importance"):
        assert not SurfacePolicyVM.default().evaluate_bucket(bucket, mode=mode).allowed
