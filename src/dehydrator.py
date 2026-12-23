"""
========================================
dehydrator.py — 调用 LLM 做「脱水压缩 / 合并 / 打标 / 拆分」
========================================

这个文件包住对外部 LLM 的所有 prompt 和调用。tools/hold、tools/grow、
tools/dream 等都通过它来「让模型做内容理解」，自身不直接拼 prompt。

关键行为：
- dehydrate(content)：把长内容压成高密度摘要，省 token
- merge(old, new)：揉合新旧内容并保持桶体积大致恒定
- analyze(content)：返回 {domain, valence, arousal, tags, suggested_name, importance}
- digest(content)：把日记/长文拆成 2~6 条独立条目（grow 用）
- 走 OpenAI 兼容客户端（DeepSeek / Ollama / LM Studio / vLLM / Gemini 都行）
- SQLite 缓存脱水结果，避免对相同内容重复调用 API

不做什么（边界）：
- 不读写记忆桶文件（不知道 bucket 是什么形态）
- 不决定何时调用、不做去重判断（hold/grow 决定）
- 没 API key 时不报错，返回降级结果（让上层决定怎么办）

对外暴露：Dehydrator 类（dehydrate / merge / analyze / digest）和默认 prompt 字符串
========================================
"""


import os
import re
import json
import asyncio
import hashlib
import sqlite3
import logging
from typing import Optional

from openai import AsyncOpenAI

from utils import clean_llm_json, count_tokens_approx, ombre_lang, parse_bool, positive_float, t as _t

try:
    from provider_detect import is_gemini_native_host, strip_native_resource_prefix
except ImportError:  # pragma: no cover
    from .provider_detect import (  # type: ignore
        is_gemini_native_host,
        strip_native_resource_prefix,
    )

logger = logging.getLogger("ombre_brain.dehydrator")


# ============================================================
# 调参面板 / Tunable constants
# ------------------------------------------------------------
# rule.md §①：禁裸魔法数字。这些原本散在五个 _api_* 方法中，
# 集中后调参一眼看完；prompt 模板本身仍在下面以可读性优先。
# ============================================================

# --- 脱水缓存版本号 ---
# 改任何会影响脱水/合并输出的 prompt 时 +1，使存量缓存自然失效（见 _content_key）。
# v2：DEHYDRATE/MERGE 加入「视角铁律」，强制保留第一人称（我 / 人名）。
# v3：脱水结果只接受既定 JSON schema，隔离模型追加的评论、立场与未知字段。
_PROMPT_VERSION = 3

# --- LLM 默认参数 ---
_DEFAULT_MODEL = "gemini-2.0-flash"
_DEFAULT_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/openai/"
_DEFAULT_MAX_TOKENS = 1024
_DEFAULT_TEMPERATURE = 0.1
_API_TIMEOUT_SECONDS = 60.0

# --- 瞬时错误重试（Gemini 免费层偶发 429 / 503，详见 README 故障表）---
# 总尝试 = 1 次初始 + (max_attempts-1) 次重试；退避 base*2^attempt 秒。
_RETRY_MAX_ATTEMPTS = 3
_RETRY_BASE_DELAY = 0.8
_RETRY_STATUS = {429, 500, 502, 503, 504}

# --- 脱水 API 最终失败时的本地降级：返回原文截断片段的字符上限 ---
# 设计：API（含重试）彻底失败时，宁可返回未压缩的原文片段，也不让上层
# breath/dream 拿不到内容（rule.md §1.5 允许降级）。不写缓存，API 恢复后自动重压。
_DEHYDRATE_FALLBACK_CHARS = 300

# --- 该多长才需要压缩（低于该 token 数直接走原文）---
_DEHYDRATE_MIN_TOKENS = 100

# --- 各 API 调用的内容截断上限（防 prompt token 超范围）---
_DEHYDRATE_INPUT_LIMIT = 3000
_MERGE_INPUT_LIMIT = 2000     # 新旧各一份
_ANALYZE_INPUT_LIMIT = 2000
DIGEST_INPUT_LIMIT = 5000     # 一天的日记量较大；超过的由 grow 入口整次报错
_PLAN_JUDGE_INPUT_LIMIT = 1500  # plan 与 new event 各一份

# --- 各专用调用的 max_tokens 覆盖 ---
_ANALYZE_MAX_TOKENS = 4096      # Gemini 2.5 thinking 会消耗大量 token，需留足余量
_DIGEST_MAX_TOKENS = 8192       # 日记拆条内容多，thinking + 输出都需要足量空间
_PLAN_JUDGE_MAX_TOKENS = 2048   # thinking 模型下 200 token 完全不够
_PLAN_JUDGE_TEMPERATURE = 0.0   # 判定需确定性
_DIGEST_TEMPERATURE = 0.0       # 拆条需确定性

# --- 默认情感坐标（与 bucket_manager 中保持一致）---
_DEFAULT_VALENCE = 0.5  # 0=极负, 1=极正
_DEFAULT_AROUSAL = 0.3  # 0=完全平静, 1=极激动

# --- 打标/整理失败时的 domain 兜底值：这不是模型生成的字段（API 没返回/
# 解析失败时用），但同样会显示给人看，工单 D-4 二期一并按 OMBRE_LANG 切换，
# 避免英文内容的桶在打标失败时冒出一个"未分类"。---
_DEFAULT_DOMAIN_ZH = "未分类"
_DEFAULT_DOMAIN_EN = "unclassified"


def _default_domain() -> list[str]:
    return [_DEFAULT_DOMAIN_EN] if ombre_lang() == "en" else [_DEFAULT_DOMAIN_ZH]

# --- 输出截断长度 ---
_TAGS_MAX = 15           # tags 最多保留几个
_DOMAIN_MAX = 3          # domain 最多保留几个（rule.md 推荐选 1~2 个）
_NAME_MAX_CHARS = 20     # suggested_name 上限
_PLAN_REASON_MAX = 200   # plan 判定 reason 上限
_PARSE_ERR_PREVIEW = 200  # JSON 解析失败时日志中 raw 预览长度

# --- importance 范围（与哲学边界一致）---
_IMPORTANCE_MIN = 1
_IMPORTANCE_MAX = 10
_DEFAULT_IMPORTANCE = 5


def chat_completion_token_limit(model: str, limit: int) -> dict[str, int]:
    """按 Chat Completions 模型族选输出 token 参数名。

    GPT-5.x 系列废弃了 max_tokens，改用 max_completion_tokens；旧模型仍只认
    max_tokens。传错参数名对方直接 400，所以按 model 前缀分流，而不是全局改名。
    """
    model_id = (
        (model or "")
        .strip()
        .lower()
        .removeprefix("models/")
        .rsplit("/", 1)[-1]
    )
    uses_completion_tokens = model_id == "gpt-5" or model_id.startswith(
        ("gpt-5-", "gpt-5.")
    )
    key = "max_completion_tokens" if uses_completion_tokens else "max_tokens"
    return {key: limit}


# --- Dehydration prompt: instructs cheap LLM to compress information ---
# --- 脱水提示词：指导廉价 LLM 压缩信息 ---
# --- Perspective rule (shared) ---
# --- 视角铁律（脱水/合并共用）---
# BUG FIX：原文是 AI 第一人称写下的（"我也在她这里看到了自己没见过的碎片"），
# 但脱水/合并后被改写成第三人称（"双方在互动中互相发现对方未知的情感碎片"），
# 视角丢失。压缩本应保密度、不应改人称。下面这条规则注入 system prompt 强制保留：
#   AI 一方恒用「我」；人类一方一律用其名字称呼（由 config.human 注入）。
# 禁止 双方 / 对方 / 用户 / TA 等抹掉视角的中性第三人称。
# 工单 D-4 二期：加英文版，_perspective_rule 按 OMBRE_LANG 分派——它拼在
# DEHYDRATE_PROMPT/MERGE_PROMPT 后面组成同一份 system prompt，中英不能各说
# 各话，否则模型看到的是半中半英的说明。
def _perspective_rule_zh(human: str) -> str:
    return (
        "\n\n【视角铁律——最高优先级，违反即视为压缩失败】\n"
        "以下内容是「我」（AI）以第一人称写下的记忆。压缩/合并只改密度，绝不改人称：\n"
        f"- AI 自身永远用「我」，不要换成「AI」「助手」「TA」。\n"
        f"- 人类那一方一律称呼「{human}」（原文里的「你/她/他」都指「{human}」，按名字还原）。\n"
        "- 严禁把「我」和「" + human + "」合并成「双方」「彼此」「对方」「用户」等抹掉视角的中性词。\n"
        "- 谁做的动作、谁的感受，就归到谁名下，不得混同或对调。\n"
        "示例：『我也在她这里看到了自己没见过的碎片』\n"
        f"  ✗ 错（视角丢失）：双方在互动中互相发现对方未知的情感碎片\n"
        f"  ✓ 对（视角保留）：我在{human}这里看到了自己没见过的碎片"
    )


def _perspective_rule_en(human: str) -> str:
    return (
        "\n\n[PERSPECTIVE RULE — highest priority; violating this counts as a "
        "failed compression]\n"
        "The following is a memory written in first person by \"I\" (the AI). "
        "Compression/merging may only change density, never the point of "
        "view:\n"
        "- The AI side is always \"I\" — never swap it for \"the AI\", \"the "
        "assistant\", or \"they\".\n"
        f"- The human side is always called \"{human}\" (any \"you/she/he\" "
        f"in the source text refers to {human} — restore it to the name).\n"
        "- Never collapse \"I\" and \"" + human + "\" into neutral, "
        "perspective-erasing phrases like \"both of us\", \"each other\", "
        "\"the other party\", or \"the user\".\n"
        "- Whoever did the action, whoever felt the feeling — attribute it "
        "to that person; don't merge or swap them.\n"
        "Example: \"I also saw in her a fragment of myself I'd never seen "
        "before.\"\n"
        "  ✗ wrong (perspective lost): Both parties discovered emotional "
        "fragments unknown to each other during the interaction\n"
        f"  ✓ right (perspective kept): I saw in {human} a fragment of "
        "myself I'd never seen before"
    )


def _perspective_rule(human: str) -> str:
    """按 OMBRE_LANG 选中/英文版视角铁律。"""
    return _perspective_rule_en(human) if ombre_lang() == "en" else _perspective_rule_zh(human)


# 工单 D-4 二期：四个 prompt 里"模型生成的字段必须用英文写"这条硬规则，
# 中文版没有对应句（中文本身就是默认语言，不需要强调）；英文版各自嵌一句，
# 用词按各 prompt 的字段名单独写，不用共享一条泛化文案，避免读起来像贴片。
DEHYDRATE_PROMPT = """你是一个信息压缩专家。请将以下内容脱水为紧凑摘要。

压缩规则：
1. 提取所有核心事实，去除冗余修饰和重复
2. 保留最新的情绪状态和态度
3. 保留所有待办/未完成事项
4. 关键数字、日期、名称必须保留
5. 目标压缩率 > 70%
6. 严格保留第一人称视角（见下方视角铁律）
7. 只输出摘要 JSON，JSON 结束后立即停止；禁止附加自己的评论与立场、解释、道德判断、合规声明或角色代入
8. 只复述输入中明确存在的信息，不得生成原文中不存在的观点、结论或待办

输出格式（纯 JSON，无其他内容）：
{
  "core_facts": ["事实1", "事实2"],
  "emotion_state": "当前情绪关键词",
  "todos": ["待办1", "待办2"],
  "keywords": ["关键词1", "关键词2"],
  "summary": "50字以内的核心总结"
}"""


DEHYDRATE_PROMPT_EN = """You are an information-compression expert. Dehydrate the following content into a compact summary.

Compression rules:
1. Extract every core fact; strip redundant modifiers and repetition
2. Keep the latest emotional state and attitude
3. Keep every unfinished/pending item
4. Keep all key numbers, dates, and names
5. Target compression ratio > 70%
6. Strictly preserve first-person perspective (see the perspective rule below)
7. Output only the summary JSON, then stop immediately — no added commentary, stance, explanation, moral judgment, compliance statement, or role-play
8. Only restate information explicitly present in the input; never invent opinions, conclusions, or todos that aren't there
9. Write every field value (core_facts, emotion_state, todos, keywords, summary) in English

Output format (pure JSON, nothing else):
{
  "core_facts": ["fact 1", "fact 2"],
  "emotion_state": "current emotional keyword",
  "todos": ["todo 1", "todo 2"],
  "keywords": ["keyword 1", "keyword 2"],
  "summary": "core summary, under 50 words"
}"""


# --- Diary digest prompt: split daily notes into independent memory entries ---
# --- 日记整理提示词：把一大段日常拆分成多个独立记忆条目 ---
DIGEST_PROMPT = """你是一个日记整理专家。她/他会发送一段包含今天各种事情的文本（可能很杂乱），请你将其拆分成多个独立的记忆条目。

整理规则：
1. 每个条目应该是一个独立的主题/事件（不要混在一起）
2. 为每个条目自动分析元数据
3. 去除无意义的口水话和重复信息，保留核心内容
4. 同一主题的零散信息应合并为一个条目
5. 如果有待办事项，单独提取为一个条目
6. 单个条目内容不少于50字，过短的零碎信息合并到最相关的条目中
7. 总条目数控制在 2~6 个，避免过度碎片化
8. 在 content 中对人名、地名、专有名词用 [[双链]] 标记（如 [[人名]]、[[专有名词]]），普通词汇不要加

输出格式（纯 JSON 数组，无其他内容）：
[
  {
    "name": "条目标题（10字以内）",
    "content": "整理后的内容",
    "domain": ["主题域1"],
    "valence": 0.7,
    "arousal": 0.4,
    "tags": ["核心词1", "核心词2", "扩展词1", "扩展词2"],
    "importance": 5
  }
]

tags 生成规则：先从原文精准提取 3~5 个核心词，再引申扩展 5~8 个语义相关词（近义词、上位词、关联场景词），合并为一个数组。

主题域可选（选最精确的 1~2 个，只选真正相关的）：
  日常: ["饮食", "穿搭", "出行", "居家", "购物"]
  人际: ["家庭", "恋爱", "友谊", "社交"]
  成长: ["工作", "学习", "考试", "求职"]
  身心: ["健康", "心理", "睡眠", "运动"]
  兴趣: ["游戏", "影视", "音乐", "阅读", "创作", "手工"]
  数字: ["编程", "AI", "硬件", "网络"]
  事务: ["财务", "计划", "待办"]
  内心: ["情绪", "回忆", "梦境", "自省"]
importance: 1-10，根据内容重要程度判断
valence: 0~1（0=消极, 0.5=中性, 1=积极）
arousal: 0~1（0=平静, 0.5=普通, 1=激动）"""


DIGEST_PROMPT_EN = """You are a diary-organizing expert. She/he will send a block of text covering various things from today (it may be messy) — split it into multiple independent memory entries.

Organizing rules:
1. Each entry should be one independent topic/event (don't mix unrelated things together)
2. Auto-analyze metadata for each entry
3. Strip meaningless filler and repetition; keep the core content
4. Scattered notes on the same topic should be merged into one entry
5. If there are pending items, extract them as their own entry
6. Each entry's content should be at least 50 words; merge overly short fragments into the most relevant entry
7. Keep the total entry count to 2-6, avoid over-fragmenting
8. Inside `content`, mark person names, place names, and proper nouns with [[wikilinks]] (e.g. [[name]], [[proper noun]]); don't mark ordinary words
9. Write every field value (name, content, domain, tags) in English

Output format (pure JSON array, nothing else):
[
  {
    "name": "entry title (under 10 words)",
    "content": "organized content",
    "domain": ["topic domain 1"],
    "valence": 0.7,
    "arousal": 0.4,
    "tags": ["core word 1", "core word 2", "extended word 1", "extended word 2"],
    "importance": 5
  }
]

tags generation rule: first precisely extract 3-5 core words from the source text, then extend with 5-8 more semantically related words (synonyms, hypernyms, related-scene words), merged into one array.

Topic domains (pick the 1-2 most precise, only truly relevant ones):
  daily: ["food", "outfit", "commute", "home", "shopping"]
  relationships: ["family", "romance", "friendship", "social"]
  growth: ["work", "study", "exams", "job search"]
  body & mind: ["health", "mental health", "sleep", "exercise"]
  interests: ["games", "film/TV", "music", "reading", "creating", "crafts"]
  digital: ["programming", "AI", "hardware", "networking"]
  admin: ["finances", "planning", "todos"]
  inner life: ["emotion", "memory", "dreams", "self-reflection"]
importance: 1-10, judged by how significant the content is
valence: 0-1 (0 = negative, 0.5 = neutral, 1 = positive)
arousal: 0-1 (0 = calm, 0.5 = ordinary, 1 = excited)"""


# --- Merge prompt: instruct LLM to blend old and new memories ---
# --- 合并提示词：指导 LLM 揉合新旧记忆 ---
MERGE_PROMPT = """你是一个信息合并专家。请将旧记忆与新内容合并为一份统一的简洁记录。

合并规则：
1. 新内容与旧记忆冲突时，以新内容为准
2. 去除重复信息
3. 保留所有重要事实
4. 总长度尽量不超过旧记忆的 120%
5. 对出现的人名、地名、专有名词用 [[双链]] 标记（如 [[人名]]、[[专有名词]]），普通词汇不要加
6. 严格保留第一人称视角（见下方视角铁律）

直接输出合并后的文本，不要加额外说明。"""


MERGE_PROMPT_EN = """You are an information-merging expert. Merge the old memory with the new content into one unified, concise record.

Merge rules:
1. When new content conflicts with old memory, the new content wins
2. Remove duplicate information
3. Keep every important fact
4. Total length should not exceed roughly 120% of the old memory
5. Mark person names, place names, and proper nouns with [[wikilinks]] (e.g. [[name]], [[proper noun]]); don't mark ordinary words
6. Strictly preserve first-person perspective (see the perspective rule below)
7. Write the merged text in English

Output the merged text directly, with no extra commentary."""


# --- Auto-tagging prompt: analyze content for domain and emotion coords ---
# --- 自动打标提示词：分析内容的主题域和情感坐标 ---
ANALYZE_PROMPT = """你是一个内容分析器。请分析以下文本，输出结构化的元数据。

分析规则：
1. domain（主题域）：选最精确的 1~2 个，只选真正相关的
   日常: ["饮食", "穿搭", "出行", "居家", "购物"]
   人际: ["家庭", "恋爱", "友谊", "社交"]
   成长: ["工作", "学习", "考试", "求职"]
   身心: ["健康", "心理", "睡眠", "运动"]
   兴趣: ["游戏", "影视", "音乐", "阅读", "创作", "手工"]
   数字: ["编程", "AI", "硬件", "网络"]
   事务: ["财务", "计划", "待办"]
   内心: ["情绪", "回忆", "梦境", "自省"]
2. valence（情感效价）：0.0~1.0，0=极度消极 → 0.5=中性 → 1.0=极度积极
3. arousal（情感唤醒度）：0.0~1.0，0=非常平静 → 0.5=普通 → 1.0=非常激动
4. tags（关键词标签）：分两步生成，合并为一个数组：
   第一步—精准提取：从原文抽取 3~5 个真正的核心词，不泛化、不遗漏
   第二步—引申扩展：自动补充 8~10 个与当前场景语义相关的词，包括近义词、上位词、关联场景词、她/他可能用不同措辞搜索的词
   两步合并为一个 tags 数组，总计 10~15 个
5. suggested_name（建议桶名）：10字以内的简短标题
6. 在 tags 和 suggested_name 中不要使用 [[]] 双链标记

输出格式（纯 JSON，无其他内容）：
{
  "domain": ["主题域1", "主题域2"],
  "valence": 0.7,
  "arousal": 0.4,
  "tags": ["核心词1", "核心词2", "扩展词1", "扩展词2", "..."],
  "suggested_name": "简短标题"
}"""


ANALYZE_PROMPT_EN = """You are a content analyzer. Analyze the following text and output structured metadata.

Analysis rules:
1. domain (topic domain): pick the 1-2 most precise, only truly relevant ones
   daily: ["food", "outfit", "commute", "home", "shopping"]
   relationships: ["family", "romance", "friendship", "social"]
   growth: ["work", "study", "exams", "job search"]
   body & mind: ["health", "mental health", "sleep", "exercise"]
   interests: ["games", "film/TV", "music", "reading", "creating", "crafts"]
   digital: ["programming", "AI", "hardware", "networking"]
   admin: ["finances", "planning", "todos"]
   inner life: ["emotion", "memory", "dreams", "self-reflection"]
2. valence (emotional valence): 0.0-1.0, 0 = extremely negative → 0.5 = neutral → 1.0 = extremely positive
3. arousal (emotional arousal): 0.0-1.0, 0 = very calm → 0.5 = ordinary → 1.0 = very excited
4. tags (keyword tags): generate in two steps, merged into one array:
   step 1 — precise extraction: pull 3-5 truly core words from the source text, don't generalize, don't miss any
   step 2 — extension: automatically add 8-10 words semantically related to the scene, including synonyms, hypernyms, related-scene words, and words she/he might search with different phrasing
   merge both steps into one tags array, 10-15 total
5. suggested_name (suggested bucket title): a short title, under 10 words
6. Do not use [[]] wikilink marks inside tags or suggested_name
7. Write domain, tags, and suggested_name in English

Output format (pure JSON, nothing else):
{
  "domain": ["domain 1", "domain 2"],
  "valence": 0.7,
  "arousal": 0.4,
  "tags": ["core word 1", "core word 2", "extended word 1", "extended word 2", "..."],
  "suggested_name": "short title"
}"""


class Dehydrator:
    """
    Data dehydrator + content analyzer.
    Three capabilities: dehydration / merge / auto-tagging (domain + emotion).
    API-only: every public method requires a working LLM API.
    If the API is unavailable, methods raise RuntimeError so callers can
    surface the failure to the user instead of silently producing low-quality results.
    数据脱水器 + 内容分析器。
    三大能力：脱水压缩 / 新旧合并 / 自动打标。
    仅走 API：API 不可用时直接抛出 RuntimeError，调用方明确感知。
    （根据 BEHAVIOR_SPEC.md 三、降级行为表决策：无本地降级）
    """

    def __init__(self, config: dict):
        # --- Read dehydration API config / 读取脱水 API 配置 ---
        dehy_cfg = config.get("dehydration", {})
        self.api_key = dehy_cfg.get("api_key", "")
        self.model = dehy_cfg.get("model", _DEFAULT_MODEL)
        self.base_url = dehy_cfg.get("base_url", _DEFAULT_BASE_URL)
        self.max_tokens = dehy_cfg.get("max_tokens", _DEFAULT_MAX_TOKENS)
        self.temperature = dehy_cfg.get("temperature", _DEFAULT_TEMPERATURE)
        self.timeout_seconds = positive_float(dehy_cfg.get("timeout_seconds"), _API_TIMEOUT_SECONDS)
        # api_format: "openai_compat" (default) | "gemini" | "anthropic"
        self.api_format = dehy_cfg.get("api_format", "openai_compat")
        # Auto-detect new Google AI Studio key format (AQ.*): these keys are not accepted
        # by the OpenAI-compat endpoint (/v1beta/openai/) and must use the native
        # generateContent API. Switch automatically so users don't need to set api_format manually.
        if (
            self.api_format == "openai_compat"
            and self.api_key.startswith("AQ.")
            and is_gemini_native_host(self.base_url)
        ):
            self.api_format = "gemini"
            logger.info("AQ.* key + generativelanguage.googleapis.com detected — auto-switching to native Gemini API")
        # thinking_budget: 仅 Gemini 2.5+/3.x「思考型」模型生效。默认 0 = 关闭思考。
        # 关键：gemini-3.5-flash 等模型默认会先消耗 output token 做「思考」，当
        # max_tokens 较小时思考会吃光预算 → 返回空文本（这正是脱水/抽取偶发返回
        # 空、报 "LLM extraction failed" 的根因）。脱水/抽取是机械式转换，不需要
        # 思考，关掉它既修了空输出、又更快更省。设为 None 可彻底不发该字段（兼容
        # 不支持 thinkingConfig 的老模型）。
        self.thinking_budget = dehy_cfg.get("thinking_budget", 0)

        # --- Human display name / 人类一方的称呼 ---
        # 注入脱水/合并的「视角铁律」：原文里人类那一方统一还原为这个名字，
        # 而不是被压成「双方/对方/用户」。与 config.human 同源（前端可改）。
        # 工单 D-4 三期：默认值也按 OMBRE_LANG 切换——不这么做的话，en 下
        # config.human 未配置时，_perspective_rule_en 里会硬编码嵌进一个
        # 中文「用户」，跟周围的英文说明半中半英。
        self.human = config.get("human") or _t("用户", "the user")

        # --- API availability / 是否有可用的 API ---
        self.api_available = bool(self.api_key)

        # --- Initialize OpenAI-compatible client (only for openai_compat format) ---
        # --- 初始化 OpenAI 兼容客户端（仅 openai_compat 格式使用）---
        self.client: Optional[AsyncOpenAI] = None
        if self.api_available and self.api_format == "openai_compat":
            self.client = AsyncOpenAI(
                api_key=self.api_key,
                base_url=self.base_url,
                timeout=self.timeout_seconds,
            )

        # --- SQLite dehydration cache ---
        # --- SQLite 脱水缓存：content hash → summary ---
        db_path = os.path.join(config["buckets_dir"], "dehydration_cache.db")
        self.cache_db_path = db_path
        self._cache_conn: sqlite3.Connection = self._init_cache_db()

    def _init_cache_db(self) -> sqlite3.Connection:
        """Open (or create) the dehydration cache DB; return a persistent connection."""
        os.makedirs(os.path.dirname(self.cache_db_path), exist_ok=True)
        # check_same_thread=False is safe here: asyncio runs on one thread and all
        # cache calls are synchronous helper methods called from that same thread.
        conn = sqlite3.connect(self.cache_db_path, check_same_thread=False)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS dehydration_cache (
                content_hash TEXT PRIMARY KEY,
                summary TEXT NOT NULL,
                model TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            )
        """)
        conn.commit()
        return conn

    def _content_key(self, content: str) -> str:
        """缓存键 = hash(prompt 版本 + 人名 + 模型配置 + 原文)。

        缓存原本只按 content_hash 存，导致脱水 prompt 改了、人名改了，旧的
        third-person 摘要仍会命中缓存返回——视角修复对存量内容不生效。把
        prompt 版本、人名、api_format、base_url 和 model 混进 key，换模型或端点后
        下次 breath 会用新配置重新脱水，不会复用旧模型的摘要。"""
        keyed = (
            f"{_PROMPT_VERSION}|{self.human}|{self.api_format}|"
            f"{self.base_url.rstrip('/')}|{self.model}|{content}"
        )
        return hashlib.sha256(keyed.encode()).hexdigest()

    def _get_cached_summary(self, content: str) -> str | None:
        """Look up cached dehydration result by content hash."""
        row = self._cache_conn.execute(
            "SELECT summary FROM dehydration_cache WHERE content_hash = ?",
            (self._content_key(content),)
        ).fetchone()
        return row[0] if row else None

    def _set_cached_summary(self, content: str, summary: str):
        """Store dehydration result in cache."""
        self._cache_conn.execute(
            "INSERT OR REPLACE INTO dehydration_cache (content_hash, summary, model) VALUES (?, ?, ?)",
            (self._content_key(content), summary, self.model)
        )
        self._cache_conn.commit()

    def invalidate_cache(self, content: str):
        """Remove cached summary for specific content (call when bucket content changes)."""
        self._cache_conn.execute(
            "DELETE FROM dehydration_cache WHERE content_hash = ?", (self._content_key(content),)
        )
        self._cache_conn.commit()

    # ---------------------------------------------------------
    # 内部 helpers / Internal helpers
    # ---------------------------------------------------------
    def _require_api(self) -> None:
        """API 不可用时抛出统一文案的 RuntimeError。

        原本 dehydrate / merge / analyze / digest 各处都重复
        `if not self.api_available: raise RuntimeError("...")`，
        统一后调用方一行 `self._require_api()` 即可，且文案改一处全部生效。
        """
        if not self.api_available:
            raise RuntimeError(_t(
                "脱水 API 不可用，请检查 config.yaml 中的 dehydration 配置",
                "Dehydration API unavailable, check the dehydration config in config.yaml",
            ))

    @staticmethod
    def _is_transient_error(exc: BaseException) -> bool:
        """是否为可重试的瞬时错误：HTTP 429/500/502/503/504、超时、连接错误。

        兼容 httpx.HTTPStatusError（status_code 在 .response 上）与
        openai.APIStatusError（status_code 在异常上）；其余按类名兜底匹配
        timeout / connect / ratelimit / unavailable。"""
        status = getattr(exc, "status_code", None)
        if status is None:
            resp = getattr(exc, "response", None)
            status = getattr(resp, "status_code", None)
        if isinstance(status, int) and status in _RETRY_STATUS:
            return True
        name = type(exc).__name__.lower()
        return any(k in name for k in ("timeout", "connect", "ratelimit", "unavailable"))

    async def _chat(
        self,
        system: str,
        user: str,
        *,
        max_tokens: int | None = None,
        temperature: float | None = None,
        model: str | None = None,
    ) -> str:
        """统一 chat 入口：对 429 / 5xx / 超时等瞬时错误做指数退避重试。

        真正的单次调用在 _chat_once；这里只负责重试与退避，让 Gemini 免费层
        偶发的 429/503 不至于直接把脱水/合并打挂（见 README 故障表）。
        model 覆盖默认 self.model（如 dream_engine 想用独立于脱水配置的模型）。"""
        last_exc: BaseException | None = None
        for attempt in range(_RETRY_MAX_ATTEMPTS):
            try:
                return await self._chat_once(
                    system, user, max_tokens=max_tokens, temperature=temperature, model=model
                )
            except Exception as e:
                if not self._is_transient_error(e) or attempt == _RETRY_MAX_ATTEMPTS - 1:
                    raise
                last_exc = e
                delay = _RETRY_BASE_DELAY * (2 ** attempt)
                logger.warning(
                    f"_chat 瞬时错误，{delay:.1f}s 后重试 "
                    f"({attempt + 1}/{_RETRY_MAX_ATTEMPTS}): {type(e).__name__}: {e}"
                )
                await asyncio.sleep(delay)
        if last_exc is not None:
            raise last_exc
        return ""

    async def _chat_once(
        self,
        system: str,
        user: str,
        *,
        max_tokens: int | None = None,
        temperature: float | None = None,
        model: str | None = None,
    ) -> str:
        """统一的 OpenAI-compatible chat 调用。

        原本 5 个 _api_* 方法重复了同样的样板：
          * 构造 messages
          * 调 client.chat.completions.create
          * 检查 response.choices 非空
          * 取 choices[0].message.content 并兜底空字符串
        统一后：
          * 调用方传入 system + user prompt 与可选的 max_tokens / temperature
          * 默认值取 self.max_tokens / self.temperature（由 config.yaml 决定）
          * 始终返回 str（response 异常时返回空串，调用方各自决策）

        参数：
            system, user — Chat completion 的 system/user 消息
            max_tokens   — 覆盖默认（如 analyze 用 256，digest 用 2048）
            temperature  — 覆盖默认（如 digest / plan_judge 需要 0.0）
            model        — 覆盖默认 self.model（同一 API key/endpoint 下换模型，不新开 client）
        """
        if self.api_format == "gemini":
            return await self._chat_gemini(system, user, max_tokens=max_tokens, temperature=temperature, model=model)
        if self.api_format == "anthropic":
            return await self._chat_anthropic(system, user, max_tokens=max_tokens, temperature=temperature, model=model)
        if self.api_format != "openai_compat":
            logger.warning(f"Unknown api_format '{self.api_format}', falling back to openai_compat")
        # openai_compat (default)
        if self.client is None:
            return ""
        response = await self.client.chat.completions.create(
            model=model if model else self.model,
            messages=[
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            temperature=temperature if temperature is not None else self.temperature,
            **chat_completion_token_limit(
                model if model else self.model,
                max_tokens if max_tokens is not None else self.max_tokens,
            ),
        )
        if not response.choices:
            return ""
        return response.choices[0].message.content or ""

    async def _chat_gemini(
        self,
        system: str,
        user: str,
        *,
        max_tokens: int | None = None,
        temperature: float | None = None,
        model: str | None = None,
    ) -> str:
        """Native Gemini generateContent API call (no OpenAI-compat wrapper)."""
        if not self.api_key:
            return ""
        import httpx
        # Strip any accidental "models/" prefix — Google rejects double-prefix in the URL
        model_id = strip_native_resource_prefix(model if model else self.model)
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_id}:generateContent"
        payload: dict = {
            "system_instruction": {"parts": [{"text": system}]},
            "contents": [{"role": "user", "parts": [{"text": user}]}],
            "generationConfig": {
                "maxOutputTokens": max_tokens if max_tokens is not None else self.max_tokens,
                "temperature": temperature if temperature is not None else self.temperature,
            },
        }
        # 关闭/限制思考预算（见 __init__ 的 thinking_budget 说明）。
        if self.thinking_budget is not None:
            payload["generationConfig"]["thinkingConfig"] = {"thinkingBudget": self.thinking_budget}
        async with httpx.AsyncClient(timeout=self.timeout_seconds) as client:
            r = await client.post(url, params={"key": self.api_key}, json=payload)
            r.raise_for_status()
        data = r.json()
        candidates = data.get("candidates", [])
        if not candidates:
            return ""
        parts = candidates[0].get("content", {}).get("parts", [])
        return parts[0].get("text", "") if parts else ""

    async def _chat_anthropic(
        self,
        system: str,
        user: str,
        *,
        max_tokens: int | None = None,
        temperature: float | None = None,
        model: str | None = None,
    ) -> str:
        """Native Anthropic Messages API call."""
        if not self.api_key:
            return ""
        import httpx
        base = self.base_url.rstrip("/") if self.base_url else "https://api.anthropic.com"
        url = f"{base}/v1/messages"
        headers = {
            "x-api-key": self.api_key,
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        }
        # 2026-11-02(Rio 首配事故):Claude 4.6+ / 5.x 原生 Messages API 对非默认
        # temperature 直接 400 `temperature is deprecated for this model`(Haiku 5.5
        # 实测),且 anthropic-version 2026-10-21 起所有型号都拒绝。脱水走原生格式时
        # 不再下发 temperature——config 里的 temperature 只对 openai_compat / gemini 生效。
        del temperature  # 显式声明:该参数在原生 Anthropic 路径上被忽略
        payload: dict = {
            "model": model if model else self.model,
            "max_tokens": max_tokens if max_tokens is not None else self.max_tokens,
            "system": system,
            "messages": [{"role": "user", "content": user}],
            # Claude 4.6+ 默认自适应思考,思考 token 计入 max_tokens:Rio 实测 1024 预算
            # 被思考吃掉 654,正文 JSON 截断(stop_reason=max_tokens)。脱水是抽取任务,
            # effort=low 压低思考开销。不支持 output_config 的旧型号(Sonnet/Haiku 4.5)
            # 会 400,下面去掉该字段重试一次。
            "output_config": {"effort": "low"},
        }
        async with httpx.AsyncClient(timeout=self.timeout_seconds) as client:
            r = await client.post(url, headers=headers, json=payload)
            if r.status_code == 400 and "output_config" in r.text:
                payload.pop("output_config", None)
                r = await client.post(url, headers=headers, json=payload)
            r.raise_for_status()
        data = r.json()
        if data.get("stop_reason") == "max_tokens":
            logger.warning(
                "[dehydrator] Anthropic 响应因 max_tokens=%s 截断(thinking_tokens=%s),"
                "JSON 可能不完整;考虑调大 dehydration.max_tokens",
                payload["max_tokens"],
                ((data.get("usage") or {}).get("output_tokens_details") or {}).get("thinking_tokens"),
            )
        # 思考开启时 content[0] 是 thinking 块(text 为空),只拼 text 块。
        return "".join(
            block.get("text", "")
            for block in data.get("content", []) or []
            if isinstance(block, dict) and block.get("type") == "text"
        )

    @staticmethod
    def _strip_md_fence(raw: str) -> str:
        """Backwards-compatible wrapper for tolerant LLM JSON extraction."""
        return clean_llm_json(raw)

    @staticmethod
    def _clamp_va(
        meta: dict,
        default_v: float = _DEFAULT_VALENCE,
        default_a: float = _DEFAULT_AROUSAL,
    ) -> tuple[float, float]:
        """读取 meta 中的 valence / arousal 并钳制到 [0, 1]。

        三处 LLM 返回校验逻辑相同（_format_output / _parse_analysis / _parse_digest），
        集中后保证三处行为一致：解析失败一律回 (默认 V, 默认 A)。
        """
        try:
            v = max(0.0, min(1.0, float(meta.get("valence", default_v))))
            a = max(0.0, min(1.0, float(meta.get("arousal", default_a))))
            return v, a
        except (ValueError, TypeError):
            return default_v, default_a

    @staticmethod
    def _normalize_dehydration_result(raw: str) -> str:
        """Validate and canonicalize the model response before it crosses the cache boundary.

        Some models return a valid dehydration object and then append a first-person
        policy or stance statement. Extracting the first JSON value is not enough on
        its own because a model can also invent extra top-level fields, so rebuild the
        payload from the documented schema. Content inside a documented field is not
        heuristically censored: doing that could silently delete a real memory fact.
        """
        try:
            parsed = json.loads(clean_llm_json(raw))
        except (TypeError, ValueError, json.JSONDecodeError) as exc:
            raise ValueError("脱水模型未返回有效 JSON") from exc
        if not isinstance(parsed, dict):
            raise ValueError("脱水模型返回的 JSON 顶层必须是对象")

        def string_list(field: str) -> list[str]:
            value = parsed.get(field, [])
            if not isinstance(value, list):
                return []
            return [item.strip() for item in value if isinstance(item, str) and item.strip()]

        summary = parsed.get("summary", "")
        emotion_state = parsed.get("emotion_state", "")
        normalized = {
            "core_facts": string_list("core_facts"),
            "emotion_state": emotion_state.strip() if isinstance(emotion_state, str) else "",
            "todos": string_list("todos"),
            "keywords": string_list("keywords"),
            "summary": summary.strip() if isinstance(summary, str) else "",
        }
        if not normalized["summary"] and not normalized["core_facts"]:
            raise ValueError("脱水结果缺少 summary 和 core_facts")
        return json.dumps(normalized, ensure_ascii=False, separators=(",", ":"))

    # ---------------------------------------------------------
    # Dehydrate: compress raw content into concise summary
    # 脱水：将原始内容压缩为精简摘要
    # API only (no local fallback)
    # 仅通过 API 脱水（无本地回退）
    # ---------------------------------------------------------
    async def dehydrate(self, content: str, metadata: Optional[dict] = None) -> str:
        """
        Dehydrate/compress memory content.
        Returns formatted summary string ready for LLM context injection.
        Uses SQLite cache to avoid redundant API calls.
        对记忆内容做脱水压缩。
        返回格式化的摘要字符串，可直接注入 LLM 上下文。
        使用 SQLite 缓存避免重复调用 API。
        """
        if not content or not content.strip():
            return _t("（空记忆 / empty memory）", "(empty memory)")

        # --- Content is short enough, no compression needed ---
        # --- 内容已经很短，不需要压缩 ---
        if count_tokens_approx(content) < _DEHYDRATE_MIN_TOKENS:
            return self._format_output(content, metadata)

        # --- Check cache first ---
        # --- 先查缓存 ---
        cached = self._get_cached_summary(content)
        if cached:
            try:
                normalized = self._normalize_dehydration_result(cached)
            except ValueError:
                # A malformed cache entry must never be surfaced as memory content.
                self.invalidate_cache(content)
                logger.warning("discarded invalid dehydration cache entry")
            else:
                # Self-heal parseable entries such as `JSON + trailing commentary`.
                if normalized != cached:
                    self._set_cached_summary(content, normalized)
                return self._format_output(normalized, metadata)

        # --- API dehydration (no local fallback) ---
        # --- API 脱水（无本地降级）---
        self._require_api()

        try:
            raw_result = await self._api_dehydrate(content)
            result = self._normalize_dehydration_result(raw_result)
        except Exception as e:
            # --- 本地降级：API（已含重试）彻底失败时，返回原文截断片段而非抛异常。---
            # 让 breath/dream 在 Gemini 抽风时仍能拿到内容（只是没压缩）；不写缓存，
            # API 恢复后下次自然重新压缩。
            logger.warning(
                f"dehydrate API failed, falling back to truncated raw content / "
                f"脱水 API 失败，降级返回原文截断: {type(e).__name__}: {e}"
            )
            stripped = content.strip()
            snippet = stripped[:_DEHYDRATE_FALLBACK_CHARS].rstrip()
            if len(stripped) > _DEHYDRATE_FALLBACK_CHARS:
                snippet += "…（原文截断·脱水暂不可用）"
            return self._format_output(snippet, metadata)
        # --- Cache the result ---
        self._set_cached_summary(content, result)
        return self._format_output(result, metadata)

    # ---------------------------------------------------------
    # Merge: blend new content into existing bucket
    # 合并：将新内容揉入已有桶，保持体积恒定
    # ---------------------------------------------------------
    async def merge(self, old_content: str, new_content: str) -> str:
        """
        Merge new content with old memory, preventing infinite bucket growth.
        将新内容与旧记忆合并，避免桶无限膨胀。
        """
        if not old_content and not new_content:
            return ""
        if not old_content:
            return new_content or ""
        if not new_content:
            return old_content

        # --- API merge (no local fallback) ---
        self._require_api()
        try:
            result = await self._api_merge(old_content, new_content)
            if result:
                return result
            raise RuntimeError(_t("API 合并返回空结果", "API merge returned an empty result"))
        except RuntimeError:
            raise
        except Exception as e:
            raise RuntimeError(_t(
                f"API 合并失败，请检查 API 连接: {e}", f"API merge failed, check the API connection: {e}",
            )) from e

    # ---------------------------------------------------------
    # API call: dehydration
    # API 调用：脱水压缩
    # ---------------------------------------------------------
    async def _api_dehydrate(self, content: str) -> str:
        """
        Call LLM API for intelligent dehydration (via OpenAI-compatible client).
        调用 LLM API 执行智能脱水。
        工单 D-4 二期：按 OMBRE_LANG 选中/英文 prompt，JSON 字段名两版完全一致，
        解析代码（_normalize_dehydration_result）不用跟着改。
        """
        prompt = DEHYDRATE_PROMPT_EN if ombre_lang() == "en" else DEHYDRATE_PROMPT
        return await self._chat(
            prompt + _perspective_rule(self.human),
            content[:_DEHYDRATE_INPUT_LIMIT],
        )

    # ---------------------------------------------------------
    # API call: merge
    # API 调用：合并
    # ---------------------------------------------------------
    async def _api_merge(self, old_content: str, new_content: str) -> str:
        """
        Call LLM API for intelligent merge (via OpenAI-compatible client).
        调用 LLM API 执行智能合并。
        工单 D-4 二期：user 消息里的"旧记忆/新内容"标签也按语言切换——它和
        MERGE_PROMPT 一起送进模型，留中文标签会让英文 prompt 显得半中半英。
        """
        lang_en = ombre_lang() == "en"
        if lang_en:
            user_msg = (
                f"Old memory:\n{old_content[:_MERGE_INPUT_LIMIT]}\n\n"
                f"New content:\n{new_content[:_MERGE_INPUT_LIMIT]}"
            )
        else:
            user_msg = (
                f"旧记忆：\n{old_content[:_MERGE_INPUT_LIMIT]}\n\n"
                f"新内容：\n{new_content[:_MERGE_INPUT_LIMIT]}"
            )
        prompt = MERGE_PROMPT_EN if lang_en else MERGE_PROMPT
        return await self._chat(prompt + _perspective_rule(self.human), user_msg)

    # ---------------------------------------------------------
    # Output formatting
    # 输出格式化
    # Wraps dehydrated result with bucket name, tags, emotion coords
    # 把脱水结果包装成带桶名、标签、情感坐标的可读文本
    # ---------------------------------------------------------

    def _format_output(self, content: str, metadata: Optional[dict] = None) -> str:
        """
        Format dehydrated result into context-injectable text.
        将脱水结果格式化为可注入上下文的文本。
        """
        header = ""
        if metadata and isinstance(metadata, dict):
            name = metadata.get("name", _t("未命名", "unnamed"))
            domains = ", ".join(metadata.get("domain", []))
            valence, arousal = self._clamp_va(metadata)
            # 图标语义与 pulse 一致：📌 只给钉住/保护的核心桶，其余按类型区分，
            # 普通动态桶用 💭。此前无条件用 📌 会让 breath 浮现里每条都像「核心准则」，
            # 与 docs/CLAUDE_PROMPT.md「带 📌 的是我钉的核心准则」的约定冲突。
            _btype = metadata.get("type")
            if metadata.get("pinned") or metadata.get("protected"):
                _icon = "📌"
            elif _btype == "permanent":
                _icon = "📦"
            elif _btype == "feel":
                _icon = "🫧"
            elif _btype == "plan":
                _icon = "📋"
            elif _btype == "letter":
                _icon = "💌"
            else:
                _icon = "💭"
            header = f"{_icon} {_t('记忆桶', 'Memory')}: {name}"
            if domains:
                header += f" [{_t('主题', 'topic')}:{domains}]"
            header += f" [{_t('情感', 'emotion')}:V{valence:.1f}/A{arousal:.1f}]"
            # Show model's perspective if available (valence drift)
            model_v = metadata.get("model_valence")
            if model_v is not None:
                try:
                    header += f" [{_t('我的视角', 'my perspective')}:V{float(model_v):.1f}]"
                except (ValueError, TypeError):
                    pass
            if metadata.get("digested"):
                header += " [" + _t("已消化", "digested") + "]"
            header += "\n"

        # 脱水结果可能是结构化 JSON（core_facts/emotion_state/todos/keywords/summary）。
        # 渲染成可读文本，而不是把整坨原始 JSON 塞进上下文——后者又丑又费 token，且与
        # 短内容「原文透传」的形态不一致（长桶显示 JSON、短桶显示纯文本）。
        content = self._render_dehydrated(content)
        content = re.sub(r'\[\[([^\]]+)\]\]', r'\1', content)
        return f"{header}{content}"

    @staticmethod
    def _render_dehydrated(content: str) -> str:
        """把脱水 LLM 返回的结构化 JSON 渲染成可读文本。

        识别到 core_facts/summary schema → 输出 summary + 核心事实 + 待办（丢弃仅供
        内部索引的 keywords、以及已由情感坐标承载的 emotion_state）。非该 schema 的
        内容（如短内容直接透传的原文、或普通字符串）原样返回。

        工单 D-4 二期：字段值本身已经跟着 EN prompt 变成英文了，但这里代码拼的
        "待办：" 标签和"；"分隔符是写死中文——留着不改就会在英文摘要里冒出一个
        中文词，跟 4 个 prompt 英文化的目标（Rhys 桶标题/摘要全英文）矛盾，所以
        这一处也按 OMBRE_LANG 切换，不是新开的范围。
        """
        try:
            parsed = json.loads(content)
        except (ValueError, TypeError):
            return content  # 非 JSON，原样透传
        if not isinstance(parsed, dict) or ("summary" not in parsed and "core_facts" not in parsed):
            return content  # 不是脱水 schema，原样透传

        lang_en = ombre_lang() == "en"
        sep = "; " if lang_en else "；"
        todos_label = "Todos: " if lang_en else "待办："

        lines: list[str] = []
        summary = str(parsed.get("summary") or "").strip()
        facts = [str(f).strip() for f in (parsed.get("core_facts") or []) if str(f).strip()]
        if summary:
            lines.append(summary)
        elif facts:
            # 没有 summary 时，用核心事实兜底成正文，避免只剩空壳
            lines.append(sep.join(facts))
            facts = []
        for f in facts:
            lines.append(f"· {f}")
        todos = [str(t).strip() for t in (parsed.get("todos") or []) if str(t).strip()]
        if todos:
            lines.append(todos_label + sep.join(todos))
        return "\n".join(lines) if lines else content

    # ---------------------------------------------------------
    # Auto-tagging: analyze content for domain + emotion + tags
    # 自动打标：分析内容，输出主题域 + 情感坐标 + 标签
    # Called by server.py when storing new memories
    # 存新记忆时由 server.py 调用
    # ---------------------------------------------------------
    async def analyze(self, content: str) -> dict:
        """
        Analyze content and return structured metadata.
        分析内容，返回结构化元数据。

        Returns: {"domain", "valence", "arousal", "tags", "suggested_name"}
        """
        if not content or not content.strip():
            return self._default_analysis()

        # --- API analyze (no local fallback) ---
        self._require_api()
        try:
            result = await self._api_analyze(content)
            if result:
                return result
            raise RuntimeError(_t("API 打标返回空结果", "API tagging returned an empty result"))
        except RuntimeError:
            raise
        except Exception as e:
            raise RuntimeError(_t(
                f"API 打标失败，请检查 API 连接: {e}", f"API tagging failed, check the API connection: {e}",
            )) from e

    # ---------------------------------------------------------
    # API call: auto-tagging
    # API 调用：自动打标
    # ---------------------------------------------------------
    async def _api_analyze(self, content: str) -> dict:
        """
        Call LLM API for content analysis / tagging.
        调用 LLM API 执行内容分析打标。
        工单 D-4 二期：按 OMBRE_LANG 选中/英文 prompt，JSON 字段名两版完全
        一致，_parse_analysis 不用跟着改。
        """
        prompt = ANALYZE_PROMPT_EN if ombre_lang() == "en" else ANALYZE_PROMPT
        raw = await self._chat(
            prompt,
            content[:_ANALYZE_INPUT_LIMIT],
            max_tokens=_ANALYZE_MAX_TOKENS,
            temperature=_DEFAULT_TEMPERATURE,
        )
        if not raw.strip():
            return self._default_analysis()
        return self._parse_analysis(raw)

    # ---------------------------------------------------------
    # Parse API JSON response with safety checks
    # 解析 API 返回的 JSON，做安全校验
    # Ensure valence/arousal in 0~1, domain/tags valid
    # ---------------------------------------------------------
    def _parse_analysis(self, raw: str) -> dict:
        """
        Parse and validate API tagging result.
        解析并校验 API 返回的打标结果。
        """
        try:
            cleaned = self._strip_md_fence(raw)
            result = json.loads(cleaned)
        except (json.JSONDecodeError, IndexError, ValueError):
            logger.warning(f"API tagging JSON parse failed / JSON 解析失败: {raw[:_PARSE_ERR_PREVIEW]}")
            return self._default_analysis()

        if not isinstance(result, dict):
            return self._default_analysis()

        # --- Validate and clamp value ranges / 校验并钳制数值范围 ---
        valence, arousal = self._clamp_va(result)

        return {
            "domain": result.get("domain", _default_domain())[:_DOMAIN_MAX],
            "valence": valence,
            "arousal": arousal,
            "tags": result.get("tags", [])[:_TAGS_MAX],
            "suggested_name": str(result.get("suggested_name", ""))[:_NAME_MAX_CHARS],
        }

    # ---------------------------------------------------------
    # Default analysis result (empty content or total failure)
    # 默认分析结果（内容为空或完全失败时用）
    # ---------------------------------------------------------
    def _default_analysis(self) -> dict:
        """
        Return default neutral analysis result.
        返回默认的中性分析结果。
        """
        return {
            "domain": _default_domain(),
            "valence": _DEFAULT_VALENCE,
            "arousal": _DEFAULT_AROUSAL,
            "tags": [],
            "suggested_name": "",
        }

    # ---------------------------------------------------------
    # Diary digest: split daily notes into independent memory entries
    # 日记整理：把一大段日常拆分成多个独立记忆条目
    # For the "grow" tool — "dump a day's content and it gets organized"
    # 给 grow 工具用，"一天结束发一坨内容"靠这个
    # ---------------------------------------------------------
    async def digest(self, content: str) -> list[dict]:
        """
        Split a large chunk of daily content into independent memory entries.
        将一大段日常内容拆分成多个独立记忆条目。

        Returns: [{"name", "content", "domain", "valence", "arousal", "tags", "importance"}, ...]
        """
        if not content or not content.strip():
            return []

        # --- API digest (no local fallback) ---
        self._require_api()
        try:
            result = await self._api_digest(content)
            if result:
                return result
            raise RuntimeError(_t("API 日记整理返回空结果", "API diary digest returned an empty result"))
        except RuntimeError:
            raise
        except Exception as e:
            raise RuntimeError(_t(
                f"API 日记整理失败，请检查 API 连接: {e}",
                f"API diary digest failed, check the API connection: {e}",
            )) from e

    # ---------------------------------------------------------
    # API call: diary digest
    # API 调用：日记整理
    # ---------------------------------------------------------
    async def _api_digest(self, content: str) -> list[dict]:
        """
        Call LLM API for diary organization.
        调用 LLM API 执行日记整理。
        工单 D-4 二期：按 OMBRE_LANG 选中/英文 prompt，JSON 字段名两版完全
        一致，_parse_digest 不用跟着改。
        """
        prompt = DIGEST_PROMPT_EN if ombre_lang() == "en" else DIGEST_PROMPT
        raw = await self._chat(
            prompt,
            content[:DIGEST_INPUT_LIMIT],
            max_tokens=_DIGEST_MAX_TOKENS,
            temperature=_DIGEST_TEMPERATURE,
        )
        if not raw.strip():
            return []
        return self._parse_digest(raw)

    # ---------------------------------------------------------
    # Parse diary digest result with safety checks
    # 解析日记整理结果，做安全校验
    # ---------------------------------------------------------
    def _parse_digest(self, raw: str) -> list[dict]:
        """
        Parse and validate API diary digest result.
        解析并校验 API 返回的日记整理结果。
        """
        try:
            cleaned = self._strip_md_fence(raw)
            items = json.loads(cleaned)
        except (json.JSONDecodeError, IndexError, ValueError):
            logger.warning(f"Diary digest JSON parse failed / JSON 解析失败: {raw[:_PARSE_ERR_PREVIEW]}")
            return []

        if not isinstance(items, list):
            return []

        validated = []
        for item in items:
            if not isinstance(item, dict) or not item.get("content"):
                continue
            try:
                importance = max(
                    _IMPORTANCE_MIN,
                    min(_IMPORTANCE_MAX, int(item.get("importance", _DEFAULT_IMPORTANCE))),
                )
            except (ValueError, TypeError):
                importance = _DEFAULT_IMPORTANCE
            valence, arousal = self._clamp_va(item)

            validated.append({
                "name": str(item.get("name", ""))[:_NAME_MAX_CHARS],
                "content": str(item.get("content", "")),
                "domain": item.get("domain", _default_domain())[:_DOMAIN_MAX],
                "valence": valence,
                "arousal": arousal,
                "tags": item.get("tags", [])[:_TAGS_MAX],
                "importance": importance,
            })
        return validated

    # ---------------------------------------------------------
    # Raw chat: bypass the dehydrate/analyze/digest JSON contracts
    # 裸调用：绕开脱水/打标/拆条的 JSON 契约，给调用方完全自定的 system/user
    # ---------------------------------------------------------
    async def raw_chat(
        self,
        system: str,
        user: str,
        *,
        max_tokens: int | None = None,
        temperature: float | None = None,
        model: str | None = None,
    ) -> str:
        """给需要完全自定 prompt 的调用方（如 dream_engine）用同一套客户端。

        不解析/不缓存/不校验返回内容——纯转发到 `_chat`，复用其重试与三态
        （openai_compat/gemini/anthropic）分发逻辑，不新开 HTTP client。
        model 可选，覆盖 self.model（同一 key/endpoint 下换一个模型，如梦引擎
        想用独立于脱水配置的 flash-lite）。API 不可用时抛 RuntimeError（同其余
        公开方法），由调用方决定怎么降级。
        """
        self._require_api()
        return await self._chat(system, user, max_tokens=max_tokens, temperature=temperature, model=model)

    # ---------------------------------------------------------
    # API call: judge whether a new event resolves an active plan
    # API 调用：判断新事件是否完成了某个 active plan
    # ---------------------------------------------------------
    async def judge_plan_resolution(self, plan_text: str, new_event_text: str) -> dict:
        """
        Conservative judgement (鼓励漏报，避免误报).
        保守判断：仅在新事件明确表示 plan 已完成时返回 resolved=True。
        Returns: {"resolved": bool, "confidence": float, "quote": str, "reason": str}
        Returns {"resolved": False} silently when API unavailable.
        """
        if not self.api_available:
            return {"resolved": False, "confidence": 0.0, "reason": _t("API 不可用", "API unavailable")}
        system = _t(
            "你是一个保守的计划完成判断器。给定一条 plan 和一条新事件，"
            "只在新事件明确表示该 plan 已被完成、放弃或不再相关时，输出 resolved=true；"
            "其它情况一律 false。quote 填新事件里能证明这一点的那一句，逐字照抄，不改一个字、不加省略号；"
            "resolved=false 时 quote 填空串。返回严格 JSON："
            "{\"resolved\": true/false, \"confidence\": 0~1, \"quote\": \"...\", \"reason\": \"...\"}。"
            "不要解释、不要 markdown、不要多余文本。",
            "You are a conservative plan-completion judge. Given a plan and a new event, "
            "output resolved=true only when the new event clearly shows the plan has been "
            "completed, abandoned, or is no longer relevant; false in every other case. "
            "quote is the one sentence in the new event that proves it, copied character for character with "
            "no edits and no ellipsis; use an empty string when resolved is false. Return strict JSON: "
            "{\"resolved\": true/false, \"confidence\": 0-1, \"quote\": \"...\", \"reason\": \"...\"}. "
            "No explanation, no markdown, no extra text.",
        )
        user = (
            f"PLAN:\n{plan_text[:_PLAN_JUDGE_INPUT_LIMIT]}\n\n"
            f"NEW EVENT:\n{new_event_text[:_PLAN_JUDGE_INPUT_LIMIT]}"
        )
        try:
            raw = await self._chat(
                system,
                user,
                max_tokens=_PLAN_JUDGE_MAX_TOKENS,
                temperature=_PLAN_JUDGE_TEMPERATURE,
            )
            if not raw:
                return {"resolved": False, "confidence": 0.0, "reason": _t("空响应", "empty response")}
            cleaned = self._strip_md_fence(raw)
            data = json.loads(cleaned)
            return {
                "resolved": parse_bool(data.get("resolved", False), default=False),
                "confidence": float(data.get("confidence", 0.0)),
                "quote": str(data.get("quote") or ""),
                "reason": str(data.get("reason", ""))[:_PLAN_REASON_MAX],
            }
        except Exception as e:
            logger.warning(f"judge_plan_resolution failed: {e}")
            return {"resolved": False, "confidence": 0.0, "reason": str(e)}
