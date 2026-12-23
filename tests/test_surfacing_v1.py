"""衰减与浮现修订 v1 段 2：默认浮现的主段、翻页、禁入规则、给人看的抬头。

G 验收表里段 2 的"硬"项都在这里或 test_v3_* 里，哪一行对哪条见施工单末尾。
"""
import json
import math
import random
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import frontmatter as fm
import pytest

import tools._runtime as rt
from tests.conftest import came_every_day
from decay_engine import DecayEngine, forgetting_curve
from surface_state import FILE_NAME, SurfaceState
from tools.anchor.core import pulse
from tools.breath import surface as surface_mod
from tools.breath.search import surface_search
from tools.breath.surface import fit_main, surface_default
from visit_clock import CONFIRMED, visit_day
from web import _shared as sh
from web import hooks

MAIN, PAGES, CHANCE, CORE = "=== 浮现记忆 ===", "=== 翻到的旧页 ===", "=== 偶然想起 ===", "=== 核心准则 ==="


@pytest.fixture
def house(bucket_mgr, monkeypatch):
    came_every_day(bucket_mgr)
    engine = DecayEngine({}, bucket_mgr)
    for key, value in {
        "config": {"surfacing": {}}, "bucket_mgr": bucket_mgr, "decay_engine": engine, "embedding_engine": None,
        "logger": MagicMock(), "fire_webhook": None, "mark_op": None,
    }.items():
        monkeypatch.setattr(rt, key, value)
    monkeypatch.setattr(surface_mod.random, "random", lambda: 1.0)  # 默认不触发偶遇
    return bucket_mgr


def patch(bm, bucket_id, **fields):
    path = Path(bm._find_bucket_file(bucket_id))
    post = fm.load(path)
    for key, value in fields.items():
        post[key] = value
    path.write_text(fm.dumps(post), encoding="utf-8")
    bm._active_cache = None


async def make(bm, importance, days=0, content=None, **meta):
    bid = await bm.create(content=content or f"重要度{importance}老{days}天", importance=importance, domain=["测试"])
    patch(bm, bid, created=(datetime.now() - timedelta(days=days)).isoformat(), **meta)
    return bid


async def wake(max_tokens=100000, **kw):
    """睁眼一次，按段拆成 {段名: [bucket_id...]}。"""
    out = await surface_default(max_results=kw.pop("max_results", 10), max_tokens=max_tokens,
                                tag_filter=kw.pop("tag_filter", []))
    parts = {}
    for name in (CORE, MAIN, PAGES, CHANCE):
        body = out.split(name)[1].split("\n=== ")[0] if name in out else ""
        parts[name] = re.findall(r"\[bucket_id:(\w+)\]", body)
    parts["raw"] = out
    return parts


# ================================================================ 主段

@pytest.mark.asyncio
async def test_main_section_is_exactly_4_4_2(house):
    band = {}
    for importance in (9, 7, 3):
        for i in range(8):
            band[await make(house, importance, days=i)] = importance
    got = [band[i] for i in (await wake())[MAIN]]
    assert got == [9] * 4 + [7] * 4 + [3] * 2


@pytest.mark.parametrize("budget,want", [
    (1000, [0, 1, 2, 3, 4, 5]),
    (330, [0, 2, 4]),        # 每档刚好一条
    (430, [0, 1, 2, 4]),     # 有余再按次序补
    (200, [1, 2]),           # 三档要不全：保高、中
    (90, [4]),               # 只有低档放得下
    (10, []),
])
def test_tight_budget_never_drops_a_band_it_could_keep(budget, want):
    costs = [("high", 110), ("high", 100), ("mid", 100), ("mid", 300), ("low", 80), ("low", 200)]
    got = fit_main(costs, budget)
    assert sum(costs[i][1] for i in got) <= budget
    if budget == 330:
        assert {costs[i][0] for i in got} == {"high", "mid", "low"}
    else:
        assert got == want


def test_tight_budget_brute_force():
    """随便给一组价钱和预算：只要三档各拿一条放得下，结果就三档都在。"""
    rnd = random.Random(7)
    for _ in range(2000):
        costs = [(b, rnd.randint(1, 60)) for b, n in (("high", 4), ("mid", 4), ("low", 2)) for _ in range(rnd.randint(0, n))]
        budget = rnd.randint(1, 260)
        got = fit_main(costs, budget)
        assert sum(costs[i][1] for i in got) <= budget
        bands = {b for b, _ in costs}
        if sum(min(c for b, c in costs if b == band) for band in bands) <= budget:
            assert {costs[i][0] for i in got} == bands


@pytest.mark.asyncio
async def test_never_used_important_bucket_does_not_jump_the_queue(house):
    """冷启动插队没了：importance 10、从没用过的老桶照样按分排。"""
    fresh = [await make(house, 9, days=i) for i in range(4)]
    old = await make(house, 10, days=300)
    got = await wake()
    assert got[MAIN] == fresh and old not in got[MAIN]


# ================================================================ 曲线

def test_curve_is_positive_monotonic_and_smooth_at_the_knee():
    for lam in (0.05, 0.025):
        values = [forgetting_curve(d, lam) for d in range(5000)]
        assert values[0] == 1.0 and all(a > b > 0 for a, b in zip(values, values[1:]))
        e = 1e-6
        left = (forgetting_curve(30, lam) - forgetting_curve(30 - e, lam)) / e
        right = (forgetting_curve(30 + e, lam) - forgetting_curve(30, lam)) / e
        assert left == pytest.approx(right, rel=1e-3)
    assert [round(forgetting_curve(d, 0.05), 3) for d in (60, 120, 240)] == [0.079, 0.028, 0.010]


def test_empty_days_change_no_score_and_ninety_messages_move_one_day(bucket_mgr):
    engine = DecayEngine({}, bucket_mgr)
    clock = bucket_mgr.visit_clock
    clock.record_days(["2026-07-01", "2026-07-02"], CONFIRMED, "t")
    metas = [
        {"type": "dynamic", "importance": i, "created": "2026-07-01T12:00:00", "semantic_unused_streak": s,
         "last_meaningful_at": "2026-07-02T12:00:00"}
        for i in (2, 5, 6, 9) for s in (0, 5, 10)
    ]
    before = [engine.rank_value(m) for m in metas]
    # 14 个自然日没来：日子表一行没多，分数一个都不动（不看现在几点）
    assert [engine.rank_value(m) for m in metas] == before
    for _ in range(90):
        clock.record_days(["2026-07-16"], CONFIRMED, "t")
    assert clock.days_after("2026-07-01T12:00:00") == 2
    expected = [m["importance"] * forgetting_curve(2, 0.05 * (0.5 if m["importance"] < 6 and m["semantic_unused_streak"] < 5 else 1))
                * (0.875 if m["importance"] < 6 and m["semantic_unused_streak"] >= 10 else 1) + 2 * math.exp(-1 / 3)
                for m in metas]
    assert [engine.rank_value(m) for m in metas] == pytest.approx(expected)


# ================================================================ 翻页

@pytest.mark.asyncio
async def test_pages_follow_the_rules_for_one_circle(house):
    """高档一条道；中低档翻两条中档才翻一条低档；从主段截断处往下按次序翻，一圈不重样。"""
    high = [await make(house, 9, days=i) for i in range(4 + 6)]
    mid = [await make(house, 7, days=i) for i in range(4 + 4)]
    low = [await make(house, 3, days=i) for i in range(2 + 2)]
    turned = []
    for _ in range(6):
        got = await wake()
        assert got[MAIN] == high[:4] + mid[:4] + low[:2]
        assert len(got[PAGES]) == 2 and not set(got[PAGES]) & set(got[MAIN])
        turned.append(got[PAGES])
    assert [p[0] for p in turned] == high[4:]
    assert [p[1] for p in turned] == [mid[4], mid[5], low[2], mid[6], mid[7], low[3]]


@pytest.mark.asyncio
async def test_empty_lane_gives_its_seat_away(house):
    high = [await make(house, 9, days=i) for i in range(4 + 4)]
    assert (await wake())[PAGES] == high[4:6]
    assert (await wake())[PAGES] == high[6:8]


@pytest.mark.asyncio
async def test_pages_change_no_file_and_no_score(house):
    ids = [await make(house, i % 10 + 1, days=i) for i in range(30)]
    before = {i: Path(house._find_bucket_file(i)).read_bytes() for i in ids}
    order = [b["id"] for b in rt.decay_engine.band_ranked(await house.list_all())]
    for _ in range(10):
        await wake()
    assert {i: Path(house._find_bucket_file(i)).read_bytes() for i in ids} == before
    assert [b["id"] for b in rt.decay_engine.band_ranked(await house.list_all())] == order


@pytest.mark.asyncio
async def test_touch_alone_changes_no_order(house):
    ids = [await make(house, 7, days=i) for i in range(6)]
    await house.touch_many([ids[-1]] * 5, ripple=False)
    house._active_cache = None
    assert [b["id"] for b in rt.decay_engine.band_ranked(await house.list_all())] == ids


@pytest.mark.asyncio
async def test_restart_continues_where_it_was(house, test_config, fake_embedding_engine):
    high = [await make(house, 9, days=i) for i in range(4 + 6)]
    first = (await wake())[PAGES]
    house.surface_state = SurfaceState(house.base_dir)  # 重启：内存没了，只剩盘上的
    assert first + (await wake())[PAGES] == high[4:8]


@pytest.mark.asyncio
async def test_broken_state_file_starts_over_and_is_kept_aside(house):
    await make(house, 9)
    path = Path(house.base_dir) / FILE_NAME
    path.write_text("{坏了", encoding="utf-8")
    house.surface_state = SurfaceState(house.base_dir)
    assert (await wake())[MAIN]
    assert json.loads(path.read_text(encoding="utf-8"))["wakes"] == 1
    assert Path(str(path) + ".bad").read_text(encoding="utf-8") == "{坏了"


@pytest.mark.asyncio
async def test_state_that_cannot_be_saved_does_not_spoil_the_wake(house, monkeypatch):
    bid = await make(house, 9)

    def boom(*_a):
        raise OSError("disk full")

    monkeypatch.setattr("surface_state.atomic_write_text", boom)
    assert (await wake())[MAIN] == [bid]


@pytest.mark.asyncio
async def test_filtered_breath_turns_no_page_and_records_nothing(house):
    for i in range(12):
        await make(house, 9, days=i, tags=["红"])
    got = await wake(tag_filter=["红"])
    assert len(got[MAIN]) == 4 and not got[PAGES]
    assert not (Path(house.base_dir) / FILE_NAME).exists()


# ---- 名单规则直接测状态机，省得造几十个文件

def turn(state, high=(), mid=(), low=(), main=(), fits=lambda i, short: True):
    got = state.wake({"high": list(high), "mid": list(mid), "low": list(low)}, main, fits)
    state.record_shown([*main, *got])
    return got


def test_dropped_out_of_main_joins_the_tail_and_newcomer_waits(tmp_path):
    s = SurfaceState(str(tmp_path))
    pool = ["m1", "m2", "a", "b", "c", "d"]
    assert turn(s, high=pool, main=["m1", "m2"]) == ["a", "b"]
    # m2 掉出主段（接队尾），new 从没进过主段（等下一圈），x 是新进主段的
    pool = ["m1", "x", "new", "m2", "a", "b", "c", "d"]
    assert turn(s, high=pool, main=["m1", "x"]) == ["c", "d"]
    assert turn(s, high=pool, main=["m1", "x"])[0] == "m2"
    lane = s.snapshot()["lanes"]["high"]
    assert lane["circle"] == 2 and "new" in lane["members"] and not {"m1", "x"} & set(lane["members"])


def test_batch_import_does_not_stretch_the_circle(tmp_path):
    s = SurfaceState(str(tmp_path))
    pool = [f"o{i:02}" for i in range(20)]
    seen = turn(s, high=pool)
    for n in range(9):
        seen += turn(s, high=[f"n{i:02}" for i in range(50)] + pool)
    assert seen == pool, "一圈还是 20 条，新来的 50 条等下一圈"


def test_page_that_does_not_fit_is_not_shown_and_does_not_block(tmp_path):
    s = SurfaceState(str(tmp_path))
    pool = ["huge", "a", "b", "c"]
    fits = lambda i, short: i != "huge"  # noqa: E731
    assert turn(s, high=pool, fits=fits) == ["a", "b"]
    assert not s.last_shown("huge") and s.last_shown("a")
    assert s.snapshot()["lanes"]["high"]["queue"] == ["huge", "c"]
    assert turn(s, high=pool)[0] == "huge", "放得下了，还是它排最前"


def test_only_the_oversized_left_gets_its_first_paragraph(tmp_path):
    s = SurfaceState(str(tmp_path))
    fits = lambda i, short: short  # noqa: E731
    assert turn(s, high=["huge"], fits=fits) == ["huge"]


def test_removed_or_rebanded_bucket_leaves_the_queue(tmp_path):
    s = SurfaceState(str(tmp_path))
    turn(s, high=["a", "b", "c", "d"])
    assert turn(s, high=["a", "b", "d"], mid=["c"]) == ["d", "c"]


def test_waits_are_counted_and_kept(tmp_path):
    s = SurfaceState(str(tmp_path))
    for _ in range(3):
        turn(s, high=["a", "b", "c", "d"])
    done = s.snapshot()["lanes"]["high"]["done"]
    assert done == [{"circle": 1, "size": 4, "wakes": 2, "wait": {"n": 4, "p50": 0, "p90": 1, "max": 1}}]


# ================================================================ 禁入

FUTURE = (datetime.now(timezone.utc) + timedelta(days=30)).isoformat()
BLOCKS = [
    {"dont_surface": True}, {"anchor": True}, {"type": "feel"}, {"type": "plan"}, {"type": "letter"},
    {"type": "self"}, {"type": "i"}, {"deleted_at": "2026-07-03T00:00:00+00:00"}, {"tombstone": True},
    {"superseded_by": "newer"}, {"superseded_by": "newer", "supersede_effective_at": "2026-07-01T00:00:00+00:00"},
]


class _MCP:
    def __init__(self):
        self.routes = {}

    def custom_route(self, path, methods):
        def deco(fn):
            self.routes[path] = fn
            return fn
        return deco


async def hook_text(bm, monkeypatch):
    monkeypatch.setattr(sh, "bucket_mgr", bm, raising=False)
    monkeypatch.setattr(sh, "decay_engine", rt.decay_engine, raising=False)
    monkeypatch.setattr(sh, "config", {}, raising=False)
    monkeypatch.setattr(sh, "fire_webhook", AsyncMock(), raising=False)
    monkeypatch.setattr(sh, "dehydrator", SimpleNamespace(dehydrate=AsyncMock(side_effect=lambda c, m: c)), raising=False)
    monkeypatch.setenv("OMBRE_HOOK_TOKEN", "t")
    mcp = _MCP()
    hooks.register(mcp)
    req = SimpleNamespace(headers={"authorization": "Bearer t", "x-ombre-hook-token": "t"},
                          query_params={"token": "t"}, client=SimpleNamespace(host="127.0.0.1"), cookies={})
    resp = await mcp.routes["/breath-hook"](req)
    assert resp.status_code == 200
    # 信和"我"在 hook 里各有自己的段，不算浮现
    return resp.body.decode("utf-8").split("\n\n=== ")[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("block", BLOCKS, ids=lambda b: "+".join(f"{k}={v}"[:24] for k, v in b.items()))
async def test_blocked_bucket_never_comes_out_by_itself(house, monkeypatch, block):
    """每种禁入标记 × 主段、翻页、偶遇、/breath-hook：一条都不漏。钉选只有"已被取代"例外，下面单测。"""
    ordinary = [await make(house, 9, days=10 + i) for i in range(8)]
    main = await make(house, 10, content="禁入甲", **block)                 # 不挡的话必进主段
    page = await make(house, 9, days=200, content="禁入乙", **block)         # 不挡的话必被翻到
    chance = await make(house, 9, content="禁入丙", resolved=True, **block)  # 不挡的话必进偶遇
    pinned = await make(house, 10, content="禁入丁", pinned=True, **block)
    good_chance = await make(house, 9, content="放下的普通桶", resolved=True)
    monkeypatch.setattr(surface_mod.random, "random", lambda: 0.0)
    seen = []
    for _ in range(6):
        got = await wake()
        ids = got[MAIN] + got[PAGES] + got[CHANCE]
        assert len(ids) == len(set(ids)), "同一次不重复"
        assert good_chance in got[CHANCE]
        assert "禁入甲" not in got["raw"] and "禁入乙" not in got["raw"] and "禁入丙" not in got["raw"]
        assert (pinned in got["raw"]) == ("superseded_by" in block)
        seen += ids
    assert set(ordinary) <= set(seen) and not {main, page, chance} & set(seen)
    hook = await hook_text(house, monkeypatch)
    assert "重要度9" in hook
    assert not any(x in hook for x in ("禁入甲", "禁入乙", "禁入丙"))


@pytest.mark.asyncio
async def test_supersede_with_a_future_date_does_not_block_yet(house):
    bid = await make(house, 9, superseded_by="newer", supersede_effective_at=FUTURE)
    assert (await wake())[MAIN] == [bid]


@pytest.mark.asyncio
async def test_superseded_is_still_found_and_names_the_new_one(house):
    old = await make(house, 5, content="旧结论独特词甲乙丙", superseded_by="newer123")
    for query in ("旧结论独特词甲乙丙", old):
        out = await surface_search(query=query, max_results=10, max_tokens=10000, domain="",
                                   valence=-1, arousal=-1, tag_filter=[])
        assert old in out and "[已被 newer123 取代]" in out


async def _found(query, max_results=10, tags=(), domain=""):
    out = await surface_search(query=query, max_results=max_results, max_tokens=10000, domain=domain,
                               valence=-1, arousal=-1, tag_filter=list(tags))
    return [h.split("]")[0] for h in out.split("[bucket_id:")[1:]], out


@pytest.mark.asyncio
async def test_the_newer_one_comes_right_before_what_it_replaced(house):
    text = "珊瑚胸针放在哪"
    newest = await make(house, 5, content="后来改放在书房了")          # 搜的词一个都没写
    middle = await make(house, 5, content="中间那次的安排", superseded_by=newest)
    old = await make(house, 5, content=text, superseded_by=middle, supersede_type="state_transition")
    ids, out = await _found("珊瑚胸针")
    assert ids[:2] == [newest, old] and middle not in ids              # 连着取代，端最新的
    assert f"[已被 {middle} 取代：状态已变化]" in out
    assert (await _found("珊瑚胸针", max_results=1))[0] == [newest]     # 算在条数里，不够时留新的
    assert f"[已被 {middle} 取代：状态已变化]" in (await _found(old))[1]  # 用 id 直接搜也写


@pytest.mark.asyncio
async def test_newer_and_older_both_found_are_put_together_newest_first(house):
    newest = await make(house, 5, content="珊瑚胸针 改放书房")
    middle = await make(house, 9, content="珊瑚胸针 改放客厅", superseded_by=newest)
    old = await make(house, 10, content="珊瑚胸针 放门口", superseded_by=middle)
    other = await make(house, 8, content="珊瑚胸针 是谁送的")
    ids, _ = await _found("珊瑚胸针")
    at = ids.index(newest)
    assert ids[at:at + 3] == [newest, middle, old] and sorted(ids) == sorted([newest, middle, old, other])


@pytest.mark.asyncio
@pytest.mark.parametrize("newer", [None, {"type": "feel"}, {"deleted_at": FUTURE}, {"tags": ["别的"]}])
async def test_unreachable_newer_one_leaves_only_the_label(house, newer):
    target = "nosuchid" if newer is None else await make(house, 5, content="后来改放在书房了", **newer)
    old = await make(house, 5, content="珊瑚胸针放在门口", superseded_by=target, tags=["首饰"])
    ids, out = await _found("珊瑚胸针", tags=["首饰"])
    assert ids == [old] and f"[已被 {target} 取代]" in out


@pytest.mark.asyncio
async def test_two_that_replace_each_other_do_not_loop(house):
    a = await make(house, 5, content="珊瑚胸针 甲")
    b = await make(house, 5, content="珊瑚胸针 乙", superseded_by=a)
    patch(house, a, superseded_by=b)
    ids, _ = await _found("珊瑚胸针")
    assert sorted(ids) == sorted([a, b])


@pytest.mark.asyncio
async def test_superseded_core_or_seed_is_listed_for_the_owner(house):
    core = await make(house, 10, content="旧准则", pinned=True, superseded_by="newcore")
    seed = await make(house, 9, content="旧种子", seed=True, superseded_by="newseed")
    plain = await make(house, 5, content="普通旧的", superseded_by="newplain")
    before = {i: Path(house._find_bucket_file(i)).read_bytes() for i in (core, seed, plain)}
    out = (await wake())["raw"]
    assert core in out and "[已被 newcore 取代]" in out
    listed = (await pulse(include_archive=False)).split("已被取代、但还是钉选或种子")[1]
    assert f"{core} → newcore" in listed and f"{seed} → newseed" in listed and plain not in listed
    assert {i: Path(house._find_bucket_file(i)).read_bytes() for i in (core, seed, plain)} == before


@pytest.mark.asyncio
async def test_page_or_chance_alone_is_still_returned(house, monkeypatch):
    """主段一条都放不下、核心区也空时，翻页放得下就照样给；只剩放下的，偶遇照样给。"""
    long = [await make(house, 9, days=i, content=f"长{i}" + "很长的正文" * 50) for i in range(4)]
    short = await make(house, 9, days=300, content="短")
    got = await wake(max_tokens=120)
    assert not got[MAIN] and got[PAGES][0] == short
    for bid in [*long, short]:
        patch(house, bid, resolved=True)
    monkeypatch.setattr(surface_mod.random, "random", lambda: 0.0)
    got = await wake()
    assert not got[MAIN] and not got[PAGES] and got[CHANCE]


@pytest.mark.asyncio
async def test_seed_takes_no_seat(house):
    seeds = [await make(house, 9, seed=True) for _ in range(6)]
    plain = [await make(house, 9, days=50 + i) for i in range(6)]
    got = await wake()
    assert got[MAIN] == plain[:4] and got[PAGES] == plain[4:]
    assert not any(s in got["raw"] for s in seeds)


# ================================================================ 给人看的

@pytest.mark.asyncio
async def test_header_shows_band_place_and_dates_without_weight(house):
    now = datetime.now().astimezone()
    today = visit_day(now).isoformat()[5:]
    first = await make(house, 9, last_meaningful_at=now.isoformat())
    twins = [await make(house, 7, days=3) for _ in range(2)]
    out = (await wake())["raw"]
    assert f"[高 · 第 1/1 · 上次强信号 {today}] [bucket_id:{first}]" in out
    assert all(f"[中 · 第 1/2（并列）] [bucket_id:{t}]" in out for t in twins), "没有的日期不写"
    out = (await wake())["raw"]
    assert f"[高 · 第 1/1 · 上次强信号 {today} · 上次露面 {today}] [bucket_id:{first}]" in out
    text = await pulse(include_archive=False)
    assert f"[高 · 第 1/1 · 上次强信号 {today} · 上次露面 {today}]" in text
    assert "权重" not in out + text


@pytest.mark.asyncio
async def test_unreadable_visit_table_says_so_instead_of_guessing(house):
    core = await make(house, 10, content="准则", pinned=True)
    bid = await make(house, 9)
    house.visit_clock = type(house.visit_clock)(house.base_dir)
    Path(house.visit_clock.path).write_text("坏的", encoding="utf-8")
    got = await wake()
    assert core in got["raw"] and bid not in got["raw"] and "读不出来" in got["raw"]
    assert "读不出来" in await pulse(include_archive=False)
