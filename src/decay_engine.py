"""
========================================
decay_engine.py — 记忆排序引擎：一条记忆现在还有多靠前
========================================

规则出处：衰减与浮现修订 v1（2026-12-22，三家签 + 外审放行）。

一条记忆的排序值 = retention（越老越低）+ activity_bonus（最近真被用上过就加一点）。
两样都按"她来过的日子"算（visit_clock.py）：她不来的日子不走，同一天说多少句只算一天。

- retention = importance × g(t)，t = 出生那天之后她来过几天。
  t ≤ 30 按指数落，t > 30 换成更慢的幂函数，接口处数值和斜率都连续，尾巴永远大于 0。
- activity_bonus = 2 × e^(−d/3)，d = 上次强信号那天之后她来过几天；从没有过 = 0。
- 先分档（importance 8-10 / 6-7 / 1-5），档内才比排序值，档与档之间不越界。

全程不舍入，只在给人看的时候舍入。

不做什么（边界）：
- 不归档、不结案、不改任何桶。后台循环只剩一件事：给缺向量的桶补向量。
- 不读 last_active、activation_count。
- 不调用 LLM。

对外暴露：DecayEngine（retention / activity_bonus / band_ranked / ensure_started）、
band_of / band_floor / apply_band_quota。
========================================
"""

import asyncio
import logging
import math

from utils import parse_bool

logger = logging.getLogger("ombre_brain.decay")

# --- 可被 config.yaml 覆盖的默认值 ---
_DEFAULT_LAMBDA = 0.05            # decay.lambda：每过一个来过的日子 × e^(-λ)
_DEFAULT_CHECK_INTERVAL_HRS = 24  # decay.check_interval_hours：补向量的循环间隔（小时）
_SECONDS_PER_HOUR = 3600

# --- 锁分：这些桶不随时间变 ---
_SCORE_PINNED = 999.0    # pinned / protected / permanent
_SCORE_FEEL = 50.0       # feel / plan / letter / anchor
_DEFAULT_SEED_FLOOR = 3.0  # seed.floor：种子不变老，停在这条线上

# --- 遗忘曲线 ---
_KNEE_DAYS = 30.0        # 前 30 个来过的日子按指数，之后换幂函数
_DEFAULT_AGE_DAYS = 30.0  # created 坏掉时按这个年龄算

# --- 强信号加成 ---
_BONUS_FADE_DAYS = 3.0       # e^(−d/3)
_DEFAULT_ACTIVITY_BONUS_SCALE = 2.0  # activity_bonus.scale

# --- 分档 ---
_BAND_HIGH_MIN = 8
_BAND_MID_MIN = 6
_BAND_ORDER = ("low", "mid", "high")  # 低→高
_BAND_SCORE_RANGE = 1000.0  # 每档独占的 _rank_score 宽度，档间物理不重叠
BANDS = ("high", "mid", "low")
# 主段配额 4/4/2（施工单定案，config.band_quota.* 可覆盖）
DEFAULT_BAND_QUOTA = {"high": 4, "mid": 4, "low": 2}

# --- 负反馈（只管 importance < 6）---
# bucket_manager.record_semantic_recall_without_use() 也有一份同样的边界，两处要一致。
_NEG_FEEDBACK_IMPORTANCE_MAX = 6
_NEG_FEEDBACK_STREAK_GRACE_ENDS = 5     # 连续 5 次没用上 → 宽限结束，按全额 λ 重算整个年龄
_NEG_FEEDBACK_STREAK_EXTRA_DECAY = 10   # 连续 10 次没用上 → 再 × 7/8
_NEG_FEEDBACK_EXTRA_DECAY_FRACTION = 0.125
_DEFAULT_RETENTION_GRACE_LAMBDA_DISCOUNT = 0.5  # 宽限期内 λ 打的折

_DEFAULT_IMPORTANCE = 5

# --- 周期自愈：每轮最多补多少条缺失向量（防一次性打爆 embedding API）---
_BACKFILL_MAX_PER_CYCLE = 50


def _importance(metadata: dict) -> int:
    try:
        return max(1, min(10, int(metadata.get("importance", _DEFAULT_IMPORTANCE))))
    except (TypeError, ValueError):
        return _DEFAULT_IMPORTANCE


def forgetting_curve(days: float, lam: float) -> float:
    """g(t)：1 → 0，处处为正、单调。30 天处两段的数值和斜率都接得上。"""
    if days <= _KNEE_DAYS:
        return math.exp(-lam * days)
    knee = _KNEE_DAYS * lam
    return math.exp(-knee) * (days / _KNEE_DAYS) ** -knee


def band_of(importance) -> str:
    """importance 决定 band：高 8-10 / 中 6-7 / 低 1-5。

    这条边界线跟 bucket_manager.py 的 seed 阈值(importance>=8 不自动成为
    种子)、负反馈阈值(importance<6 才适用)共用同一组数字不是巧合——"中档"
    本来就是从这两条既有边界之间切出来的。
    """
    try:
        imp = int(importance)
    except (TypeError, ValueError):
        imp = _DEFAULT_IMPORTANCE
    if imp >= _BAND_HIGH_MIN:
        return "high"
    if imp >= _BAND_MID_MIN:
        return "mid"
    return "low"


def band_floor(band: str) -> float:
    """band 的分数区间下限。不同 band 的最终分数永远落在各自独占的
    [floor, floor+_BAND_SCORE_RANGE) 区间——band 内怎么排都不会跨到别的
    band 头上，物理上不重叠，不依赖排序逻辑"尽量不越界"。
    """
    try:
        idx = _BAND_ORDER.index(band)
    except ValueError:
        idx = 0
    return idx * _BAND_SCORE_RANGE


def apply_band_quota(ranked_buckets: list, quota: dict) -> list:
    """按配额截取 DecayEngine.band_ranked() 的输出。

    quota 例：{"high": 4, "mid": 4, "low": 2}。band 内已经排好序，这里只是
    分段截断——"各配额 band 均有代表"这条不变量，只要该 band 池非空、
    配额>=1 就自然满足，不需要额外"至少一条"特判。

    返回顺序：high 段 → mid 段 → low 段（按 band 优先级摆放，不是把三个
    band 的分数交叉在一起排——band 之间的相对次序由"重要度"这个更高层的
    语义决定，不是由 band_floor 的数值大小顺便决定的实现细节）。
    """
    by_band: dict[str, list] = {"high": [], "mid": [], "low": []}
    for b in ranked_buckets:
        by_band.setdefault(b.get("_band", "low"), []).append(b)
    result: list = []
    for band in ("high", "mid", "low"):
        n = max(0, int(quota.get(band, 0)))
        result.extend(by_band.get(band, [])[:n])
    return result


class DecayEngine:
    """给记忆排序，外加一个补向量的后台循环。"""

    def __init__(self, config: dict, bucket_mgr):
        decay_cfg = config.get("decay") or {}
        self.decay_lambda = float(decay_cfg.get("lambda", _DEFAULT_LAMBDA))
        self.check_interval = decay_cfg.get("check_interval_hours", _DEFAULT_CHECK_INTERVAL_HRS)
        self.seed_floor = (config.get("seed") or {}).get("floor", _DEFAULT_SEED_FLOOR)
        self.retention_grace_lambda_discount = (config.get("retention") or {}).get(
            "grace_lambda_discount", _DEFAULT_RETENTION_GRACE_LAMBDA_DISCOUNT
        )
        self.activity_bonus_scale = (config.get("activity_bonus") or {}).get(
            "scale", _DEFAULT_ACTIVITY_BONUS_SCALE
        )
        quota = config.get("band_quota") or {}
        self.band_quota = {b: int(quota.get(b, DEFAULT_BAND_QUOTA[b])) for b in BANDS}

        self.bucket_mgr = bucket_mgr
        self._task: asyncio.Task | None = None
        self._running = False

    @property
    def is_running(self) -> bool:
        """后台循环是否在跑。"""
        return self._running

    # ---------------------------------------------------------
    # 排序
    # ---------------------------------------------------------
    def _days_after(self, moment: object) -> int | None:
        """那天之后她来过几天。时间写坏了返回 None；日子表读不出来照样抛（不当成 0 天）。"""
        try:
            return self.bucket_mgr.visit_clock.days_after(str(moment or ""))
        except (ValueError, TypeError):
            return None

    def retention(self, metadata: dict) -> float:
        """越老越低的那一半。seed 停在 floor；钉选 / feel / plan / letter / anchor 是锁分，
        它们各有自己的通道，不进主段。"""
        if not isinstance(metadata, dict):
            return 0.0
        if parse_bool(metadata.get("seed"), default=False):
            return self.seed_floor
        if metadata.get("pinned") or metadata.get("protected") or metadata.get("type") == "permanent":
            return _SCORE_PINNED
        if metadata.get("type") in ("feel", "plan", "letter"):
            return _SCORE_FEEL
        if parse_bool(metadata.get("anchor"), default=False):
            return _SCORE_FEEL

        importance = _importance(metadata)
        age = self._days_after(metadata.get("created"))
        streak = int(metadata.get("semantic_unused_streak") or 0)
        low = importance < _NEG_FEEDBACK_IMPORTANCE_MAX
        lam = self.decay_lambda
        if low and streak < _NEG_FEEDBACK_STREAK_GRACE_ENDS:
            lam *= self.retention_grace_lambda_discount
        value = importance * forgetting_curve(_DEFAULT_AGE_DAYS if age is None else age, lam)
        if low and streak >= _NEG_FEEDBACK_STREAK_EXTRA_DECAY:
            value *= 1.0 - _NEG_FEEDBACK_EXTRA_DECAY_FRACTION
        return value

    def activity_bonus(self, metadata: dict) -> float:
        """最近一次强信号（hold 追加 / meaning 追加 / 引用）带来的加成，过几天就回落，不累积。

        非种子不看 importance，一律满额；种子乘 (10 − importance) / 9，10 分的种子为 0。
        """
        if not isinstance(metadata, dict) or not metadata.get("last_meaningful_at"):
            return 0.0
        days = self._days_after(metadata["last_meaningful_at"])
        if days is None:
            return 0.0
        bonus = self.activity_bonus_scale * math.exp(-days / _BONUS_FADE_DAYS)
        if parse_bool(metadata.get("seed"), default=False):
            bonus *= (10 - _importance(metadata)) / 9.0
        return bonus

    def rank_value(self, metadata: dict) -> float:
        """档内比大小用的值。"""
        return self.retention(metadata) + self.activity_bonus(metadata)

    def band_ranked(self, buckets: list) -> list:
        """排好序返回同一批对象：高档 → 中档 → 低档，档内按 rank_value，同分只按 bucket_id。

        就地加几个键（调用方拿的都是 list_all() 现造的临时列表）：
        _band 档位；_rank 档内第几（同分同名次）；_band_size 这个池子里本档一共几条；
        _rank_tied 是否并列；_rank_score 归一到本档独占区间的分，档间不重叠。
        """
        by_band: dict[str, list] = {b: [] for b in BANDS}
        for b in buckets:
            meta = b.get("metadata") or {}
            by_band[band_of(meta.get("importance"))].append((self.rank_value(meta), str(b.get("id") or ""), b))

        ranked: list = []
        for band in BANDS:
            group = sorted(by_band[band], key=lambda x: x[:2], reverse=True)
            if not group:
                continue
            hi, lo = group[0][0], group[-1][0]
            span = (hi - lo) or 1.0
            values = [x[0] for x in group]
            rank = 0
            for i, (value, _, b) in enumerate(group):
                if i == 0 or value != values[i - 1]:
                    rank = i + 1
                b["_band"], b["_rank"], b["_band_size"] = band, rank, len(group)
                b["_rank_tied"] = value in values[max(0, i - 1):i] + values[i + 1:i + 2]
                b["_rank_score"] = band_floor(band) + (value - lo) / span * (_BAND_SCORE_RANGE - 1.0)
                ranked.append(b)
        return ranked

    # ---------------------------------------------------------
    # 后台：补向量。不归档、不结案、不改桶
    # ---------------------------------------------------------
    async def run_decay_cycle(self) -> dict:
        """跑一轮。返回 {"checked": 活跃桶数, "backfilled_embeddings": 补了几条}。"""
        try:
            buckets = await self.bucket_mgr.list_all(include_archive=False)
        except Exception as e:
            logger.error(f"Failed to list buckets for maintenance / 列桶失败: {e}")
            return {"checked": 0, "backfilled_embeddings": 0, "error": str(e)}
        result = {
            "checked": len(buckets),
            "backfilled_embeddings": await self._self_heal_embeddings(buckets),
        }
        logger.info(f"Maintenance cycle complete / 后台周期完成: {result}")
        return result

    async def _self_heal_embeddings(self, buckets: list) -> int:
        """周期自愈：给「落盘了但 embeddings.db 里没向量」的活跃桶补向量。

        背景（#6）：permanent 桶常因批量导入 / dashboard 钉选而漏建向量，
        breath 的向量通道就检索不到它们，表现为「只读得到 dynamic」。衰减循环
        每轮顺手补齐，无需人工跑 backfill_embeddings.py。

        边界：embedding 未启用 → 跳过；每轮最多补 _BACKFILL_MAX_PER_CYCLE 条
        （防打爆 API），剩余下一轮继续；单条失败仅 warning（rule.md §1.5 允许降级）。
        只处理活跃桶（buckets 不含 archive），不在此删孤儿向量（删除走专用脚本，
        避免把 archive 桶的有效向量误判为孤儿）。"""
        outbox = getattr(self.bucket_mgr, "embedding_outbox", None)
        if outbox is not None and getattr(outbox, "running", False):
            try:
                queued = await outbox.reconcile(
                    buckets=buckets,
                    include_archive=False,
                )
                if queued:
                    logger.info(
                        "Decay self-heal queued / 衰减自愈已加入向量队列: %s 条",
                        queued,
                    )
                return queued
            except Exception as e:
                logger.warning(f"self-heal embeddings: 投递后台队列失败: {e}")
                return 0

        ee = getattr(self.bucket_mgr, "embedding_engine", None)
        if not ee or not getattr(ee, "enabled", False):
            return 0
        try:
            index_ids = set(ee.list_all_ids())
        except Exception as e:
            logger.warning(f"self-heal embeddings: 读取向量索引失败: {e}")
            return 0
        missing = [b for b in buckets if b["id"] not in index_ids and (b.get("content") or "").strip()]
        if not missing:
            return 0
        healed = 0
        for b in missing[:_BACKFILL_MAX_PER_CYCLE]:
            try:
                if await ee.generate_and_store(b["id"], b["content"]):
                    healed += 1
            except Exception as e:
                logger.warning(f"self-heal embeddings: 补 {b['id']} 失败: {e}")
        if healed:
            remaining = len(missing) - healed
            logger.info(
                f"Decay self-heal / 自愈补向量: {healed} 条"
                + (f"（本轮上限 {_BACKFILL_MAX_PER_CYCLE}，剩 {remaining} 下轮继续）"
                   if remaining > 0 else "")
            )
        return healed

    # ---------------------------------------------------------
    # Background decay task management
    # 后台衰减任务管理
    # ---------------------------------------------------------
    async def ensure_started(self) -> None:
        """
        Ensure the decay engine is started (lazy init on first call).
        确保衰减引擎已启动（懒加载，首次调用时启动）。
        """
        if not self._running:
            await self.start()

    async def start(self) -> None:
        """Start the background decay loop.
        启动后台衰减循环。"""
        if self._running:
            return
        self._running = True
        self._task = asyncio.create_task(self._background_loop())
        logger.info(
            f"Decay engine started, interval: {self.check_interval}h / "
            f"衰减引擎已启动，检查间隔: {self.check_interval} 小时"
        )

    async def stop(self) -> None:
        """Stop the background decay loop.
        停止后台衰减循环。"""
        self._running = False
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        logger.info("Decay engine stopped / 衰减引擎已停止")

    async def _background_loop(self) -> None:
        """Background loop: run decay → sleep → repeat.
        后台循环体：执行衰减 → 睡眠 → 重复。"""
        while self._running:
            try:
                await self.run_decay_cycle()
            except Exception as e:
                logger.error(f"Decay cycle error / 衰减周期出错: {e}")
            # --- Wait for next cycle / 等待下一个周期 ---
            try:
                await asyncio.sleep(self.check_interval * _SECONDS_PER_HOUR)
            except asyncio.CancelledError:
                break
