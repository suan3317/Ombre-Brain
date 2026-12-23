"""
========================================
bucket_manager.py — 记忆桶的增删改查与多维索引
========================================

一个「记忆桶」就是一份带 YAML frontmatter 的 Markdown 文件。
这个文件负责把它们读出来、写回去、按主题域+情感坐标+文本模糊匹配筛出来。

关键行为：
- 每个桶 = 一个 .md 文件，按 permanent / dynamic / archive / feel / plans / letters 分目录存
- 创建/读取/更新/删除/搬家（move）都在这里
- 检索 = 先按 domain 预筛，再按情感坐标 + 文本相似度加权排序
- 情感坐标是 Russell 环形模型的连续值：valence 0~1（消极→积极），arousal 0~1（平静→激动）
- create()/update(content=...) 先落盘再投递 embedding outbox；delete() 清理派生索引
- 所有记忆类型都以 Markdown 为真源；向量化失败不会回滚原文，由后台统一重试
- iter 2.0：create() 接受 ``bucket_id_override``（feel 用分钟级可读 id），
  以及 ``source_tool`` / ``grow_batch_id`` 用于来源追踪

不做什么（边界）：
- 不做衰减打分（那是 decay_engine 的事）
- 不做 LLM 调用、不做向量化（那是 dehydrator / embedding_engine 的事）
- 不直接对外提供 MCP 工具（被 tools/* 通过 _runtime 引用）

对外暴露：BucketManager 类（create / get / update / delete / search / list_by_type 等）
========================================
"""
# ============================================================

import os
import re
import json
import asyncio
import logging
import math
import shutil
import time
import uuid
from datetime import date, datetime, timedelta

try:
    from surface_state import SurfaceState  # type: ignore
    from visit_clock import VisitClock, VisitClockError  # type: ignore
except ImportError:  # pragma: no cover
    from .surface_state import SurfaceState  # type: ignore
    from .visit_clock import VisitClock, VisitClockError  # type: ignore

# 统一错误体系：越界 clamp 时上报 OB-W001/OB-W002（rule.md §11）
try:
    from errors import push_warning as _ob_push_warning  # type: ignore
except Exception:
    try:
        from .errors import push_warning as _ob_push_warning  # type: ignore
    except Exception:
        def _ob_push_warning(*_a, **_kw):  # type: ignore
            return None


def _clamp_importance(v, source: str) -> int:
    """importance 越界 → clamp 到 [1,10]，并产生 OB-W001 提示。"""
    try:
        iv = int(v)
    except (TypeError, ValueError, OverflowError):
        _ob_push_warning("OB-W001", f"importance={v!r} 无法解析，回退为 5（{source}）")
        return 5
    if iv < 1 or iv > 10:
        clamped = max(1, min(10, iv))
        _ob_push_warning("OB-W001", f"importance={iv} 超出 [1,10]，已修正为 {clamped}（{source}）")
        return clamped
    return iv


def _clamp_unit(v, field: str, source: str) -> float:
    """valence/arousal 越界 → clamp 到 [0.0,1.0]，并产生 OB-W002 提示。"""
    try:
        fv = float(v)
    except (TypeError, ValueError):
        _ob_push_warning("OB-W002", f"{field}={v!r} 无法解析，回退为 0.5（{source}）")
        return 0.5
    if not math.isfinite(fv):
        _ob_push_warning("OB-W002", f"{field}={v!r} 不是有限数，回退为 0.5（{source}）")
        return 0.5
    if fv < 0.0 or fv > 1.0:
        clamped = max(0.0, min(1.0, fv))
        _ob_push_warning("OB-W002", f"{field}={fv} 超出 [0.0,1.0]，已修正为 {clamped}（{source}）")
        return clamped
    return fv


from pathlib import Path
from typing import Any, Optional

import frontmatter

from utils import (
    atomic_write_text,
    generate_bucket_id,
    sanitize_name,
    safe_path,
    now_iso,
    parse_bool,
    parse_iso_datetime,
)
from bucket_scoring import (
    calc_topic_score,
    calc_emotion_score,
    calc_time_score,
)
from ledger_mirror import LedgerMirror
from ledger_replay import LedgerReplayValidator
from projection_mirror import TraceCatalogProjection
from projection_sqlite import TraceSQLiteProjection
from projection_vector import TraceVectorProjectionManifest
from ombrebrain.policy.formal_invariants import FormalInvariantChecker

try:
    from bm25_index import BM25Index as _BM25Index
except ImportError:
    _BM25Index = None  # type: ignore

logger = logging.getLogger("ombre_brain.bucket")


_atomic_write_text = atomic_write_text  # Backward-compatible private alias.


# ============================================================
# 调参面板 / Tunable constants
# ------------------------------------------------------------
# rule.md §①：禁裸魔法数字。检索评分、时间涾漪、字段截断上限集中在这里。
# 修改这些数值 → 请同步跑 tests/regression 验证评分行为。
# ============================================================

# --- 默认元数据值（与 dehydrator/import_memory 保持一致）---
_DEFAULT_VALENCE = 0.5
_DEFAULT_AROUSAL = 0.3
_DEFAULT_IMPORTANCE = 5
_PINNED_IMPORTANCE = 10           # pinned/protected 桶 importance 锁定值
_DEFAULT_DOMAIN_NAME = "未分类"     # 未提供 domain 时的占位
ANCHOR_LIMIT_DEFAULT = 24         # 返修单一号改动五：anchor 上限默认值，config anchor.max_count 可覆盖
# v3 Commit A：seed 上限默认值，config seed.max_count 可覆盖。施工单已定案
# K/F/G 三家本期同用 ≤30（K 家原话）；不是 importance/pinned 的自动延伸，
# 是户主逐条圈定的独立上限。
SEED_LIMIT_DEFAULT = 30

# v3 Commit B：信号体系。
# citation_credit 同桶滚动窗口——设计定稿已定案的数字（"K 的窗口跨度"），
# 不是待回放的未定参数，故不做 config 项，跟 decay 模块里 _SHORT_TERM_DAYS
# 一类"已拍板的设计常数"同等对待。
_CITATION_CREDIT_WINDOW_HOURS = 48.0
# 反向匹配（近逐字 / 模糊语义候选）两条分界线：设计文档只给了"近逐字"和
# "模糊语义"两个定性描述，没给数字——这两个是本次施工需要落地才能跑起来的
# 未定参数，做成 config.reverse_match.* 可调项，不写死。初值理由：
#   near_verbatim_min=60——比 merge_threshold(75)低但不会离太远，只圈"确实
#     很像但没到该合并"的候选，不会把普通话题重叠也算进来。
#   fuzzy_review_min=40——低于这个基本认为不相关，不值得进人工队列。
_DEFAULT_REVERSE_MATCH_NEAR_VERBATIM_MIN = 60.0
_DEFAULT_REVERSE_MATCH_FUZZY_REVIEW_MIN = 40.0
# 负反馈 streak 适用范围：importance<6 且非 pinned/protected/permanent/anchor/seed。
_NEGATIVE_FEEDBACK_IMPORTANCE_MAX = 6

# --- 字段截断长度（避免 frontmatter 肨胀）---
_SOURCE_TOOL_MAX = 32
_GROW_BATCH_ID_MAX = 64
_WHY_REMEMBERED_MAX = 500
_TRIGGERED_BY_MAX = 64
_DEFAULT_MAX_BUCKET_BYTES = 50 * 1024
_MAX_TAGS = 64
_MAX_TAG_CHARS = 128
_MAX_DOMAINS = 16
_MAX_DOMAIN_CHARS = 128

# --- Miss：meaning / media（hold 的体验锚定扩展）---
# meaning 存储为 list[str]：同一条记忆可能在不同时刻被反复触动，每次 hold
# 传入的是新增的一条，追加到列表，不覆盖已有的（见 tools/_common.py merge_or_create）。
_MEANING_ITEM_MAX = 2000        # 单条 meaning 的长度上限
_MEANING_LIST_MAX_ITEMS = 50    # 一个桶最多累积多少条 meaning
_MEDIA_MAX_ITEMS = 20           # 单条记忆最多关联多少个 media 引用
_MEDIA_PATH_MAX = 500
_MEDIA_TITLE_MAX = 200
_MEDIA_TYPE_MAX = 32
_MEDIA_NOTE_MAX = 500

# create(lifecycle=...) 收哪几格
_LIFECYCLE_FIELDS = {
    "plan": ("status", "change_log", "related_bucket"),
    "letter": ("author", "user_name", "title", "letter_date"),
    "i": ("dont_surface",),
}
# 强信号只有这三种（见 record_strong_signal）
_STRONG_SIGNAL_KINDS = ("hold_append", "meaning_append", "citation_credit")

_METADATA_TEXT_LIMITS = {
    "status": 32,
    "type": 32,
    "resolution_reason": 500,
    "resolved_by": 128,
    "related_bucket": 128,
    "author": 120,
    "user_name": 120,
    "title": 120,
    "letter_date": 64,
    # U-1 第 3 条：信件时间锁四件套
    "lock_type": 16,
    "unlock_date": 64,
    "locked_by": 16,
    "writer_name": 120,
    "why_remembered": _WHY_REMEMBERED_MAX,
    "triggered_by": _TRIGGERED_BY_MAX,
    "source_tool": _SOURCE_TOOL_MAX,
    "grow_batch_id": _GROW_BATCH_ID_MAX,
    "last_merged_by": _SOURCE_TOOL_MAX,
    "_pre_anchor_source_tool": _SOURCE_TOOL_MAX,
}

# --- _time_ripple：时间涾漪 ---
_RIPPLE_HOURS = 48.0       # ±该小时内的桶被轻微唤醒
_RIPPLE_MAX_BUCKETS = 5    # 一次 touch 最多唤醒几个邻居（有界 I/O）
_RIPPLE_BOOST = 0.3        # 唤醒时 activation_count 增量

# --- search 评分 ---
_VECTOR_TOPK = 50          # embedding 预取 top_k（仅作 semantic 分源，不窄化候选集）
_DEFAULT_PASS_SCORE = 38       # 搜得到的最低分（0~100，不含时间和重要度）
_VECTOR_RECALL_THRESHOLD = 0.65  # 纯语义候选进入结果池的最低余弦相似度
_RESOLVED_RANK_PENALTY = 0.3   # 只在并桶那条道上打折，新东西才不会并进已结案的桶；搜东西不打折
_TIE_WIDTH = 1.0               # 相关性相差不到这么多分算同分，同分才看重要度、再看新旧
# 多词检索的加分 = 上限 × 对上的词占这句话多少^share × 合起来有多指向这一条^pointing（都是 0~1）
_WORDS_BONUS = 25.0
_WORDS_SHARE_POWER = 1.0       # 0.5 = 开平方：长句子里只对上一个少见词也能多加些
_WORDS_POINTING_POWER = 2.0
# 语义保底（只在搜东西时用，并桶判断不用）：语义排前几、且语义分到了这条线的，一定搜得到，
# 并按超出起点多少加分。线是绝对的，库里没有的时候照样空手。这几个数只对现在这个向量模型成立，
# 换模型要重新量：bge-m3 下库里没有的问法语义第一最高 0.56，该搜到的最低 0.58。
_SEMANTIC_LIFT_TOP = 3
_SEMANTIC_LIFT_FLOOR = 0.57
_SEMANTIC_LIFT_FROM = 0.54
_SEMANTIC_LIFT_RATE = 120.0    # 语义每高 0.01 加 1.2 分
_DEDICATED_TYPES = ("feel", "plan", "letter")  # 有自己的入口，不占语义前几名的位子
_LITERAL_MATCH_BONUS = 40.0    # 查询串原样命中 name/tags/domain/正文时的召回加分（修短查询召回）

# topic/emotion/time 三个评分维度的纯函数 + 权重常量已拆到
# bucket_scoring.py（search() 和 _calc_*_score 兼容 wrapper 都从那边导入）。


def derive_provenance_edges(citation_events: list[dict]) -> list[dict]:
    """把 citation_event 流聚合成 (source,target,location) 幂等边。

    v3 Commit B：provenance edge 不单独持久化——同一个 (source,target,
    location) 出现 N 次，聚合结果就是 event_count=N 的一条边，first_seen/
    last_seen 取最早/最晚——纯函数，天然幂等，不会跟事件日志本身漂移。
    ISO 8601 时间戳按字符串比较等价于按时间比较，不需要先解析。

    不做什么：不判定这条边"该不该"存在（citation_event 已经决定了），
    不做任何 I/O。
    """
    edges: dict[tuple, dict] = {}
    for event in citation_events:
        payload = event.get("payload") or {}
        key = (
            str(payload.get("source", "")),
            str(payload.get("target", "")),
            str(payload.get("location", "")),
        )
        at = str(payload.get("at") or "")
        edge = edges.get(key)
        if edge is None:
            edges[key] = {
                "source": key[0], "target": key[1], "location": key[2],
                "first_seen": at, "last_seen": at, "event_count": 1,
            }
            continue
        edge["event_count"] += 1
        if at and (not edge["first_seen"] or at < edge["first_seen"]):
            edge["first_seen"] = at
        if at and (not edge["last_seen"] or at > edge["last_seen"]):
            edge["last_seen"] = at
    return list(edges.values())


# v3 Commit D：supersede 四类型（设计定稿已定案，不复议）。
SUPERSEDE_TYPES = frozenset({"contradiction", "state_transition", "plan_completed", "plan_abandoned"})

_SUPERSEDE_TYPE_LABELS = {
    "contradiction": "被推翻",
    "state_transition": "状态已变化",
    "plan_completed": "计划已完成",
    "plan_abandoned": "计划已放弃",
}

# catalog_line()/render_stored_bucket()（tools/breath/_verbatim.py）渲染桶
# 正文时统一用这个字面格式标出 bucket_id；legacy migration 扫的也是它。
_BUCKET_ID_MARKER_TEMPLATE = "[bucket_id:{}]"


def find_marker_line(text: str, bucket_id: str) -> int | None:
    """在文本里找字面 [bucket_id:xxx] 标记第一次出现的行号（1-indexed）。

    v3 Commit D 两级精度的"段"级锚点：这个标记是 catalog_line()/
    render_stored_bucket() 渲染桶正文时已经在用的现成格式（人工把渲染结果
    复制进 files/*.md 时最容易留下的痕迹），扫描成本是纯字符串查找，不需要
    发明新的段落/句子寻址基础设施（那是三期 claim/span 粒度的范围）。

    找不到返回 None——调用方据此判断走"段"级还是退化到"引用行为"级
    （诚实条款承认的当前颗粒度上限）。
    """
    marker = _BUCKET_ID_MARKER_TEMPLATE.format(bucket_id)
    for i, line in enumerate((text or "").splitlines(), start=1):
        if marker in line:
            return i
    return None


def format_staleness_warning(entries: list[dict]) -> str:
    """把 derived_freshness sidecar 条目格式化成警示文案。

    两级精度都精确到"哪一次引用/哪一行"，不做整份文档级模糊警示（红线，
    对两级精度都生效）：
    - precision="paragraph"：location 形如 "line:N"，文案点名第 N 行。
    - precision="citation"：退化到"本处曾通过 XX 引用"，location 是
      Commit B 记录的引用行为标签（hold/trace/grow/file_save 等）。

    字段语义：stale_by = 本处引用的、现已过期的旧事实桶 id（"引用了哪个
    现在该被核实的东西"）；replaced_by = 取代它的新事实桶 id（"该去看
    哪条新的"）。文案里两个 id 都要点名，不能只写一个——只写 stale_by
    会让"被 X 取代"读反（X 其实是被取代的那个，不是取代者）。
    """
    if not entries:
        return ""
    lines = []
    for e in entries:
        supersede_type = e.get("supersede_type") or ""
        label = _SUPERSEDE_TYPE_LABELS.get(supersede_type, supersede_type or "已变化")
        stale_by = e.get("stale_by", "?")
        replaced_by = e.get("replaced_by", "?")
        location = str(e.get("location") or "")
        if e.get("precision") == "paragraph" and location.startswith("line:"):
            where = f"第 {location[len('line:'):]} 行"
        else:
            where = f"本处（曾通过 {location or '未知引用位置'} 引用）"
        lines.append(
            f"⚠️ {where}引用的 [bucket_id:{stale_by}] 已{label}，"
            f"已被 [bucket_id:{replaced_by}] 取代，建议核对是否仍然准确。"
        )
    return "\n".join(lines)


def _clamp01(value, default: float) -> float:
    """将任意输入钳制到 [0.0, 1.0]；失败返回 default。

    专门处理身体里散落的 ``max(0.0, min(1.0, float(x)))`` 样板
    （model_valence / weight / bucket_type_defaults.weight 等）。
    哲学 valence/arousal 请走 _clamp_unit，那个会 push OB-W002。
    这个 helper 静默钳制，适用于“调用方保证范围、充其量充个防”的场景。
    """
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(numeric):
        return default
    return max(0.0, min(1.0, numeric))


class BucketManager:
    """
    Memory bucket manager — entry point for all bucket CRUD operations.
    Buckets are stored as Markdown files with YAML frontmatter for metadata
    and body for content. Natively compatible with Obsidian browsing/editing.
    记忆桶管理器 —— 所有桶的 CRUD 操作入口。
    桶以 Markdown 文件存储，YAML frontmatter 存元数据，正文存内容。
    天然兼容 Obsidian 直接浏览和编辑。
    """

    def __init__(self, config: dict, embedding_engine=None, v3_runtime=None):
        # iter 1.9 G: 保留原始 config 引用，让 create() 能读 bucket_type_defaults
        # Keep raw config so create() can look up bucket_type_defaults at write time.
        self.config = config
        self.v3_runtime = v3_runtime
        # --- Read storage paths from config / 从配置中读取存储路径 ---
        self.base_dir = config["buckets_dir"]
        self.permanent_dir = os.path.join(self.base_dir, "permanent")
        self.dynamic_dir = os.path.join(self.base_dir, "dynamic")
        self.archive_dir = os.path.join(self.base_dir, "archive")
        self.feel_dir = os.path.join(self.base_dir, "feel")
        self.plan_dir = os.path.join(self.base_dir, "plans")
        self.letter_dir = os.path.join(self.base_dir, "letters")
        # 过线分：文字 + 语义 + 关键词 + 情绪，不含时间和重要度（见 search() 里的说明）。
        # 老配置里的 matching.fuzzy_threshold 是含时间和触碰分的旧线，量纲不同，不再读。
        self.pass_score = config.get("matching", {}).get("pass_score", _DEFAULT_PASS_SCORE)
        self.max_results = config.get("matching", {}).get("max_results", 5)
        self.words_bonus = self._matching_number("words_bonus", _WORDS_BONUS, high=100.0)
        self.words_share_power = self._matching_number("words_share_power", _WORDS_SHARE_POWER)
        self.words_pointing_power = self._matching_number("words_pointing_power", _WORDS_POINTING_POWER)
        self.semantic_lift_floor = self._matching_number("semantic_lift_floor", _SEMANTIC_LIFT_FLOOR, high=1.0)
        self.semantic_lift_from = self._matching_number("semantic_lift_from", _SEMANTIC_LIFT_FROM, high=1.0)
        self.semantic_lift_rate = self._matching_number("semantic_lift_rate", _SEMANTIC_LIFT_RATE, high=1000.0)

        # 返修单一号改动五：anchor 上限从硬编码改为可配置。实例属性覆盖下面
        # 类属性 ANCHOR_LIMIT 的默认值 24；config 没配就还是 24，行为不变。
        self.ANCHOR_LIMIT = int(config.get("anchor", {}).get("max_count", ANCHOR_LIMIT_DEFAULT))
        # v3 Commit A：seed 上限，同一套 config.<field>.max_count 约定。
        self.SEED_LIMIT = int(config.get("seed", {}).get("max_count", SEED_LIMIT_DEFAULT))

        # --- Wikilink config / 双链配置 ---
        wikilink_cfg = config.get("wikilink", {})
        self.wikilink_enabled = wikilink_cfg.get("enabled", True)
        self.wikilink_use_tags = wikilink_cfg.get("use_tags", False)
        self.wikilink_use_domain = wikilink_cfg.get("use_domain", True)
        self.wikilink_use_auto_keywords = wikilink_cfg.get("use_auto_keywords", True)
        self.wikilink_auto_top_k = wikilink_cfg.get("auto_top_k", 8)
        self.wikilink_min_len = wikilink_cfg.get("min_keyword_len", 2)
        self.wikilink_exclude_keywords = set(wikilink_cfg.get("exclude_keywords", []))
        self.wikilink_stopwords = {
            "的", "了", "在", "是", "我", "有", "和", "就", "不", "人",
            "都", "一个", "上", "也", "很", "到", "说", "要", "去",
            "你", "会", "着", "没有", "看", "好", "自己", "这", "他", "她",
            "我们", "你们", "他们", "然后", "今天", "昨天", "明天", "一下",
            "the", "and", "for", "are", "but", "not", "you", "all", "can",
            "had", "her", "was", "one", "our", "out", "has", "have", "with",
            "this", "that", "from", "they", "been", "said", "will", "each",
        }
        self.wikilink_stopwords |= {w.lower() for w in self.wikilink_exclude_keywords}

        # --- Search scoring weights / 检索权重配置 ---
        scoring = config.get("scoring_weights", {})
        self.w_topic = scoring.get("topic_relevance", 4.0)
        self.w_emotion = scoring.get("emotion_resonance", 2.0)
        self.w_time = scoring.get("time_proximity", 1.5)
        self.w_importance = scoring.get("importance", 1.0)
        self.content_weight = scoring.get("content_weight", 1.0)  # body×1, per spec
        # iter 2.1: semantic 维度
        # semantic: embedding 余弦相似度（仅 embedding 启用时生效）
        self.w_semantic = scoring.get("semantic_weight", 2.5)
        # BM25: TF-IDF 加权关键词匹配（rank_bm25+jieba，软依赖）
        self.w_bm25 = scoring.get("bm25_weight", 1.5)

        # --- Optional embedding engine for pre-filtering / 可选 embedding 引擎，用于预筛候选集 ---
        self.embedding_engine = embedding_engine
        self.embedding_outbox = None
        # 衰减修订 v1:她来过的日子(记忆按它变老),和默认浮现翻页翻到哪了。
        self.visit_clock = VisitClock(self.base_dir)
        self.surface_state = SurfaceState(self.base_dir)
        ledger_path = config.get("ledger_path") or os.path.join(
            self.base_dir, "_ledger", "events.jsonl"
        )
        self.ledger_mirror = LedgerMirror(ledger_path)
        # v3 Commit B：citation_event / citation_credit / StrongSignal /
        # FuzzyReviewQueued 独立于桶变更 ledger 的一份 append-only 日志——
        # 语义不同（"哪条记忆影响了这次输出"，不是"哪个字段被改了"），混进
        # events.jsonl 会让两种查询互相污染。provenance edge 不单独持久化，
        # 是 derive_provenance_edges() 对这份日志的只读聚合。
        citation_ledger_path = config.get("citation_ledger_path") or os.path.join(
            self.base_dir, "_ledger", "citations.jsonl"
        )
        self.citation_ledger = LedgerMirror(citation_ledger_path)
        reverse_match_cfg = config.get("reverse_match", {})
        self.reverse_match_near_verbatim_min = reverse_match_cfg.get(
            "near_verbatim_min", _DEFAULT_REVERSE_MATCH_NEAR_VERBATIM_MIN
        )
        self.reverse_match_fuzzy_review_min = reverse_match_cfg.get(
            "fuzzy_review_min", _DEFAULT_REVERSE_MATCH_FUZZY_REVIEW_MIN
        )

        # BM25 稀疏索引（写操作后脏标记，search() 时懒重建）
        self._bm25: "_BM25Index | None" = _BM25Index() if _BM25Index is not None else None
        self._bm25_dirty: bool = True
        self._bm25_rebuilding: bool = False  # Avoid concurrent duplicate rebuilds.
        self._bm25_task: "asyncio.Task | None" = None

        # Active-bucket cache and its on-disk fingerprint are invalidated after writes.
        self._active_cache: "list[dict] | None" = None
        self._active_file_state: dict[str, tuple[int, int]] = {}
        self._active_cache_lock = asyncio.Lock()

        # P0-5 5-D: per-bucket update() lock. update() reads a full frontmatter
        # snapshot, mutates fields in memory across a couple of `await` points
        # (count_anchors/count_seeds), then writes the whole snapshot back —
        # two concurrent update() calls on the SAME bucket can interleave in
        # that window, and whichever writes last silently discards the other's
        # field changes. Locking per bucket_id (not one global lock) serializes
        # only same-bucket updates; unrelated buckets still update concurrently.
        # Deliberately not cleaned up as buckets stop being updated — reclaiming
        # a per-key asyncio.Lock() safely while a waiter might already be queued
        # on it is a real correctness hazard, and the growth here is bounded by
        # "distinct buckets ever updated," not request volume. Single-process
        # only (see 5-C's multi-worker note) — a multi-worker deployment would
        # need file-level locking or a real CAS instead.
        self._update_locks: dict[str, asyncio.Lock] = {}
        # 负反馈计数的先后：每次召回领一个号，清零时记下当时发到几号。后台晚到的
        # 旧召回号更小，不会盖掉清零。只活在进程里——后台任务也只活在进程里。
        self._recall_seq = 0
        self._streak_cleared_at: dict[str, int] = {}
        storage_cfg = config.get("storage", {}) or {}
        try:
            self.external_change_poll_seconds = max(
                0.0, float(storage_cfg.get("external_change_poll_seconds", 1.0))
            )
        except (TypeError, ValueError):
            self.external_change_poll_seconds = 1.0
        self._last_file_state_check = 0.0
        self._external_changes_detected = 0
        self._last_external_change = ""

    def attach_v3_runtime(self, runtime) -> None:
        self.v3_runtime = runtime

    def attach_embedding_outbox(self, outbox) -> None:
        """Attach the durable derived-index queue after both objects exist."""
        self.embedding_outbox = outbox

    def _record_v3_bucket_event(
        self,
        action: str,
        bucket_id: str,
        bucket_type: str,
        content: str,
        metadata: dict | None,
    ) -> None:
        runtime = getattr(self, "v3_runtime", None)
        recorder = getattr(runtime, "record_bucket_event", None)
        if not callable(recorder):
            return
        try:
            recorder(
                action=action,
                bucket_id=bucket_id,
                bucket_type=bucket_type,
                content=content,
                metadata=metadata or {},
            )
        except Exception as exc:
            logger.warning(f"v3 bucket event record failed for {action}:{bucket_id}: {exc}")

    def _record_ledger_event(
        self,
        event_type: str,
        bucket_id: str,
        bucket_type: str,
        content: str,
        metadata: dict | None,
        extra_payload: dict | None = None,
    ) -> None:
        payload = dict(metadata or {})
        if extra_payload:
            payload.update(extra_payload)
        try:
            self.ledger_mirror.append_event(
                event_type=event_type,
                trace_id=bucket_id,
                trace_kind=bucket_type,
                payload=payload,
                body=content,
            )
        except Exception as exc:
            logger.warning(f"ledger mirror record failed for {event_type}:{bucket_id}: {exc}")

    def ledger_integrity_report(self) -> dict:
        """Return a read-only integrity report for the Phase 1 ledger mirror."""
        report = self.ledger_mirror.verify_integrity()
        events = list(self.ledger_mirror.iter_events())
        projection = TraceCatalogProjection()
        projection.rebuild(events)
        report["trace_catalog_projection"] = projection.to_report(
            source_latest_seq=int(report.get("latest_seq", 0) or 0)
        )
        sqlite_projection_path = os.path.join(
            self.base_dir, "_ledger", "projections", "trace_catalog.sqlite3"
        )
        try:
            sqlite_projection = TraceSQLiteProjection(sqlite_projection_path)
            sqlite_projection.rebuild(events)
            report["sqlite_projection"] = sqlite_projection.to_report(
                source_latest_seq=int(report.get("latest_seq", 0) or 0)
            )
        except Exception as exc:
            report["sqlite_projection"] = {
                "projection_name": "trace_catalog_sqlite",
                "projection_role": "shadow",
                "canonical": False,
                "path": sqlite_projection_path,
                "ok": False,
                "error_type": type(exc).__name__,
                "error_message": str(exc)[:240],
            }
        vector_projection_path = getattr(
            self.embedding_engine,
            "db_path",
            os.path.join(self.base_dir, "embeddings.db"),
        )
        try:
            vector_projection = TraceVectorProjectionManifest(vector_projection_path)
            report["vector_projection"] = vector_projection.rebuild(events)
        except Exception as exc:
            report["vector_projection"] = {
                "projection_name": "trace_vector_manifest",
                "projection_role": "shadow",
                "canonical": False,
                "path": str(vector_projection_path),
                "ok": False,
                "error_type": type(exc).__name__,
                "error_message": str(exc)[:240],
            }
        try:
            report["formal_invariants"] = FormalInvariantChecker.default().evaluate_ledger(events).to_dict()
        except Exception as exc:
            report["formal_invariants"] = {
                "projection_name": "formal_invariants",
                "projection_role": "shadow",
                "canonical": False,
                "ok": False,
                "error_type": type(exc).__name__,
                "error_message": str(exc)[:240],
            }
        report["replay"] = LedgerReplayValidator.default().validate(events)
        return report

    # ---------------------------------------------------------
    # Internal helpers【代码多复用、不作为公共 API】
    # 内部工具：目录遍历 / 主域路径 / 装入与开销完全一致于原原本
    # ---------------------------------------------------------
    @property
    def _active_dirs(self) -> list[str]:
        """不含 archive 的活跃桶目录（list_all/_collect_all_tags/查找均使用）。。。顺序不可随意调整：feel/plan/letter 在 dynamic 之后是为了与原代码扫描顺序保持一致。"""
        return [self.permanent_dir, self.dynamic_dir,
                self.feel_dir, self.plan_dir, self.letter_dir]

    def _iter_md_files(self, dirs: list[str]):
        """递归遍历多个目录下的 *.md，yield (root, filename, full_path)。

        原本中 5 处 ``for root, _, files in os.walk(…): for f in files: if not f.endswith('.md'): continue`` 同表现。。。
        这里不加任何过滤逻辑，调用方自己判断是否跳过。
        """
        for dir_path in dirs:
            if not os.path.exists(dir_path):
                continue
            for root, _, files in os.walk(dir_path):
                for fname in files:
                    if not fname.endswith(".md"):
                        continue
                    yield root, fname, os.path.join(root, fname)

    @staticmethod
    def _primary_domain(domain: list[str] | None) -> str:
        """取 domain[0] 作为主域子目录名，空/缺失 → 默认 ``未分类``。

        在 create / _move_bucket / archive 三处使用。sanitize_name 后才能当路径用。
        """
        return sanitize_name(domain[0]) if domain else _DEFAULT_DOMAIN_NAME

    def _max_bucket_bytes(self) -> int:
        raw = (self.config.get("limits") or {}).get(
            "max_bucket_bytes", _DEFAULT_MAX_BUCKET_BYTES
        )
        try:
            value = int(raw)
        except (TypeError, ValueError, OverflowError):
            return _DEFAULT_MAX_BUCKET_BYTES
        return value if value >= 0 else _DEFAULT_MAX_BUCKET_BYTES

    def _validate_bucket_content(self, content: str) -> None:
        cap = self._max_bucket_bytes()
        if cap <= 0:
            return
        size = len(content.encode("utf-8"))
        if size > cap:
            raise ValueError(
                f"内容过大（{size / 1024:.1f} KB > 上限 {cap / 1024:.0f} KB）。"
                "请拆分后存入，或调整 config.limits.max_bucket_bytes。"
            )

    @classmethod
    def _normalize_metadata_list(
        cls,
        values,
        *,
        max_items: int,
        max_chars: int,
    ) -> list[str]:
        if values is None:
            return []
        if isinstance(values, str):
            values = [values]
        elif not isinstance(values, (list, tuple, set)):
            values = [values]
        normalized: list[str] = []
        for value in values:
            text = cls._sanitize_text(str(value)).strip()[:max_chars]
            if text and text not in normalized:
                normalized.append(text)
            if len(normalized) >= max_items:
                break
        return normalized

    @classmethod
    def _normalize_meaning_item(cls, text) -> str:
        """裁剪单条 meaning 文本；不是摘要，只做长度上限保护。"""
        if not text:
            return ""
        return cls._sanitize_text(str(text)).strip()[:_MEANING_ITEM_MAX]

    @classmethod
    def _normalize_meaning_list(cls, values) -> list[str]:
        """整体替换用：逐条裁剪 + 丢空条目 + 裁总数上限。

        不去重：同一句话在不同时刻写下也是信息，去重会抹掉这个时间差。
        """
        if not values:
            return []
        if isinstance(values, str):
            values = [values]
        normalized: list[str] = []
        for v in values:
            item = cls._normalize_meaning_item(v)
            if item:
                normalized.append(item)
            if len(normalized) >= _MEANING_LIST_MAX_ITEMS:
                break
        return normalized

    @classmethod
    def _normalize_media(cls, media) -> list[dict]:
        """校验/裁剪 media 引用列表。path 是唯一必填项，其余字段可选透传。

        系统不解析、不存储、不迁移文件本身，只保存不透明的引用字符串。
        """
        if not media:
            return []
        if not isinstance(media, list):
            media = [media]
        normalized: list[dict] = []
        for item in media:
            if not isinstance(item, dict):
                continue
            path = cls._sanitize_text(str(item.get("path") or "")).strip()[:_MEDIA_PATH_MAX]
            if not path:
                continue
            entry: dict = {"path": path}
            title = item.get("title")
            if title:
                entry["title"] = cls._sanitize_text(str(title)).strip()[:_MEDIA_TITLE_MAX]
            media_type = item.get("type")
            if media_type:
                entry["type"] = cls._sanitize_text(str(media_type)).strip()[:_MEDIA_TYPE_MAX]
            note = item.get("note")
            if note:
                entry["note"] = cls._sanitize_text(str(note)).strip()[:_MEDIA_NOTE_MAX]
            normalized.append(entry)
            if len(normalized) >= _MEDIA_MAX_ITEMS:
                break
        return normalized

    # ---------------------------------------------------------
    # Internal: keep embedding index in sync with markdown storage
    # 内部：保证向量索引与 markdown 存储层一致
    # ---------------------------------------------------------
    async def _sync_embedding(self, bucket_id: str, content: str) -> bool:
        """Best-effort inline indexing for runtimes without a queue worker."""
        if not self.embedding_engine or not getattr(self.embedding_engine, "enabled", False):
            return False
        if not content or not content.strip():
            return True
        return bool(
            await self.embedding_engine.generate_and_store(bucket_id, content)
        )

    async def _sync_meaning_embedding(self, bucket_id: str, meaning_list: list[str]) -> None:
        """Best-effort: embed the most recent meaning entry, separate from content.

        取列表最后一条：最新的感受通常最贴近当前语境。没有专门的 outbox/重试
        队列——meaning 向量失败不影响记忆本身已经落盘，稍后可通过再次
        hold/trace 追加新 meaning 时重新尝试。
        """
        if not meaning_list:
            return
        engine = self.embedding_engine
        if not engine or not getattr(engine, "enabled", False):
            return
        store_meaning = getattr(engine, "generate_and_store_meaning", None)
        if not callable(store_meaning):
            return
        try:
            await store_meaning(bucket_id, meaning_list[-1])
        except Exception as exc:
            logger.warning(f"meaning embedding failed for {bucket_id}: {exc}")

    async def _index_after_write(self, bucket_id: str, content: str) -> None:
        """Queue derived indexing after Markdown is safely on disk.

        The server runtime starts a durable outbox worker, so this returns
        without waiting for network I/O.  Standalone/stdio users still get one
        inline attempt; failures remain queued for a later managed startup.
        """
        outbox = self.embedding_outbox
        queued = False
        if outbox is not None:
            try:
                queued = bool(outbox.enqueue(bucket_id, content))
            except Exception as exc:
                logger.error(
                    "Failed to persist embedding outbox item for %s: %s",
                    bucket_id,
                    exc,
                )
            if queued and getattr(outbox, "running", False):
                return

        try:
            indexed = await self._sync_embedding(bucket_id, content)
        except Exception as exc:
            indexed = False
            logger.warning(
                "Inline embedding attempt failed; memory remains queued / "
                "同步向量尝试失败，记忆已保留待后台重试: %s: %s",
                bucket_id,
                exc,
            )
        if indexed and outbox is not None:
            try:
                outbox.discard(bucket_id)
            except Exception:
                logger.warning("Failed to acknowledge embedding outbox item: %s", bucket_id)
        elif not indexed:
            logger.warning(
                "Memory saved without vector; pending retry / 记忆已落盘，向量待重试: %s",
                bucket_id,
            )

    def _invalidate_bm25(self) -> None:
        """写操作后调用：标记 BM25 需重建 + 清活跃桶缓存（集合已变，缓存作废）。

        名字沿用历史（各写路径已在调它），实际是「集合变更」的统一失效钩子。
        """
        self._bm25_dirty = True
        self._active_cache = None
        self._active_file_state = {}
        self._last_file_state_check = 0.0

    def _cache_bump(
        self,
        bucket_id: str,
        *,
        last_active=None,
        activation_count=None,
        file_path: str = "",
    ) -> None:
        """touch/ripple 只改了某桶的激活字段（集合没变）→ 就地更新缓存，不清整表。"""
        if self._active_cache is None:
            return
        for b in self._active_cache:
            if b.get("id") == bucket_id:
                m = b.get("metadata")
                if isinstance(m, dict):
                    if last_active is not None:
                        m["last_active"] = last_active
                    if activation_count is not None:
                        m["activation_count"] = activation_count
                break
        if file_path:
            self._refresh_cached_file_state(file_path)

    def _refresh_cached_file_state(self, file_path: str) -> None:
        """Acknowledge an internal in-place write without invalidating the cache."""
        if self._active_cache is None:
            return
        normalized = os.path.normcase(os.path.abspath(file_path))
        try:
            stat = os.stat(file_path)
            self._active_file_state[normalized] = (stat.st_mtime_ns, stat.st_size)
        except OSError:
            self._active_file_state.pop(normalized, None)
        self._last_file_state_check = time.monotonic()

    def _scan_active_file_state(self) -> dict[str, tuple[int, int]]:
        """Return a cheap metadata fingerprint for every active Markdown file."""
        state: dict[str, tuple[int, int]] = {}
        for _root, _fname, file_path in self._iter_md_files(self._active_dirs):
            try:
                stat = os.stat(file_path)
            except OSError:
                continue
            state[os.path.normcase(os.path.abspath(file_path))] = (
                stat.st_mtime_ns,
                stat.st_size,
            )
        return state

    def external_change_status(self) -> dict[str, Any]:
        return {
            "poll_seconds": self.external_change_poll_seconds,
            "detected": self._external_changes_detected,
            "last_detected": self._last_external_change,
            "cached_files": len(self._active_file_state),
        }

    def _reconcile_external_changes(
        self,
        previous: list[dict],
        current: list[dict],
    ) -> None:
        """Propagate externally-created/edited/deleted Markdown to derived state."""
        old_by_id = {str(bucket.get("id") or ""): bucket for bucket in previous}
        new_by_id = {str(bucket.get("id") or ""): bucket for bucket in current}
        old_by_id.pop("", None)
        new_by_id.pop("", None)

        added_ids = set(new_by_id) - set(old_by_id)
        removed_ids = set(old_by_id) - set(new_by_id)
        content_changed_ids = {
            bucket_id
            for bucket_id in set(old_by_id) & set(new_by_id)
            if str(old_by_id[bucket_id].get("content") or "")
            != str(new_by_id[bucket_id].get("content") or "")
        }
        updated_ids = {
            bucket_id
            for bucket_id in set(old_by_id) & set(new_by_id)
            if bucket_id in content_changed_ids
            or (old_by_id[bucket_id].get("metadata") or {})
            != (new_by_id[bucket_id].get("metadata") or {})
        }

        outbox = self.embedding_outbox
        if outbox is not None:
            for bucket_id in sorted(added_ids | content_changed_ids):
                try:
                    outbox.enqueue(
                        bucket_id,
                        str(new_by_id[bucket_id].get("content") or ""),
                    )
                except Exception as exc:
                    logger.warning(
                        "external edit embedding enqueue failed for %s: %s",
                        bucket_id,
                        exc,
                    )
            for bucket_id in sorted(removed_ids):
                try:
                    outbox.discard(bucket_id)
                except Exception:
                    pass

        for bucket_id in sorted(removed_ids):
            # Moving a file to archive is not physical deletion; keep its
            # derived vector. Only remove the index when the ID vanished from
            # every managed directory.
            if self._find_bucket_file(bucket_id) is not None:
                continue
            if self.embedding_engine is not None:
                try:
                    self.embedding_engine.delete_embedding(bucket_id)
                except Exception as exc:
                    logger.warning(
                        "external delete embedding cleanup failed for %s: %s",
                        bucket_id,
                        exc,
                    )

        for bucket_id in sorted(added_ids):
            bucket = new_by_id[bucket_id]
            self._record_v3_bucket_event(
                "external_create",
                bucket_id,
                str((bucket.get("metadata") or {}).get("type") or "dynamic"),
                str(bucket.get("content") or ""),
                dict(bucket.get("metadata") or {}),
            )
        for bucket_id in sorted(updated_ids):
            bucket = new_by_id[bucket_id]
            self._record_v3_bucket_event(
                "external_update",
                bucket_id,
                str((bucket.get("metadata") or {}).get("type") or "dynamic"),
                str(bucket.get("content") or ""),
                dict(bucket.get("metadata") or {}),
            )
        for bucket_id in sorted(removed_ids):
            bucket = old_by_id[bucket_id]
            self._record_v3_bucket_event(
                "external_delete",
                bucket_id,
                str((bucket.get("metadata") or {}).get("type") or "dynamic"),
                str(bucket.get("content") or ""),
                dict(bucket.get("metadata") or {}),
            )

        logger.info(
            "External vault change reconciled / 外部记忆文件变更已对账: "
            "added=%s changed=%s removed=%s",
            len(added_ids),
            len(updated_ids),
            len(removed_ids),
        )

    def _build_bm25_index(self, buckets: list):
        """在线程里构建一个**全新**的 BM25 索引并返回（性能 P4：jieba 全库分词很慢）。"""
        idx = _BM25Index()  # type: ignore[operator]
        idx.build(buckets)
        return idx

    async def _rebuild_bm25_async(self, buckets: list) -> None:
        """后台重建 BM25：to_thread 里建新索引，建好原子换入 self._bm25，不阻塞事件循环。"""
        try:
            fresh = await asyncio.to_thread(self._build_bm25_index, buckets)
            self._bm25 = fresh          # 原子替换（单次赋值）
            self._bm25_dirty = False
        except Exception as e:
            logger.warning(f"[bm25] 后台重建失败，保留旧索引: {e}")
        finally:
            self._bm25_rebuilding = False

    # ---------------------------------------------------------
    # Create a new bucket
    # 创建新桶
    # Write content and metadata into a .md file
    # 将内容和元数据写入一个 .md 文件
    # ---------------------------------------------------------
    async def create(
        self,
        content: str,
        tags: Optional[list[str]] = None,
        importance: int = 5,
        domain: Optional[list[str]] = None,
        valence: float = 0.5,
        arousal: float = 0.3,
        bucket_type: str = "dynamic",
        name: Optional[str] = None,
        pinned: bool = False,
        protected: bool = False,
        why_remembered: str = "",
        triggered_by: str = "",
        weight: Optional[float] = None,
        source_tool: str = "",
        grow_batch_id: str = "",
        bucket_id_override: str = "",
        allow_embedding_fallback: bool = False,
        meaning: str = "",
        media: Optional[list[dict]] = None,
        test_data: bool = False,
        lock_type: str = "",
        unlock_date: Optional[str] = None,
        locked_by: str = "",
        writer_name: str = "",
        lifecycle: Optional[dict] = None,
    ) -> str:
        """
        Create a new memory bucket, return bucket ID.
        创建一个新的记忆桶，返回桶 ID。

        pinned/protected=True: bucket won't be merged, decayed, or have importance changed.
        Importance is locked to 10 for pinned/protected buckets.
        pinned/protected 桶不参与合并与衰减，importance 强制锁定为 10。

        iter 2.0 来源追踪：
        - source_tool: "hold" | "grow" — 记录由哪个工具创建。feel 走 hold 分支，
          所以 feel 桶 source_tool="hold"，依靠 bucket_type 区分。
        - grow_batch_id: 同一次 grow 调用拆出的所有桶共享同一个 batch_id，
          dashboard 可按 batch 聚合显示。
        - bucket_id_override: 调用方提供的可读 id（如 feel 的
          ``feel_202605011423_V085``）。如果与已有桶冲突，自动追加秒级后缀。
          为空 → 走默认 ``generate_bucket_id()``（12 位 hex）。
        - lifecycle: plan / letter / i 自己的那几格（_LIFECYCLE_FIELDS），和正文同一次落盘。
          从前是先建桶再补，补的那步失败了回执照样说写了。
        """
        # ``allow_embedding_fallback`` is retained for API compatibility.
        # All memory types now write first; embedding is a derived index.

        # F-04: 清洗 content / tags / name 中的危险控制字符和双向覆写符
        content = self._sanitize_text(content)
        self._validate_bucket_content(content)
        if name:
            name = self._sanitize_text(name)

        # --- iter 2.0: 允许调用方提供可读 bucket_id（feel 分钟级命名等）---
        # 冲突时追加 ``_<ss>``（秒），再冲突追加 ``_<2hex>`` 随机后缀，
        # 兜底用纯 UUID，保证不会无限循环。
        if bucket_id_override:
            candidate = sanitize_name(bucket_id_override) or generate_bucket_id()
            bucket_id = candidate
            if self._find_bucket_file(bucket_id):
                ss = datetime.now().strftime("%S")
                bucket_id = f"{candidate}_{ss}"
                tries = 0
                while self._find_bucket_file(bucket_id) and tries < 5:
                    bucket_id = f"{candidate}_{uuid.uuid4().hex[:2]}"
                    tries += 1
                if self._find_bucket_file(bucket_id):
                    logger.warning(
                        f"bucket_id_override '{candidate}' 反复冲突，回落到随机 id"
                    )
                    bucket_id = generate_bucket_id()
        else:
            bucket_id = generate_bucket_id()
        # 桶名 = "YYYY-MM-DD HH-MM-SS [LLM生成的标题]"，无标题时仅用时间戳。
        # 使用连字符替代冒号，避免 sanitize_name 后续编辑时把冒号去掉破坏可读性。
        _ts = datetime.now().strftime("%Y-%m-%d %H-%M-%S")
        _clean = sanitize_name(name) if name else ""
        bucket_name = (f"{_ts} {_clean}" if (_clean and _clean != "unnamed") else _ts)[:80]
        # feel buckets are allowed to have empty domain; others default to ["未分类"]
        if bucket_type == "feel":
            domain = domain if domain is not None else []
        else:
            domain = domain or [_DEFAULT_DOMAIN_NAME]
        domain = self._normalize_metadata_list(
            domain,
            max_items=_MAX_DOMAINS,
            max_chars=_MAX_DOMAIN_CHARS,
        )
        if bucket_type != "feel" and not domain:
            domain = [_DEFAULT_DOMAIN_NAME]
        tags = self._normalize_metadata_list(
            tags,
            max_items=_MAX_TAGS,
            max_chars=_MAX_TAG_CHARS,
        )
        linked_content = content  # wikilink injection disabled; LLM adds [[]] via prompt

        # --- Pinned/protected buckets: lock importance to 10 ---
        # --- 钉选/保护桶：importance 强制锁定为 10 ---
        if pinned or protected:
            importance = _PINNED_IMPORTANCE

        # --- Build YAML frontmatter metadata / 构建元数据 ---
        # 越界不静默 clamp：会产生 OB-W001/OB-W002 提示走到 MCP 返回末尾
        metadata = {
            "id": bucket_id,
            "name": bucket_name,
            "tags": tags,
            "domain": domain,
            "valence": _clamp_unit(valence, "valence", f"create:{bucket_id}"),
            "arousal": _clamp_unit(arousal, "arousal", f"create:{bucket_id}"),
            "importance": _clamp_importance(importance, f"create:{bucket_id}"),
            "type": bucket_type,
            "created": now_iso(),
            "last_active": now_iso(),
            "activation_count": 0,
        }
        if test_data:
            metadata["provenance"] = {
                "kind": "test",
                "created_by": str(source_tool or "developer")[:_SOURCE_TOOL_MAX],
                "erasable": True,
            }
        if pinned:
            metadata["pinned"] = True
        if protected:
            metadata["protected"] = True
        # U-1 第 3 条：信件锁元数据跟正文一起原子落盘。create→update 之间
        # 有窗口，并发读或向量检索可能在窗口里拿到一封本该锁着的信的裸正文。
        if bucket_type == "letter" and locked_by:
            metadata["lock_type"] = str(lock_type or "none")[:16]
            if unlock_date:
                metadata["unlock_date"] = str(unlock_date)[:64]
            metadata["locked_by"] = str(locked_by)[:16]
            if writer_name:
                metadata["writer_name"] = self._sanitize_text(str(writer_name)).strip()[:120]
        for key, value in (lifecycle or {}).items():
            if key not in _LIFECYCLE_FIELDS.get(bucket_type, ()):
                raise ValueError(f"{bucket_type} 桶没有 {key} 这一格")
            metadata[key] = (
                self._sanitize_text(str(value)).strip()[:_METADATA_TEXT_LIMITS[key]]
                if key in _METADATA_TEXT_LIMITS else value
            )
        if bucket_type == "permanent" or pinned:
            metadata["type"] = "permanent"

        # --- iter 2.0: 来源工具与 grow 批次 ---
        # source_tool 留空 = 调用方未声明（兼容老逻辑），不写 frontmatter。
        # grow_batch_id 仅 grow 路径会传，hold/feel 不会有这个字段。
        if source_tool:
            metadata["source_tool"] = str(source_tool).strip()[:_SOURCE_TOOL_MAX]
        if grow_batch_id:
            metadata["grow_batch_id"] = str(grow_batch_id).strip()[:_GROW_BATCH_ID_MAX]

        # --- iter 1.8: 让记忆带「为什么记得」 / why this is worth remembering ---
        # 自由文本字段。模型 / 人类手写。不参与评分，只参与展示与搜索。
        # Empty string = 没说原因，dashboard 直接不渲染该行。
        if why_remembered:
            metadata["why_remembered"] = str(why_remembered).strip()[:_WHY_REMEMBERED_MAX]
        # --- iter 1.8: feel 桶的因果链出口（暂不强校验存在性，只透传） ---
        # triggered_by = 触发这条 feel 的源 bucket_id。1.9 会做 UI 联动。
        if triggered_by:
            metadata["triggered_by"] = str(triggered_by).strip()[:_TRIGGERED_BY_MAX]
        # --- Miss: meaning / media —— 我自己觉得这条记忆为什么值得被想起 ---
        # meaning 是 list[str]：新建时只有一条（这次 hold 传入的那句）；后续
        # 每次 hold/trace 追加都会往这个列表里继续加。media 是不透明的外部引用列表。
        # 两者都可选，互不依赖，也不参与打分。
        meaning_item = self._normalize_meaning_item(meaning)
        if meaning_item:
            metadata["meaning"] = [meaning_item]
        normalized_media = self._normalize_media(media)
        if normalized_media:
            metadata["media"] = normalized_media
        # --- iter 1.8: plan 的「承诺重量」0.0-1.0，与 importance 不同 ---
        # importance = 这件事多重要；weight = 这件事压在我心头多重。
        if bucket_type == "plan" and weight is not None:
            metadata["weight"] = _clamp01(weight, _DEFAULT_VALENCE)
        # --- iter 1.9 G: bucket_type_defaults / 类型默认值 ---
        # config.bucket_type_defaults 里可以写 {letter: {weight: 1.0, dont_surface: false}, ...}
        # 仅在调用方未显式传该字段时套用。letter 默认 weight=1.0 体现「信件天然有重量」。
        # 老配置没这段时静默跳过。
        try:
            type_defaults = (self.config.get("bucket_type_defaults") or {}).get(bucket_type, {})
            if type_defaults:
                if "weight" in type_defaults and "weight" not in metadata and weight is None:
                    metadata["weight"] = _clamp01(type_defaults["weight"], _DEFAULT_VALENCE)
                if "dont_surface" in type_defaults and "dont_surface" not in metadata:
                    if parse_bool(type_defaults["dont_surface"], default=False):
                        metadata["dont_surface"] = True
                if "why_remembered" in type_defaults and not why_remembered:
                    metadata["why_remembered"] = str(type_defaults["why_remembered"]).strip()[:_WHY_REMEMBERED_MAX]
        except Exception as e:
            logger.warning(f"bucket_type_defaults apply failed / 类型默认值应用失败: {e}")
        # --- iter 1.8: 主动遗忘开关，默认 False。新桶不写 frontmatter 节省空间 ---
        # 通过 update(dont_surface=True) 后才会出现在 frontmatter 里。
        # --- iter 1.8: first_of_kind 自动判定 ---
        # 规则：当前桶的 tags 与全库已有 tags 完全无交集 → 这是一个「第一次」
        # 仅对带 tag 的桶判定。空 tag 桶不标。
        if tags:
            try:
                existing_tags = self._collect_all_tags()
                if existing_tags is not None and not (set(tags) & existing_tags):
                    metadata["first_of_kind"] = True
            except Exception as e:
                # 失败不阻塞写入主流程
                logger.warning(f"first_of_kind check failed / 首次标记检测失败: {e}")

        # --- Assemble Markdown file (frontmatter + body) ---
        # --- 组装 Markdown 文件 ---
        post = frontmatter.Post(linked_content, **metadata)  # type: ignore[arg-type]

        # --- Choose directory by type + primary domain ---
        # --- 按类型 + 主题域选择存储目录 ---
        if bucket_type == "permanent" or pinned:
            type_dir = self.permanent_dir
        elif bucket_type == "feel":
            type_dir = self.feel_dir
        elif bucket_type == "plan":
            type_dir = self.plan_dir
        elif bucket_type == "letter":
            type_dir = self.letter_dir
        else:
            type_dir = self.dynamic_dir
        if bucket_type == "feel":
            primary_domain = "沉淀物"  # feel subfolder name
        elif bucket_type == "plan":
            primary_domain = "active"  # plans/active/ by default; trace can move via status update
        elif bucket_type == "letter":
            primary_domain = "history"
        else:
            primary_domain = self._primary_domain(domain)
        target_dir = os.path.join(type_dir, primary_domain)
        os.makedirs(target_dir, exist_ok=True)

        # --- Filename: readable_name_bucketID.md (Obsidian friendly) ---
        # --- 文件名：可读名称_桶ID.md ---
        if bucket_name and bucket_name != bucket_id:
            filename = f"{bucket_name}_{bucket_id}.md"
        else:
            filename = f"{bucket_id}.md"
        file_path = safe_path(target_dir, filename)

        try:
            _atomic_write_text(file_path, frontmatter.dumps(post))
        except OSError as e:
            logger.error(f"Failed to write bucket file / 写入桶文件失败: {file_path}: {e}")
            raise

        logger.info(
            f"Created bucket / 创建记忆桶: {bucket_id} ({bucket_name}) → {primary_domain}/"
            + (" [PINNED]" if pinned else "") + (" [PROTECTED]" if protected else "")
        )

        # Markdown is committed before any derived-index work. The managed
        # server enqueues and returns immediately; standalone mode tries once.
        await self._index_after_write(bucket_id, linked_content)
        # Miss: meaning 独立生成一份 embedding（不是拼进 content 里合并生成一份）。
        # 拼接会让长 content 主导向量、稀释掉一句话 meaning 的信号；分开存，
        # 检索时取两者相似度的较高值，一句感受也能被单独检索命中。
        # 最佳努力：失败只记警告，不影响桶已经落盘的事实。
        await self._sync_meaning_embedding(bucket_id, metadata.get("meaning") or [])
        self._invalidate_bm25()
        self._record_v3_bucket_event(
            "create",
            bucket_id,
            str(metadata.get("type") or bucket_type),
            linked_content,
            metadata,
        )
        self._record_ledger_event(
            "TraceCreated",
            bucket_id,
            str(metadata.get("type") or bucket_type),
            linked_content,
            metadata,
        )

        return bucket_id

    # ---------------------------------------------------------
    # Read bucket content
    # 读取桶内容
    # Returns {"id", "metadata", "content", "path"} or None
    # ---------------------------------------------------------
    async def get(self, bucket_id: str) -> Optional[dict]:
        """
        Read a single bucket by ID.
        根据 ID 读取单个桶。
        F-10: 软删除的桶（带 deleted_at）对常规调用者透明，返回 None。
        """
        if not bucket_id or not isinstance(bucket_id, str):
            return None
        file_path = self._find_bucket_file(bucket_id)
        if not file_path:
            return None
        data = self._load_bucket(file_path)
        # F-10: 软删除的桶不应通过 get() 可见
        if data and data.get("metadata", {}).get("deleted_at"):
            return None
        return data

    def find_exact_content(
        self,
        content: str,
        domain_filter: Optional[list[str]] = None,
    ) -> Optional[dict]:
        """Read Markdown directly for an exact match, bypassing derived caches."""
        expected = self._sanitize_text(content)
        filter_set = {
            str(domain).strip().lower()
            for domain in (domain_filter or [])
            if str(domain).strip()
        }
        for _root, _fname, file_path in self._iter_md_files(self._active_dirs):
            bucket = self._load_bucket(file_path)
            if not bucket or bucket.get("content") != expected:
                continue
            metadata = bucket.get("metadata", {})
            if metadata.get("deleted_at"):
                continue
            domains = metadata.get("domain") or []
            if isinstance(domains, str):
                domains = [domains]
            if filter_set and not {
                str(domain).strip().lower() for domain in domains
            } & filter_set:
                continue
            return bucket
        return None

    # ---------------------------------------------------------
    # Move bucket between directories
    # 在目录间移动桶文件
    # ---------------------------------------------------------
    def _move_bucket(self, file_path: str, target_type_dir: str, domain: Optional[list[str]] = None) -> str:
        """
        Move a bucket file to a new type directory, preserving domain subfolder.
        Returns new file path.
        """
        primary_domain = self._primary_domain(domain)
        target_dir = os.path.join(target_type_dir, primary_domain)
        os.makedirs(target_dir, exist_ok=True)
        filename = os.path.basename(file_path)
        new_path = safe_path(target_dir, filename)
        if os.path.normpath(file_path) != os.path.normpath(new_path):
            os.rename(file_path, new_path)
            logger.info(f"Moved bucket / 移动记忆桶: {filename} → {target_dir}/")
        return str(new_path)

    # ---------------------------------------------------------
    # Update bucket
    # 更新桶
    # Supports: content, tags, importance, valence, arousal, name, resolved
    # ---------------------------------------------------------
    async def update(
        self,
        bucket_id: str,
        *,
        allow_embedding_fallback: bool = False,
        bump_active: bool = False,
        **kwargs,
    ) -> bool:
        """Update bucket content or metadata fields — see _update_locked for
        the actual behavior. This wrapper only adds the P0-5 5-D per-bucket
        lock so two concurrent update() calls on the same bucket_id can't
        interleave their read-modify-write and silently drop one side's
        field changes; it does not change what a single call does."""
        if "last_meaningful_at" in kwargs:
            # 只有 record_strong_signal() 能推进它；谁都能写，老化的钟就不准了。
            logger.warning(f"update() ignored last_meaningful_at for {bucket_id}: only strong signals may set it")
            del kwargs["last_meaningful_at"]
        lock = self._update_locks.setdefault(bucket_id, asyncio.Lock())
        async with lock:
            return await self._update_locked(
                bucket_id,
                allow_embedding_fallback=allow_embedding_fallback,
                bump_active=bump_active,
                **kwargs,
            )

    async def _update_locked(
        self,
        bucket_id: str,
        *,
        allow_embedding_fallback: bool = False,
        bump_active: bool = False,
        **kwargs,
    ) -> bool:
        """
        Update bucket content or metadata fields.
        更新桶的内容或元数据字段。

        bump_active=False（默认）：纯元数据/内容编辑（trace、plan、anchor、后台
        自动 resolve、导入等）——**不**刷新 last_active，也不动 activation_count。
        bump_active=True：把这次写入视作一次真实激活（如 hold/grow 合并近邻桶），
        同步刷新 last_active 并累加 activation_count，语义与 touch() 一致。

        只能通过 update() 这个加锁包装调用，不要直接调 _update_locked——同一
        bucket_id 并发调用必须互斥,详见 __init__ 里 self._update_locks 的注释。
        """
        file_path = self._find_bucket_file(bucket_id)
        if not file_path:
            return False

        # Normalize public/migration inputs at the storage boundary.  A quoted
        # YAML value such as "false" must never be persisted as true merely
        # because Python considers non-empty strings truthy.
        for field in (
            "resolved",
            "pinned",
            "digested",
            "dont_surface",
            "first_of_kind",
            "anchor",
            "seed",
            "used_inferred",
        ):
            if field in kwargs:
                kwargs[field] = parse_bool(kwargs[field])

        if "content" in kwargs:
            kwargs["content"] = self._sanitize_text(kwargs["content"])
            self._validate_bucket_content(kwargs["content"])
        if "tags" in kwargs:
            kwargs["tags"] = self._normalize_metadata_list(
                kwargs["tags"],
                max_items=_MAX_TAGS,
                max_chars=_MAX_TAG_CHARS,
            )
        if "domain" in kwargs:
            kwargs["domain"] = self._normalize_metadata_list(
                kwargs["domain"],
                max_items=_MAX_DOMAINS,
                max_chars=_MAX_DOMAIN_CHARS,
            ) or [_DEFAULT_DOMAIN_NAME]
        if "media" in kwargs:
            # Miss: media 是整体覆盖写入（trace 的 media_replace）。传空列表即清空该字段。
            kwargs["media"] = self._normalize_media(kwargs["media"])
        if "media_append" in kwargs:
            # Miss: media_append 是追加写入（trace 的 media_append / hold 每次调用）。
            kwargs["media_append"] = self._normalize_media(kwargs["media_append"])
        if "meaning" in kwargs:
            # Miss: meaning 整体覆盖写入（trace 的 meaning_replace，用于纠错/清理）。
            kwargs["meaning"] = self._normalize_meaning_list(kwargs["meaning"])
        if "meaning_append" in kwargs:
            # Miss: meaning_append 是追加一条新 meaning（trace 的 meaning_append / hold 每次调用）。
            kwargs["meaning_append"] = self._normalize_meaning_item(kwargs["meaning_append"])

        try:
            post = frontmatter.load(file_path)
        except Exception as e:
            logger.warning(f"Failed to load bucket for update / 加载桶失败: {file_path}: {e}")
            return False

        # --- Pinned/protected buckets: lock importance to 10, ignore importance changes ---
        # --- 钉选/保护桶：importance 不可修改，强制保持 10 ---
        was_pinned = parse_bool(post.get("pinned", False), default=False)
        is_pinned = was_pinned or parse_bool(
            post.get("protected", False), default=False
        )
        if is_pinned:
            kwargs.pop("importance", None)  # silently ignore importance update

        # --- Update only fields that were passed in / 只改传入的字段 ---
        if "content" in kwargs:
            post.content = kwargs["content"]  # wikilink injection disabled; LLM adds [[]] via prompt
        if "tags" in kwargs:
            post["tags"] = kwargs["tags"]
        if "importance" in kwargs:
            post["importance"] = _clamp_importance(kwargs["importance"], f"update:{bucket_id}")
        if "domain" in kwargs:
            post["domain"] = kwargs["domain"]
        if "valence" in kwargs:
            post["valence"] = _clamp_unit(kwargs["valence"], "valence", f"update:{bucket_id}")
        if "arousal" in kwargs:
            post["arousal"] = _clamp_unit(kwargs["arousal"], "arousal", f"update:{bucket_id}")
        if "name" in kwargs:
            post["name"] = sanitize_name(kwargs["name"])
        if "resolved" in kwargs:
            post["resolved"] = kwargs["resolved"]
        if "pinned" in kwargs:
            post["pinned"] = kwargs["pinned"]
            if kwargs["pinned"]:
                post["importance"] = _PINNED_IMPORTANCE  # pinned → lock importance to 10
                post.metadata.pop("anchor", None)  # pinned 与 anchor 互斥：钉为核心准则即清除坐标系标记
        if "digested" in kwargs:
            post["digested"] = kwargs["digested"]
        if "model_valence" in kwargs:
            post["model_valence"] = _clamp01(kwargs["model_valence"], _DEFAULT_VALENCE)
        if "media" in kwargs:
            # Miss: 整体覆盖写入（trace media_replace）；空列表清空该字段。
            if kwargs["media"]:
                post["media"] = kwargs["media"]
            else:
                post.metadata.pop("media", None)
        if "media_append" in kwargs and kwargs["media_append"]:
            # Miss: 追加写入，去重同 path 的旧引用（trace media_append / hold 每次调用）。
            existing_media = post.get("media") or []
            existing_paths = {m.get("path") for m in existing_media if isinstance(m, dict)}
            appended = existing_media + [
                m for m in kwargs["media_append"] if m.get("path") not in existing_paths
            ]
            post["media"] = appended[:_MEDIA_MAX_ITEMS]
        if "meaning" in kwargs:
            # Miss: 整体覆盖写入（trace meaning_replace，用于纠错/清理）；空列表清空该字段。
            if kwargs["meaning"]:
                post["meaning"] = kwargs["meaning"]
            else:
                post.metadata.pop("meaning", None)
        if "meaning_append" in kwargs and kwargs["meaning_append"]:
            # Miss: 追加一条新 meaning，不覆盖已有的（trace meaning_append / hold 每次调用）。
            existing_meaning = post.get("meaning") or []
            if isinstance(existing_meaning, str):
                existing_meaning = [existing_meaning]
            post["meaning"] = (list(existing_meaning) + [kwargs["meaning_append"]])[:_MEANING_LIST_MAX_ITEMS]
        # --- Pass-through fields for plan/letter lifecycle ---
        # --- plan/letter/iter1.7 生命周期相关字段直接透传到 frontmatter ---
        # 这一组字段没有「校验/转换」逻辑，给什么写什么。新增字段往这个元组里加即可。
        # iter 1.7 §G3 在这里加入了 "change_log"——plan 桶的状态/编辑历史 list[dict]，
        # 由 server.py 的 plan() / trace() / /api/plans/{id}/action 维护，bucket_manager 不参与生成。
        for k in ("status", "type", "resolution_reason", "resolved_by",
                  "related_bucket", "author", "user_name", "title", "letter_date",
                  # U-1 第 3 条：信件时间锁。unlock_date=None 表示删字段（解锁/过期归一）。
                  "lock_type", "unlock_date", "locked_by", "writer_name",
                  "change_log",
                  # iter 1.8 新增字段。除 weight 外全部透传不转换。
                  # weight 在 plan 上才有意义；这里不在这个循环里校验类型，由上层 server.py 保证传入范围。
                  "why_remembered", "dont_surface", "first_of_kind",
                  "weight", "triggered_by",
                  # iter 2.0 新增 anchor。bool 字段，不参与评分，上限见 self.ANCHOR_LIMIT。
                  # 上限校验在下面 anchor 分支里做（False→True 切换时计数），
                  # set_anchor() 仍是首选入口，update() 只是兜底兼容批量迁移脚本。
                  "anchor",
                  # v3 Commit A 新增 seed。bool 字段，不锁 importance、不与
                  # pinned/anchor 互斥（同一桶可以又是核心准则又是种子）。
                  # 上限校验在下面 seed 分支里做，与 anchor 同一套写法；
                  # set_seed() 是首选入口，这里同样只是兜底。
                  "seed",
                  # v3 Commit B 新增两个信号体系字段：
                  # used_inferred——反向匹配自动层标记"被隐式用到"，bool，
                  # 无上限校验，直接透传（False 时同样直接写 False，不像
                  # anchor/seed 那样删字段——这里保留显式 False 有意义，
                  # 表示"检查过，确实没被隐式用到"，不是"从没被检查过"）。
                  # semantic_unused_streak——负反馈计数器，int，下面单独
                  # elif 分支做安全转换（不能走 bool 归一化）。
                  "used_inferred",
                  "semantic_unused_streak",
                  # v3 Commit C 新增两个时间语义字段：
                  # last_meaningful_at——只有 record_strong_signal() 一处
                  # 写它：它直接调本方法；公开的 update() 会先把这一格摘掉。
                  # event_at——事情发生的时刻，跟 created(记录进入
                  # 系统的时刻)是两回事；仅三用途(supersede 时序判断、
                  # "当时/后来"语义、未来事件新鲜度独立因子)，不进通用
                  # age_decay，_encoded_age_days()/retention() 不读这个字段。
                  "last_meaningful_at",
                  "event_at",
                  # v3 Commit D 新增 supersede 三件套：superseded_by(新事实
                  # 桶 id)/supersede_type(四类型之一)/supersede_effective_at
                  # (新事实生效时刻)。旧桶正文不改——这三个字段只是元数据，
                  # mark_superseded() 是首选入口(校验类型合法+触发 sidecar
                  # 传播)，这里的透传只服务批量迁移脚本。
                  "superseded_by",
                  "supersede_type",
                  "supersede_effective_at",
                  # iter 2.0 来源追踪字段：
                  # source_tool / grow_batch_id 一般在 create() 时定型，
                  # 这里的透传只服务于迁移脚本（给历史桶补字段）。
                  # last_merged_by 由 _common.merge_or_create 在 merge 后写入，
                  # 表示「最后一次合并是 hold 还是 grow 触发的」。
                  # _pre_anchor_source_tool 是 anchor 时保存的原始 source_tool，
                  # release 时自动恢复；None 表示删除该字段。
                  "source_tool", "grow_batch_id", "last_merged_by", "_pre_anchor_source_tool"):
            if k in kwargs:
                if k == "weight" and kwargs[k] is not None:
                    post[k] = _clamp01(kwargs[k], _DEFAULT_VALENCE)
                elif k == "dont_surface":
                    post[k] = kwargs[k]
                elif k == "first_of_kind":
                    post[k] = kwargs[k]
                elif k == "anchor":
                    # iter 2.0: anchor 是布尔；False 时直接删除字段保持 frontmatter 干净。
                    # 修复：透传路径之前会绕过 ANCHOR_LIMIT，导致批量脚本/前端直接 update(anchor=True)
                    # 可以让 anchor 总数突破 ANCHOR_LIMIT 上限。这里补一道校验：
                    # 仅当从 False→True 切换时才计数；当前已是 anchor 的桶重复设置不计数。
                    if kwargs[k]:
                        already_anchor = parse_bool(
                            post.get("anchor", False), default=False
                        )
                        if not already_anchor:
                            # FIX (RED-02): count_anchors 是 async，必须 await，否则
                            # `coroutine >= int` 会 TypeError，整个上限校验失效。
                            current = await self.count_anchors()
                            if current >= self.ANCHOR_LIMIT:
                                logger.warning(
                                    f"update() 拒绝 anchor=True：已达上限 "
                                    f"{self.ANCHOR_LIMIT}（当前 {current}）。bucket={bucket_id}"
                                )
                                return False
                        post["anchor"] = True
                    else:
                        post.metadata.pop("anchor", None)
                elif k == "seed":
                    # v3 Commit A：seed 布尔字段，写法与上面 anchor 分支同构——
                    # False 时删字段保持 frontmatter 干净；True 时只在
                    # False→True 切换时计数校验上限，已是 seed 的桶重复设置
                    # 不重复计数。
                    if kwargs[k]:
                        already_seed = parse_bool(post.get("seed", False), default=False)
                        if not already_seed:
                            current = await self.count_seeds()
                            if current >= self.SEED_LIMIT:
                                logger.warning(
                                    f"update() 拒绝 seed=True：已达上限 "
                                    f"{self.SEED_LIMIT}（当前 {current}）。bucket={bucket_id}"
                                )
                                return False
                        post["seed"] = True
                    else:
                        post.metadata.pop("seed", None)
                elif k == "semantic_unused_streak":
                    try:
                        post["semantic_unused_streak"] = max(0, int(kwargs[k]))
                    except (TypeError, ValueError):
                        pass  # 坏值不写，保留原值，不让脏输入把计数器炸出异常
                else:
                    if kwargs[k] is None:
                        # None = 明确删除该 frontmatter 字段（用于 anchor release 清理临时字段）
                        post.metadata.pop(k, None)
                    elif k in _METADATA_TEXT_LIMITS:
                        post[k] = self._sanitize_text(str(kwargs[k])).strip()[
                            :_METADATA_TEXT_LIMITS[k]
                        ]
                    else:
                        post[k] = kwargs[k]

        # --- 激活时间 / 激活次数 ---
        # last_active 只代表「最后一次真实激活/召回」，并作为衰减 recency 打分的输入。
        # 元数据编辑（trace / plan / anchor / 后台自动 resolve 等）**不算「活跃」**：
        # 若在此无条件刷新，会重置遗忘时效，还会让 activation_count 与 last_active
        # 长期不一致（次数不涨、时间却变新）。只有真正的「新事件写入」才把这条记忆
        # 当作被重新激活一次——由 bump_active=True 显式触发（如 hold/grow 合并近邻桶），
        # 同步刷新 last_active 并累加 activation_count，语义与 touch() 一致。
        if bump_active:
            post["last_active"] = now_iso()
            post["activation_count"] = int(post.get("activation_count") or 0) + 1

        try:
            _atomic_write_text(file_path, frontmatter.dumps(post))
        except OSError as e:
            logger.error(f"Failed to write bucket update / 写入桶更新失败: {file_path}: {e}")
            return False

        if bump_active:
            self._cache_bump(
                bucket_id,
                last_active=post["last_active"],
                activation_count=post["activation_count"],
                file_path=file_path,
            )

        # --- Auto-move: pinned → permanent/ ---
        # --- 自动移动：钉选 → permanent/ ---
        # NOTE: resolved buckets are NOT auto-archived here.
        # They stay in dynamic/ and decay naturally until score < threshold.
        # 注意：resolved 桶不在此自动归档，留在 dynamic/ 随衰减引擎自然归档。
        domain: list[str] = post.get("domain") or ["未分类"]  # type: ignore[assignment]
        if kwargs.get("pinned") and post.get("type") != "permanent":
            post["type"] = "permanent"
            _atomic_write_text(file_path, frontmatter.dumps(post))
            self._move_bucket(file_path, self.permanent_dir, domain)
        # --- Reverse: unpin → demote only buckets that were actually pinned.
        # `type=permanent` is also a first-class bucket type, so an idempotent
        # pinned=False update must not move explicit permanent memories.
        elif (
            "pinned" in kwargs
            and not kwargs.get("pinned")
            and was_pinned
            and not parse_bool(post.get("protected", False), default=False)
            and post.get("type") == "permanent"
        ):
            post["type"] = "dynamic"
            _atomic_write_text(file_path, frontmatter.dumps(post))
            self._move_bucket(file_path, self.dynamic_dir, domain)

        logger.info(f"Updated bucket / 更新记忆桶: {bucket_id}")

        # Content is already committed. Queue the derived vector without
        # turning provider failure into a false "memory write failed" result.
        if "content" in kwargs:
            await self._index_after_write(bucket_id, post.content or "")
        # Miss: meaning 有独立的 embedding，content 和 meaning 改动分别触发各自的重生成。
        if "meaning" in kwargs or "meaning_append" in kwargs:
            await self._sync_meaning_embedding(bucket_id, post.get("meaning") or [])
        self._invalidate_bm25()
        self._record_v3_bucket_event(
            "update",
            bucket_id,
            str(post.get("type") or "dynamic"),
            post.content or "",
            dict(post.metadata),
        )
        self._record_ledger_event(
            "TraceUpdated",
            bucket_id,
            str(post.get("type") or "dynamic"),
            post.content or "",
            dict(post.metadata),
            {"changed_fields": sorted(str(k) for k in kwargs.keys())},
        )

        return True

    async def hard_delete_test_bucket(self, bucket_id: str, *, reason: str = "") -> dict:
        """Physically erase only a bucket born as explicitly erasable test data."""
        file_path = self._find_bucket_file(bucket_id)
        if not file_path:
            return {"ok": False, "error": "not_found"}
        try:
            post = frontmatter.load(file_path)
        except Exception as exc:
            return {"ok": False, "error": f"read_failed: {exc}"}
        provenance = post.get("provenance")
        if not (isinstance(provenance, dict)
                and provenance.get("kind") == "test"
                and provenance.get("erasable") is True):
            return {"ok": False, "error": "not_erasable_test_data"}
        bucket_type = str(post.get("type") or "dynamic")
        try:
            os.remove(file_path)
        except OSError as exc:
            return {"ok": False, "error": f"delete_failed: {exc}"}
        if self.embedding_outbox is not None:
            try:
                self.embedding_outbox.discard(bucket_id)
            except Exception:
                pass
        if self.embedding_engine is not None:
            try:
                self.embedding_engine.delete_embedding(bucket_id)
            except Exception as exc:
                logger.warning("hard delete embedding cleanup failed for %s: %s", bucket_id, exc)
        self._invalidate_bm25()
        self._record_ledger_event(
            "TraceHardDeleted", bucket_id, bucket_type, "",
            {"provenance": {"kind": "test", "erasable": True}},
            {"reason": str(reason).strip()[:500], "content_erased": True},
        )
        logger.warning("Physically erased test bucket: %s", bucket_id)
        return {"ok": True, "deleted": bucket_id}

    # ---------------------------------------------------------
    # Wikilink injection — DISABLED
    # 自动添加 Obsidian 双链 — 已禁用
    # Now handled by LLM prompts (Gemini adds [[]] for proper nouns)
    # 现在由 LLM prompt 处理（Gemini 对人名/地名/专有名词加 [[]]）
    # ---------------------------------------------------------
    # def _apply_wikilinks(self, content, tags, domain, name): ...
    # def _collect_wikilink_keywords(self, content, tags, domain, name): ...
    # def _normalize_keywords(self, keywords): ...
    # def _extract_auto_keywords(self, content): ...

    # ---------------------------------------------------------
    # Delete bucket
    # 删除桶
    # ---------------------------------------------------------
    async def delete(self, bucket_id: str) -> bool:
        """
        Soft-delete a memory bucket: move to archive/ and stamp `deleted_at`.
        F-10: 记忆不消失，只是淡去。不做物理删除，将文件移入 archive/
        并在 frontmatter 中写入 deleted_at 时间戳；embedding 仍清理以节省空间。
        """
        file_path = self._find_bucket_file(bucket_id)
        if not file_path:
            return False

        # --- 读取文件，写入 deleted_at，移入 archive/ ---
        try:
            post = frontmatter.load(file_path)
            tombstone_at = now_iso()
            post["deleted_at"] = tombstone_at
            post["tombstone"] = True
            post["tombstoned_at"] = tombstone_at
            post["erasure_mode"] = "tombstone_only"
            os.makedirs(self.archive_dir, exist_ok=True)
            dest = os.path.join(self.archive_dir, os.path.basename(file_path))
            # 若 archive/ 里已有同名文件（极罕见），追加 bucket_id 后缀避免覆盖
            if os.path.exists(dest) and dest != file_path:
                dest = os.path.join(
                    self.archive_dir,
                    f"{os.path.splitext(os.path.basename(file_path))[0]}_{bucket_id}.md",
                )
            _atomic_write_text(dest, frontmatter.dumps(post))
            if dest != file_path:
                os.remove(file_path)
        except OSError as e:
            logger.error(f"Failed to soft-delete bucket / 软删除桶文件失败: {file_path}: {e}")
            return False

        # iter 1.6 §4：仍清理 embedding，避免孤儿向量占用空间
        if self.embedding_outbox is not None:
            try:
                self.embedding_outbox.discard(bucket_id)
            except Exception as e:
                logger.warning(f"discard embedding outbox failed for {bucket_id}: {e}")
        if self.embedding_engine is not None:
            try:
                self.embedding_engine.delete_embedding(bucket_id)
            except Exception as e:
                logger.warning(f"delete embedding failed for {bucket_id}: {e}")

        self._invalidate_bm25()
        logger.info(f"Soft-deleted bucket (moved to archive) / 软删除记忆桶: {bucket_id}")
        self._record_v3_bucket_event(
            "delete",
            bucket_id,
            str(post.get("type") or "dynamic"),
            post.content or "",
            dict(post.metadata),
        )
        self._record_ledger_event(
            "TraceDeletedToArchive",
            bucket_id,
            str(post.get("type") or "dynamic"),
            post.content or "",
            dict(post.metadata),
        )
        return True

    # ---------------------------------------------------------
    # Touch bucket (refresh activation time + increment count)
    # 触碰桶（刷新激活时间 + 累加激活次数）
    # Called on every recall hit; affects decay score.
    # 每次检索命中时调用，影响衰减得分。
    # ---------------------------------------------------------
    async def touch(self, bucket_id: str, ripple: bool = True) -> None:
        """
        Update a bucket's last activation time and count.
        Also triggers time ripple: nearby memories get a slight activation boost.
        更新桶的最后激活时间和激活次数。
        同时触发时间涟漪：时间上相邻的记忆轻微唤醒。

        ripple=False 可跳过读全库的时间涟漪（性能 P2：批量浮现时不值当为它多跑 list_all）。
        """
        file_path = self._find_bucket_file(bucket_id)
        if not file_path:
            return

        try:
            post = frontmatter.load(file_path)
            post["last_active"] = now_iso()
            post["activation_count"] = int(post.get("activation_count") or 0) + 1  # type: ignore[call-overload]

            _atomic_write_text(file_path, frontmatter.dumps(post))
            self._cache_bump(
                bucket_id,
                last_active=post["last_active"],
                activation_count=post["activation_count"],
                file_path=file_path,
            )

            # --- Time ripple: boost nearby memories within ±48h ---
            # --- 时间涟漪：±48小时内的记忆轻微唤醒 ---
            if ripple:
                current_time = parse_iso_datetime(
                    post.get("created", post.get("last_active", ""))
                )
                await self._time_ripple(bucket_id, current_time)
            self._record_ledger_event(
                "TraceTouched",
                bucket_id,
                str(post.get("type") or "dynamic"),
                post.content or "",
                dict(post.metadata),
            )
        except Exception as e:
            logger.warning(f"Failed to touch bucket / 触碰桶失败: {bucket_id}: {e}")

    async def touch_many(self, bucket_ids: list, ripple: bool = False) -> None:
        """批量 touch（性能 P2）：breath 浮现后一次性更新一批桶的激活，供后台任务调用。

        ripple 默认 False —— 时间涟漪是「可选的激活微调」，在批量浮现时不值当为它多跑
        list_all；需要时可显式开启（只对第一个桶做一次涟漪，避免 N×list_all）。
        单条失败不影响其他。
        """
        first = True
        for bid in bucket_ids:
            try:
                await self.touch(bid, ripple=ripple and first)
            except Exception as e:
                logger.warning(f"touch_many: 触碰 {bid} 失败: {e}")
            first = False

    async def _time_ripple(self, source_id: str, reference_time: datetime, hours: float = _RIPPLE_HOURS) -> None:
        """
        Slightly boost activation_count of buckets created/activated near the reference time.
        轻微提升时间相邻桶的激活次数（+0.3），不改 last_active 避免递归唤醒。
        Max 5 buckets rippled per touch to bound I/O.
        """
        try:
            all_buckets = await self.list_all(include_archive=False)
        except Exception:
            return

        rippled = 0
        for bucket in all_buckets:
            if rippled >= _RIPPLE_MAX_BUCKETS:
                break
            if bucket["id"] == source_id:
                continue
            meta = bucket.get("metadata", {})
            # Skip pinned/permanent/feel
            if meta.get("pinned") or meta.get("protected") or meta.get("type") in ("permanent", "feel"):
                continue

            created_str = meta.get("created", meta.get("last_active", ""))
            try:
                created = parse_iso_datetime(created_str)
                delta_hours = abs((reference_time - created).total_seconds()) / 3600
            except (ValueError, TypeError):
                continue

            if delta_hours <= hours:
                # Boost activation_count by _RIPPLE_BOOST (fractional), don't change last_active
                file_path = self._find_bucket_file(bucket["id"])
                if not file_path:
                    continue
                try:
                    post = frontmatter.load(file_path)
                    current_count = float(post.get("activation_count") or 0)  # type: ignore[arg-type]
                    # Store as float for fractional increments (audit only, never ranked)
                    post["activation_count"] = round(current_count + _RIPPLE_BOOST, 1)
                    _atomic_write_text(file_path, frontmatter.dumps(post))
                    self._cache_bump(
                        bucket["id"],
                        activation_count=post["activation_count"],
                        file_path=file_path,
                    )
                    rippled += 1
                except Exception as _ripple_exc:
                    logger.warning(
                        f"[ripple] Failed to update activation_count for {bucket['id']!r}: "
                        f"{type(_ripple_exc).__name__}: {_ripple_exc}"
                    )
                    continue

    # ---------------------------------------------------------
    # Multi-dimensional search (core feature)
    # 多维搜索（核心功能）
    #
    # Strategy: domain pre-filter → weighted multi-dim ranking
    # 策略：主题域预筛 → 多维加权精排
    #
    # Ranking formula:
    #   total = topic(×w_topic) + emotion(×w_emotion) + semantic(×w_semantic) + bm25(×w_bm25)
    #   time、importance 不进分数，只在同分时定先后（importance 先，time 后）
    #
    # Per-dimension scores (normalized to 0~1):
    #   topic     = rapidfuzz weighted match (name/tags/domain/body)
    #   emotion   = 1 - Euclidean distance (query v/a vs bucket v/a)
    #   time      = e^(-0.02 × 来过的日子数)，从出生或上次强信号算，取近的
    #   importance = importance / 10
    # ---------------------------------------------------------
    async def search(
        self,
        query: str,
        limit: Optional[int] = None,
        domain_filter: Optional[list[str]] = None,
        query_valence: Optional[float] = None,
        query_arousal: Optional[float] = None,
        vector_scores: Optional[dict[str, float]] = None,
        explicit: bool = False,
    ) -> list[dict]:
        """
        Multi-dimensional indexed search for memory buckets.
        多维索引搜索记忆桶。

        domain_filter: pre-filter by domain (None = search all)
        query_valence/arousal: emotion coordinates for resonance scoring
        explicit: 有人在搜东西。语义够高的保底过线并加分，已结案的不打折。拿分数去和并桶线比的不开，
                       不然意思相近的会被多并。
        """
        if not query or not query.strip():
            return []

        limit = limit or self.max_results
        # 字面召回：把查询原样（小写、去空白）留作子串匹配，保证显式搜的词必被召回
        q_norm = query.strip().lower()
        all_buckets = await self.list_all(include_archive=False)

        if not all_buckets:
            return []

        # --- Layer 0: bucket-id 直达通道（纯定位，短路）---
        # bucket id 是随机 hex、**没有语义**，不该进向量/BM25/模糊通道（塞进去只会
        # 污染语义空间）。这里独立做「完整 id 精确匹配」：查询串正好等于某个可见桶的
        # 完整 id → 直接返回该桶（满分），绕开语义排序。「我知道要哪条」的精确定位。
        # 只认完整 id（不做前缀匹配），避免普通关键词误触；软删除/归档桶不在 all_buckets
        # 中，故按 id 也搜不到已删除桶，与 get() 的可见性一致。
        q_exact = query.strip()
        if q_exact:
            for b in all_buckets:
                if str(b.get("id")) == q_exact:
                    hit = dict(b)
                    hit["score"] = 1.0
                    return [hit]

        # --- Layer 1: domain pre-filter (fast scope reduction) ---
        # --- 第一层：主题域预筛（快速缩小范围）---
        if domain_filter:
            filter_set = {d.lower() for d in domain_filter}
            candidates = [
                b for b in all_buckets
                if {d.lower() for d in b["metadata"].get("domain", [])} & filter_set
            ]
            # Fall back to full search if pre-filter yields nothing
            # 预筛为空则回退全量搜索
            if not candidates:
                candidates = all_buckets
        else:
            candidates = all_buckets

        # --- Layer 1.5: embedding 语义分数（仅作为打分维度，不再窄化候选集）---
        # 历史上这里把候选集替换成「在 embeddings.db 里的桶」，导致：
        #   - 任何缺少 embedding 的桶（落盘时 embed key 失败 / 旧脚本批量导入未补向量）
        #     只要查询命中过任意向量，就会被整体过滤掉 → breath 检索数对不上 pulse。
        # 修复：保留 vector_scores 给 Layer 2 的 semantic 维度用，但不动 candidates。
        # 没 embedding 的桶 semantic_score=0，仍可凭 topic/emotion/time/importance 命中。
        # ``None`` means this caller wants BucketManager to query the engine.
        # An explicit dict (including {}) lets an orchestration layer perform
        # the query once and reuse the same scores for ranking and recall.
        vector_scores_provided = vector_scores is not None
        if vector_scores is None:
            vector_scores = {}
        else:
            vector_scores = dict(vector_scores)
        if (
            not vector_scores_provided
            and self.embedding_engine
            and self.embedding_engine.enabled
        ):
            try:
                vector_results = await self.embedding_engine.search_similar(query, top_k=_VECTOR_TOPK)
                if vector_results:
                    vector_scores = {bid: score for bid, score in vector_results}
            except Exception as e:
                logger.warning(f"Embedding score failed, using fuzzy only / embedding 评分失败: {e}")

        # --- BM25 打分（性能 P4：脏了就后台线程重建，不在请求里同步阻塞 ~17s）---
        # 脏且没人在重建 → 起一个后台重建；本次查询用「当前索引」打分（首次为空，
        # 之后是上一版，略旧但有效）。向量+模糊+字面召回仍在，单次查询不会因 BM25 卡住。
        bm25_scores: dict[str, float] = {}
        bm25_on = False
        if self._bm25 is not None:
            if self._bm25_dirty and not self._bm25_rebuilding:
                self._bm25_rebuilding = True
                self._bm25_task = asyncio.create_task(self._rebuild_bm25_async(all_buckets))
            # 重启后第一次搜，还没有上一版可用：等它建好再答。没有关键词分，
            # 光靠"字面有点像"会端出一堆库里没有的。
            building = self._bm25_task
            if (
                not self._bm25.ready and building is not None and not building.done()
                and building.get_loop() is asyncio.get_running_loop()
            ):
                await asyncio.shield(building)
            try:
                bm25_scores = self._bm25.score(query)
                bm25_on = self._bm25.ready
            except Exception as e:
                logger.warning(f"[bm25] score 失败，本次跳过 BM25 维度: {e}")
                bm25_scores = {}

        # --- Layer 2: weighted multi-dim ranking ---
        # --- 第二层：多维加权精排 ---
        def hay_of(b: dict) -> str:
            m = b.get("metadata", {})
            return " ".join([
                str(m.get("name", "")),
                " ".join(str(t) for t in (m.get("tags") or [])),
                " ".join(str(d) for d in (m.get("domain") or [])),
                b.get("content", "") or "",
            ]).lower()

        # 空格隔开的多个词：每个词在全库几条里有，决定它有多稀有。
        words = [w for w in dict.fromkeys(q_norm.split()) if len(w) >= 2]
        rarity: dict[str, float] = {}
        words_in: list[frozenset] = []
        if len(words) > 1:
            words_in = [frozenset(w for w in words if w in h) for h in map(hay_of, all_buckets)]
            for w in words:
                df = sum(w in found for found in words_in)
                rarity[w] = math.log((len(words_in) + 1) / (df + 1))
        rarity_sum = sum(rarity.values())
        bonus_of: dict[frozenset, float] = {}

        def words_bonus(found: frozenset) -> float:
            """对上的词越能把这句话说全、合起来越只指向这一条，加得越多。
            没有"几条以内才算"的门槛：库里多一条同样的，只少一点，不会一下没了。"""
            if not found or rarity_sum <= 0:
                return 0.0
            if found not in bonus_of:
                same = max(1, sum(found <= other for other in words_in))
                total = len(words_in) + 1
                # 只有这一条 = 1，满库都是 = 0
                pointing = 1.0 if same == 1 else max(0.0, math.log(total / (same + 1)) / math.log(total / 2))
                share = sum(rarity[w] for w in found) / rarity_sum
                bonus_of[found] = (
                    self.words_bonus * share ** self.words_share_power * pointing ** self.words_pointing_power
                )
            return bonus_of[found]

        lifted: dict[str, float] = {}
        if explicit:
            hits = [b for b in candidates if b["id"] in vector_scores
                    and b.get("metadata", {}).get("type") not in _DEDICATED_TYPES]
            # 整句原样写在哪条里，她要的就是那条，不用猜意思
            if not any(q_norm in hay_of(b) for b in candidates
                       if b.get("metadata", {}).get("type") not in _DEDICATED_TYPES):
                hits.sort(key=lambda b: (-vector_scores[b["id"]], b["id"]))
                lifted = {
                    b["id"]: max(0.0, vector_scores[b["id"]] - self.semantic_lift_from) * self.semantic_lift_rate
                    for b in hits[:_SEMANTIC_LIFT_TOP]
                    if vector_scores[b["id"]] >= self.semantic_lift_floor
                }

        scored = []
        ties: dict[str, tuple] = {}
        for bucket in candidates:
            meta = bucket.get("metadata", {})

            try:
                # 字面命中：查询串原样出现在 name/tags/domain/正文 → 召回保障 + 排序加分
                literal_hit = False
                word_bonus = 0.0
                if q_norm:
                    hay = hay_of(bucket)
                    literal_hit = q_norm in hay
                    word_bonus = words_bonus(frozenset(w for w in rarity if w in hay))

                # Dim 1: topic relevance (fuzzy text, 0~1)
                topic_score = self._calc_topic_score(query, bucket)

                # Dim 2: emotion resonance (coordinate distance, 0~1)
                emotion_score = self._calc_emotion_score(
                    query_valence, query_arousal, meta
                )

                # Dim 3: time proximity (exponential decay, 0~1)
                time_score = self._calc_time_score(meta)

                # Dim 4: importance (direct normalization)
                importance_score = max(1, min(10, int(meta.get("importance") or 5))) / 10.0

                # --- Weighted sum / 加权求和 ---
                total = (
                    topic_score * self.w_topic
                    + emotion_score * self.w_emotion
                )
                weight_sum = self.w_topic + self.w_emotion
                # Dim 5: semantic similarity — only when embedding is available (iter 2.1)
                # 仅 embedding 可用时加入语义相似度维度；不可用时不影响 weight_sum 平衡
                semantic_score = vector_scores.get(bucket["id"])
                if semantic_score is not None:
                    total += semantic_score * self.w_semantic
                    weight_sum += self.w_semantic
                # Dim 6: BM25 TF-IDF 关键词分（rank_bm25+jieba，软依赖，缺包时 bm25_scores={}）
                if bm25_on:
                    total += bm25_scores.get(bucket["id"], 0.0) * self.w_bm25
                    weight_sum += self.w_bm25
                # 过不过线只看对不对题。时间掺进来，她每来一天老记忆就低一点，线定多少
                # 都会慢慢搜不到；重要度掺进来，不重要的更难搜到。这两样只管搜到的谁在前。
                pass_score = (total / weight_sum) * 100 if weight_sum > 0 else 0
                # 排序也只看对不对题；重要度和时间只在同分时定先后（见 _order_by_relevance）。
                normalized = pass_score

                # 字面命中加分 + 召回保障：修复短查询（如 2 字"杭州"）即使正文里有也
                # 因加权分被各维度稀释到过线分以下而整条搜不到。
                # 用户显式搜的词必须召回，故 literal_hit 直接放行（OR），并给排序加分。
                if literal_hit:
                    normalized = min(100.0, normalized + _LITERAL_MATCH_BONUS)
                else:
                    normalized = min(100.0, normalized + word_bonus)

                # Threshold check uses raw (pre-penalty) score so resolved buckets
                # 阈值用原始分数判定，确保 resolved 桶在关键词命中时仍可被搜出
                # remain reachable by keyword (penalty applied only to ranking).
                text_match = normalized >= self.pass_score or literal_hit
                semantic_match = (
                    semantic_score is not None
                    and semantic_score >= _VECTOR_RECALL_THRESHOLD
                ) or bucket["id"] in lifted
                # 加在过线判断之后：只靠语义进来的，照旧标成"语义关联"。
                normalized = min(100.0, normalized + lifted.get(bucket["id"], 0.0))
                if text_match or semantic_match:
                    # 搜东西：已结案的照常按对不对题排，只在同分时让没结案的先
                    resolved = bool(meta.get("resolved", False))
                    if resolved and not explicit:
                        normalized *= _RESOLVED_RANK_PENALTY
                    bucket["score"] = round(normalized, 2)
                    ties[bucket["id"]] = (resolved, -importance_score, -time_score, bucket["id"])
                    if semantic_match and not text_match:
                        bucket["vector_match"] = True
                    else:
                        bucket.pop("vector_match", None)
                    # 够不到语义线、全靠保底放进来的：线是我们放宽的，不把"没用上"记在它头上。
                    if bucket.get("vector_match") and semantic_score < _VECTOR_RECALL_THRESHOLD:
                        bucket["lifted_in"] = True
                    else:
                        bucket.pop("lifted_in", None)
                    scored.append(bucket)
            except Exception as e:
                logger.warning(
                    f"Scoring failed for bucket {bucket.get('id', '?')} / "
                    f"桶评分失败: {e}"
                )
                continue

        return self._order_by_relevance(scored, ties)[:limit]

    def _matching_number(self, key: str, default: float, high: float = 10.0) -> float:
        """matching 里的一个数：0 就是 0；空着、写错或超出 0~high 用默认值。"""
        raw = (self.config.get("matching") or {}).get(key)
        try:
            value = default if raw is None or isinstance(raw, bool) else float(raw)
        except (TypeError, ValueError):
            return default
        return value if math.isfinite(value) and 0 <= value <= high else default

    @staticmethod
    def _order_by_relevance(scored: list[dict], ties: dict[str, tuple]) -> list[dict]:
        """相关的在前。和一组里最高的那条相差不到 _TIE_WIDTH 分算同分，
        同分先放没结案的，再看重要度、新旧，最后按 id。"""
        ranked = sorted(scored, key=lambda b: b["score"], reverse=True)
        out: list[dict] = []
        while ranked:
            top = ranked[0]["score"]
            n = sum(1 for b in ranked if top - b["score"] < _TIE_WIDTH)
            out += sorted(ranked[:n], key=lambda b: ties[b["id"]])
            ranked = ranked[n:]
        return out

    # ---------------------------------------------------------
    # 三个评分维度的纯函数实现已拆到 bucket_scoring.py；这里保留同名
    # wrapper 方法 —— 测试和历史调用方一直用 bucket_mgr._calc_xxx_score(...)
    # 这种实例方法写法，wrapper 保持该接口不变，同时让实现本身可独立单测/复用。
    # ---------------------------------------------------------
    def _calc_topic_score(self, query: str, bucket: dict) -> float:
        return calc_topic_score(query, bucket, content_weight=self.content_weight)

    def _calc_emotion_score(
        self, q_valence: Optional[float], q_arousal: Optional[float], meta: dict
    ) -> float:
        return calc_emotion_score(q_valence, q_arousal, meta)

    def _calc_time_score(self, meta: dict) -> float:
        """从出生或上次强信号到现在，她来过几天，取近的那个。"""
        ages = []
        for key in ("created", "last_meaningful_at"):
            if meta.get(key):
                try:
                    ages.append(self.visit_clock.days_after(str(meta[key])))
                except ValueError:
                    continue
                except VisitClockError:
                    # 日子表读不出来：大家一样，时间这一维等于没有；搜索照常。
                    return 1.0
        return calc_time_score(min(ages) if ages else None)

    # ---------------------------------------------------------
    # iter 2.0: anchor 系统（坐标系桶，上限默认 24）
    # anchor system — coordinate-system buckets, default cap 24
    # 返修单一号改动五：上限从硬编码改为可配置(config.anchor.max_count)，
    # __init__ 里用实例属性覆盖这个类属性默认值；没配置时行为不变。
    # ---------------------------------------------------------
    ANCHOR_LIMIT = ANCHOR_LIMIT_DEFAULT

    async def count_anchors(self) -> int:
        """Return current count of buckets with anchor=True."""
        # 用 list_all 数；规模小（默认最多 24，可配置调高）所以扫描成本可忽略。
        all_b = await self.list_all(include_archive=False)
        return sum(1 for b in all_b if b.get("metadata", {}).get("anchor"))

    async def set_anchor(self, bucket_id: str, value: bool) -> dict:
        """
        Toggle the anchor flag on a bucket. Hard-rejects if cap reached.
        切换桶的 anchor 标记。设为 True 且当前已满 self.ANCHOR_LIMIT 时拒绝。

        Returns: {"ok": bool, "anchor": bool, "count": int, "limit": int, "error": Optional[str]}
        """
        bucket = await self.get(bucket_id)
        if not bucket:
            return {"ok": False, "error": "bucket not found", "count": 0, "limit": self.ANCHOR_LIMIT}
        current_value = parse_bool(
            bucket["metadata"].get("anchor", False), default=False
        )
        target = parse_bool(value)
        # Idempotent: same state → noop
        if current_value == target:
            count = await self.count_anchors()
            return {"ok": True, "anchor": target, "count": count, "limit": self.ANCHOR_LIMIT, "noop": True}
        if target is True:
            # pinned/protected 与 anchor 互斥：pinned=永远置顶浮现（核心准则），
            # anchor=刻意不浮现（坐标系），两者语义直接矛盾。允许并存会让一个
            # pinned+anchor 桶每会话都以「核心准则」冒头，诱导模型反复 release
            # 却压不住它。这里直接拒绝，提示先 trace(pinned=0) 再改坐标系。
            if bucket["metadata"].get("pinned") or bucket["metadata"].get("protected"):
                return {
                    "ok": False,
                    "error": "这是 pinned 核心准则，不能同时设为 anchor（两者互斥）。要改成坐标系请先 trace(pinned=0)。",
                    "count": await self.count_anchors(),
                    "limit": self.ANCHOR_LIMIT,
                }
            count = await self.count_anchors()
            if count >= self.ANCHOR_LIMIT:
                return {
                    "ok": False,
                    "error": f"anchor 已达上限 {self.ANCHOR_LIMIT}。请先 release 一条再 anchor 新的。",
                    "count": count,
                    "limit": self.ANCHOR_LIMIT,
                }
        # iter 2.0：钉为 anchor 时同步把 source_tool 改为 "anchor"，
        # 释放时恢复为原始来源（保存在 _pre_anchor_source_tool 里）。
        # 这样 dashboard 「按来源筛选」能正确反映桶的当前状态。
        update_kwargs: dict = {"anchor": target}
        bucket_meta = bucket.get("metadata", {})
        if target:
            # 先把当前 source_tool 存为 _pre_anchor_source_tool，再覆写为 "anchor"
            original = bucket_meta.get("source_tool", "")
            update_kwargs["_pre_anchor_source_tool"] = original
            update_kwargs["source_tool"] = "anchor"
        else:
            # 释放：恢复原始 source_tool，清掉临时字段
            original = bucket_meta.get("_pre_anchor_source_tool", "")
            update_kwargs["source_tool"] = original
            update_kwargs["_pre_anchor_source_tool"] = None  # 删除字段
        ok = await self.update(bucket_id, **update_kwargs)
        if not ok:
            return {"ok": False, "error": "update failed", "count": 0, "limit": self.ANCHOR_LIMIT}
        new_count = await self.count_anchors()
        return {"ok": True, "anchor": target, "count": new_count, "limit": self.ANCHOR_LIMIT}

    async def list_anchors(self) -> list[dict]:
        """Return all buckets with anchor=True, sorted by created ascending."""
        all_b = await self.list_all(include_archive=False)
        anchors = [b for b in all_b if b.get("metadata", {}).get("anchor")]
        anchors.sort(key=lambda b: b.get("metadata", {}).get("created", ""))
        return anchors

    # ---------------------------------------------------------
    # v3 Commit A: seed 系统（种子桶，上限默认 30，同 anchor 一套写法）
    # seed system — inheritance-zone buckets for the next blank instance
    # 设计定稿推论四：种子的价值不在被使用，在被继承；资格由 seed:true
    # 显式声明，importance/pinned/anchor 都不自动构成 seed。
    # ---------------------------------------------------------
    SEED_LIMIT = SEED_LIMIT_DEFAULT

    async def count_seeds(self) -> int:
        """Return current count of buckets with seed=True."""
        all_b = await self.list_all(include_archive=False)
        return sum(1 for b in all_b if b.get("metadata", {}).get("seed"))

    async def set_seed(self, bucket_id: str, value: bool) -> dict:
        """
        Toggle the seed flag on a bucket. Hard-rejects if cap reached.
        切换桶的 seed 标记。设为 True 且当前已满 self.SEED_LIMIT 时拒绝。

        与 anchor 不同：seed 不与 pinned/protected/anchor 互斥（这四者是
        正交的承诺——同一桶完全可以既是核心准则又是要继承给下个实例的
        种子），因此这里没有 anchor 那套「pinned 冲突拒绝」分支。

        Returns: {"ok": bool, "seed": bool, "count": int, "limit": int, "error": Optional[str]}
        """
        bucket = await self.get(bucket_id)
        if not bucket:
            return {"ok": False, "error": "bucket not found", "count": 0, "limit": self.SEED_LIMIT}
        current_value = parse_bool(bucket["metadata"].get("seed", False), default=False)
        target = parse_bool(value)
        if current_value == target:
            count = await self.count_seeds()
            return {"ok": True, "seed": target, "count": count, "limit": self.SEED_LIMIT, "noop": True}
        if target is True:
            count = await self.count_seeds()
            if count >= self.SEED_LIMIT:
                return {
                    "ok": False,
                    "error": f"seed 已达上限 {self.SEED_LIMIT}。请先 trace(bucket_id, seed=0) 释放一条再设新的。",
                    "count": count,
                    "limit": self.SEED_LIMIT,
                }
        ok = await self.update(bucket_id, seed=target)
        if not ok:
            return {"ok": False, "error": "update failed", "count": 0, "limit": self.SEED_LIMIT}
        new_count = await self.count_seeds()
        return {"ok": True, "seed": target, "count": new_count, "limit": self.SEED_LIMIT}

    async def list_seeds(self) -> list[dict]:
        """Return all buckets with seed=True, sorted by created ascending."""
        all_b = await self.list_all(include_archive=False)
        seeds = [b for b in all_b if b.get("metadata", {}).get("seed")]
        seeds.sort(key=lambda b: b.get("metadata", {}).get("created", ""))
        return seeds

    # ---------------------------------------------------------
    # v3 Commit B: 信号体系（citation / 强信号 / 反向匹配 / 负反馈记账）
    # ---------------------------------------------------------
    # 字段白名单（设计定稿"字段白名单(G)"）：强信号仅三类，彼此同级——
    # hold 向既有桶追加(hold/core.py 调 record_strong_signal)、
    # trace.meaning_append(trace/core.py 调 record_strong_signal)、
    # citation_credit(record_citation() 内部触发)。一切控制面操作
    # （resolved/digested/pinned/dont_surface/delete/status/weight/name/
    # domain/tags/importance/content 纠错）零正向信号——本节任何方法都
    # 不会被那些路径调用，状态维护和记忆使用彻底分家。
    #
    # 本期不做的事（留给 Commit C）：这里只记录"发生过强信号/负反馈事件"，
    # 不把它们接进 decay_engine 的打分公式——last_meaningful_at 字段与
    # activity_bonus/retention 双轴是 Commit C 的施工范围，本节只产出
    # Commit C 要读的事件流与计数器。
    async def record_citation(self, target_bucket_id: str, *, source: str, location: str = "") -> dict:
        """记一次引用：target 桶在 source 语境下被引用，且实质改变了本次输出。

        citation_event 永不封顶，每次调用都追加一条；citation_credit 有节流：
        同一 target 桶滚动 48h 至多一次（K 的窗口跨度，设计定稿已定案，不是
        待回放参数）。"同轮至多一次"由调用方保证——同一次工具调用内对同一
        target 去重后再调本方法（见 tools/_common.py resolve_citations）。

        provenance edge（source,target,location 幂等关系，挂 first_seen/
        last_seen/event_count）不单独持久化，是 derive_provenance_edges() 对
        citation_event 日志的只读聚合——天然幂等，不会跟事件日志本身漂移。

        Returns: {"ok", "target", "credited", "error"(可选)}
        """
        bucket = await self.get(target_bucket_id)
        if not bucket:
            return {"ok": False, "error": "bucket not found", "target": target_bucket_id, "credited": False}

        now = datetime.now()
        payload = {"source": source, "target": target_bucket_id, "location": location or ""}
        self._record_citation_ledger_event("CitationEvent", target_bucket_id, payload, now)

        # 账没落下来就不算：窗口靠这本账认，没记上还加分，下一次引用又会再加一次。
        credited = (
            not self._citation_credited_within_window(target_bucket_id, now)
            and self._record_citation_ledger_event("CitationCredit", target_bucket_id, payload, now)
        )
        if credited:
            await self.record_strong_signal(target_bucket_id, kind="citation_credit")

        return {"ok": True, "target": target_bucket_id, "credited": credited}

    def _record_citation_ledger_event(
        self, event_type: str, bucket_id: str, payload: dict, at: datetime
    ) -> bool:
        """记上了返回 True。"""
        try:
            self.citation_ledger.append_event(
                event_type=event_type,
                trace_id=bucket_id,
                trace_kind="citation",
                payload={**payload, "at": at.isoformat()},
            )
            return True
        except Exception as exc:
            logger.warning(f"citation ledger record failed for {event_type}:{bucket_id}: {exc}")
            return False

    def _citation_credited_within_window(
        self, bucket_id: str, now: datetime, hours: float = _CITATION_CREDIT_WINDOW_HOURS
    ) -> bool:
        cutoff = now - timedelta(hours=hours)
        for event in self.citation_ledger.iter_events():
            if event.get("event_type") != "CitationCredit" or event.get("trace_id") != bucket_id:
                continue
            try:
                at = parse_iso_datetime((event.get("payload") or {}).get("at"))
            except (ValueError, TypeError):
                continue
            if at >= cutoff:
                return True
        return False

    async def list_citation_events(self, target_bucket_id: str | None = None) -> list[dict]:
        """列出 citation_event 审计日志（只读，供 provenance 聚合/人工核对用）。"""
        events = [
            e for e in self.citation_ledger.iter_events()
            if e.get("event_type") == "CitationEvent"
        ]
        if target_bucket_id:
            events = [e for e in events if e.get("trace_id") == target_bucket_id]
        return events

    async def provenance_edges(self, target_bucket_id: str | None = None) -> list[dict]:
        """target 桶的 provenance edge 聚合视图（幂等，见 derive_provenance_edges）。"""
        events = await self.list_citation_events(target_bucket_id)
        return derive_provenance_edges(events)

    async def record_strong_signal(self, bucket_id: str, *, kind: str) -> None:
        """强信号发生（hold_append / meaning_append / citation_credit，三者
        同级）：清零该桶的 semantic_unused_streak，并推进 last_meaningful_at
        （v3 Commit C：last_meaningful_at 新建字段，维护操作与 surfaced 均
        不得触碰它——全仓库唯一写它的地方就是这里）。不 touch、不
        bump_active、不直接加权，只把"这条记忆刚刚真的被用上了"这件事记下来，
        供 activity_bonus() 读取。
        """
        if kind not in _STRONG_SIGNAL_KINDS:
            raise ValueError(f"强信号没有 {kind!r} 这一种，只有 {' / '.join(_STRONG_SIGNAL_KINDS)}")
        if not await self._clear_streak(bucket_id, last_meaningful_at=now_iso()):
            return
        try:
            self.citation_ledger.append_event(
                event_type="StrongSignal",
                trace_id=bucket_id,
                trace_kind="citation",
                payload={"kind": kind, "at": datetime.now().isoformat()},
            )
        except Exception as exc:
            logger.warning(f"citation ledger strong-signal record failed for {bucket_id}: {exc}")

    async def mark_used_inferred(self, bucket_id: str) -> bool:
        """反向匹配自动层：近逐字但未达合并阈值的候选——标记该桶"被隐式
        用到"，清零 semantic_unused_streak。不加权、不 touch、不算三种强
        信号之一（设计原话"强信号或 used_inferred 清零"并列陈述两条独立
        清零路径，故这里不调用 record_strong_signal）。
        """
        return await self._clear_streak(bucket_id, used_inferred=True)

    def recall_mark(self) -> int:
        """这一次召回的号，端回结果的那一刻领；记 streak 时带上。"""
        self._recall_seq += 1
        return self._recall_seq

    async def _clear_streak(self, bucket_id: str, **updates) -> bool:
        """清零，连同 updates 一起写。读和写在同一把锁里，不会漏掉正在写的那次加一。"""
        cleared_at = self._recall_seq
        async with self._update_locks.setdefault(bucket_id, asyncio.Lock()):
            bucket = await self.get(bucket_id)
            if not bucket:
                return False
            if int(bucket.get("metadata", {}).get("semantic_unused_streak") or 0) != 0:
                updates["semantic_unused_streak"] = 0
            ok = await self._update_locked(bucket_id, **updates)
            if ok:
                self._streak_cleared_at[bucket_id] = max(
                    cleared_at, self._streak_cleared_at.get(bucket_id, 0)
                )
            return ok

    async def queue_fuzzy_review_candidate(
        self, bucket_id: str, *, score: float, preview: str
    ) -> None:
        """模糊语义候选（近逐字阈值以下、仍有相关性）——只进人工队列，
        不自动处理、不碰桶本身任何字段。"""
        try:
            self.citation_ledger.append_event(
                event_type="FuzzyReviewQueued",
                trace_id=bucket_id,
                trace_kind="citation",
                payload={"score": score, "preview": (preview or "")[:200], "at": datetime.now().isoformat()},
            )
        except Exception as exc:
            logger.warning(f"fuzzy review queue record failed for {bucket_id}: {exc}")

    async def list_fuzzy_review_queue(self, limit: int = 50) -> list[dict]:
        """列出待人工复核的模糊语义候选（最新在前）。"""
        events = [
            e for e in self.citation_ledger.iter_events()
            if e.get("event_type") == "FuzzyReviewQueued"
        ]
        events.sort(key=lambda e: (e.get("payload") or {}).get("at", ""), reverse=True)
        return events[:limit]

    async def record_semantic_recall_without_use(self, bucket_id: str, mark: int | None = None) -> None:
        """负反馈记账：一次纯语义召回（vector_match，非关键词/BM25 命中）
        对"还没被用上"的桶记一次 streak。适用范围 importance<6 且非
        pinned/protected/permanent/anchor/seed——重要的、已被保护的桶不该被
        这套"没用上就扣分"的逻辑碰（设计定稿"适用范围"条款）。

        只计数，不改变检索排序——breath_search 的可达性不受影响；streak
        接进衰减打分是 Commit C 的事。

        mark = 这次召回的号（recall_mark()）；不传就当是此刻的召回。号不晚于上次
        清零的，说明召回在前、清零在后，不记。
        """
        if mark is None:
            mark = self.recall_mark()
        async with self._update_locks.setdefault(bucket_id, asyncio.Lock()):
            await self._count_unused_recall(bucket_id, mark)

    async def _count_unused_recall(self, bucket_id: str, mark: int) -> None:
        if mark <= self._streak_cleared_at.get(bucket_id, 0):
            return
        bucket = await self.get(bucket_id)
        if not bucket:
            return
        meta = bucket.get("metadata", {})
        try:
            importance = int(meta.get("importance") or _DEFAULT_IMPORTANCE)
        except (TypeError, ValueError):
            importance = _DEFAULT_IMPORTANCE
        if (
            importance >= _NEGATIVE_FEEDBACK_IMPORTANCE_MAX
            or meta.get("pinned")
            or meta.get("protected")
            or meta.get("type") == "permanent"
            or parse_bool(meta.get("anchor"), default=False)
            or parse_bool(meta.get("seed"), default=False)
        ):
            return
        current = int(meta.get("semantic_unused_streak") or 0)
        await self._update_locked(bucket_id, semantic_unused_streak=current + 1)

    # ---------------------------------------------------------
    # v3 Commit D: supersede + derived_freshness sidecar
    # ---------------------------------------------------------
    # 桶级 superseded_by 关系：旧桶正文不改，处置人工（mark_superseded() 是
    # 显式调用，不是自动检测）。derived_freshness 是独立 sidecar 索引
    # （<base_dir>/_derived_freshness.json），文件/桶本体一字不碰——三入口
    # （wake 的"自我"段与留言板段、file_read、Dashboard 桶详情）渲染时读它
    # 注入警示，校准（clear_derived_stale）后三入口同步看不到，因为三处读的
    # 是同一份 sidecar，不需要"分别清"。

    def _derived_freshness_path(self) -> str:
        return os.path.join(self.base_dir, "_derived_freshness.json")

    def _load_derived_freshness(self) -> dict:
        path = self._derived_freshness_path()
        if not os.path.isfile(path):
            return {}
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning(f"derived_freshness 读取失败，视为空: {exc}")
            return {}

    def _save_derived_freshness(self, data: dict) -> None:
        path = self._derived_freshness_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2, sort_keys=True)
        os.replace(tmp, path)

    async def get_derived_stale(self, path: str) -> list[dict]:
        """三入口共用的读接口：path 是 provenance edge 的 source（裸
        bucket_id 或 "file:<name>"）。没有陈旧标记返回空列表。"""
        data = self._load_derived_freshness()
        return list(data.get(path, []))

    async def mark_derived_stale(
        self, path: str, *, stale_by: str, location: str,
        supersede_type: str, precision: str, replaced_by: str = "",
    ) -> None:
        """给 path 加一条陈旧标记。stale_by=本处引用的、现已过期的旧事实桶
        id；replaced_by=取代它的新事实桶 id（两个都存，警示文案两个都要
        点名，只存一个会让"谁取代谁"说反）。幂等：同一个
        (path, stale_by, location) 不重复追加（供
        _propagate_supersede_staleness 重复调用/迁移脚本重跑安全）。
        """
        data = self._load_derived_freshness()
        entries = data.setdefault(path, [])
        for e in entries:
            if e.get("stale_by") == stale_by and e.get("location") == location:
                return
        entries.append({
            "stale_by": stale_by,
            "replaced_by": replaced_by,
            "location": location,
            "marked_at": now_iso(),
            "supersede_type": supersede_type,
            "precision": precision,
        })
        self._save_derived_freshness(data)

    async def clear_derived_stale(self, path: str, *, stale_by: str | None = None) -> int:
        """校准：清除 path 下的陈旧标记（不传 stale_by 清该 path 全部；传了
        只清对应那一条来源）。返回清除条数。三入口共用同一份 sidecar，这里
        清一次，wake/file_read/Dashboard 三处渲染下次读到的都是清过的状态，
        不需要三处分别清。"""
        data = self._load_derived_freshness()
        entries = data.get(path)
        if not entries:
            return 0
        if stale_by is None:
            removed = len(entries)
            data.pop(path, None)
        else:
            remaining = [e for e in entries if e.get("stale_by") != stale_by]
            removed = len(entries) - len(remaining)
            if remaining:
                data[path] = remaining
            else:
                data.pop(path, None)
        if removed:
            self._save_derived_freshness(data)
        return removed

    async def _read_source_text(self, source: str) -> str | None:
        """provenance edge 的 source 要么是 "file:<name>"（files/ 下的文档），
        要么是裸 bucket_id（另一个桶的正文引用了它）。找不到/读取失败返回
        None，调用方据此降级到"引用行为"级精度。"""
        if source.startswith("file:"):
            name = source[len("file:"):]
            try:
                path = safe_path(os.path.join(self.base_dir, "files"), name)
            except ValueError:
                return None
            if not path.is_file():
                return None
            try:
                return path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                return None
        bucket = await self.get(source)
        return bucket.get("content") if bucket else None

    async def _propagate_supersede_staleness(
        self, bucket_id: str, superseded_by: str, supersede_type: str
    ) -> int:
        """superseded_by 生效后，把 provenance 里引用过这个桶的每个 source
        标进 derived_freshness sidecar。两级精度（F 裁定 2026-08-09）：
        source 正文里能找到字面 [bucket_id:xxx] 标记的，定位到具体行号
        （"段"级）；只有 cited 记录、正文里没有字面标记的，退化到"引用
        行为"级（诚实条款承认的当前颗粒度上限，claim/span 细粒度列三期）。
        """
        edges = await self.provenance_edges(bucket_id)
        marked = 0
        for edge in edges:
            source = edge.get("source") or ""
            if not source:
                continue
            text = await self._read_source_text(source)
            line_no = find_marker_line(text, bucket_id) if text is not None else None
            if line_no is not None:
                await self.mark_derived_stale(
                    source, stale_by=bucket_id, replaced_by=superseded_by, location=f"line:{line_no}",
                    supersede_type=supersede_type, precision="paragraph",
                )
            else:
                await self.mark_derived_stale(
                    source, stale_by=bucket_id, replaced_by=superseded_by,
                    location=str(edge.get("location") or ""),
                    supersede_type=supersede_type, precision="citation",
                )
            marked += 1
        return marked

    async def mark_superseded(
        self, bucket_id: str, *, superseded_by: str, supersede_type: str, effective_at: str = "",
        also: dict | None = None,
    ) -> dict:
        """把 bucket_id 标记为被 superseded_by 取代。标记本身不改旧正文；
        处置人工——这是显式调用，不是自动检测。

        also = 同一次要写的其他字段（trace 一起传的），合成一次落盘：
        要么都写进去，要么 ok=False 什么都没写。

        Returns: {"ok", "superseded_by", "marked_stale_count", "error"(可选)}
        """
        if supersede_type not in SUPERSEDE_TYPES:
            return {
                "ok": False,
                "error": f"supersede_type 必须是 {sorted(SUPERSEDE_TYPES)} 之一，收到 {supersede_type!r}",
            }
        if bucket_id == superseded_by:
            return {"ok": False, "error": "不能标记为被自己取代"}
        old_bucket = await self.get(bucket_id)
        if not old_bucket:
            return {"ok": False, "error": f"bucket not found: {bucket_id}"}
        new_bucket = await self.get(superseded_by)
        if not new_bucket:
            return {"ok": False, "error": f"新事实桶不存在: {superseded_by}"}

        updates: dict = {**(also or {}), "superseded_by": superseded_by, "supersede_type": supersede_type}
        if effective_at:
            updates["supersede_effective_at"] = effective_at
        ok = await self.update(bucket_id, **updates)
        if not ok:
            return {"ok": False, "error": "update failed"}

        marked = await self._propagate_supersede_staleness(bucket_id, superseded_by, supersede_type)
        return {"ok": True, "superseded_by": superseded_by, "marked_stale_count": marked}

    async def queue_legacy_claim_candidate(self, *, path: str, bucket_id: str, location: str) -> None:
        """tools/migrate_legacy_claim_index.py 专用：字面 [bucket_id:xxx]
        标记命中、且该桶已被 superseded_by 标记，但 provenance 里没有这次
        引用的记录（早于 Commit B 上线，或者从没走过 cited 参数）——不确定
        "该不该标 stale"，只进候选队列，不自动写入 derived_freshness（设计
        定稿"不确定匹配只进候选队列，禁止自动标 stale"）。
        """
        try:
            self.citation_ledger.append_event(
                event_type="LegacyClaimCandidate",
                trace_id=bucket_id,
                trace_kind="citation",
                payload={"path": path, "bucket_id": bucket_id, "location": location, "at": datetime.now().isoformat()},
            )
        except Exception as exc:
            logger.warning(f"legacy claim candidate record failed for {path}:{bucket_id}: {exc}")

    async def list_legacy_claim_candidates(self, limit: int = 50) -> list[dict]:
        """列出待人工复核的 legacy claim 候选（最新在前）。"""
        events = [
            e for e in self.citation_ledger.iter_events()
            if e.get("event_type") == "LegacyClaimCandidate"
        ]
        events.sort(key=lambda e: (e.get("payload") or {}).get("at", ""), reverse=True)
        return events[:limit]

    # ---------------------------------------------------------
    # List all buckets
    # 列出所有桶
    # ---------------------------------------------------------
    async def get_triggered_feels(self, source_bucket_id: str) -> list[dict]:
        """
        Return all feel buckets whose triggered_by == source_bucket_id.
        只扫 feel_dir，O(feel桶数) 而非 O(全库)。iter 2.0 §10 U-04 优化反向链查询。
        每条返回 {id, name, created}。
        """
        results = []
        for _root, _fname, file_path in self._iter_md_files([self.feel_dir]):
            bucket = self._load_bucket(file_path)
            if not bucket:
                continue
            meta = bucket.get("metadata", {})
            if meta.get("triggered_by") == source_bucket_id:
                results.append({
                    "id": bucket["id"],
                    "name": meta.get("name") or bucket["id"],
                    "created": meta.get("created", ""),
                })
        results.sort(key=lambda x: x.get("created", ""), reverse=True)
        return results

    async def list_all(self, include_archive: bool = False) -> list[dict]:
        """
        Recursively walk directories (including domain subdirs), list all buckets.
        递归遍历目录（含域子目录），列出所有记忆桶。
        """
        if include_archive:
            buckets = []
            dirs = list(self._active_dirs) + [self.archive_dir]
            for _root, _fname, file_path in self._iter_md_files(dirs):
                bucket = self._load_bucket(file_path)
                if bucket:
                    buckets.append(bucket)
            return buckets

        # Active buckets use a parsed cache, but Obsidian/Git/manual edits may
        # bypass BucketManager. Periodically stat the Markdown files; parsing
        # is only repeated when path/mtime/size changed.
        async with self._active_cache_lock:
            previous_cache: list[dict] | None = None
            now = time.monotonic()
            if self._active_cache is not None:
                poll_due = (
                    self.external_change_poll_seconds == 0
                    or now - self._last_file_state_check
                    >= self.external_change_poll_seconds
                )
                if not poll_due:
                    return [dict(bucket) for bucket in self._active_cache]

                current_state = self._scan_active_file_state()
                self._last_file_state_check = now
                if current_state == self._active_file_state:
                    return [dict(bucket) for bucket in self._active_cache]

                previous_cache = [dict(bucket) for bucket in self._active_cache]
                self._active_cache = None
                self._bm25_dirty = True
                self._external_changes_detected += 1
                self._last_external_change = now_iso()

            buckets = []
            for _root, _fname, file_path in self._iter_md_files(self._active_dirs):
                bucket = self._load_bucket(file_path)
                if bucket:
                    buckets.append(bucket)

            self._active_cache = [dict(bucket) for bucket in buckets]
            self._active_file_state = self._scan_active_file_state()
            self._last_file_state_check = time.monotonic()
            if previous_cache is not None:
                self._reconcile_external_changes(previous_cache, buckets)

            return buckets

    # ---------------------------------------------------------
    # Statistics (counts per category + total size)
    # 统计信息（各分类桶数量 + 总体积）
    # ---------------------------------------------------------
    async def get_stats(self) -> dict:
        """
        Return memory bucket statistics (including domain subdirs).
        返回记忆桶的统计数据。
        """
        stats: dict[str, Any] = {
            "permanent_count": 0,
            "dynamic_count": 0,
            "archive_count": 0,
            "feel_count": 0,
            "plan_count": 0,
            "letter_count": 0,
            "total_size_kb": 0.0,
            "domains": {},
        }

        for subdir, key in [
            (self.permanent_dir, "permanent_count"),
            (self.dynamic_dir, "dynamic_count"),
            (self.archive_dir, "archive_count"),
            (self.feel_dir, "feel_count"),
            (self.plan_dir, "plan_count"),
            (self.letter_dir, "letter_count"),
        ]:
            if not os.path.exists(subdir):
                continue
            for root, _, files in os.walk(subdir):
                for f in files:
                    if f.endswith(".md"):
                        stats[key] += 1
                        fpath = os.path.join(root, f)
                        try:
                            stats["total_size_kb"] += os.path.getsize(fpath) / 1024
                        except OSError:
                            pass
                        # Per-domain counts / 每个域的桶数量
                        domain_name = os.path.basename(root)
                        if domain_name != os.path.basename(subdir):
                            stats["domains"][domain_name] = stats["domains"].get(domain_name, 0) + 1

        return stats

    # ---------------------------------------------------------
    # Archive bucket (move from permanent/dynamic into archive)
    # 归档桶（从 permanent/dynamic 移入 archive）
    # Called by decay engine to simulate "forgetting"
    # 由衰减引擎调用，模拟"遗忘"
    # ---------------------------------------------------------
    async def archive(self, bucket_id: str) -> bool:
        """
        Move a bucket into the archive directory (preserving domain subdirs).
        将指定桶移入归档目录（保留域子目录结构）。
        """
        file_path = self._find_bucket_file(bucket_id)
        if not file_path:
            return False

        try:
            # Read once, get domain info and update type / 一次性读取
            post = frontmatter.load(file_path)
            domain: list[str] = post.get("domain") or [_DEFAULT_DOMAIN_NAME]  # type: ignore[assignment]
            primary_domain = self._primary_domain(domain)
            archive_subdir = os.path.join(self.archive_dir, primary_domain)
            os.makedirs(archive_subdir, exist_ok=True)

            dest = safe_path(archive_subdir, os.path.basename(file_path))
            # 防撞名：archive/ 里已有同名文件时，追加 bucket_id 后缀，避免 shutil.move
            # 把一条早先归档的记忆悄悄覆盖掉（与 delete() 的软删除保护一致）。
            if os.path.exists(dest) and os.path.abspath(dest) != os.path.abspath(file_path):
                stem = os.path.splitext(os.path.basename(file_path))[0]
                dest = safe_path(archive_subdir, f"{stem}_{bucket_id}.md")

            # Update type marker then move file / 更新类型标记后移动文件
            post["type"] = "archived"
            _atomic_write_text(file_path, frontmatter.dumps(post))

            # Use shutil.move for cross-filesystem safety
            # 使用 shutil.move 保证跨文件系统安全
            shutil.move(file_path, str(dest))
        except Exception as e:
            logger.error(
                f"Failed to archive bucket / 归档桶失败: {bucket_id}: {e}"
            )
            return False

        self._invalidate_bm25()
        logger.info(f"Archived bucket / 归档记忆桶: {bucket_id} → archive/{primary_domain}/")
        self._record_v3_bucket_event(
            "archive",
            bucket_id,
            str(post.get("type") or "archived"),
            post.content or "",
            dict(post.metadata),
        )
        self._record_ledger_event(
            "TraceArchived",
            bucket_id,
            str(post.get("type") or "archived"),
            post.content or "",
            dict(post.metadata),
        )
        return True

    # ---------------------------------------------------------
    # iter 1.8: 收集全库已有 tag 集合，用于 first_of_kind 检测
    # Collect all tags currently in the vault (excluding archive)
    # 返回 set[str]；空 vault 返回空 set；遇异常返回 None 提示调用方放弃
    # ---------------------------------------------------------
    def _collect_all_tags(self) -> Optional[set]:
        tags = set()
        # 不包括 archive：归档桶代表“过去”，不应阻止“第一次”判定
        # archive_dir is excluded — archived buckets are "the past", they
        # shouldn't block a tag from being marked first_of_kind today.
        for _root, _fname, full_path in self._iter_md_files(self._active_dirs):
            try:
                post = frontmatter.load(full_path)
                for t in list(post.get("tags") or []):  # type: ignore[call-overload]
                    if t:
                        tags.add(str(t))
            except Exception:
                # 单个桶解析失败不影响整体；first_of_kind 是软特性
                continue
        return tags

    # ---------------------------------------------------------
    # Internal: find bucket file across all three directories
    # 内部：在三个目录中查找桶文件
    # ---------------------------------------------------------
    def _find_bucket_file(self, bucket_id: str) -> Optional[str]:
        """
        Recursively search permanent/dynamic/archive for a bucket file
        matching the given ID.
        在 permanent/dynamic/archive 中递归查找指定 ID 的桶文件。
        """
        if not bucket_id:
            return None
        # 含 archive：软删除后的桶仍然需要可被内部路径查找。
        dirs = [self.permanent_dir, self.dynamic_dir, self.archive_dir,
                self.feel_dir, self.plan_dir, self.letter_dir]
        candidates = []
        for _root, fname, full_path in self._iter_md_files(dirs):
            name_part = fname[:-3]  # remove .md
            if name_part == bucket_id or name_part.endswith(f"_{bucket_id}"):
                return full_path
            candidates.append(full_path)
        # Fallback: check frontmatter id field (for imported files where filename ≠ id)
        for full_path in candidates:
            try:
                post = frontmatter.load(full_path)
                if post.get("id") == bucket_id:
                    return full_path
            except Exception:
                pass
        return None

    # ---------------------------------------------------------
    # Internal: load bucket data from .md file
    # 内部：从 .md 文件加载桶数据
    # ---------------------------------------------------------
    @staticmethod
    def _sanitize_text(text: str) -> str:
        """F-04 fix: 清除 NUL、危险控制字符和双向覆写符（Unicode bidi override / isolate）。

        保留 \\n（LF）、\\r（CR）、\\t（Tab）。
        清除范围：
          U+0000~U+0008, U+000B, U+000C, U+000E~U+001F, U+007F（C0/C1 控制字符）
          U+202A~U+202E 双向控制符（LRE / RLE / PDF / LRO / RLO）
          U+2066~U+2069 双向隔离符（LRI / RLI / FSI / PDI）
        Emoji 与 CJK 不受影响。
        """
        _ctrl_table = {
            c: None
            for c in list(range(0x00, 0x09))    # 0x00..0x08
            + [0x0B, 0x0C]                       # VT, FF
            + list(range(0x0E, 0x20))            # 0x0E..0x1F
            + [0x7F]                             # DEL
            + list(range(0x202A, 0x202F))        # bidi controls 0x202A..0x202E
            + list(range(0x2066, 0x206A))        # bidi isolates 0x2066..0x2069
        }
        return str(text).translate(_ctrl_table)

    @staticmethod
    def _sanitize_float_field(value, default: float) -> float:
        """从任意格式提取 float（兼容 'V0.9'、'[我的视角:V0.3]'、0.9 等老格式）"""
        if isinstance(value, (int, float)):
            numeric = float(value)
            if not math.isfinite(numeric):
                return default
            return max(0.0, min(1.0, numeric))
        try:
            nums = re.findall(r'[-+]?\d*\.?\d+', str(value))
            if not nums:
                return default
            numeric = float(nums[0])
            if not math.isfinite(numeric):
                return default
            return max(0.0, min(1.0, numeric))
        except Exception:
            return default

    @classmethod
    def _normalize_metadata_value(cls, value):
        """Return JSON-safe metadata values from YAML frontmatter reads."""
        if isinstance(value, datetime):
            return value.isoformat()
        if isinstance(value, date):
            return value.isoformat()
        if isinstance(value, dict):
            return {k: cls._normalize_metadata_value(v) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return [cls._normalize_metadata_value(v) for v in value]
        return value

    def _load_bucket(self, file_path: str) -> Optional[dict]:
        """
        Parse a Markdown file and return structured bucket data.
        解析 Markdown 文件，返回桶的结构化数据。
        """
        try:
            post = frontmatter.load(file_path)
            metadata = {
                key: self._normalize_metadata_value(value)
                for key, value in dict(post.metadata).items()
            }
            domain_value = metadata.get("domain")
            if isinstance(domain_value, str):
                metadata["domain"] = [domain_value] if domain_value.strip() else []
            elif domain_value is None:
                metadata["domain"] = []
            elif not isinstance(domain_value, list):
                metadata["domain"] = list(domain_value) if isinstance(domain_value, tuple) else [str(domain_value)]
            # 兼容老桶可能存储了 'V0.9'、'[我的视角:V0.3]' 等字符串格式
            for field, default in (("valence", 0.5), ("arousal", 0.3)):
                if field in metadata:
                    metadata[field] = self._sanitize_float_field(metadata[field], default)
            return {
                "id": post.get("id", Path(file_path).stem),
                "metadata": metadata,
                "content": post.content,
                "path": file_path,
            }
        except Exception as e:
            logger.warning(
                f"Failed to load bucket file / 加载桶文件失败: {file_path}: {e}"
            )
            return None
