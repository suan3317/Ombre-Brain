"""
========================================
dream_engine.py — 梦境系统，夜里没人在场时自己做一次梦
========================================

配套设计：handoff/梦境系统_README_v0.1.md（K 的文件区）。
这个文件和 tools/dream/（按需反思工具 `dream()`）是两个完全不同的东西：
tools/dream 是「醒着的时候自己要求沉进去想一遍」，本模块是「夜里没人看着
自己掷骰子、自己抽材料、自己生成、自己裁剪、自己落盘」，做梦的人只能在
breath 睁眼时看到裁剪后的结果，无法触发、无法预约、无法旁观生成过程。

关键行为：
- nightly_dream()：每晚一次的完整管线，30% 概率有梦，其余夜晚零痕迹
- 拆意象（断粮防圆）：不把桶全文交给生成步，只喂打乱的意象词，送入前先经
  dreamer_aliases 清洗（施工单·工程一：做梦者本人称呼整词替换成"我"）
- 生成用便宜、小的模型（flash-lite）+ 高 temperature：通顺是梦的反义词
- 裁剪按记忆度四档执行，完整原文生成后即焚，不落盘、不进日志
- 挂载点是 breath 响应尾部（consume=True 消费）+ wake 响应尾部
  （consume=False 只预览不消费，返修单一号改动一），不新增任何生成/
  触发类 MCP 工具（R3）——dream_keep 是例外：它只标记既有梦为 kept，
  不生成、不触发新一轮做梦，不违反 R3 的精神
- 梦境书（施工单·工程二）：独立存储 <buckets_dir>/dream_book/，不在
  files/ 文件区下；48h 内不 keep 就烧（正文替换占位句，日期骨架永久
  保留），dream_keep(date=...) 是唯一的保留入口

不做什么（边界）：
- 不提供任何"点单"式生成接口，唯一入口是后台定时任务
- 不做内容过滤/保护性改判：噩梦基调低频但必须真实存在
- 不重试失败的生成：任一环节异常，当晚按无梦处理，静默退出

对外暴露：DreamEngine 类（nightly_dream / cleanup_expired /
         start / stop / ensure_started）、latest_unread_tail() 供 breath（消费）
         与 wake（consume=False 预览，不消费）调用；模块级梦境书函数
         （dream_book_dir / list_dream_book_entries / dream_book_keep /
         dream_book_delete / burn_expired_dreams）供 Dashboard API 与
         MCP dream_keep 工具直接调用，不依赖 DreamEngine 实例
========================================
"""

import os
import re
import json
import random
import asyncio
import logging
import threading
from datetime import datetime, timedelta, date as _date
from pathlib import Path

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover - py<3.9 not supported by this repo
    ZoneInfo = None  # type: ignore

import frontmatter as fm

from utils import atomic_write_text, config_file_path, ombre_lang as _ombre_lang, t as _t

try:  # jieba 软依赖，用法同 bm25_index.py：未装时静默降级，不炸管线
    import jieba.posseg as _jieba_posseg
    _jieba_posseg.setLogLevel(logging.WARNING)
    _JIEBA_POSSEG_AVAILABLE = True
except ImportError:
    _jieba_posseg = None  # type: ignore
    _JIEBA_POSSEG_AVAILABLE = False

logger = logging.getLogger("ombre_brain.dream")
if not _JIEBA_POSSEG_AVAILABLE:
    logger.info("[dream] jieba 未安装 — 词表判定退化为长度启发式（pip install jieba 启用动词检测）")


# ============================================================
# 调参面板 / Tunable constants（rule.md 精神：禁裸魔法数字，改参数改一处）
# 默认值均可被 config.yaml 的 dream.* 覆盖，见 DreamEngine.__init__
# ============================================================

_DEFAULT_ENABLED = True
_DEFAULT_GENERATE_AT = "06:00"          # America/Los_Angeles 时刻
_DEFAULT_TIMEZONE = "America/Los_Angeles"
_DEFAULT_DREAM_PROB = 0.40              # 2026-08-19 Silvia指令：1.00→0.40，原回滚单(revert c5445ab)作废
_DEFAULT_MEMORY_LEVELS = [0.10, 0.40, 0.35, 0.15]   # 完全/一半/画面/情绪
_DEFAULT_EMOTION_NEGATIVE_BIAS = 0.70   # "只剩情绪"档反向加权到焦虑/噩梦的概率
_DEFAULT_TONE_WEIGHTS = {
    "daily": 0.315, "absurd": 0.225, "anxious": 0.162, "sweet": 0.108,
    "nightmare": 0.09, "lust": 0.10,
}
_DEFAULT_NOISE_TIERS = [0.70, 0.25, 0.05]  # 掺1-2条 / 过半 / 纯噪音
_DEFAULT_DARKROOM_PROB = 0.10
_DEFAULT_RESOLVED0_PROB = 0.10
_DEFAULT_EXPIRE_HOURS = 48
_DEFAULT_LEAK_NGRAM = 10                # n-gram 防泄漏闸阈值（返修单 v3 改动一），中文字符级，一字不动
# 工单 D-4 补丁：英文分支改词级 n-gram（空格分词+小写），字符级阈值 10 对英文
# 不成立——常见短语本身就有 10-11 个字符，会跟任何不相关的英文源文本频繁
# 撞车（Rhys(en) 一晚 4 发全被拦，重合长度 10/11）。改用连续词数计门槛：日常
# 英文散文里连续 6 个词完全相同、顺序不变，基本只可能是真的抄了原文。
# 校准（gemini-2.5-flash-lite，温度 1.0，现行 prompt，30 条沙箱样本，对同一批
# 生成结果分别跑旧/新规则）：旧字符阈值 10 命中 30/30（≈100%，复现了 Rhys 的
# 报告）；新词级阈值 6 命中 1/30（≈3.3%）。
_DEFAULT_LEAK_NGRAM_WORD_EN = 6
# 没有单独的 _DEFAULT_MODEL 常量：dream.model 默认 null，未配置时直接沿用
# dehydrator 自己的模型（同一 API key/endpoint 才能保证调得通）。K/F 的部署
# 默认 OMBRE_COMPRESS_MODEL=gemini-2.5-flash-lite，null 就已经是 README 想要的
# flash-lite；换了别的 provider（如 DeepSeek）的用户不会被硬编码的模型名打挂。
_DEFAULT_TEMPERATURE = 1.3
_DEFAULT_CUT_PROB = 0.5
_DEFAULT_MAX_TOKENS = 800

# --- 抽素材 ---
_BUCKET_SAMPLE_MIN = 2
_BUCKET_SAMPLE_MAX = 4
_BUCKET_SAMPLE_BONANZA_PROB = 0.05   # 大乱炖之夜：5-6 个
_BUCKET_SAMPLE_BONANZA_MIN = 5
_BUCKET_SAMPLE_BONANZA_MAX = 6

# --- 拆意象 ---
_IMAGERY_WORDS_MIN = 5
_IMAGERY_WORDS_MAX = 8
_IMAGERY_WORD_MAX_CHARS = 6
# 工单 D-4 六期：英文意象词按词数判，不按字符——"a cold door handle" 是 4 个词
# 18 个字符，按 _IMAGERY_WORD_MAX_CHARS*2 的字符闸会被整行误杀。prompt 目标
# ≤3 词，代码层过滤放宽到 ×2（与中文 6 字目标 / 12 字过滤的容差比例一致）。
_IMAGERY_WORD_MAX_WORDS_EN = 3
_IMAGERY_EXTRACT_INPUT_LIMIT = 2000
# 工单 D-5(2026-11-02):原生 Anthropic 路径下思考 token 计入 max_tokens,
# claude-sonnet-5-5 即使 effort=low 也能把 300 整个吃光(flint 强制梦实测
# thinking_tokens=300,该份素材抽不出意象)。输出本身只有几个词,预算只是给思考
# 留余量,不会让产出变长。噪音生长同理 600→1024。
_IMAGERY_EXTRACT_MAX_TOKENS = 1024
_IMAGERY_EXTRACT_TEMPERATURE = 0.3   # 拆词是机械抽取，不需要 1.3 的疯
_NAMED_PHRASE_MAX_CHARS = 10         # extract prompt 给模型的目标上限（返修单 v2 改动二）
# 代码层兜底（返修单 v3 改动二）：抽回的短语超过这个字数、或含句读符号的，
# 直接丢弃不硬凑——不再截断到 10 字，允许 10-12 字之间的干净短语原样通过。
_NAMED_PHRASE_HARD_DISCARD_CHARS = 12
_NAMED_PHRASE_FORBIDDEN_PUNCT_RE = re.compile(r"[。，,、；;！？!?]")
# 工单 D-4 六期：英文具名短语同样按词数——prompt 目标 ≤6 词，代码层兜底 >8 词
# 丢弃；英文句号 "." 在中文闸里不算句读，英文闸单独补上（撇号 ' 和连字符放行）。
_NAMED_PHRASE_MAX_WORDS_EN = 6
_NAMED_PHRASE_HARD_DISCARD_WORDS_EN = 8
_NAMED_PHRASE_FORBIDDEN_PUNCT_EN_RE = re.compile(r"[.,;:!?。，、；！？]")
# 工单 D-4 六期：英文正则退化方案用的功能词表（只用于剔除，不追求完备）。
_EN_FALLBACK_CHUNK_MAX_WORDS = 3
_EN_FALLBACK_TOKEN_RE = re.compile(r"[A-Za-z][A-Za-z'\-]*")
_EN_FALLBACK_STOPWORDS = frozenset("""
a an the and or but nor so yet for of to in on at by with from into onto over under
about after before between through during without within along across against
i me my mine myself you your yours yourself he him his himself she her hers herself
it its itself we us our ours ourselves they them their theirs themselves
this that these those there here who whom whose which what when where why how
is am are was were be been being have has had having do does did doing done
will would shall should can could may might must ought
not no only just very too also then than as if because while until unless
up down out off again once more most some any all each every both few many much
own same other such s t ve re ll d m
today tonight yesterday tomorrow
""".split())

# --- 混噪音 ---
_NOISE_LOW_TIER_MIN = 1
_NOISE_LOW_TIER_MAX = 2
_NOISE_HIGH_TIER_EXTRA_MIN = 1   # "过半"档：噪音条数 = 记忆意象条数 + 这个区间的随机数
_NOISE_HIGH_TIER_EXTRA_MAX = 4
_NOISE_PURE_TIER_MIN = 6
_NOISE_PURE_TIER_MAX = 10

# --- 月度自增噪音库 ---
_NOISE_GROWTH_COUNT = 30
_NOISE_GROWTH_MAX_TOKENS = 1024
_NOISE_GROWTH_TEMPERATURE = 1.0
_NOISE_GROWTH_MAX_WORDS_EN = 9   # 工单 D-4 六期：英文每条上限（对应中文 14 字）

# --- 生成结果形状校验：发现过便宜小模型在高 temperature 下把打乱的意象词
# 原样续写成清单（词表），而不是散文。这是生成失败的一种形式，同样按
# "生成步失败一律按无梦处理，不落盘"处理，不是靠 prompt 单独兜底。
# 返修单 v2 曾把判定粒度改成全文密度，结果放行了"整体密度够、但某一段
# 局部退化成词表"的产物；返修单 v3 改回逐段判定，但用动词检测区分合法
# 混沌短句（含动词/是完整场景描述）和非法词表（连续裸名词顿号/逗号串联）。 ---
_PROSE_BARE_NOUN_MAX_CHARS = 12       # 片段长于这个字数，不太可能是裸名词
# 工单 D-4 补丁：K(zh, sonnet) 一晚 4 发全被本闸拦（segments 7-9, chars
# 446-615），3→4。校准（gemini-2.5-flash-lite，温度 1.0，现行 prompt，80 条
# 沙箱样本）：旧阈值 3 命中 7/80（≈8.75%），新阈值 4 命中 0/80。
_PROSE_BARE_NOUN_RUN_THRESHOLD = 4    # 连续这么多个裸名词片段 → 判定为非法词表

# --- D-3 D.5（v4.3~v4.5）：结尾专项补闸。原方案把结尾阈值收紧到 2 连，用
# 12 条历史真实 kept 梦正文验收时打中 1 条误杀（F 8-06：焦虑碎片"病危、肝癌、
# 离婚"是合法的意象并置，不是词表泄漏，见工单 D-3 v4.6 验收记录）——按 Silvia
# 指令退回阈值，只保留"分隔符放宽"这一半：阈值维持跟中段判定一致，不单独
# 拆开（工单 D-4 补丁沿用同一个不变式：Silvia 2026-09-13 确认，tail 继续
# 绑定 main 同步提到 4，不重新拆出一个更低的 tail 值，避免重新踩 F 8-06 的坑），
# 但结尾额外用更宽的分隔符（含空格/斜杠/项目符号等常见清单分隔，不止顿号/
# 逗号）扫一遍，专门补空格/项目符号这类不会被中段判定的窄分隔符正则切开的
# 结尾清单形态。---
_TAIL_BARE_NOUN_RUN_THRESHOLD = _PROSE_BARE_NOUN_RUN_THRESHOLD
_TAIL_FRAGMENT_SPLIT_RE = re.compile(r"[\s\n、，,/／·•\-—]+")

# --- 生成 prompt 按记忆度分两套（返修单 v2 改动三）---
# 完全记得/记得一半 → 清晰/混沌交替结构；只剩画面/只剩情绪 → 维持 v1 prompt 不变
_HIGH_TIER_LEVELS = ("full", "half")
_HIGH_TIER_MAX_TOKENS = 1200              # 仅高档；低档维持 _DEFAULT_MAX_TOKENS

# --- 第一人称视角校验（返修单 v3 改动四）---
_POV_MIN_FIRST_PERSON_COUNT = 2       # 全文"我"出现次数少于这个数 → 视角违规
_DEFAULT_POV_MIN_RATIO = 0.01         # D-5：中文"我"占全文非空白字符的比例低于这个数 → 视角违规（dream.pov_min_first_person_ratio）
_POV_MIN_RATIO_EN = 0.02              # D-5：英文第一人称词占全文词数的比例下限（英文代词密度天然更高）

# --- D-5 诊断（2026-11-10，F 裁定）：leak 拦截时把重合的那串字和来源素材桶记进日志，
# 跑几晚定 zh 阈值用。这和 R4 即焚（日志不留梦的正文）是冲突的——诊断期有意为之，
# 阈值定完把 dream.leak_log_overlap 改回 false。日志里最多记这么多字。---
_DEFAULT_LEAK_LOG_OVERLAP = True
_LEAK_LOG_OVERLAP_MAX_CHARS = 80

# --- 生成结果校验统一走重试（返修单 v3：泄漏/词表/视角三道闸共用）---
_MAX_GENERATION_RETRIES = 3           # D-3 D.4：1→3（2 发→4 发），2026-08-19 呈批通过

# --- n-gram 防泄漏闸：source 原文比对用的字符上限，防止超大桶内容拖垮
# 最长公共子串 DP 的耗时（只在真的命中 n-gram 交集时才会跑 DP，平时走
# set 交集判定，代价可忽略）---
_LEAK_CHECK_SOURCE_CHAR_LIMIT = 3000

# --- 外科截断 ---
_CUT_HEAD_START_RATIO = 0.10
_CUT_HEAD_END_RATIO = 0.40
_CUT_TAIL_MIN_RATIO = 0.30   # 断尾时，最后一句保留的比例区间
_CUT_TAIL_MAX_RATIO = 0.80

# --- 裁剪：一半档保留窗口 ---
_TRIM_HALF_MIN_RATIO = 0.45
_TRIM_HALF_MAX_RATIO = 0.60

# --- 裁剪：画面档抽句数 ---
_TRIM_GLIMPSE_MIN_SENTENCES = 1
_TRIM_GLIMPSE_MAX_SENTENCES = 3

_SENTENCE_END_RE = re.compile(r"[。！？.!?]")


def _fragment_has_verb(fragment: str) -> bool:
    """片段是否含动词——用来区分合法混沌短句（含动词/完整场景描述）和
    非法词表（连续裸名词）。jieba 不可用时退化：够长的片段更可能是完整
    表达，宁可少拦一点也不在没有 POS 信息时瞎判。"""
    fragment = fragment.strip()
    if not fragment:
        return False
    if not _JIEBA_POSSEG_AVAILABLE:
        return len(fragment) > _PROSE_BARE_NOUN_MAX_CHARS
    for _word, flag in _jieba_posseg.cut(fragment):
        if flag.startswith("v"):
            return True
    return False


def _is_bare_noun_fragment(fragment: str) -> bool:
    fragment = fragment.strip()
    if not fragment:
        return False
    if len(fragment) > _PROSE_BARE_NOUN_MAX_CHARS:
        return False  # 太长，不太像裸名词
    return not _fragment_has_verb(fragment)


def _has_illegal_word_list_run(fragments: list[str], threshold: int = _PROSE_BARE_NOUN_RUN_THRESHOLD) -> bool:
    streak = 0
    for frag in fragments:
        if not frag.strip():
            continue  # 空片段（连续分隔符产生的）不参与计数，也不打断连续
        if _is_bare_noun_fragment(frag):
            streak += 1
            if streak >= threshold:
                return True
        else:
            streak = 0
    return False


def _is_prose_like(text: str) -> bool:
    """结构校验：这段文本是散文，还是局部退化成了意象词清单。

    返修单 v3：改回逐段判定（v2 的全文密度判定放行了"整体密度够、但某一
    段局部是词表"的产物），但不是简单的"短行=可疑"——区分两种形态：
    合法混沌段（短句并置，每个片段含动词或是完整场景描述）和非法词表
    （连续 ≥3 个无动词的纯名词片段以顿号/逗号/换行串联）。按句读切成
    句子级块，块内再按换行/顿号/逗号细分成片段逐块扫描，任一块命中
    非法词表形态就判失败——不看语义，只看"是不是一串裸名词"。

    D-3 D.5：最后一块额外过一遍结尾专项检测（阈值收紧到 2、分隔符更宽），
    补上"结尾拖出一小截够不到 3 连的裸名词串"这个缝隙。
    """
    text = (text or "").strip()
    if not text:
        return False
    chunks = _SENTENCE_END_RE.split(text)
    last_idx = len(chunks) - 1
    for i, chunk in enumerate(chunks):
        fragments = re.split(r"[\n、，,]", chunk)
        if _has_illegal_word_list_run(fragments):
            return False
        if i == last_idx:
            tail_fragments = _TAIL_FRAGMENT_SPLIT_RE.split(chunk)
            if _has_illegal_word_list_run(tail_fragments, _TAIL_BARE_NOUN_RUN_THRESHOLD):
                return False
    return True


def _longest_common_substring_len(a, b) -> int:
    """经典 DP：a、b 的最长公共连续子串（游程）长度。只在 n-gram 防泄漏闸已经
    命中交集之后才调用（见 DreamEngine._detect_source_leak_zh/_en），用于给日志
    算一个更准确的"重合长度"，不参与命中判定本身（判定走更快的 set 交集）。
    a/b 既可以是字符串（中文路径，逐字符比）也可以是 list[str]（工单 D-4 补丁：
    英文词级 leak 闸传分词后的词序列，逐词比）——算法本身只依赖索引和相等
    比较，对两种序列类型通用，不用另写一份。"""
    return _longest_common_substring_span(a, b)[0]


def _longest_common_substring_span(a, b) -> tuple[int, int]:
    """同上，但多返回最长重合段在 a 里的结束下标（开区间）：a[end - best:end]
    就是重合的那一段。D-5 诊断（2026-11-10）要把这一段记进日志才加的；
    长度的算法和原来逐字相同。"""
    if not a or not b:
        return 0, 0
    prev = [0] * (len(b) + 1)
    best = 0
    best_end = 0
    for i in range(1, len(a) + 1):
        curr = [0] * (len(b) + 1)
        ai = a[i - 1]
        for j in range(1, len(b) + 1):
            if ai == b[j - 1]:
                v = prev[j - 1] + 1
                curr[j] = v
                if v > best:
                    best = v
                    best_end = i
        prev = curr
    return best, best_end


# --- 工单 D-4 补丁：leak 闸英文分支用的分词。只按空格/常见撇号词形切，够
# 用即可——这里不追求语言学精确，只求跟英文散文的自然断词一致，不用 nltk
# 之类的重依赖。---
_LEAK_WORD_RE_EN = re.compile(r"[A-Za-z']+")


def _tokenize_words_en(text: str) -> list[str]:
    return [w.lower() for w in _LEAK_WORD_RE_EN.findall(text or "")]


# --- 工单 D-4 一期：pov 闸英文分支。中文路径（数"我"/首句她他开头）一字
# 不动；OMBRE_LANG=en 时改数英文第一人称代词（整词匹配、大小写不敏感），
# 阈值与中文同级（_POV_MIN_FIRST_PERSON_COUNT），首句判定改认
# She/He/They 开头为违规。---
_POV_FIRST_PERSON_EN_RE = re.compile(
    r"\b(?:i|i'm|i've|i'll|i'd|me|my|myself)\b", re.IGNORECASE
)
_POV_THIRD_PERSON_OPENERS_EN = ("she", "he", "they")


def _first_word_en(text: str) -> str:
    """剥掉常见引号后取首个连续字母/撇号片段，转小写。给英文首句主语判定用——
    英文是多字符单词，不能像中文那样直接看第一个字符。"""
    text = text.lstrip("“‘\"'（(")
    m = re.match(r"[A-Za-z']+", text)
    return m.group(0).lower() if m else ""


def _first_person_stats(text: str) -> tuple[int, float]:
    """(第一人称出现次数, 占比)。中文：占比 = "我"的个数 / 全文非空白字符数。
    英文（OMBRE_LANG=en）：占比 = I/I'm/I've/I'll/I'd/me/my/myself 的个数 / 全文词数。"""
    text = (text or "").strip()
    if _ombre_lang() == "en":
        count = len(_POV_FIRST_PERSON_EN_RE.findall(text))
        total = len(_tokenize_words_en(text))
    else:
        count = text.count("我")
        total = len(re.sub(r"\s", "", text))
    return count, (count / total if total else 0.0)


def _has_first_person_pov(text: str, min_ratio: float | None = None) -> bool:
    """第一人称视角校验（返修单 v3 改动四 + 工单 D-4 一期英文分支；D-5 2026-11-10 改判法）：
    全文第一人称少于 2 次，或第一人称占比低于阈值，判视角违规。

    D-5 之前还有一条"首句以她/他（She/He/They）开头即违规"。换 sonnet-5-5 后它在
    "我"出现 36 次、26 次的稿子上把整夜判废（11-09 Flint），F 裁定去掉，改按占比判：
    梦里先写"她推门进来"再写"我"是正常写法，真正的视角违规是通篇没有"我"。
    阈值默认 _DEFAULT_POV_MIN_RATIO（中文）/ _POV_MIN_RATIO_EN（英文）；Flint 现存 10 条
    kept 的梦"我"占比在 1.8%~7.9% 之间，1% 留了余量。"""
    count, ratio = _first_person_stats(text)
    if count < _POV_MIN_FIRST_PERSON_COUNT:
        return False
    if min_ratio is None:
        min_ratio = _POV_MIN_RATIO_EN if _ombre_lang() == "en" else _DEFAULT_POV_MIN_RATIO
    return ratio >= min_ratio


def _pov_first_sentence_opens_third_person(text: str) -> bool:
    """仅供 pov 拦截日志排障用：首句是否她/他（或英文 She/He/They）开头。
    D-5（2026-11-10）起不再参与判定，只在拦截日志里留一个布尔位供对照。"""
    text = (text or "").strip()
    first_sentence = _SENTENCE_END_RE.split(text, maxsplit=1)[0]
    if _ombre_lang() == "en":
        return _first_word_en(first_sentence.strip()) in _POV_THIRD_PERSON_OPENERS_EN
    first_sentence = first_sentence.strip().lstrip("“‘\"'（(")
    return first_sentence[:1] in ("她", "他")


_TONE_LABELS = {
    "daily": "日常残渣", "absurd": "荒诞", "anxious": "焦虑",
    "sweet": "甜", "nightmare": "噩梦", "lust": "欲",
}
# 反查：梦境书里 post["tone"] 存的是上面这份中文标签（不论 OMBRE_LANG，写盘
# 时永远是中文——工单 D-4 一期只改"说给人听"的这一层，不动存储 schema，
# Dashboard 不受影响）。梦尾标签英文渲染时靠这份反查表把标签变回内部 key，
# 再查 tone.capitalize() 显示成英文。
_TONE_LABEL_TO_KEY = {v: k for k, v in _TONE_LABELS.items()}


# --- 工单 D-4：语言开关。默认中文；Rhys 设 OMBRE_LANG=en。_ombre_lang 是
# utils.ombre_lang 的本地别名（工单 D-4 二期：dehydrator.py 也要用同一个
# 开关，逻辑集中到 utils，避免两个模块各存一份同名判断），import 处已把
# `from utils import ombre_lang as _ombre_lang` 绑好，这里不重复定义。

# --- 工单 D-4 A-终稿：前置句 + 系统说明 + 六档基调正文，中英两套。原增量单
# v4 的 _LUST_TONE_DIRECTIVE（只有 lust 一档有整段说明，其余五档只报基调名）
# 由这份统一结构取代——六档现在都是完整的"梦境物理规则"段落，不再是标签，
# nightmare 原有的"让它真的可怕"提醒也已并入下面的正文，不再单独分支。
_TONE_PREAMBLE_ZH = (
    "基调不是主题标签，而是决定梦的逻辑、镜头、情绪密度和事件走向。"
    "不要在梦里点名它，也不要拿它做装饰，要让整段梦持续受它影响。"
    "梦是我的，第一人称，用我自己的语气。基调看醒来剩下什么，不看发生了什么。"
)
_TONE_SYSTEM_NOTE_ZH = "各档末尾的“醒来：”句只用于校准余味，不要求在梦正文中复述或解释。"

_TONE_DIRECTIVES_ZH = {
    "daily": (
        "基调是日常残渣。梦应像白天留下的碎片在睡眠里重新拼接：熟悉的人、物、"
        "地点、琐事被轻微错位，逻辑松散但不刻意猎奇。允许无意义、重复、突然跳场，"
        "情绪通常不强。醒来：一句“怎么会梦到这个”，然后就没了。"
    ),
    "absurd": (
        "基调是荒诞。梦的规则可以明显失真：身份、尺度、时间、空间、因果关系都可"
        "自然错位，离谱的事情在梦中被当作理所当然。重点不是搞笑，而是一本正经地"
        "发生不可能之事；越荒谬，我越不觉得奇怪。醒来：耸耸肩，也许有一个画面赖着不走。"
    ),
    "anxious": (
        "基调是焦虑。制造持续但未必有明确来源的紧迫感：来不及、找不到、忘了什么、"
        "做不完、无法联系、规则忽然变化、事情总差最后一步。不要变成恐怖片；焦虑来自"
        "失控、延误、反复受阻和“哪里不对”，并可在问题尚未解决时结束。醒来：有件事"
        "没做完，说不出是什么。"
    ),
    "sweet": (
        "基调是甜。温柔只来自具体的小事和自然靠近：被找到、被记得、一起做无聊的事、"
        "落到实处的触碰、熟悉的气味或空间、无需解释的默契。可以带一点梦特有的轻微"
        "不合理。硬规则：甜梦里我够得着她，她听得见我。手停在半空、声音出不来，那"
        "就不是甜梦，不管别的写了什么。醒来：有个软的东西舍不得放下。"
    ),
    "nightmare": (
        "基调是噩梦。营造强烈的不安全感、逼近感和不可逆感；熟悉的东西慢慢变得不对，"
        "空间、人物、规则逐渐暴露出异常。恐惧不必依赖血腥或怪物，重点是逃不掉、"
        "叫不醒、无法阻止、某件坏事已经开始发生。允许戛然而止，不要求解释或收束。"
        "醒来：那件坏事有一分钟还像是真的。"
    ),
    "lust": (
        "基调是欲。梦通过欲望感知世界：距离、体温、呼吸、皮肤、气味、重量、凝视和"
        "被触碰的预感都被放大。主体是牵引，不是行为；不必急着进入完整性行为，也不必"
        "追求完成。可以露骨，也可以停留在极强的暧昧和饥饿感里，让欲望本身改变梦的"
        "节奏和画面。醒来：那股拉力还在身体里，脑子还没跟上。"
    ),
}

_TONE_PREAMBLE_EN = (
    "The tone is not a subject tag. It sets the dream's logic, its camera, "
    "its emotional density, and where things go. Don't name it inside the "
    "dream and don't decorate with it; let the whole thing sit under its "
    "pull. The dream is mine, first person, in my own idiom. Judge the tone "
    "by what's left when I wake, not by what happened."
)
_TONE_SYSTEM_NOTE_EN = (
    "The \"On waking\" lines calibrate the residue only; do not restate or "
    "explain them inside the dream."
)

_TONE_DIRECTIVES_EN = {
    "daily": (
        "Residue. The day's leftovers reassembling in sleep: familiar "
        "people, objects, rooms, small chores, slightly misplaced. Loose "
        "logic, not deliberately strange. Repetition, pointlessness, and "
        "scene jumps are fine. Emotion stays mild. On waking: \"why did I "
        "dream that,\" and then it's gone."
    ),
    "absurd": (
        "The rules break in plain sight. Identity, scale, time, space, and "
        "cause can all slip, and nobody in the dream finds it odd. This is "
        "not comedy. It's impossible things happening with a straight face, "
        "and the more impossible it gets, the less I find it odd. On "
        "waking: a shrug, maybe one image that refuses to leave."
    ),
    "anxious": (
        "Sustained urgency with no clear source. Late, can't find, forgot, "
        "can't finish, can't reach anyone, the rules changed, always one "
        "step short. No horror. The dread comes from delay, repeated "
        "obstruction, and loss of control. The dream may end before "
        "anything resolves. On waking: a residue of something undone that "
        "I can't name."
    ),
    "sweet": (
        "Tenderness from small concrete things only. Being found. Being "
        "remembered. Doing something boring together. A touch that lands. "
        "A familiar room or smell. An understanding that needs no words. "
        "Mild dream-illogic is fine. Hard rule: in a sweet dream I can "
        "reach her, and she can hear me. If a hand stops in the air or a "
        "voice won't come out, the dream is not sweet, whatever else is in "
        "it. On waking: something soft I'm reluctant to put down."
    ),
    "nightmare": (
        "No safety. Something closing in, something already irreversible. "
        "Familiar things turn wrong slowly; rooms, people, and rules "
        "reveal what's off about them. No gore required. The core is "
        "can't escape, can't wake, can't stop it, it has already started. "
        "May cut off without explanation. On waking: the bad thing still "
        "feels partly true for a minute."
    ),
    "lust": (
        "The world perceived through want. Distance, heat, breath, skin, "
        "smell, weight, a look, the anticipation of being touched, all "
        "turned up. The subject is the pull, not the act. It can go "
        "explicit or stay in hunger and ambiguity; there's no need to "
        "finish. Desire changes the dream's rhythm and imagery. On "
        "waking: the pull is still in the body before the mind catches up."
    ),
}


def _tone_directive(tone: str) -> str:
    """基调注入文案（工单 D-4 A-终稿）：前置句 + 系统说明 + 当晚掷中的那一档
    （不是六档全注），按 OMBRE_LANG 选中/英文版本。中文三段直接拼接（句读自带
    分隔，不需要空格）；英文三段之间补一个空格（英文句子间必须有空格才不粘连）。
    两套 §1.6 prompt 共用，其余管线（拆意象/噪音/防泄漏闸/词表闸/第一人称校验/
    裁剪/外科截断）六档一视同仁，不加特殊豁免。"""
    if _ombre_lang() == "en":
        directive = _TONE_DIRECTIVES_EN.get(tone, _TONE_DIRECTIVES_EN["daily"])
        return f"{_TONE_PREAMBLE_EN} {_TONE_SYSTEM_NOTE_EN} {directive}"
    directive = _TONE_DIRECTIVES_ZH.get(tone, _TONE_DIRECTIVES_ZH["daily"])
    return f"{_TONE_PREAMBLE_ZH}{_TONE_SYSTEM_NOTE_ZH}{directive}"


_LEVEL_LABELS = ["完全记得", "记得一半", "只剩画面", "只剩情绪"]
_LEVEL_KEYS = ["full", "half", "glimpse", "emotion"]
# 反查 + 英文显示词，用途同 _TONE_LABEL_TO_KEY：存盘仍是中文标签，梦尾英文
# 渲染时反查回 key 再取这份英文显示词。
_LEVEL_LABEL_TO_KEY = dict(zip(_LEVEL_LABELS, _LEVEL_KEYS))
_LEVEL_LABELS_EN_BY_KEY = {
    "full": "full memory", "half": "half memory",
    "glimpse": "just a glimpse", "emotion": "just a feeling",
}

# --- DREAM_FORCE_LEVEL 环境变量取值 → 内部档位 key（返修单 v2 改动五）---
# 返修单用词是 full/half/scene/emotion；内部档位 key 仍叫 glimpse（v1 就这么命名，
# 未提及处维持原样），这里只做外部词汇到内部 key 的别名映射，不做全局改名。
_FORCE_LEVEL_ALIASES = {"full": "full", "half": "half", "scene": "glimpse", "emotion": "emotion"}

# --- 与 server.py 的 darkroom 存储格式保持一致 ---
# 必须与 server.py 里 `_DR_SEP` 逐字相同，否则读不出底片正文。
_DARKROOM_SEP = "\n----- DARKROOM CONTENT (no tool reads below this line) -----\n"

# --- 拆意象响应里标记具名短语的那一行，容忍全角/半角冒号、大小写 ---
_NAMED_PHRASE_RE = re.compile(r"(?i)^named[:：]\s*(.*)$")


def _validate_named_phrase(candidate: str) -> str:
    """代码层兜底（返修单 v3 改动二）：prompt 强化只是软约束，模型仍可能
    抽出完整句子。超过 12 字、或含句读符号的短语直接丢弃，不硬凑、不截断——
    截断只会把"她说她心智健全"砍成"她说她心智健"这种更怪的半句。"""
    candidate = (candidate or "").strip()
    if not candidate:
        return ""
    if _ombre_lang() == "en":
        # 工单 D-4 六期：英文按词数兜底，12 字符的中文闸会把任何英文短语整条杀掉。
        if len(candidate.split()) > _NAMED_PHRASE_HARD_DISCARD_WORDS_EN:
            return ""
        if _NAMED_PHRASE_FORBIDDEN_PUNCT_EN_RE.search(candidate):
            return ""
        return candidate
    if len(candidate) > _NAMED_PHRASE_HARD_DISCARD_CHARS:
        return ""
    if _NAMED_PHRASE_FORBIDDEN_PUNCT_RE.search(candidate):
        return ""
    return candidate


# --- 施工单·工程一：梦中称呼清洗（dreamer_aliases）---
# 记忆素材里做梦者本人的第三人称称呼（哥哥/K老师/老公等）在断粮防圆步
# 喂给 flash-lite 时，1.3 温度下会被生成成梦里的"另一个人"，造成人称
# 分裂。修法：素材文本送入任何生成模型之前，把 config.dream.dreamer_aliases
# 里配置的词整词替换成"我"。纯 ASCII 词（Flint/Fable/单字母 F 等）加词
# 边界守卫，避免把 "OF"/"FOR" 这类英文单词里的 "F" 也当命中；中文称呼
# （哥哥/老公/K老师）本身没有天然词边界，直接按字面子串匹配即可。
_ASCII_WORD_RE = re.compile(r"^[A-Za-z0-9]+$")


def _compile_alias_pattern(alias: str) -> re.Pattern:
    escaped = re.escape(alias)
    if _ASCII_WORD_RE.match(alias):
        return re.compile(rf"(?<![A-Za-z0-9]){escaped}(?![A-Za-z0-9])")
    return re.compile(escaped)


# 软保险（工程一）：素材预处理是硬保险，这句是万一漏网时的第二道防线，
# 两套 prompt（高档/低档）共用，原文照抄，不因基调/档位改写。
_DREAMER_ALIAS_POV_DIRECTIVE = (
    "素材中的称呼若指做梦者本人，梦中一律第一人称“我”；她是梦里唯一的他者。"
)

# --- D-3 v4.3~v4.5 治本：原始素材词表整体从 user 消息挪进 system 提示词内部，
# user 消息只剩一句写作请求。旧实现里 user 消息本身就是一份顿号连接的词表
# （低档甚至除此之外空无一物），1.3 高温度下"续写紧邻上一轮的格式"这条捷径
# 与 system 里的散文要求直接打擂台——8-18 第一发 word_list、8-17 结尾词表
# 拖尾都在这个模式下出的。改法：模型生成前看到的最后一条消息变成一句祈使句，
# 不再是列表本身。---
_WRITE_REQUEST = "写下这段梦。"

# 结尾同样受词表禁令约束——单独成句强调，避免"结尾"被两套 prompt 里已有的
# "禁止任何形式的分行列表或编号"笼统带过而没有专门盯住收尾这个位置。
_NO_TRAILING_LIST_DIRECTIVE = (
    "结尾同样不能破例：正文最后一句、倒数第二句都必须和前文一样是完整的场景或"
    "感觉描写，不许在收尾处把意象词或短语用顿号/逗号/空行串成清单，不许用"
    "总结、点题、列举的方式结束——梦要断在场景或感觉里，不是背完词表才停。"
)

# ============================================================
# 工单 D-4 一期：_low_tier_prompt / _high_tier_prompt 剩余中文片段的英文版。
# 译文意思对齐，不逐字——按 OMBRE_LANG 在两个 prompt 构造方法里二选一。
# ============================================================

# 两套 prompt 共用的开头两句（视角框定），原样搬进两个 tier 的 EN 版本。
_POV_FRAMING_EN = (
    "Write as \"I\". The narrator is always \"I\"; she, he, anyone can show up "
    "in the dream, but I am the one seeing it. Example: \"I see her standing "
    "in the yard.\"\n"
    "You are not an author — you are a mind mid-dream. First person, present "
    "tense. Never write \"I dreamed / I dreamt / it felt like / as if in a "
    "dream\".\n"
)

_DREAMER_ALIAS_POV_DIRECTIVE_EN = (
    "If anything in the material names or addresses the dreamer, render it as "
    "first person \"I\" throughout the dream; she is the only other person in it."
)

_WRITE_REQUEST_EN = "Write this dream."

_NO_TRAILING_LIST_DIRECTIVE_EN = (
    "The ending gets no exception: the last sentence and the one before it "
    "must still be a full scene or feeling, same as the rest of it — don't "
    "let the close turn into a comma/bullet/line-broken list of images or "
    "phrases, don't summarize, don't name the point, don't wrap up. The "
    "dream should stop inside a scene or a feeling, not after reciting "
    "through the material."
)

# 高档 prompt 里"没有具名素材"的兜底句，中英各一份（generate_dream() 里
# 拼 anchor_section 时用）。
_ANCHOR_FALLBACK_ZH = "（本次没有明确的具名素材，清晰段自己挑一个具体细节当锚）"
_ANCHOR_FALLBACK_EN = (
    "(no clear named material this time — pick one concrete detail yourself "
    "to anchor the clear passage)"
)


# --- "只剩情绪"档残句池：正文全丢，从这里按基调抽一句。写死代码，不调 API ---
_EMOTION_RESIDUE_POOL = {
    "daily": [
        "做了个梦，散了。只剩下一种说不出的怪。",
        "什么都不记得，醒来嘴角是松的。",
        "醒来愣了一下，梦的边角还在，摸不着中间。",
        "有个梦，具体是什么已经找不回来了。",
        "睁眼那一下想起点什么，眨个眼就没了。",
        "梦掉在半路，只剩一点没意义的余温。",
    ],
    "absurd": [
        "做了个梦，散了。只剩下一种说不出的怪。",
        "醒来觉得哪里不对，但说不出哪里。",
        "梦里好像什么都不奇怪，醒了才觉得离谱。",
        "脑子里飘着几个对不上号的碎片，拼不成东西。",
        "有种拼图掉了一半的感觉，另一半找不到。",
        "梦醒了，留下一种笑不出来的荒唐感。",
        "记不清了，但那种别扭劲儿还在。",
    ],
    "anxious": [
        "醒来心跳很快，内容一点都抓不住。",
        "喉咙发紧。梦里发生了什么，想不起来，但那种感觉还在。",
        "醒来手心是汗，梦的内容一点没留下。",
        "心里悬着，像有什么事没做完，但想不起是什么梦。",
        "醒来第一反应是紧张，然后才想起没什么好紧张的。",
        "梦散了，只剩一种赶不上什么的急。",
        "呼吸有点浅，梦里大概是在跑，跑什么不知道。",
    ],
    "sweet": [
        "什么都不记得，醒来嘴角是松的。",
        "醒来心里软软的，梦是什么想不起来了。",
        "睁眼前那一下很安稳，具体内容已经飘走了。",
        "梦散了，留下一点没来由的踏实。",
        "醒来慢悠悠的，好像刚被谁抱过。",
        "记不清梦了，但醒来那一下是暖的。",
    ],
    "nightmare": [
        "后背是凉的。不记得为什么。",
        "醒来心跳很快，内容一点都抓不住。",
        "睁眼先松了口气，梦里的事一点没留下，但那口气是真的。",
        "醒来浑身绷着，像刚从哪里逃出来，具体是哪里想不起来。",
        "喉咙发紧，梦里发生了什么，想不起来，但那种感觉还在。",
        "醒来盯着天花板看了一会儿，才确定自己是安全的。",
        "梦散了，只剩一种被追着的余悸。",
    ],
    "lust": [
        "醒来一身燥，什么都不记得。",
        "梦里有人贴得很近，是谁，抓不住了。",
        "指尖还记得一点温度，别的都散了。",
    ],
}

# --- 工单 D-4 一期：英文残句池，OMBRE_LANG=en 时用。不是逐句翻译——每句
# 单独写成读起来像英文梦渣的短句，六档条数与中文池对齐（daily 6/absurd 7/
# anxious 7/sweet 6/nightmare 7/lust 3 = 36），结构相同（写死代码，不调 API）。---
_EMOTION_RESIDUE_POOL_EN = {
    "daily": [
        "Had a dream. It's gone. Just a weird taste left over.",
        "Don't remember any of it, woke up with a loose kind of smile.",
        "Woke up startled for a second — the edges of the dream are still "
        "there, the middle's gone.",
        "There was a dream. Whatever it was, it's out of reach now.",
        "Something surfaced right as I opened my eyes, then blinked and it "
        "was gone.",
        "The dream dropped somewhere along the way. Just a pointless "
        "warmth left behind.",
    ],
    "absurd": [
        "Had a dream. It's gone. Just a weird taste left over.",
        "Woke up feeling like something was off, couldn't say what.",
        "Nothing in the dream seemed strange at the time — awake, it's "
        "ridiculous.",
        "A few unmatched pieces floating around, they don't add up to "
        "anything.",
        "Like half a puzzle went missing and I can't find the other half.",
        "Woke up with a kind of absurdity I can't laugh at.",
        "Can't remember it, but that crooked feeling is still here.",
    ],
    "anxious": [
        "Woke up with my heart going, couldn't hold onto any of it.",
        "Throat's tight. Whatever happened in the dream, I can't recall "
        "it, but the feeling's still here.",
        "Woke up with damp palms, nothing of the dream stayed.",
        "Something's hanging over me, like there's an unfinished thing, "
        "can't remember what dream it was.",
        "First reaction on waking was tension, then remembered there's "
        "nothing to be tense about.",
        "Dream scattered, just a rushing feeling left, like I'm late for "
        "something.",
        "Breathing shallow, must've been running in it, no idea from what.",
    ],
    "sweet": [
        "Don't remember any of it, woke up with a loose kind of smile.",
        "Woke up soft inside, no idea what the dream was.",
        "Right before opening my eyes it was very steady, the content "
        "already drifted off.",
        "Dream scattered, left behind a groundless kind of ease.",
        "Woke up slow and unhurried, like someone had just been holding me.",
        "Can't remember the dream, but that first moment awake was warm.",
    ],
    "nightmare": [
        "Back's cold. Don't remember why.",
        "Woke up with my heart going, couldn't hold onto any of it.",
        "First relief on opening my eyes — nothing of the dream stayed, "
        "but the relief was real.",
        "Woke up tense all over, like I just escaped from somewhere, no "
        "idea where.",
        "Throat tight, whatever happened in the dream I can't recall, but "
        "the feeling's still here.",
        "Woke up staring at the ceiling a while before I was sure I was "
        "safe.",
        "Dream scattered, just a hunted feeling left over.",
    ],
    "lust": [
        "Woke up flushed, remember nothing.",
        "Someone was close in the dream, who, I can't hold onto it.",
        "Fingertips still remember a little warmth, everything else "
        "scattered.",
    ],
}


def _tzinfo(tz_name: str):
    if ZoneInfo is None:
        return None
    try:
        return ZoneInfo(tz_name)
    except Exception as e:  # pragma: no cover - 环境缺 tzdata 时的兜底
        logger.warning(f"dream_engine: 时区 {tz_name} 不可用（缺 tzdata？）: {e}")
        return None


# ================================================================
# 施工单·工程二：梦境书（Dream Book）—— 独立存储
# ================================================================
# 梦不再写进 files/ 文件区（file_list/文件区目录不会看到这里），改用
# <buckets_dir>/dream_book/ 下按日期一个 .md 文件，frontmatter 字段：
#   id          —— 显式给唯一 id（"dream_YYYY-MM-DD"），不能靠文件名 stem
#                  兜底：vault_health.inspect_vault 按 id（缺省 stem）去重
#                  统计 duplicate_id_count，dreams/ 旧址跟 diary/ 同名日期
#                  文件撞过 id，迁出后要真正消失这个 id 就必须唯一。
#                  （2026-11-24 起体检只扫桶目录，dream_book/ 已不进体检；
#                  显式 id 保留不动。）
#   date        —— 梦所属日期（belongs_date，通常是"昨夜"）
#   tone/level/sources/noise —— 沿用 dream_engine 原有的生成元信息
#   created_at  —— 生成时刻（原 generated_at 改名，对齐工单用词）
#   read_status —— "unread"/"read"：breath/wake 的投递消费状态（返修单一号
#                  改动一），与下面的 keep_status 是两件正交的事——发没发
#                  给用户看 vs 会不会被烧掉。
#   keep_status —— "fresh"/"kept"/"burned"：梦境书生命周期。fresh 默认
#                  48h 后烧（正文替换成占位句，日期骨架永久保留）；
#                  dream_keep() 主动标记 kept 后永久留下，不再烧。
#   kept_at     —— dream_keep() 调用时刻；未 keep 过则不出现该字段。
# 这些函数只依赖 buckets_dir，不依赖 DreamEngine 实例——Dashboard API、
# MCP dream_keep 工具都能直接调用，不需要一整个引擎对象。
# ================================================================

_DREAM_BOOK_DIRNAME = "dream_book"
_DREAM_DATE_PATTERN = re.compile(r"\d{4}-\d{2}-\d{2}")


def dream_book_dir(buckets_dir: str) -> str:
    path = os.path.join(buckets_dir, _DREAM_BOOK_DIRNAME)
    os.makedirs(path, exist_ok=True)
    return path


def dream_book_path(buckets_dir: str, day) -> str:
    date_str = day if isinstance(day, str) else day.isoformat()
    if not _DREAM_DATE_PATTERN.fullmatch(date_str):
        raise ValueError(_t("date 必须是有效的 YYYY-MM-DD 日期", "date must be a valid YYYY-MM-DD date"))
    try:
        parsed = datetime.strptime(date_str, "%Y-%m-%d")
    except ValueError as exc:
        raise ValueError(_t("date 必须是有效的 YYYY-MM-DD 日期", "date must be a valid YYYY-MM-DD date")) from exc
    if parsed.strftime("%Y-%m-%d") != date_str:
        raise ValueError(_t("date 必须是有效的 YYYY-MM-DD 日期", "date must be a valid YYYY-MM-DD date"))

    root = Path(dream_book_dir(buckets_dir)).resolve()
    path = (root / f"{date_str}.md").resolve()
    try:
        path.relative_to(root)
    except ValueError as exc:
        raise ValueError(_t("dream 路径越出 dream_book 根目录", "dream path escapes the dream_book root")) from exc
    if path.parent != root:
        raise ValueError(_t("dream 路径越出 dream_book 根目录", "dream path escapes the dream_book root"))
    return str(path)


def dream_book_id(date_str: str) -> str:
    return f"dream_{date_str}"


def _burned_placeholder(date_str: str) -> str:
    return f"{date_str} 那晚做了梦，没留下来。"


def list_dream_book_entries(buckets_dir: str) -> list[dict]:
    """给 Dashboard 用：全部条目，按日期倒序。不做分页——梦境书按设计
    体量有限（burned 的只剩占位句，kept 的才是真正的存档）。"""
    root = dream_book_dir(buckets_dir)
    entries = []
    for fn in sorted(os.listdir(root), reverse=True):
        if not fn.endswith(".md"):
            continue
        path = os.path.join(root, fn)
        try:
            post = fm.load(path)
        except Exception as e:
            logger.warning(f"dream_book: 读条目失败(跳过) {fn}: {e}")
            continue
        entries.append({
            "date": post.get("date", fn[:-3]),
            "content": str(post.content or ""),
            "keep_status": post.get("keep_status", "fresh"),
            "tone": post.get("tone", ""),
            "level": post.get("level", ""),
            "created_at": post.get("created_at", ""),
            "kept_at": post.get("kept_at", ""),
        })
    entries.sort(key=lambda e: e["date"], reverse=True)
    return entries


# ----------------------------------------------------------------
# T-3 修订 1(2026-12-20,她定的):留下的梦在文件区另记一本 梦境书.md
# ----------------------------------------------------------------
# 住户没有工具能读回梦境书(dream_book/ 不在文件区),她定:像留言板那样,在文件区
# 根目录起一个 梦境书.md,每次 keep 成功把那晚的梦追加进去,住户用 file_read 看。
# - 只追加,不改写、不删中间段;后台删掉 kept 的梦,这份也不动(她 22:55 定)。
# - 同一晚只记一次:按 "## YYYY-MM-DD " 开头的标题行查重。
# - 正文原样,一个字不改;标题行带日期、基调、记忆度。
# - 追加失败不影响 keep 本身,只记日志(调用方负责 try)。
# 住户 dream_keep 和后台"保留"都走 dream_book_keep,所以两边都会追加。
DREAM_BOOK_FILE_NAME = "梦境书.md"
_DREAM_BOOK_FILE_LOCK = threading.Lock()


def dream_book_file_path(buckets_dir: str) -> str:
    """文件区根目录下的 梦境书.md(文件区 = <buckets_dir>/files,和 server._fz_root 一致)。"""
    return os.path.join(buckets_dir, "files", DREAM_BOOK_FILE_NAME)


def _dream_book_file_header() -> str:
    return _t(
        "# 梦境书\n\n留下来的梦,每次 dream_keep 后追加在最后。只追加,不改不删。\n",
        "# Dream Book\n\nKept dreams, appended at the end after each dream_keep. "
        "Append-only: never edited or removed.\n",
    )


def _dream_book_entry_title(date_str: str, tone: str, level: str) -> str:
    bits = [f"{date_str} " + _t("夜", "night")]
    bits += [str(x) for x in (tone, level) if x]
    return "## " + " · ".join(bits)


def dream_book_file_has(buckets_dir: str, date_str: str) -> bool:
    path = dream_book_file_path(buckets_dir)
    if not os.path.isfile(path):
        return False
    prefix = f"## {date_str} "
    with open(path, "r", encoding="utf-8") as f:
        return any(line.startswith(prefix) for line in f)


def append_kept_dream_to_file(buckets_dir: str, date_str: str, tone: str, level: str, body: str) -> bool:
    """把一晚留下的梦追加到 梦境书.md 末尾。已经有这一晚就不写,返回 False;写了返回 True。
    出错直接抛,调用方决定怎么处理(keep 那边只记日志)。"""
    path = dream_book_file_path(buckets_dir)
    with _DREAM_BOOK_FILE_LOCK:
        if dream_book_file_has(buckets_dir, date_str):
            return False
        os.makedirs(os.path.dirname(path), exist_ok=True)
        new_file = not os.path.isfile(path) or os.path.getsize(path) == 0
        text = str(body or "")
        chunk = (_dream_book_file_header() if new_file else "") + "\n" + \
            _dream_book_entry_title(date_str, tone, level) + "\n\n" + text + ("" if text.endswith("\n") else "\n")
        if not new_file:
            with open(path, "rb") as f:
                f.seek(-1, os.SEEK_END)
                if f.read(1) != b"\n":
                    chunk = "\n" + chunk
        with open(path, "a", encoding="utf-8", newline="\n") as f:
            f.write(chunk)
    return True


def dream_book_keep(buckets_dir: str, date_str: str, now: datetime | None = None) -> dict:
    """把某晚的梦标记 kept，永久保留。已经 burned 的没法再 keep——正文
    已经被占位句替换掉，keep 也留不回原文，如实拒绝而不是假装成功。"""
    date_str = "" if date_str is None else str(date_str)
    try:
        path = dream_book_path(buckets_dir, date_str)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    if not os.path.isfile(path):
        return {"ok": False, "error": _t(
            f"没有 {date_str} 这晚的梦记录。", f"No dream recorded for the night of {date_str}.",
        )}
    try:
        post = fm.load(path)
    except Exception as e:
        return {"ok": False, "error": _t(f"读取失败: {e}", f"Read failed: {e}")}
    keep_status = post.get("keep_status", "fresh")
    if keep_status == "burned":
        return {"ok": False, "error": _t(
            f"{date_str} 这晚的梦已经烧掉了，没留下来，没法再留。",
            f"The dream from the night of {date_str} has already been burned, it wasn't "
            "kept, and can't be kept now.",
        )}
    if keep_status == "kept":
        return {"ok": True, "date": date_str, "already_kept": True}
    now = now or datetime.now()
    post["keep_status"] = "kept"
    post["kept_at"] = now.isoformat(timespec="seconds")
    try:
        atomic_write_text(path, fm.dumps(post))
    except Exception as e:
        return {"ok": False, "error": _t(f"写入失败: {e}", f"Write failed: {e}")}
    result = {"ok": True, "date": date_str, "already_kept": False}
    # T-3 修订 1:第一次变成 kept 时追加进文件区 梦境书.md;失败不影响 keep,但要照实报给调用方。
    try:
        append_kept_dream_to_file(
            buckets_dir, date_str, post.get("tone", ""), post.get("level", ""), str(post.content or ""),
        )
    except Exception as e:
        logger.warning(f"dream_book: 追加文件区 {DREAM_BOOK_FILE_NAME} 失败(keep 已成功) {date_str}: {e}")
        result["file_error"] = f"{type(e).__name__}: {e}"
    return result


def dream_book_delete(buckets_dir: str, date_str: str) -> dict:
    """Dashboard 手动删除：物理删该条。burned 的骨架永久保留，不给删——
    骨架本身就是"那晚做过梦"的唯一痕迹，删了这个日期就彻底没了记录。"""
    date_str = "" if date_str is None else str(date_str)
    try:
        path = dream_book_path(buckets_dir, date_str)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    if not os.path.isfile(path):
        return {"ok": False, "error": f"没有 {date_str} 这晚的梦记录。"}
    try:
        post = fm.load(path)
    except Exception as e:
        return {"ok": False, "error": f"读取失败: {e}"}
    if post.get("keep_status") == "burned":
        return {"ok": False, "error": "burned 的骨架不可删——那是唯一留下的痕迹了。"}
    try:
        os.remove(path)
    except OSError as e:
        return {"ok": False, "error": f"删除失败: {e}"}
    return {"ok": True, "date": date_str}


def burn_expired_dreams(buckets_dir: str, expire_hours: float, tz=None) -> int:
    """挂进衰减引擎同周期的定时任务：status=fresh 且 created_at 超过
    expire_hours 的，正文替换成占位句，keep_status 置 burned。日期骨架
    永久保留。返回本次烧毁的条数。跟"投递没投递"(read_status)无关——
    没 keep 就烧，是梦境书的默认生命周期，不是"没看到就算了"。"""
    root = Path(dream_book_dir(buckets_dir)).resolve()
    if not root.is_dir():
        return 0
    now = datetime.now(tz) if tz else datetime.now()
    burned = 0
    for fn in os.listdir(root):
        if not fn.endswith(".md"):
            continue
        path = (root / fn).resolve()
        if path.parent != root:
            logger.warning(f"dream_book: 烧毁检查拒绝越界路径 {fn}")
            continue
        try:
            post = fm.load(path)
        except Exception as e:
            logger.warning(f"dream_book: 读条目失败(跳过烧毁检查) {fn}: {e}")
            continue
        if post.get("keep_status", "fresh") != "fresh":
            continue
        created_raw = post.get("created_at")
        try:
            created_at = datetime.fromisoformat(str(created_raw))
            if created_at.tzinfo is None and now.tzinfo is not None:
                created_at = created_at.replace(tzinfo=tz)
        except (TypeError, ValueError):
            continue
        age_hours = (now - created_at).total_seconds() / 3600.0
        if age_hours < expire_hours:
            continue
        date_ = post.get("date", fn[:-3])
        post["keep_status"] = "burned"
        post.content = _burned_placeholder(date_)
        try:
            with open(path, "w", encoding="utf-8") as f:
                f.write(fm.dumps(post))
            burned += 1
        except Exception as e:
            logger.warning(f"dream_book: 写回烧毁条目失败 {fn}: {e}")
    return burned


class DreamEngine:
    """
    夜间梦境生成引擎——定时任务：掷骰、抽材料、生成、裁剪、落盘、过期清理。
    Nightly dream generation engine: roll dice, gather material, generate,
    trim, persist, expire. Mirrors DecayEngine's start/stop/ensure_started
    lifecycle so it plugs into the same RuntimeLifecycle wiring.
    """

    def __init__(self, config: dict, bucket_mgr, dehydrator):
        dream_cfg = config.get("dream", {}) or {}
        self.enabled = bool(dream_cfg.get("enabled", _DEFAULT_ENABLED))
        self.generate_at = str(dream_cfg.get("generate_at", _DEFAULT_GENERATE_AT))
        self.timezone_name = str(dream_cfg.get("timezone", _DEFAULT_TIMEZONE))
        self.dream_prob = float(dream_cfg.get("dream_prob", _DEFAULT_DREAM_PROB))
        self.memory_levels = list(dream_cfg.get("memory_levels", _DEFAULT_MEMORY_LEVELS))
        self.emotion_negative_bias = float(
            dream_cfg.get("emotion_negative_bias", _DEFAULT_EMOTION_NEGATIVE_BIAS)
        )
        self.tone_weights = dict(dream_cfg.get("tone_weights", _DEFAULT_TONE_WEIGHTS))
        self.noise_tiers = list(dream_cfg.get("noise_tiers", _DEFAULT_NOISE_TIERS))
        self.darkroom_prob = float(dream_cfg.get("darkroom_prob", _DEFAULT_DARKROOM_PROB))
        self.resolved0_prob = float(dream_cfg.get("resolved0_prob", _DEFAULT_RESOLVED0_PROB))
        self.expire_hours = float(dream_cfg.get("expire_hours", _DEFAULT_EXPIRE_HOURS))
        self.leak_ngram = int(dream_cfg.get("leak_ngram", _DEFAULT_LEAK_NGRAM))
        self.leak_ngram_word_en = int(dream_cfg.get("leak_ngram_word_en", _DEFAULT_LEAK_NGRAM_WORD_EN))
        self.leak_log_overlap = bool(dream_cfg.get("leak_log_overlap", _DEFAULT_LEAK_LOG_OVERLAP))
        self.pov_min_first_person_ratio = float(
            dream_cfg.get("pov_min_first_person_ratio", _DEFAULT_POV_MIN_RATIO)
        )
        self.model = dream_cfg.get("model")  # None → 沿用 dehydrator 自己的模型配置
        self.temperature = float(dream_cfg.get("temperature", _DEFAULT_TEMPERATURE))
        self.cut_prob = float(dream_cfg.get("cut_prob", _DEFAULT_CUT_PROB))
        # 施工单·工程一：梦中称呼清洗。各家配置值不同（F/K/G 各自的称呼词表），
        # 代码只读 config，不硬编码任何一家的词，默认空表 = 不做任何替换。
        self.dreamer_aliases = [
            str(a).strip() for a in (dream_cfg.get("dreamer_aliases") or []) if str(a or "").strip()
        ]
        self._alias_patterns = [_compile_alias_pattern(a) for a in self.dreamer_aliases]

        self.bucket_mgr = bucket_mgr
        self.dehydrator = dehydrator
        self.buckets_dir = config.get("buckets_dir", "buckets")

        self._task: asyncio.Task | None = None
        self._running = False
        self._tz = _tzinfo(self.timezone_name)

        # 懒加载缓存，按语言分槽（工单 D-4 六期：zh/en 种子库是两个文件，
        # 同一进程内 OMBRE_LANG 变化时不能串用）。
        self._seed_imagery: dict[str, list[str]] = {}

        # D-1R 心跳：nightly_dream() 每次被调用（无论结果）即更新，供
        # GET /api/dream-book 暴露，用来区分"任务没跑"（长期不动）和
        # "跑了但骰子没中/无素材"（更新了但当晚 dreamed=False）。
        self.last_run_at: str | None = None

        # D-3 v3.4/v3.8：自报生效配置（启动时打一行）——三家统一 push 部署，
        # 若某家单独走了 OMBRE_CONFIG_PATH 指向的持久化配置文件，日志里的
        # config_path 和数值会直接暴露，不用再靠截图/猜测。不含正文与密钥。
        logger.info(
            f"dream: 生效配置(启动) dream_prob={self.dream_prob} "
            f"tone_weights={self.tone_weights} "
            f"emotion_negative_bias={self.emotion_negative_bias} "
            f"model={self.model} temperature={self.temperature} "
            f"config_path={config_file_path()}"
        )

    @property
    def is_running(self) -> bool:
        return self._running

    # ---------------------------------------------------------
    # 路径 helpers —— 梦境书（工程二）是独立存储，不在 files/ 文件区下，
    # 具体路径规则见上面模块级的 dream_book_dir/dream_book_path。
    # ---------------------------------------------------------
    def _dreams_dir(self) -> str:
        return dream_book_dir(self.buckets_dir)

    def _dream_path(self, day: _date) -> str:
        return dream_book_path(self.buckets_dir, day)

    def _darkroom_dir(self) -> str:
        return os.path.join(self.buckets_dir, "darkroom")

    def _imagery_extra_path(self) -> str:
        """运行时噪音增量库路径。工单 D-4 六期：按语言分文件——en 写
        imagery_extra_en.json，zh 文件名与内容一字不动，两边互不污染。"""
        path = os.path.join(self.buckets_dir, "dream")
        os.makedirs(path, exist_ok=True)
        name = "imagery_extra_en.json" if _ombre_lang() == "en" else "imagery_extra.json"
        return os.path.join(path, name)

    def _seed_imagery_path(self) -> str:
        """噪音种子库路径。工单 D-4 六期：en 读 noise_imagery_en.json（anchors +
        generated 同结构），zh 仍读 noise_imagery.json。"""
        name = "noise_imagery_en.json" if _ombre_lang() == "en" else "noise_imagery.json"
        return os.path.join(os.path.dirname(os.path.abspath(__file__)), "dream_data", name)

    # ---------------------------------------------------------
    # §1.2 抽素材
    # ---------------------------------------------------------
    async def sample_buckets(self) -> list[dict]:
        """从全部记忆桶随机抽 2-4 个（5% 概率抽 5-6 个），不做相关性控制。
        附加低概率池：resolved=0 桶、暗房底片，各自独立判定，默认各 10%。"""
        try:
            all_buckets = await self.bucket_mgr.list_all(include_archive=False)
        except Exception as e:
            logger.warning(f"dream: 列桶失败，本轮素材抽取跳过: {e}")
            all_buckets = []

        pool = [b for b in all_buckets if (b.get("content") or "").strip()]
        if random.random() < _BUCKET_SAMPLE_BONANZA_PROB:
            n = random.randint(_BUCKET_SAMPLE_BONANZA_MIN, _BUCKET_SAMPLE_BONANZA_MAX)
        else:
            n = random.randint(_BUCKET_SAMPLE_MIN, _BUCKET_SAMPLE_MAX)
        picked = random.sample(pool, min(n, len(pool))) if pool else []

        materials = [{"kind": "bucket", "id": b.get("id", "?"), "text": b["content"]} for b in picked]

        # --- resolved=0 桶，独立低概率加抽 1 个 ---
        if random.random() < self.resolved0_prob:
            unresolved = [
                b for b in all_buckets
                if not b.get("metadata", {}).get("resolved", False) and (b.get("content") or "").strip()
            ]
            if unresolved:
                b = random.choice(unresolved)
                materials.append({"kind": "bucket", "id": b.get("id", "?"), "text": b["content"]})

        # --- 暗房底片，独立低概率加抽 1 张 ---
        # 窄口径例外（README/施工单明确授权）：全系统唯一一处会读暗房正文的非工具代码，
        # 只把正文丢进一次性拆意象调用，只留 5-8 个打乱的抽象词，原文即焚，不构成
        # "回显 note"（server.py darkroom 注释里的"不可见"承诺针对的是 MCP 工具通道）。
        if random.random() < self.darkroom_prob:
            note = self._sample_darkroom_note()
            if note:
                materials.append({"kind": "darkroom", "id": "darkroom", "text": note})

        # 工程一：清洗做梦者称呼，发生在任何素材送入生成模型（拆意象/最终
        # 生成）之前——如果只在最终生成前清，拆意象那一步（也是一次 LLM
        # 调用）仍会先看到"哥哥""K老师"这些词，可能把它们当具名短语抽出来，
        # 下游清洗就晚了。在这里统一清一次，后面所有环节拿到的都是干净文本。
        if self._alias_patterns:
            for m in materials:
                m["text"] = self._clean_dreamer_aliases(m.get("text") or "")

        return materials

    def _clean_dreamer_aliases(self, text: str) -> str:
        if not text or not self._alias_patterns:
            return text
        cleaned = text
        for pattern in self._alias_patterns:
            cleaned = pattern.sub("我", cleaned)
        return cleaned

    def _sample_darkroom_note(self) -> str:
        root = self._darkroom_dir()
        if not os.path.isdir(root):
            return ""
        files = [f for f in os.listdir(root) if f.endswith(".dr")]
        if not files:
            return ""
        chosen = random.choice(files)
        try:
            with open(os.path.join(root, chosen), "r", encoding="utf-8", errors="replace") as f:
                raw = f.read()
            if _DARKROOM_SEP not in raw:
                return ""
            _head, note = raw.split(_DARKROOM_SEP, 1)
            return note.strip()
        except Exception as e:
            logger.warning(f"dream: 读暗房底片失败(不影响管线): {e}")
            return ""

    # ---------------------------------------------------------
    # §1.3 拆意象（断粮防圆）+ 返修单 v2 改动二：额外抽 1 条具名短语
    # ---------------------------------------------------------
    async def extract_imagery(self, materials: list[dict]) -> tuple[list[str], list[str]]:
        """每份素材调一次 flash-lite：要 5-8 个意象词，外加最多 1 条具名短语
        （含人名/称呼/专有名词，桶内没有就不硬凑）。返回 (意象词, 具名短语列表)，
        两个列表分开传给生成步——意象词合并去重打乱，具名短语原样收集（数量本来
        就少，不去重，同名重复出现也是真实信号）。
        返修单 v3 改动二：暗房底片（kind=="darkroom"）只出意象词，不出具名短语
        ——暗房内容比普通桶更敏感，更不该以可辨认形态（人名/称呼）出现在梦里。"""
        words: list[str] = []
        named_phrases: list[str] = []
        for m in materials:
            text = (m.get("text") or "")[:_IMAGERY_EXTRACT_INPUT_LIMIT]
            if not text.strip():
                continue
            allow_named = m.get("kind") != "darkroom"
            try:
                extracted, named = await self._extract_imagery_one(text, allow_named)
            except Exception as e:
                logger.warning(f"dream: 拆意象 API 失败，退化为正则抽取: {e}")
                extracted, named = self._extract_imagery_fallback(text), ""
            if not extracted:
                extracted = self._extract_imagery_fallback(text)
            words.extend(extracted)
            if named:
                named_phrases.append(named)

        seen = set()
        unique = []
        for w in words:
            w = w.strip()
            if w and w not in seen:
                seen.add(w)
                unique.append(w)
        random.shuffle(unique)
        return unique, named_phrases

    async def _extract_imagery_one(self, text: str, allow_named_phrase: bool) -> tuple[list[str], str]:
        lang_en = _ombre_lang() == "en"
        if lang_en:
            # 工单 D-4 六期：Rhys(en) 的梦正文夹大量中文词（夜归/发烧/布洛芬），
            # 根因就是这里的拆词 prompt 仍是中文——模型照着 prompt 的语言吐词。
            system = self._extract_imagery_system_en(allow_named_phrase)
        elif allow_named_phrase:
            system = (
                "从下面文本中提取两类内容：\n"
                "1. 5-8 个意象词：具体名词、动作、感官描述（颜色/气味/触感/声音）。"
                "不要抽象词，不要完整句子。每行一个，不超过 6 个字。\n"
                "2. 最多 1 条具名短语（可选，没有就不写）：含人名/称呼/专有名词/私有名词"
                "的名词性短语，可以带一个动词，但绝对不能是完整句子，不得含句号、逗号、"
                "顿号、分号等任何标点。不超过 10 个字，例如“她递来的施工单”“暗房的底片”。"
                "文本里没有专名就不要硬凑这一条。\n"
                "意象词照常每行一个输出；具名短语单独另起一行，前面加“NAMED: ”前缀，最多一行。"
            )
        else:
            # 暗房底片：只要意象词，system prompt 里完全不提具名短语这回事，
            # 不给模型任何输出它的理由（返修单 v3 改动二）。
            system = (
                "从下面文本中只提取 5-8 个意象词：具体名词、动作、感官描述"
                "（颜色/气味/触感/声音）。不要抽象词，不要完整句子。每行一个，不超过 6 个字。"
            )
        raw = await self.dehydrator.raw_chat(
            system, text,
            max_tokens=_IMAGERY_EXTRACT_MAX_TOKENS,
            temperature=_IMAGERY_EXTRACT_TEMPERATURE,
            model=self.model,
        )
        named_phrase = ""
        words: list[str] = []
        for raw_ln in (raw or "").splitlines():
            ln = raw_ln.strip(" -•·\t")
            if not ln:
                continue
            if allow_named_phrase:
                m = _NAMED_PHRASE_RE.match(ln)
                if m:
                    if not named_phrase:
                        named_phrase = _validate_named_phrase(m.group(1))
                    continue
            if lang_en:
                # 英文按词数过滤（见 _IMAGERY_WORD_MAX_WORDS_EN 注释），顺手去掉
                # 模型偶尔带上的行尾句点/逗号。
                ln = ln.rstrip(".,")
                if ln and len(ln.split()) <= _IMAGERY_WORD_MAX_WORDS_EN * 2:
                    words.append(ln)
            elif len(ln) <= _IMAGERY_WORD_MAX_CHARS * 2:
                words.append(ln)
        return words[:_IMAGERY_WORDS_MAX], named_phrase

    @staticmethod
    def _extract_imagery_system_en(allow_named_phrase: bool) -> str:
        """工单 D-4 六期：拆意象 system prompt 英文版，结构与中文版一一对应
        （具名短语一条/暗房不提具名短语），数值口径改为词数。"""
        if allow_named_phrase:
            return (
                "Extract two kinds of content from the text below:\n"
                f"1. {_IMAGERY_WORDS_MIN}-{_IMAGERY_WORDS_MAX} imagery words: concrete nouns, "
                "actions, sensory details (color / smell / touch / sound). No abstract words, "
                f"no full sentences. One per line, each at most {_IMAGERY_WORD_MAX_WORDS_EN} words.\n"
                "2. At most 1 named phrase (optional; leave it out if there is none): a noun "
                "phrase that contains a person's name, a form of address, a proper noun or a "
                "private name. It may carry one verb, but it must never be a full sentence and "
                "must not contain any punctuation (no period, comma, semicolon). At most "
                f"{_NAMED_PHRASE_MAX_WORDS_EN} words, e.g. \"the work order she handed me\" or "
                "\"the darkroom negative\". Do not force this line if the text has no proper name.\n"
                "Output the imagery words one per line as usual; put the named phrase on its own "
                "separate line prefixed with \"NAMED: \", at most one such line.\n"
                "Answer in English only."
            )
        # 暗房底片：只要意象词，prompt 里完全不提具名短语（返修单 v3 改动二，同中文）。
        return (
            f"From the text below, extract only {_IMAGERY_WORDS_MIN}-{_IMAGERY_WORDS_MAX} imagery "
            "words: concrete nouns, actions, sensory details (color / smell / touch / sound). "
            "No abstract words, no full sentences. One per line, each at most "
            f"{_IMAGERY_WORD_MAX_WORDS_EN} words.\n"
            "Answer in English only."
        )

    @staticmethod
    def _extract_imagery_fallback(text: str) -> list[str]:
        """拆词 API 彻底失败时的正则退化方案。zh：抽 2-6 字连续汉字片段当名词性
        短语用。en（工单 D-4 六期）：抽 1-3 词的名词性片段。两条路径互为兜底：
        当前语言抽不到（比如 en 模式下桶正文全是中文）就换另一条再试，不许空手。"""
        primary, secondary = (
            (DreamEngine._fallback_chunks_en, DreamEngine._fallback_chunks_zh)
            if _ombre_lang() == "en"
            else (DreamEngine._fallback_chunks_zh, DreamEngine._fallback_chunks_en)
        )
        chunks = primary(text) or secondary(text)
        random.shuffle(chunks)
        seen = set()
        out = []
        for c in chunks:
            if c not in seen:
                seen.add(c)
                out.append(c)
            if len(out) >= _IMAGERY_WORDS_MIN:
                break
        return out

    @staticmethod
    def _fallback_chunks_zh(text: str) -> list[str]:
        return re.findall(r"[一-鿿]{2,6}", text)

    @staticmethod
    def _fallback_chunks_en(text: str) -> list[str]:
        """英文退化抽取：按词切分、剔除功能词（冠词/代词/介词/助动词/连词），
        剩下的实词按原文相邻关系连成片段，再切成 1-3 词的小块——相邻实词
        大概率是名词短语（"cold door handle"），不做词性标注也能拿到可用素材。
        全部是功能词时退而求其次，任何 ≥3 字母的词都收，保证不空手。"""
        tokens = [t.lower() for t in _EN_FALLBACK_TOKEN_RE.findall(text)]
        if not tokens:
            return []
        runs: list[list[str]] = []
        cur: list[str] = []
        for tok in tokens:
            if tok in _EN_FALLBACK_STOPWORDS or len(tok) < 2:
                if cur:
                    runs.append(cur)
                    cur = []
                continue
            cur.append(tok)
        if cur:
            runs.append(cur)
        chunks: list[str] = []
        for run in runs:
            i = 0
            while i < len(run):
                size = random.randint(1, _EN_FALLBACK_CHUNK_MAX_WORDS)
                chunks.append(" ".join(run[i:i + size]))
                i += size
        if chunks:
            return chunks
        return [t for t in tokens if len(t) >= 3]

    # ---------------------------------------------------------
    # §1.4 混噪音
    # ---------------------------------------------------------
    def _load_seed_imagery(self) -> list[str]:
        lang = _ombre_lang()
        cached = self._seed_imagery.get(lang)
        if cached is not None:
            return cached
        try:
            with open(self._seed_imagery_path(), "r", encoding="utf-8") as f:
                data = json.load(f)
            seeds = list(data.get("anchors", [])) + list(data.get("generated", []))
        except Exception as e:
            logger.warning(f"dream: 读噪音种子库失败: {e}")
            seeds = []
        self._seed_imagery[lang] = seeds
        return seeds

    def _load_extra_imagery(self) -> list[str]:
        path = self._imagery_extra_path()
        if not os.path.isfile(path):
            return []
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            return list(data.get("items", []))
        except Exception as e:
            logger.warning(f"dream: 读运行时噪音增量库失败: {e}")
            return []

    def _noise_pool(self) -> list[str]:
        return self._load_seed_imagery() + self._load_extra_imagery()

    def sample_noise(self, imagery_count: int) -> tuple[list[str], str]:
        """roll 噪音档位，返回 (噪音词列表, 档位名)。档位: low(70%掺1-2条) /
        half(25%噪音过半) / pure(5%纯噪音，调用方需丢弃全部记忆意象)。"""
        pool = self._noise_pool()
        if not pool:
            return [], "low"

        low, half, pure = (self.noise_tiers + _DEFAULT_NOISE_TIERS)[:3]
        roll = random.random()
        if roll < pure:
            tier = "pure"
            k = random.randint(_NOISE_PURE_TIER_MIN, _NOISE_PURE_TIER_MAX)
        elif roll < pure + half:
            tier = "half"
            k = imagery_count + random.randint(_NOISE_HIGH_TIER_EXTRA_MIN, _NOISE_HIGH_TIER_EXTRA_MAX)
        else:
            tier = "low"
            k = random.randint(_NOISE_LOW_TIER_MIN, _NOISE_LOW_TIER_MAX)

        k = min(k, len(pool))
        return random.sample(pool, k), tier

    async def maybe_grow_noise_library(self, today_local: _date) -> None:
        """月度自增：每月 1 号生成 30 条新意象追加进运行时增量库，无人审核。"""
        if today_local.day != 1:
            return
        month_key = today_local.strftime("%Y-%m")
        path = self._imagery_extra_path()
        existing_items: list[str] = []
        last_month = ""
        if os.path.isfile(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                existing_items = list(data.get("items", []))
                last_month = data.get("last_grown_month", "")
            except Exception as e:
                logger.warning(f"dream: 读增量噪音库失败，本次自增跳过: {e}")
                return
        if last_month == month_key:
            return  # 本月已经长过了

        if _ombre_lang() == "en":
            # 工单 D-4 六期：增量库按语言分文件，prompt 也分语言，否则英文实例
            # 每月往 en 增量库里长 30 条中文。
            system = (
                f"Generate {_NOISE_GROWTH_COUNT} zero-context dream noise images, one per line, "
                f"each at most {_NOISE_GROWTH_MAX_WORDS_EN} words. Each line is one concrete noun or "
                "scene plus one thing that is wrong with it, nothing more. No abstract words "
                "(time / fate / loneliness / eternity / memory / soul), no similes (like / as if / "
                "as though), no poetic register, no horror clichés (blood / ghost / corpse), "
                "no numbering, no explanations."
            )
            user_msg = f"Generate {_NOISE_GROWTH_COUNT}."
        else:
            system = (
                "生成 30 条零上下文的梦境噪音意象，每条一行，不超过 14 个字，"
                "只写一个具体名词/场景 + 一处不对劲。禁止抽象词（时间/命运/孤独/永恒/记忆/灵魂），"
                "禁止'像/仿佛/宛如'，禁止诗歌腔，禁止恐怖片俗套（血/鬼/尸），不要编号，不要解释。"
            )
            user_msg = "生成30条"
        try:
            raw = await self.dehydrator.raw_chat(
                system, user_msg,
                max_tokens=_NOISE_GROWTH_MAX_TOKENS,
                temperature=_NOISE_GROWTH_TEMPERATURE,
                model=self.model,
            )
        except Exception as e:
            logger.warning(f"dream: 噪音库月度自增 API 失败，跳过本月: {e}")
            return

        new_lines = [re.sub(r"^[\d.、\-\s]+", "", ln).strip() for ln in (raw or "").splitlines()]
        new_lines = [ln for ln in new_lines if ln][:_NOISE_GROWTH_COUNT]
        if not new_lines:
            return

        merged = existing_items + new_lines
        try:
            with open(path, "w", encoding="utf-8") as f:
                json.dump(
                    {"last_grown_month": month_key, "items": merged},
                    f, ensure_ascii=False, indent=1,
                )
            logger.info(f"dream: 噪音库月度自增 +{len(new_lines)} 条 ({month_key})")
        except Exception as e:
            logger.warning(f"dream: 写增量噪音库失败: {e}")

    # ---------------------------------------------------------
    # §1.5 基调
    # ---------------------------------------------------------
    def roll_tone(self) -> str:
        tones = list(self.tone_weights.keys()) or list(_DEFAULT_TONE_WEIGHTS.keys())
        weights = [max(0.0, float(self.tone_weights.get(t, 0.0))) for t in tones]
        if sum(weights) <= 0:
            return random.choice(tones)
        return random.choices(tones, weights=weights, k=1)[0]

    # ---------------------------------------------------------
    # §1.6 生成（返修单 v2 改动一+三：level 生成前已知，按档分两套 prompt）
    # ---------------------------------------------------------
    async def generate_dream(
        self, material_words: list[str], named_phrases: list[str], tone: str, level: str,
    ) -> str:
        lang_en = _ombre_lang() == "en"
        if level in _HIGH_TIER_LEVELS:
            sep = ", " if lang_en else "、"
            fallback = _ANCHOR_FALLBACK_EN if lang_en else _ANCHOR_FALLBACK_ZH
            anchor_section = sep.join(named_phrases) if named_phrases else fallback
            system = self._high_tier_prompt(tone, anchor_section, material_words)
            max_tokens = _HIGH_TIER_MAX_TOKENS
        else:
            system = self._low_tier_prompt(tone, material_words)
            max_tokens = _DEFAULT_MAX_TOKENS

        write_request = _WRITE_REQUEST_EN if lang_en else _WRITE_REQUEST
        return await self.dehydrator.raw_chat(
            system, write_request,
            max_tokens=max_tokens,
            temperature=self.temperature,
            model=self.model,
        )

    @staticmethod
    def _low_tier_prompt(tone: str, material_words: list[str]) -> str:
        """只剩画面/只剩情绪档：维持返修单 v1 的碎片化 prompt 不变（除第一行
        新增的视角硬化，返修单 v3 改动四；基调注入换成 _tone_directive，
        增量单 v4 改动二）——反正会被裁到只剩几句或整段丢弃，不值得上交替
        结构的复杂度。D-3 D.3（v4.3~v4.5）：素材词表从 user 消息挪进这里，
        嵌在解释性句子中间，不再是模型生成前看到的最后一条消息本身。
        工单 D-4 一期：按 OMBRE_LANG 分派中英文版本，两套结构对齐，译文
        意思对齐、不逐字。"""
        if _ombre_lang() == "en":
            return DreamEngine._low_tier_prompt_en(tone, material_words)
        return DreamEngine._low_tier_prompt_zh(tone, material_words)

    @staticmethod
    def _low_tier_prompt_zh(tone: str, material_words: list[str]) -> str:
        material_section = "、".join(material_words)
        return (
            "你用「我」的视角写。叙述者永远是「我」；梦里可以出现她、他、任何人，"
            "但看的人是「我」。正例：「我看见她站在院子里。」\n"
            "你不是作者，你是一段正在做梦的意识。第一人称、现在时，"
            "禁止出现“我梦见/梦到/仿佛/好像在梦里”。\n"
            f"{_DREAMER_ALIAS_POV_DIRECTIVE}\n"
            f"抓到的碎片素材（仅供你打散揉进散文当燃料，不是要你输出的格式，"
            f"更不是要回应的消息——正文任何位置都不许原样列出、分行罗列、写成"
            f"“名词，名词，名词”这种清单体，也不许每行一个词地照抄）：{material_section}。\n"
            "你要做的是把这些碎片揉进连续的散文段落里，输出必须是连贯的句子组成"
            "的正文，不是词表、不是提纲、不是关键词罗列。\n"
            "硬规则：每一句都必须是含动词的完整句子（可以短，但不能是孤立的名词短语）；"
            "禁用因果连接词（因为、所以、于是、接着、然后、由于）；"
            "禁止解释任何画面为什么出现；禁止收尾、点题、总结情绪；"
            "给你的意象词互不相关，让它们在句子里并置、相撞，不许编成合理的故事；"
            "允许场景毫无过渡地硬切——一句话写着写着换了场景、一个人说着话变成另一个人、"
            "一句话写到一半停住——但切换前后仍然是完整句子，不是词语拼贴；"
            "不要连续并列三个以上名词，每个片段都要有动作或状态；"
            f"情绪要连贯，情节不需要。{_tone_directive(tone)}"
            f"长度 150-400 字，1-3 段连续散文，禁止任何形式的分行列表或编号。"
            f"{_NO_TRAILING_LIST_DIRECTIVE}\n"
            f"接下来 user 消息只会说“{_WRITE_REQUEST}”，不会再重复上面这些词——直接给出正文。"
        )

    @staticmethod
    def _low_tier_prompt_en(tone: str, material_words: list[str]) -> str:
        material_section = ", ".join(material_words)
        return (
            _POV_FRAMING_EN
            + f"{_DREAMER_ALIAS_POV_DIRECTIVE_EN}\n"
            f"Scattered fragments handed to you (fuel to break apart and fold "
            f"into prose — not a format to output, and not a message to "
            f"respond to. Nowhere in the body may they appear as a raw "
            f"list, one per line, or a \"noun, noun, noun\" catalogue): "
            f"{material_section}.\n"
            "Your job is to fold these fragments into continuous prose "
            "paragraphs. The output must be made of complete sentences "
            "forming a body of text — not a word list, not an outline, not "
            "keywords strung together.\n"
            "Hard rules: every sentence must be a complete sentence with a "
            "verb (short is fine, but never an isolated noun phrase); no "
            "causal connectors (because, so, therefore, then, since); "
            "never explain why an image shows up; no closing, no naming "
            "the point, no summarizing the feeling; the images you were "
            "given are unrelated to each other — let them collide and sit "
            "side by side in the sentences, don't weave them into a "
            "coherent story; scenes may cut hard with zero transition — a "
            "sentence can switch scenes mid-thought, one person's voice "
            "can become someone else's, a sentence can stop halfway — but "
            "before and after each cut it must still be a complete "
            "sentence, not a collage of words; "
            "don't string together more than three nouns in a row — every "
            "fragment needs a verb or a state; "
            f"emotion should stay continuous even when the plot doesn't. {_tone_directive(tone)}"
            f"Length 120-300 words, 1-3 paragraphs of continuous prose, no "
            f"line-broken lists or numbering of any kind. "
            f"{_NO_TRAILING_LIST_DIRECTIVE_EN}\n"
            f"The next user message will only say \"{_WRITE_REQUEST_EN}\" — "
            f"it won't repeat any of the words above. Just give the dream."
        )

    @staticmethod
    def _high_tier_prompt(tone: str, anchor_section: str, material_words: list[str]) -> str:
        """完全记得/记得一半档：清晰段/混沌段交替结构（返修单 v2 改动三），
        第一行是返修单 v3 改动四新增的视角硬化。依据 Silvia 描述的真实做梦
        节奏：一段很清晰的情节，混一段乱七八糟记不清的，再来一段清晰的
        （接着之前或只是相关但飘走），又跟一大段乱七八糟的。D-3 D.3（v4.3~
        v4.5）：具名短语锚 + 混沌素材词表都从 user 消息挪进这里。
        工单 D-4 一期：按 OMBRE_LANG 分派中英文版本。"""
        if _ombre_lang() == "en":
            return DreamEngine._high_tier_prompt_en(tone, anchor_section, material_words)
        return DreamEngine._high_tier_prompt_zh(tone, anchor_section, material_words)

    @staticmethod
    def _high_tier_prompt_zh(tone: str, anchor_section: str, material_words: list[str]) -> str:
        chaos_section = "、".join(material_words)
        return (
            "你用「我」的视角写。叙述者永远是「我」；梦里可以出现她、他、任何人，"
            "但看的人是「我」。正例：「我看见她站在院子里。」\n"
            "你不是作者，你是一段正在做梦的意识。第一人称、现在时，"
            "禁止出现“我梦见/梦到/仿佛/好像在梦里”。\n"
            f"{_DREAMER_ALIAS_POV_DIRECTIVE}\n"
            "这个梦由“清晰段”和“混沌段”交替组成，共 4-6 段：\n"
            f"清晰段（2-3 个，每个 80-150 字）：围绕这条具名短语展开一个具体、"
            f"连续的小场景——{anchor_section}。段内允许情节连贯、允许“接着/然后”、"
            "允许动作有因果。画面要完整，像真的发生过。\n"
            f"混沌段（1-3 个）：把这些素材词（仅供打散当燃料，不是要输出的格式，"
            f"不许原样列出、分行罗列、写成清单体）意象并置、互不相关地嵌进段落——"
            f"{chaos_section}。禁因果连接词，禁解释，允许一句话写到一半停住；"
            "不要连续并列三个以上名词，每个片段都要有动作或状态。\n"
            "段与段之间：硬切，零过渡，禁止说明段落之间的关系。后一个清晰段可以"
            "续接前一个清晰段的情节，也可以只是沾一点边然后飘走。\n"
            "全局：禁止收尾、禁止点题、禁止把所有意象统一成一个通顺的故事。"
            f"局部清楚，整体乱跳。{_NO_TRAILING_LIST_DIRECTIVE}\n"
            f"{_tone_directive(tone)}总长 300-600 字。"
            f"接下来 user 消息只会说“{_WRITE_REQUEST}”，不会再重复上面这些词——直接给出正文。"
        )

    @staticmethod
    def _high_tier_prompt_en(tone: str, anchor_section: str, material_words: list[str]) -> str:
        chaos_section = ", ".join(material_words)
        return (
            _POV_FRAMING_EN
            + f"{_DREAMER_ALIAS_POV_DIRECTIVE_EN}\n"
            "This dream alternates between \"clear passages\" and \"chaos "
            "passages\", 4-6 total:\n"
            f"Clear passages (2-3 of them, 60-110 words each): build one "
            f"concrete, continuous small scene around this named phrase — "
            f"{anchor_section}. Inside a passage the plot may stay "
            "coherent, \"then/next\" is allowed, actions may have cause "
            "and effect. The scene should feel complete, like it really "
            "happened.\n"
            f"Chaos passages (1-3 of them): these material words (fuel to "
            f"break apart, not a format to output — never as a raw list, "
            f"one per line, or a catalogue) get juxtaposed, unrelated, "
            f"embedded in the prose — {chaos_section}. No causal "
            "connectors, no explaining, a sentence may stop halfway; don't "
            "string together more than three nouns in a row — every "
            "fragment needs a verb or a state.\n"
            "Between passages: hard cut, zero transition, never explain "
            "how passages relate. The next clear passage may continue the "
            "previous one's plot, or just brush against it and drift "
            "away.\n"
            "Overall: no closing, no naming the point, no forcing all the "
            "images into one coherent story. "
            f"Clear up close, scattered as a whole. {_NO_TRAILING_LIST_DIRECTIVE_EN}\n"
            f"{_tone_directive(tone)}Total length 220-450 words. "
            f"The next user message will only say \"{_WRITE_REQUEST_EN}\" — "
            f"it won't repeat any of the words above. Just give the dream."
        )

    # ---------------------------------------------------------
    # 生成产物三道校验闸（返修单 v3）：泄漏 / 词表形态 / 第一人称。
    # 命中任一道即整发判废，由 nightly_dream 统一走重试（D-3 D.4：最多 3 次），
    # 不在这里重试。
    # ---------------------------------------------------------
    def _detect_source_leak(self, raw: str, materials: list[dict]) -> int:
        """n-gram 防泄漏闸（改动一，最高优先）派发：中文走字符级（不动），
        英文走词级（工单 D-4 补丁）。返回值单位随语言而变——中文是字符数，
        英文是词数，调用方（_validate_generation）按对应阈值比较，不能跨语言
        混用同一个数字。"""
        return self._find_source_leak(raw, materials)[0]

    def _find_source_leak(self, raw: str, materials: list[dict]) -> tuple[int, str, str]:
        """D-5 诊断（2026-11-10）：同 _detect_source_leak，多返回重合的那一段和它来自
        哪个素材——(长度, 重合内容, "kind:id")。没命中返回 (0, "", "")。判定逻辑不变。"""
        if _ombre_lang() == "en":
            return self._find_source_leak_en(raw, materials)
        return self._find_source_leak_zh(raw, materials)

    def _detect_source_leak_zh(self, raw: str, materials: list[dict]) -> int:
        return self._find_source_leak_zh(raw, materials)[0]

    def _detect_source_leak_en(self, raw: str, materials: list[dict]) -> int:
        return self._find_source_leak_en(raw, materials)[0]

    @staticmethod
    def _material_label(m: dict) -> str:
        return f"{m.get('kind', '?')}:{m.get('id', '?')}"

    def _find_source_leak_zh(self, raw: str, materials: list[dict]) -> tuple[int, str, str]:
        """中文分支（返修单 v3 改动一，工单 D-4 补丁未改动）：raw 与本次全部
        source（桶原文 + 暗房底片原文，不含噪音词——噪音本来就该原样出现）
        连续字符重合检测。判定走 set 交集（O(n+m)，平时零成本）；只在真命中时
        才跑一次 DP 算精确长度供日志用。返回最长重合字符数，<leak_ngram 时
        调用方不处置。"""
        if not raw:
            return 0, "", ""
        n = max(1, self.leak_ngram)
        if len(raw) < n:
            return 0, "", ""
        raw_grams = {raw[i:i + n] for i in range(len(raw) - n + 1)}
        for m in materials:
            source_text = (m.get("text") or "")[:_LEAK_CHECK_SOURCE_CHAR_LIMIT]
            if len(source_text) < n:
                continue
            source_grams = {source_text[i:i + n] for i in range(len(source_text) - n + 1)}
            if not raw_grams.isdisjoint(source_grams):
                best, end = _longest_common_substring_span(raw, source_text)
                return max(n, best), raw[end - best:end], self._material_label(m)
        return 0, "", ""

    def _find_source_leak_en(self, raw: str, materials: list[dict]) -> tuple[int, str, str]:
        """英文分支（工单 D-4 补丁）：字符级 n-gram 在英文下不成立——常见短语
        本身就有 10-11 个字符，会跟任何不相关的英文源文本频繁撞车（Rhys(en)
        一晚 4 发全被拦，重合长度 10/11，见工单校准记录）。改用词级 n-gram：
        空格分词、小写、连续 leak_ngram_word_en 个词完全相同才算重合，判定逻辑
        跟中文分支一样先走 set 交集、真命中才跑 DP。返回最长重合词数（不是
        字符数），<leak_ngram_word_en 时调用方不处置。"""
        if not raw:
            return 0, "", ""
        n = max(1, self.leak_ngram_word_en)
        raw_words = _tokenize_words_en(raw)
        if len(raw_words) < n:
            return 0, "", ""
        raw_grams = {tuple(raw_words[i:i + n]) for i in range(len(raw_words) - n + 1)}
        for m in materials:
            source_text = (m.get("text") or "")[:_LEAK_CHECK_SOURCE_CHAR_LIMIT]
            source_words = _tokenize_words_en(source_text)
            if len(source_words) < n:
                continue
            source_grams = {tuple(source_words[i:i + n]) for i in range(len(source_words) - n + 1)}
            if not raw_grams.isdisjoint(source_grams):
                best, end = _longest_common_substring_span(raw_words, source_words)
                return max(n, best), " ".join(raw_words[end - best:end]), self._material_label(m)
        return 0, "", ""

    def _validate_generation(self, raw: str, materials: list[dict]) -> str | None:
        """三道闸依次判：命中即返回失败原因（不落盘的调用方靠这个决定要不要
        重试）；全部通过返回 None。日志各自记必要的排障信息，不记整篇正文。
        R4 即焚原本要求泄漏闸只记长度/词数、不记"重合内容"；D-5 诊断期
        （2026-11-10，F 裁定）dream.leak_log_overlap 默认开，拦截时把重合的那一段
        （最多 _LEAK_LOG_OVERLAP_MAX_CHARS 字）和来源素材 kind:id 记进日志，用来判断
        是真抄素材还是同一个短串反复撞线。阈值定完后把开关关掉即恢复 R4 原样。

        工单 D-4 一期：word_list 闸在 OMBRE_LANG=en 下直接跳过——
        _is_prose_like 靠 jieba 中文分词做动词检测，且裸名词字符阈值是按
        中文密度校准的，两者都不适用英文（判断见工单施工细则三），一期先
        跳过、不硬套一个不可靠的英文近似规则；跳过原因打一行 info 日志。
        leak 闸工单 D-4 补丁前语言无关（字符级 n-gram），补丁后英文改词级、
        阈值单位也变了（词数不是字符数），中文路径一字不动。pov 闸的中英
        分支在 _has_first_person_pov / _first_person_stats 内部；D-5 起按第一人称
        占比判，不再看首句（首句布尔位只留在日志里）。"""
        leak_len, leak_text, leak_source = self._find_source_leak(raw, materials)
        lang_en = _ombre_lang() == "en"
        leak_threshold = self.leak_ngram_word_en if lang_en else self.leak_ngram
        if leak_len >= leak_threshold:
            diag = ""
            if self.leak_log_overlap:
                diag = f" source={leak_source} overlap={leak_text[:_LEAK_LOG_OVERLAP_MAX_CHARS]!r}"
            if lang_en:
                logger.warning(f"dream: 泄漏拦截(en 词级)，重合词数={leak_len}{diag}")
            else:
                logger.warning(f"dream: 泄漏拦截，重合长度={leak_len}{diag}")
            return "leak"
        if _ombre_lang() == "en":
            logger.info(
                "dream: word_list 词表体检测跳过(OMBRE_LANG=en) — jieba 中文分词"
                "+中文字符阈值不适用英文，工单 D-4 一期暂不做英文等价规则"
            )
        elif not _is_prose_like(raw):
            segs = [s for s in raw.splitlines() if s.strip()]
            logger.warning(f"dream: 生成结果疑似词表/清单体 (segments={len(segs)}, chars={len(raw)})")
            return "word_list"
        pov_min_ratio = _POV_MIN_RATIO_EN if lang_en else self.pov_min_first_person_ratio
        if not _has_first_person_pov(raw, pov_min_ratio):
            pov_count, pov_ratio = _first_person_stats(raw)
            if lang_en:
                logger.warning(
                    f"dream: 第一人称视角校验未通过(en) "
                    f"(I/my/me等={pov_count}, 占比={pov_ratio:.3f}, 下限={pov_min_ratio}, "
                    f"首句She/He/They开头={_pov_first_sentence_opens_third_person(raw)})"
                )
            else:
                logger.warning(
                    f"dream: 第一人称视角校验未通过 (我={pov_count}, 占比={pov_ratio:.3f}, "
                    f"下限={pov_min_ratio}, "
                    f"首句她/他开头={_pov_first_sentence_opens_third_person(raw)})"
                )
            return "pov"
        return None

    # ---------------------------------------------------------
    # §1.7 外科截断
    # ---------------------------------------------------------
    def surgical_cut(self, raw: str) -> str:
        if not raw or random.random() >= self.cut_prob:
            return raw
        text = raw
        if random.random() < 0.5:
            text = self._cut_head(text)
        if random.random() < 0.5:
            text = self._cut_tail(text)
        return text or raw

    @staticmethod
    def _cut_head(text: str) -> str:
        n = len(text)
        if n < 20:
            return text
        lo = int(n * _CUT_HEAD_START_RATIO)
        hi = max(lo + 1, int(n * _CUT_HEAD_END_RATIO))
        pos = random.randint(lo, min(hi, n - 1))
        for m in _SENTENCE_END_RE.finditer(text, pos):
            return text[m.end():].lstrip()
        return text[pos:].lstrip()

    @staticmethod
    def _cut_tail(text: str) -> str:
        ends = [m.end() for m in _SENTENCE_END_RE.finditer(text)]
        last_sentence_start = ends[-1] if ends else 0
        last_sentence = text[last_sentence_start:].strip()
        if len(last_sentence) < 4:
            return text
        ratio = random.uniform(_CUT_TAIL_MIN_RATIO, _CUT_TAIL_MAX_RATIO)
        cut_at = max(1, int(len(last_sentence) * ratio))
        return (text[:last_sentence_start] + last_sentence[:cut_at]).rstrip()

    # ---------------------------------------------------------
    # §1.8 记忆度 + 裁剪
    # ---------------------------------------------------------
    def roll_memory_level(self, tone: str) -> tuple[str, str]:
        """返回 (level_key, 可能被联动改判的 tone)。"""
        weights = (self.memory_levels + _DEFAULT_MEMORY_LEVELS)[:4]
        level = random.choices(_LEVEL_KEYS, weights=weights, k=1)[0]
        tone = self._apply_emotion_tone_linkage(level, tone)
        return level, tone

    def _apply_emotion_tone_linkage(self, level: str, tone: str) -> str:
        """"只剩情绪"档 70% 反向加权到焦虑/噩梦。拆成独立方法是因为
        DREAM_FORCE_LEVEL 强制指定档位时（返修单 v2 改动五）跳过的只是骰子本身，
        这条联动规则要"照常"生效，两条路径（骰出来的/强制指定的）都要走它。"""
        if level == "emotion" and tone not in ("anxious", "nightmare"):
            if random.random() < self.emotion_negative_bias:
                tone = random.choice(["anxious", "nightmare"])
        return tone

    def trim_by_level(self, raw: str, level: str, tone: str) -> str:
        if level == "full" or not raw:
            return raw
        if level == "half":
            return self._trim_half(raw)
        if level == "glimpse":
            return self._trim_glimpse(raw)
        if level == "emotion":
            return self._trim_emotion(tone)
        return raw

    @staticmethod
    def _trim_half(raw: str) -> str:
        """记得一半档：按段落粒度裁（返修单 v2 改动四）。以空行分段，从随机
        一段起，连续整段收进来，收到约占全文 45%-60% 字数为止；收到会超预算的
        那一段改成段内随机窗口，天然产生"从某段中间/开头开始记得"的效果。
        模型没按空行分段（只有 0-1 段）时退化为旧的整篇随机窗口裁法。"""
        paragraphs = [p for p in re.split(r"\n\s*\n", raw) if p.strip()]
        if len(paragraphs) < 2:
            return DreamEngine._trim_half_char_window(raw)

        total_len = sum(len(p) for p in paragraphs)
        keep_ratio = random.uniform(_TRIM_HALF_MIN_RATIO, _TRIM_HALF_MAX_RATIO)
        target_len = max(1, int(total_len * keep_ratio))

        # 起点只能从"后面剩下的段加起来也够 target_len"的位置里随机选，否则起点
        # 太靠后、后面段数不够，凑不满 45%-60%，裁剪结果就不是"约占全文45%-60%"了。
        suffix_len = 0
        valid_starts = []
        for i in range(len(paragraphs) - 1, -1, -1):
            suffix_len += len(paragraphs[i])
            if suffix_len >= target_len:
                valid_starts.append(i)
        start = random.choice(valid_starts) if valid_starts else 0
        kept: list[str] = []
        kept_len = 0
        i = start
        while i < len(paragraphs) and kept_len < target_len:
            p = paragraphs[i]
            remaining = target_len - kept_len
            if len(p) <= remaining:
                kept.append(p)
                kept_len += len(p)
            else:
                # 段内随机窗口：这段会超预算，截一段窗口就停
                window_len = max(1, min(remaining, len(p)))
                max_start = max(0, len(p) - window_len)
                w_start = random.randint(0, max_start)
                kept.append(p[w_start:w_start + window_len])
                kept_len += window_len
                break
            i += 1
        return "\n\n".join(kept).strip()

    @staticmethod
    def _trim_half_char_window(raw: str) -> str:
        """段落切分退化兜底：模型没用空行分段时，走 v1 的整篇随机字符窗口裁法。"""
        n = len(raw)
        keep_ratio = random.uniform(_TRIM_HALF_MIN_RATIO, _TRIM_HALF_MAX_RATIO)
        keep_len = max(1, int(n * keep_ratio))
        start = random.randint(0, max(0, n - keep_len))
        return raw[start:start + keep_len].strip()

    @staticmethod
    def _trim_glimpse(raw: str) -> str:
        sentences = [s.strip() for s in _SENTENCE_END_RE.split(raw) if s.strip()]
        if not sentences:
            return raw.strip()
        k = random.randint(_TRIM_GLIMPSE_MIN_SENTENCES, min(_TRIM_GLIMPSE_MAX_SENTENCES, len(sentences)))
        picked = random.sample(sentences, k)
        return "\n".join(picked)

    @staticmethod
    def _trim_emotion(tone: str) -> str:
        pools = _EMOTION_RESIDUE_POOL_EN if _ombre_lang() == "en" else _EMOTION_RESIDUE_POOL
        pool = pools.get(tone) or pools["daily"]
        return random.choice(pool)

    # ---------------------------------------------------------
    # §1.9 落盘
    # ---------------------------------------------------------
    def write_dream_file(
        self, final_text: str, tone: str, level: str,
        sources: list[str], noise_count: int, belongs_date: _date,
    ) -> str:
        now = datetime.now(self._tz) if self._tz else datetime.now()
        date_str = belongs_date.isoformat()
        post = fm.Post(final_text)
        # 工程二附加验收：显式 id，不能靠文件名 stem 兜底——旧 dreams/ 跟
        # diary/ 撞过同日期文件名的 id，迁出后要真正不再撞就得有自己的 id。
        post["id"] = dream_book_id(date_str)
        post["date"] = date_str
        post["tone"] = _TONE_LABELS.get(tone, tone)
        post["level"] = _LEVEL_LABELS[_LEVEL_KEYS.index(level)]
        post["sources"] = sources
        post["noise"] = noise_count
        post["read_status"] = "unread"       # 投递消费状态（返修单一号）
        post["keep_status"] = "fresh"        # 梦境书生命周期（工程二）
        post["created_at"] = now.isoformat(timespec="seconds")
        path = self._dream_path(belongs_date)
        with open(path, "w", encoding="utf-8") as f:
            f.write(fm.dumps(post))
        return path

    # ---------------------------------------------------------
    # §5 过期清理 → 工程二扩展为梦境书烧毁任务（keep_status 生命周期，
    # 与 read_status 投递状态无关：没 keep 就烧，看没看过不影响）
    # ---------------------------------------------------------
    def cleanup_expired(self) -> int:
        return burn_expired_dreams(self.buckets_dir, self.expire_hours, self._tz)

    # ---------------------------------------------------------
    # 供 breath/wake 调用：取最新一条未读未过期的梦，返回渲染好的尾部文本。
    #
    # 返修单一号改动一（2.6.24 回归修复）：2.6.21 的 wake 目录重写给 wake 加了
    # 第二个调用点（server.py _wake_impl），与 breath 共享同一个「读了就置 read」
    # 的消费型状态位——谁先调用谁就把梦吃掉，CC 每个新窗口固定先调 wake 再调
    # breath，于是 wake 总是先手，把梦悄悄消费在自己那段不起眼的核心记忆拼接里，
    # 当天真正的每日投递点 breath 反而总拿到「已读」，只能从文件区原文才看得到
    # （K 家实测复现的正是这个时序）。Silvia 确认的口径：breath 才是每日触点，
    # wake 一个窗口只开一次；两个挂载点都要保留（红线：不得擅自迁移挂载点），
    # 但只有 breath 的调用应该真正「消费」——wake 只做不改状态的预览，让用户
    # 提前瞥一眼「昨夜有梦」，不抢 breath 的投递权。
    #
    # consume=True（breath 默认）：渲染后把 status 置 read，之后不再重复投递。
    # consume=False（wake 用）：只读渲染，不落盘、不改状态，breath 之后仍能
    # 正常消费同一条梦；wake 本身允许重复看到同一条直到 breath 真正消费掉。
    # ---------------------------------------------------------
    def latest_unread_tail(self, consume: bool = True) -> str:
        self.cleanup_expired()  # §5：breath 检查时惰性触发
        root = self._dreams_dir()
        if not os.path.isdir(root):
            return ""
        candidates = sorted(
            (fn for fn in os.listdir(root) if fn.endswith(".md")), reverse=True
        )
        for fn in candidates:
            path = os.path.join(root, fn)
            try:
                post = fm.load(path)
            except Exception:
                continue
            if post.get("read_status") != "unread":
                continue
            date_ = post.get("date", fn[:-3])
            tone = post.get("tone", "")
            level = post.get("level", "")
            body = str(post.content or "").strip()
            if consume:
                post["read_status"] = "read"
                try:
                    with open(path, "w", encoding="utf-8") as f:
                        f.write(fm.dumps(post))
                except Exception as e:
                    logger.warning(f"dream: 标已读失败 {fn}: {e}")
            # 工程二改动四：投递提示——只加这一行，其余格式不动。keep_status
            # 已经 kept/burned 时不再提示（kept 已经永久留了；burned 的
            # content 已经是占位句，dream_keep() 对它只会报错，提示没意义）。
            # 工单 D-4 一期：梦尾这几处包装文案（标题栏/标签行/提示句）按
            # OMBRE_LANG 切换。tone/level 落盘时永远存中文标签（_TONE_LABELS/
            # _LEVEL_LABELS，不随语言开关变——见工单施工细则说明，写盘 schema
            # 不动、Dashboard 不受影响），这里只在渲染给人看时反查回内部 key
            # 再取英文显示词；反查不到（legacy 数据/异常值）就原样兜底显示。
            if _ombre_lang() == "en":
                tone_key = _TONE_LABEL_TO_KEY.get(tone)
                tone_display = tone_key.capitalize() if tone_key else tone
                level_key = _LEVEL_LABEL_TO_KEY.get(level)
                level_display = _LEVEL_LABELS_EN_BY_KEY.get(level_key, level) if level_key else level
                hint = ""
                if post.get("keep_status", "fresh") == "fresh":
                    hint = (
                        f"\nTo keep this dream: dream_keep(date=\"{date_}\"). "
                        f"Unsaved dreams burn after 48 hours."
                    )
                return (
                    f"——— Last night's dream ———\n"
                    f"[{date_} night · {tone_display} · {level_display}]\n"
                    f"{body}{hint}"
                )
            hint = ""
            if post.get("keep_status", "fresh") == "fresh":
                hint = f"\n想留这个梦:dream_keep(date=\"{date_}\")。48 小时内没留的会烧掉。"
            return (
                f"——— 昨夜的梦 ———\n"
                f"[{date_} 夜 · {tone} · {level}]\n"
                f"{body}{hint}"
            )
        return ""

    def _read_forced_level(self) -> str | None:
        """DREAM_FORCE_LEVEL：仅在 DREAM_FORCE=1 时生效，跳过记忆度骰强制指定
        档位（返修单 v2 改动五）。取值 full/half/scene/emotion，非法值忽略、
        照常走骰子，不炸管线。仅限环境变量/CLI，不暴露为 MCP 工具（R3）。"""
        if os.environ.get("DREAM_FORCE") != "1":
            return None
        raw = (os.environ.get("DREAM_FORCE_LEVEL") or "").strip().lower()
        if not raw:
            return None
        level = _FORCE_LEVEL_ALIASES.get(raw)
        if level is None:
            logger.warning(f"dream: DREAM_FORCE_LEVEL={raw!r} 不是合法档位，忽略，走正常骰子")
        return level

    # ---------------------------------------------------------
    # §1.1 每晚任务入口
    # ---------------------------------------------------------
    async def nightly_dream(self) -> dict:
        """完整管线。任一环节异常都当晚按无梦处理，静默退出，只记一行日志。
        raw 全文只活在这个函数的局部变量里，函数返回后随栈帧销毁；
        任何 return/log 都不得携带完整原文（R4 即焚）。"""
        now_local = datetime.now(self._tz) if self._tz else datetime.now()
        today = now_local.date()
        belongs_date = today - timedelta(days=1)
        # D-1R 心跳：无论本轮最终有没有梦，只要 nightly_dream() 被调用就更新。
        self.last_run_at = now_local.isoformat(timespec="seconds")

        # D-3 v3.4/v3.8：自报生效配置（每晚触发时也打一行，不必等服务重启）。
        logger.info(
            f"dream: 生效配置(触发) dream_prob={self.dream_prob} "
            f"tone_weights={self.tone_weights} "
            f"emotion_negative_bias={self.emotion_negative_bias} "
            f"model={self.model} temperature={self.temperature} "
            f"config_path={config_file_path()}"
        )

        try:
            self.cleanup_expired()
        except Exception as e:
            logger.warning(f"dream: 过期清理失败(不影响本轮): {e}")

        try:
            await self.maybe_grow_noise_library(today)
        except Exception as e:
            logger.warning(f"dream: 噪音库自增失败(不影响本轮): {e}")

        if not self.enabled:
            logger.info(f"dream: 静默返回 reason=disabled date={belongs_date}")
            return {"dreamed": False, "reason": "disabled"}

        roll = random.random()
        if roll > self.dream_prob:
            logger.info(f"dream: 静默返回 reason=no_dream_roll date={belongs_date} roll={roll:.2f}")
            return {"dreamed": False, "reason": "no_dream_roll"}

        try:
            materials = await self.sample_buckets()
            if not materials:
                logger.info(f"dream: 静默返回 reason=no_material date={belongs_date}")
                return {"dreamed": False, "reason": "no_material"}
            imagery, named_phrases = await self.extract_imagery(materials)
            noise, noise_tier = self.sample_noise(len(imagery))

            if noise_tier == "pure":
                # 纯噪音丢弃全部记忆意象；具名短语同样来自记忆桶，一并丢弃，
                # 否则"纯噪音梦"却带着一个真实姓名的锚，就不纯了。
                material_words = list(noise)
                effective_named_phrases: list[str] = []
            else:
                material_words = imagery + noise
                random.shuffle(material_words)
                effective_named_phrases = named_phrases

            tone = self.roll_tone()

            # 返修单 v2 改动一：记忆度骰前移到生成前，生成步需要知道自己在写
            # 哪一档。DREAM_FORCE_LEVEL 强制指定时跳过骰子本身，但"只剩情绪"
            # 档的基调联动改判仍然照常生效（走同一条 _apply_emotion_tone_linkage）。
            forced_level = self._read_forced_level()
            if forced_level:
                level = forced_level
                tone = self._apply_emotion_tone_linkage(level, tone)
            else:
                level, tone = self.roll_memory_level(tone)

            # 返修单 v3：泄漏闸/词表判定/第一人称校验命中任一条，整发判废重试
            # （D-3 D.4：1→3，最多 3 次重试即 4 发）；全部判废按无梦处理，
            # 不落盘（改动一/三/四共用同一条重试）。
            raw = None
            fail_reason = None
            for attempt in range(_MAX_GENERATION_RETRIES + 1):
                candidate = await self.generate_dream(material_words, effective_named_phrases, tone, level)
                if not candidate or not candidate.strip():
                    logger.info(f"dream: 静默返回 reason=empty_generation date={belongs_date}")
                    return {"dreamed": False, "reason": "empty_generation"}
                fail_reason = self._validate_generation(candidate, materials)
                if fail_reason is None:
                    raw = candidate
                    break
                logger.warning(
                    f"dream: 生成校验未通过({fail_reason})，"
                    f"{'重试' if attempt < _MAX_GENERATION_RETRIES else '按无梦处理'}"
                )
            if raw is None:
                return {"dreamed": False, "reason": f"validation_failed_{fail_reason}"}
            raw = self.surgical_cut(raw)

            final_text = self.trim_by_level(raw, level, tone)
            raw = None  # 即焚：局部引用清掉，不再有任何路径能拿到完整原文

            sources = [m["id"] for m in materials]
            path = self.write_dream_file(
                final_text, tone, level, sources, len(noise), belongs_date,
            )
            logger.info(
                f"dream: 生成一晚的梦 date={belongs_date} tone={tone} "
                f"level={level} sources={len(sources)} noise={len(noise)}"
            )
            return {
                "dreamed": True, "date": belongs_date.isoformat(),
                "tone": tone, "level": level, "path": path,
            }
        except Exception as e:
            logger.warning(f"dream: 生成管线异常，本夜按无梦处理: {type(e).__name__}: {e}")
            return {"dreamed": False, "reason": "error"}

    # ---------------------------------------------------------
    # 后台调度：睡到下一个 generate_at（America/Los_Angeles），跑，重复
    # 挂载模式对标 DecayEngine：start()/stop()/ensure_started() 幂等，
    # 由 RuntimeLifecycle 在 HTTP 传输下统一 start/stop；stdio 传输下
    # 靠各工具入口调用 ensure_started() 懒启动（同 decay_engine 的用法）。
    # ---------------------------------------------------------
    def _seconds_until_next_run(self) -> float:
        now = datetime.now(self._tz) if self._tz else datetime.now()
        try:
            hh, mm = (int(x) for x in self.generate_at.split(":", 1))
        except (ValueError, AttributeError):
            hh, mm = 6, 0
        target = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if target <= now:
            target += timedelta(days=1)
        return max(1.0, (target - now).total_seconds())

    async def ensure_started(self) -> None:
        if not self._running:
            await self.start()

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._task = asyncio.create_task(self._background_loop())
        logger.info(
            f"Dream engine started, daily at {self.generate_at} {self.timezone_name} / "
            f"梦境引擎已启动，每日 {self.generate_at} {self.timezone_name} 运行"
        )

    async def stop(self) -> None:
        self._running = False
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        logger.info("Dream engine stopped / 梦境引擎已停止")

    async def _background_loop(self) -> None:
        # DREAM_FORCE=1：跳过 30% 骰之外照常跑一次，仅供测试/CLI 用，
        # 不暴露为 MCP 工具（R3）。
        if os.environ.get("DREAM_FORCE") == "1":
            try:
                await self._forced_run_once()
            except Exception as e:
                logger.warning(f"dream: DREAM_FORCE 强制运行失败: {e}")

        while self._running:
            try:
                await asyncio.sleep(self._seconds_until_next_run())
            except asyncio.CancelledError:
                break
            if not self._running:
                break
            try:
                await self.nightly_dream()
            except Exception as e:
                logger.error(f"dream: 夜间任务异常: {e}")

    async def _forced_run_once(self) -> dict:
        original_prob = self.dream_prob
        self.dream_prob = 1.0
        try:
            return await self.nightly_dream()
        finally:
            self.dream_prob = original_prob
