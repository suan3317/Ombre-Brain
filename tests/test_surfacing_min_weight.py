"""低重要度的记忆不一定自己冒出来，但按关键词一定搜得到。

浮现权重下限 surfacing.min_weight 已退役（衰减修订 v1 段 2），这里只留检索这条。
"""
from unittest.mock import MagicMock

import pytest

import tools._runtime as rt
from decay_engine import DecayEngine
from tools.breath.search import surface_search


class EmptyEmbedding:
    enabled = False

    async def search_similar(self, query, top_k=20):
        return []


def install_runtime(bucket_mgr):
    rt.config = {"surfacing": {}}
    rt.bucket_mgr = bucket_mgr
    rt.decay_engine = DecayEngine({}, bucket_mgr)
    rt.dehydrator = None
    rt.embedding_engine = EmptyEmbedding()
    rt.logger = MagicMock()
    rt.fire_webhook = None
    rt.mark_op = None
    rt.record_v3_tool_event = lambda *_args, **_kwargs: None


@pytest.mark.asyncio
async def test_breath_search_still_finds_bucket_below_min_weight(bucket_mgr):
    low_id = await bucket_mgr.create(
        content="低权重但可以被关键词找到的桶正文标记findme关键词", domain=["daily"], importance=1,
    )

    install_runtime(bucket_mgr)
    result = await surface_search(
        query="findme关键词", max_results=10, max_tokens=10000,
        domain="", valence=-1, arousal=-1, tag_filter=[],
    )

    assert low_id in result, "显式检索(breath_search)不看重要度，低重要度也搜得到"
