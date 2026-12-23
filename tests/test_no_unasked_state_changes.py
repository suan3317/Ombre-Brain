"""工单 修订 1：随机带出来的记忆守规矩；自动结案、自动归档默认不做；
设置页存 0 不被写回默认值。"""

import json
import random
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
    monkeypatch.setattr(rt, "config", {"surfacing": {}})
    monkeypatch.setattr(rt, "bucket_mgr", bucket_mgr)
    monkeypatch.setattr(rt, "decay_engine", decay_eng)
    monkeypatch.setattr(rt, "embedding_engine", None)
    monkeypatch.setattr(rt, "logger", MagicMock())
    monkeypatch.setattr(rt, "fire_webhook", None)
    monkeypatch.setattr(rt, "mark_op", None)
    return bucket_mgr


# ---------------- A：搜不满 3 条也不随机带 ----------------

@pytest.mark.asyncio
async def test_search_never_adds_what_was_not_searched_for(runtime, monkeypatch):
    others = [await _make(runtime, f"不相干的旧桶{i}", resolved=bool(i % 2)) for i in range(6)]

    async def no_match(*_a, **_k):
        return []

    monkeypatch.setattr(rt.bucket_mgr, "search", no_match)
    monkeypatch.setattr(random, "random", lambda: 0.0)  # 最容易触发随机的情形
    out = await search_mod.surface_search(
        query="绝不会命中的词", max_results=10, max_tokens=10000, domain="",
        valence=-1, arousal=-1, tag_filter=[],
    )
    assert not [i for i in others if i in out]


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
@pytest.mark.parametrize("decay", [
    {},
    {"threshold": 0.3},
    {"threshold": 9999, "auto_archive_enabled": True},
    {"auto_resolve_enabled": "true"},
])
async def test_decay_cycle_changes_nothing_however_configured(bucket_mgr, test_config, monkeypatch, decay):
    test_config["decay"].update(decay)
    engine = DecayEngine(test_config, bucket_mgr)
    healed = []

    async def heal(buckets):
        healed.append(len(buckets))
        return 0

    monkeypatch.setattr(engine, "_self_heal_embeddings", heal)
    ids = await _decay_set(bucket_mgr)
    before = _bytes(bucket_mgr, ids)
    await engine.run_decay_cycle()
    assert _bytes(bucket_mgr, ids) == before
    assert healed == [3], "向量自愈照跑"


@pytest.mark.asyncio
async def test_manual_archive_still_works(bucket_mgr):
    bid = await _make(bucket_mgr, "手动归档")
    assert await bucket_mgr.archive(bid)
    assert bid not in {b["id"] for b in await bucket_mgr.list_all()}


# ---------------- D：设置页存 0 ----------------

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
@pytest.mark.parametrize("sent,live", [(0, 0.0), ("0", 0.0), (0.7, 0.7)])
async def test_dehydration_temperature_zero_is_kept(config_route, sent, live):
    call, path = config_route
    config_api.sh.dehydrator.temperature = 0.1
    await call("POST", {"dehydration": {"temperature": sent}, "persist": True})
    assert config_api.sh.dehydrator.temperature == live
    assert float(yaml.safe_load(path.read_text(encoding="utf-8"))["dehydration"]["temperature"]) == live


@pytest.mark.asyncio
async def test_retired_surfacing_settings_are_ignored(config_route):
    call, path = config_route
    await call("POST", {"surfacing": {"min_weight": 3.5, "sampling": {"enabled": True}}, "persist": True})
    assert "min_weight" not in (await call("GET"))["surfacing"]
    assert yaml.safe_load(path.read_text(encoding="utf-8"))["surfacing"] == {"min_weight": 2.5}, "旧行留着没人读"


def test_dashboard_does_not_swallow_zero_temperature():
    html = (ROOT / "frontend" / "dashboard.html").read_text(encoding="utf-8")
    lines = [ln for ln in html.splitlines() if "cfg-dehy-temp" in ln and "<input" not in ln]
    assert len(lines) == 2 and all("numberOr(" in ln and "||" not in ln for ln in lines)
