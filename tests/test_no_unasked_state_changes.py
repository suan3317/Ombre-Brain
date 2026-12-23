"""工单 修订 1：随机带出来的记忆守规矩；自动结案、自动归档默认不做；
Dashboard 存 min_weight=0 不被写回 2.5。"""

import json
import random
import re
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import frontmatter as fm
import pytest
import yaml

import tools._runtime as rt
from decay_engine import DecayEngine
from tools.breath import search as search_mod
from tools.breath import surface as surface_mod
from web import config_api

ROOT = Path(__file__).resolve().parents[1]


def _patch_meta(bm, bucket_id, **fields):
    path = bm._find_bucket_file(bucket_id)
    post = fm.load(path)
    for key, value in fields.items():
        post[key] = value
    Path(path).write_text(fm.dumps(post), encoding="utf-8")
    bm._active_cache = None


def _old(days):
    return (datetime.now() - timedelta(days=days)).isoformat()


async def _make(bm, content, *, days=60, importance=5, domain=None, tags=None, bucket_type="dynamic", **meta):
    bid = await bm.create(
        content=content, importance=importance, domain=domain or ["测试"],
        tags=tags or [], bucket_type=bucket_type,
    )
    _patch_meta(bm, bid, last_active=_old(days), created=_old(days), **meta)
    return bid


@pytest.fixture
def runtime(bucket_mgr, decay_eng, monkeypatch):
    monkeypatch.setattr(rt, "config", {"surfacing": {"min_weight": 0}})
    monkeypatch.setattr(rt, "bucket_mgr", bucket_mgr)
    monkeypatch.setattr(rt, "decay_engine", decay_eng)
    monkeypatch.setattr(rt, "embedding_engine", None)
    monkeypatch.setattr(rt, "logger", MagicMock())
    monkeypatch.setattr(rt, "fire_webhook", None)
    monkeypatch.setattr(rt, "mark_op", None)
    return bucket_mgr


# ---------------- A：检索不足 3 条时的随机漂流 ----------------

async def _drift(monkeypatch, domain="", tag_filter=None):
    """零匹配 + 必定触发漂流；固定随机种子，多跑几轮把随机抽样跑满。"""
    async def no_match(*_a, **_k):
        return []

    monkeypatch.setattr(rt.bucket_mgr, "search", no_match)
    monkeypatch.setattr(search_mod.random, "random", lambda: 0.0)
    out = []
    for seed in range(12):
        random.seed(seed)
        out.append(await search_mod.surface_search(
            query="绝不会命中的词", max_results=10, max_tokens=10000, domain=domain,
            valence=-1, arousal=-1, tag_filter=tag_filter or [],
        ))
    return "\n".join(out)


@pytest.mark.asyncio
@pytest.mark.parametrize("meta", [
    {"anchor": True, "dont_surface": True},  # G 的构造
    {"anchor": True},
    {"dont_surface": True},
    {"seed": True},
])
async def test_drift_never_brings_out_guarded_bucket(runtime, monkeypatch, meta):
    # floor 压到 0，确保挡住 seed 的是规则，不是"分数不够低"
    rt.decay_engine.seed_floor = 0.0
    bid = await _make(runtime, "不许自己冒的", **meta)
    out = await _drift(monkeypatch)
    assert bid not in out and "surface_type: random" not in out


@pytest.mark.asyncio
@pytest.mark.parametrize("meta", [{}, {"resolved": True}])
async def test_drift_still_brings_out_plain_and_resolved(runtime, monkeypatch, meta):
    bid = await _make(runtime, "普通旧桶", **meta)
    assert bid in await _drift(monkeypatch)


@pytest.mark.asyncio
async def test_drift_respects_domain_and_tag_filters(runtime, monkeypatch):
    hit = await _make(runtime, "甲", domain=["Work"], tags=["红"])
    other_domain = await _make(runtime, "乙", domain=["生活"], tags=["红"])
    other_tag = await _make(runtime, "丙", domain=["Work"], tags=["蓝"])
    out = await _drift(monkeypatch, domain="work", tag_filter=["红"])
    assert hit in out
    assert other_domain not in out and other_tag not in out


# ---------------- A：默认浮现的 3% 偶遇 ----------------

@pytest.mark.asyncio
async def test_chance_encounter_skips_seed_and_core(runtime, monkeypatch):
    plain = await _make(runtime, "放下的普通桶", resolved=True)
    seed = await _make(runtime, "放下的种子", resolved=True, seed=True)
    core = await _make(runtime, "放下过的核心准则", resolved=True, protected=True)
    # 浮现段要有一条，否则空池子提前返回，走不到偶遇
    await _make(runtime, "还没放下的", days=1)
    monkeypatch.setattr(surface_mod.random, "random", lambda: 0.0)
    out = await surface_mod.surface_default(10, 20000, [])
    chance = out.split("=== 偶然想起 ===")[1]
    assert plain in chance
    assert seed not in chance and core not in chance
    assert core in out.split("=== 浮现记忆 ===")[0]


# ---------------- B / C：自动结案、自动归档 ----------------

async def _decay_set(bm):
    return {
        "dynamic": await _make(bm, "小事", importance=2, days=100),
        "plan": await _make(bm, "小承诺", importance=2, days=100, bucket_type="plan"),
        "letter": await _make(bm, "一封信", importance=2, days=100, bucket_type="letter"),
    }


def _bytes(bm, ids):
    return {k: Path(bm._find_bucket_file(i)).read_bytes() for k, i in ids.items()}


@pytest.mark.asyncio
async def test_decay_cycle_changes_nothing_by_default(bucket_mgr, test_config, monkeypatch):
    test_config["decay"]["threshold"] = 0.3  # 那行 0 丢了的情形，开关都没配
    engine = DecayEngine(test_config, bucket_mgr)
    healed = []

    async def heal(buckets):
        healed.append(len(buckets))
        return 0

    monkeypatch.setattr(engine, "_self_heal_embeddings", heal)
    ids = await _decay_set(bucket_mgr)
    before = _bytes(bucket_mgr, ids)
    stats = await engine.run_decay_cycle()
    assert (stats["archived"], stats["auto_resolved"]) == (0, 0)
    assert stats["lowest_score"] < 0.3, "确实有该归档的低分桶，不是空跑"
    assert _bytes(bucket_mgr, ids) == before
    assert healed == [3], "向量自愈照跑"


@pytest.mark.asyncio
async def test_auto_resolve_when_enabled_never_touches_plan_or_letter(bucket_mgr, test_config):
    test_config["decay"]["auto_resolve_enabled"] = "true"
    engine = DecayEngine(test_config, bucket_mgr)
    ids = await _decay_set(bucket_mgr)
    before = _bytes(bucket_mgr, ids)
    stats = await engine.run_decay_cycle()
    after = _bytes(bucket_mgr, ids)
    assert stats["auto_resolved"] == 1 and stats["archived"] == 0
    assert (await bucket_mgr.get(ids["dynamic"]))["metadata"]["resolved"] is True
    assert (after["plan"], after["letter"]) == (before["plan"], before["letter"])


@pytest.mark.asyncio
async def test_auto_archive_when_enabled_still_works(bucket_mgr, test_config):
    test_config["decay"].update(threshold=0.3, auto_archive_enabled=True)
    ids = await _decay_set(bucket_mgr)
    stats = await DecayEngine(test_config, bucket_mgr).run_decay_cycle()
    assert stats["archived"] == 1
    active = {b["id"] for b in await bucket_mgr.list_all()}
    assert ids["dynamic"] not in active and {ids["plan"], ids["letter"]} <= active


@pytest.mark.asyncio
async def test_manual_archive_unaffected_by_switch(bucket_mgr):
    bid = await _make(bucket_mgr, "手动归档")
    assert await bucket_mgr.archive(bid)
    assert bid not in {b["id"] for b in await bucket_mgr.list_all()}


# ---------------- D：min_weight=0 存盘 ----------------

class _MCP:
    def __init__(self):
        self.routes = {}

    def custom_route(self, path, methods):
        def deco(fn):
            for m in methods:
                self.routes[(m, path)] = fn
            return fn
        return deco


@pytest.fixture
def config_route(monkeypatch, tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text("surfacing:\n  min_weight: 2.5\n", encoding="utf-8")
    monkeypatch.setenv("OMBRE_CONFIG_PATH", str(path))
    monkeypatch.setattr(config_api.sh, "_require_auth", lambda _r: None)
    monkeypatch.setattr(config_api.sh, "config", {
        "buckets_dir": str(tmp_path), "surfacing": {"min_weight": 2.5},
        "embedding": {"enabled": False}, "dehydration": {},
    })
    monkeypatch.setattr(config_api.sh, "dehydrator", MagicMock())
    mcp = _MCP()
    config_api.register(mcp)

    async def call(method, body=None):
        async def read():
            return body
        raw = json.dumps(body or {}).encode()

        async def raw_body():
            return raw

        async def stream():
            yield raw
            yield b""

        req = SimpleNamespace(json=read, body=raw_body, stream=stream, headers={}, query_params={})
        resp = await mcp.routes[(method, "/api/config")](req)
        assert resp.status_code == 200, resp.body
        return json.loads(resp.body)

    return call, path


@pytest.mark.asyncio
@pytest.mark.parametrize("sent,stored", [(0, 0), ("0", 0), (3.5, 3.5), (None, 2.5), ("", 2.5), ("abc", 1.0)])
async def test_min_weight_round_trip(config_route, sent, stored):
    call, path = config_route
    await call("POST", {"surfacing": {"min_weight": 1.0}, "persist": True})
    await call("POST", {"surfacing": {"min_weight": sent}, "persist": True})
    assert (await call("GET"))["surfacing"]["min_weight"] == stored
    assert yaml.safe_load(path.read_text(encoding="utf-8"))["surfacing"]["min_weight"] == stored


def test_dashboard_does_not_swallow_zero_min_weight():
    html = (ROOT / "frontend" / "dashboard.html").read_text(encoding="utf-8")
    line = re.search(r"min_weight: .*cfg-sf-min-weight.*", html).group(0)
    assert "numberOr(" in line and "||" not in line
