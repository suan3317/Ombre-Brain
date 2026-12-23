"""
========================================
tools/hold/__init__.py — hold 工具入口
========================================

hold 是「我把这件事/这个感受存进我的记忆」。这个文件按入参把请求
路由到三种分支：feel（写第一人称感受）、pinned（钉为永久核心准则）、
core（普通存入 + 自动合并）。

关键行为：
- null-safe 兜底；先查 content / 上限 / 数值，写不全就整次报错，再分支
- feel=True / pinned=True 是互斥分支，否则走 core
- core 写完后 fire-and-forget 触发疑似重复扫描；像是完成了的 plan 只在回执里提示

不做什么（边界）：
- 不在这里做 LLM 打标，分支模块负责
- 不返回结构化数据，统一返回供模型阅读的中文短句

对外暴露：dispatch(content, tags, importance, pinned, feel, source_bucket,
                   valence, arousal, why_remembered, meaning, media) → str
========================================
"""

from typing import Optional

from utils import parse_bool, t as _t

from .. import _runtime as rt
from .._common import (
    check_content_size,
    check_metadata_size,
    enforce_high_importance_quota,
    enforce_pinned_quota,
)
from .._fits import Fits, check_fits
from .feel import store_feel
from .pinned import store_pinned
from .core import store_core


async def dispatch(
    content: str,
    tags: Optional[str] = "",
    importance: Optional[int] = 5,
    pinned: Optional[bool] = False,
    feel: Optional[bool] = False,
    source_bucket: Optional[str] = "",
    valence: Optional[float] = -1,
    arousal: Optional[float] = -1,
    why_remembered: Optional[str] = "",
    meaning: Optional[str] = "",
    media: Optional[list] = None,
    test_data: Optional[bool] = False,
    cited: Optional[str] = "",
) -> str:
    content = "" if content is None else str(content)
    if tags is None:
        tags = ""
    if importance is None:
        importance = 5
    if pinned is None:
        pinned = False
    if feel is None:
        feel = False
    if source_bucket is None:
        source_bucket = ""
    if valence is None:
        valence = -1
    if arousal is None:
        arousal = -1
    if why_remembered is None:
        why_remembered = ""
    why_remembered = str(why_remembered).strip()
    if meaning is None:
        meaning = ""
    meaning = str(meaning).strip()
    if cited is None:
        cited = ""
    cited = str(cited).strip()
    test_data = parse_bool(test_data, default=False)
    if test_data and (pinned or feel):
        return _t(
            "测试数据不能创建为 pinned 或 feel；请使用普通测试桶。",
            "Test data can't be created as pinned or feel; use a plain test bucket.",
        )
    fits = Fits()
    importance = fits.number("importance", importance, int, 1, 10, unset=None)
    valence = fits.number("valence", valence, float, 0, 1)
    arousal = fits.number("arousal", arousal, float, 0, 1)
    if media is not None and not isinstance(media, list):
        fits.add('media 要是列表，每项写 {"path": …}', 'media must be a list of {"path": …}')
        media = None

    metadata_err = check_metadata_size(
        tags=tags,
        source_bucket=source_bucket,
        why_remembered=why_remembered,
        meaning=meaning,
    )
    if metadata_err:
        return metadata_err
    if rt.mark_op:
        rt.mark_op("hold")
    rt.record_v3_tool_event("hold", {
        "content_length": len(content or ""),
        "tags": tags,
        "importance": importance,
        "pinned": pinned,
        "feel": feel,
        "source_bucket": source_bucket,
        "valence": valence,
        "arousal": arousal,
        "why_remembered_length": len(why_remembered or ""),
    })
    await rt.decay_engine.ensure_started()

    if not content or not content.strip():
        return _t("内容为空，无法存储。", "Content is empty, nothing to store.")

    err = check_content_size(content)
    if err:
        return err

    if isinstance(tags, list):
        extra_tags = [str(t).strip() for t in tags if t]
    else:
        extra_tags = [t.strip() for t in str(tags).split(",") if t.strip()]
    source_bucket = str(source_bucket).strip()
    # feel 自己还要占一个系统标签的位子
    check_fits({
        "tags": extra_tags + (["__feel__"] if feel else []), "why_remembered": why_remembered,
        "meaning": meaning, "media": media,
    }, {}, fits)
    if feel and source_bucket and not await rt.bucket_mgr.get(source_bucket):
        fits.add(f"source_bucket 找不到这条记忆: {source_bucket}", f"source_bucket not found: {source_bucket}")
    if fits.problems:
        return fits.refusal()

    # pinned 配额检查（OB-W004 软警告 / OB-I002 自动退出）
    if pinned and not feel:
        pinned = await enforce_pinned_quota(True)

    # importance≥9 配额检查（OB-W003 软警告 / OB-I001 自动降级）
    if not pinned and not feel:
        importance = await enforce_high_importance_quota(importance)

    # 所有配额提醒走统一 warnings channel；server.py _with_notice 末尾自动追加。
    # 这里返回值只承载业务正文。

    if feel:
        if not source_bucket:
            return _t(
                "feel 必须指向一条原始记忆（source_bucket 不能为空）。请先用 breath_search(query=...) "
                "找到那条桶的 bucket_id，再传入 source_bucket=id。",
                "feel must point to an original memory (source_bucket can't be empty). "
                "Use breath_search(query=...) to find that bucket's bucket_id first, "
                "then pass it as source_bucket=id.",
            )
        result = await store_feel(
            content=content,
            extra_tags=extra_tags,
            valence=valence,
            arousal=arousal,
            source_bucket=source_bucket,
            why_remembered=why_remembered,
            meaning=meaning,
            media=media,
            cited=cited,
        )
        return result

    unused = "\n⚠️ " + _t(
        "source_bucket 只有 feel=True 时才用，这次没记。",
        "source_bucket is only used with feel=True; it was not recorded.",
    ) if source_bucket else ""
    if pinned:
        result = await store_pinned(
            content=content,
            extra_tags=extra_tags,
            valence=valence,
            arousal=arousal,
            why_remembered=why_remembered,
            meaning=meaning,
            media=media,
            cited=cited,
        )
        return result + unused

    result = await store_core(
        content=content,
        extra_tags=extra_tags,
        importance=importance,
        valence=valence,
        arousal=arousal,
        why_remembered=why_remembered,
        meaning=meaning,
        media=media,
        test_data=test_data,
        cited=cited,
    )
    return result + unused
