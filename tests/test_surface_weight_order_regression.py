"""浮现记忆排序回归（任务书阶段 1 的老问题，按衰减修订 v1 的新规矩重写）。

老问题：低分的排在高分前面，先吃掉 token 预算，结尾高分条目被截断。根因是选出来之后又洗牌。
现在主段没有随机：输出次序和 band_ranked 的次序逐条相同，哪个随机种子都一样。
"""
import random
import re
from datetime import datetime, timedelta
from unittest.mock import MagicMock

import frontmatter as fm
import pytest

import tools._runtime as rt
from decay_engine import DecayEngine, apply_band_quota
from tools.breath.surface import surface_default


@pytest.mark.asyncio
async def test_main_section_order_equals_band_ranked(bucket_mgr, every_day):
    engine = DecayEngine({}, bucket_mgr)
    rt.config = {"surfacing": {}}
    rt.bucket_mgr = bucket_mgr
    rt.decay_engine = engine
    rt.dehydrator = rt.embedding_engine = rt.fire_webhook = rt.mark_op = None
    rt.logger = MagicMock()
    for i, importance in enumerate([5, 9, 7, 3, 10, 6, 8, 2, 7, 9, 6, 8]):
        bid = await bucket_mgr.create(content=f"第 {i} 条", importance=importance)
        path = bucket_mgr._find_bucket_file(bid)
        post = fm.load(path)
        post["created"] = (datetime.now() - timedelta(days=i * 7)).isoformat()
        with open(path, "w", encoding="utf-8") as f:
            f.write(fm.dumps(post))
    bucket_mgr._active_cache = None

    expected = [b["id"] for b in apply_band_quota(
        engine.band_ranked(await bucket_mgr.list_all()), engine.band_quota)]
    assert len(expected) == 10
    for seed in range(20):
        random.seed(seed)
        out = await surface_default(max_results=20, max_tokens=100000, tag_filter=[])
        main = out.split("=== 浮现记忆 ===")[1].split("\n=== ")[0]
        assert re.findall(r"\[bucket_id:(\w+)\]", main) == expected
