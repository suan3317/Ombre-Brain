"""plan 标完成只改 plan 自己：关联桶、证明完成的那条桶都不跟着沉底。

起因：2026-12-19 一条 plan 标完成，related_bucket 指着的规矩桶被一起标成
resolved。两个入口（住户 trace / Dashboard 看板）各测一遍。
"""

import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest

import tools._runtime as rt
from tools.trace.core import trace_core
from web import _shared as sh
from web import plans as plans_web


class _Routes:
    def __init__(self):
        self.routes = {}

    def custom_route(self, path, methods):
        def deco(fn):
            for m in methods:
                self.routes[(m, path)] = fn
            return fn
        return deco


class _Request:
    def __init__(self, bucket_id, body):
        self.path_params = {"bucket_id": bucket_id}
        self.headers = {}
        self._raw = json.dumps(body).encode()

    async def body(self):
        return self._raw

    async def json(self):
        return json.loads(self._raw)


@pytest.fixture
def env(bucket_mgr, monkeypatch):
    monkeypatch.delenv("OMBRE_LANG", raising=False)
    monkeypatch.setattr(rt, "config", {"surfacing": {}})
    monkeypatch.setattr(rt, "bucket_mgr", bucket_mgr)
    monkeypatch.setattr(rt, "logger", MagicMock())
    monkeypatch.setattr(rt, "fire_webhook", None)
    monkeypatch.setattr(rt, "mark_op", None)
    monkeypatch.setattr(sh, "bucket_mgr", bucket_mgr)
    monkeypatch.setattr(sh, "_require_auth", lambda request: None)

    async def read_json(request, *a, **k):
        return await request.json()

    monkeypatch.setattr(sh, "_read_json_object", read_json)
    mcp = _Routes()
    plans_web.register(mcp)
    handler = mcp.routes[("POST", "/api/plans/{bucket_id}/action")]

    async def via_trace(pid, action):
        status = {"resolve": "resolved", "reopen": "active"}[action]
        return await trace_core(pid, status=status)

    async def via_web(pid, action):
        resp = await handler(_Request(pid, {"action": action}))
        assert resp.status_code == 200, resp.body
        return json.loads(resp.body).get("notice", "")

    return bucket_mgr, {"trace": via_trace, "web": via_web}


async def _setup(bm, related=True):
    rule = await bm.create(content="一条还在用的规矩", importance=7, domain=["测试"])
    proof = await bm.create(content="证明事情做完的新记忆", importance=6, domain=["测试"])
    pid = await bm.create(content="一条承诺", importance=7, domain=["plan"], bucket_type="plan")
    fields = {"status": "active", "resolved_by": proof}
    if related:
        fields["related_bucket"] = rule
    await bm.update(pid, **fields)
    return pid, rule, proof


def _raw(bm, *ids):
    return [Path(bm._find_bucket_file(i)).read_bytes() for i in ids]


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["trace", "web"])
async def test_resolve_repeat_reopen_never_touch_other_buckets(env, entry):
    bm, entries = env
    act = entries[entry]
    pid, rule, proof = await _setup(bm)
    before = _raw(bm, rule, proof)

    for action, status in (
        ("resolve", "resolved"),
        ("resolve", "resolved"),  # 重复标完成
        ("reopen", "active"),
        ("resolve", "resolved"),  # 带着旧 resolved_by 再完成一次
    ):
        await act(pid, action)
        assert (await bm.get(pid))["metadata"]["status"] == status
        assert _raw(bm, rule, proof) == before, (entry, action)


@pytest.mark.asyncio
async def test_repeat_resolve_does_not_grow_change_log(env):
    bm, entries = env
    for entry, act in entries.items():
        pid, _, _ = await _setup(bm)
        await act(pid, "resolve")
        log = (await bm.get(pid))["metadata"]["change_log"]
        await act(pid, "resolve")
        assert (await bm.get(pid))["metadata"]["change_log"] == log, entry


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["trace", "web"])
async def test_receipt_mentions_related_bucket_only_when_present(env, entry):
    bm, entries = env
    act = entries[entry]
    pid, rule, _ = await _setup(bm)
    assert f"关联桶 {rule} 没动，要一起放下请单独 trace。" in await act(pid, "resolve")
    assert "没动" not in await act(pid, "reopen")

    lonely, _, _ = await _setup(bm, related=False)
    assert "没动" not in await act(lonely, "resolve")
