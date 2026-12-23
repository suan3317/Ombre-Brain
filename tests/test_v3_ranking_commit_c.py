"""
记忆动力学二期 · Commit C：时间语义 + 排序结构（retention + activity_bonus
双轴，band 配额浮现）。

年龄和加成按"她来过的日子"算（衰减修订 v1）。下面用 every_day：她天天来，
来过的日子数等于自然日数。

覆盖：
- decay_engine：band_of/band_floor/apply_band_quota 纯函数；
  retention()（created 年龄基准、负反馈两段式、seed floor、同一天导入同龄、
  特殊类型锁分）；activity_bonus()（last_meaningful_at 新鲜度曲线、
  importance 递减、从未设置=0）；band_ranked()（band 内归一化、band 间
  不重叠、tie-breaker）。
- bucket_manager：record_strong_signal() 推进 last_meaningful_at。
- trace_core：event_at 读写/校验/清空，且不影响 age_decay。
- tools/breath/surface.py：band 配额（4/4/2）端到端生效。
- tools/breath/search.py：检索排序相邻 band 不可越界。
- tools/migrate_last_meaningful_at.py：回填 = created、跳过已有值、
  mtime 写盘纪律、导入窗口报告。
"""

import os
import sys
from datetime import datetime, timedelta
from unittest.mock import MagicMock

import frontmatter as fm
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "tools"))

import tools._runtime as rt
from decay_engine import DecayEngine, apply_band_quota, band_floor, band_of
from tools.trace.core import trace_core


def install_runtime(bucket_mgr, decay_eng=None):
    rt.config = {"surfacing": {}}
    rt.bucket_mgr = bucket_mgr
    rt.decay_engine = decay_eng or DecayEngine({}, bucket_mgr)
    rt.logger = MagicMock()
    rt.fire_webhook = None
    rt.mark_op = None


# ============================================================
# band_of / band_floor / apply_band_quota（纯函数）
# ============================================================
class TestBandHelpers:
    @pytest.mark.parametrize(
        ("importance", "expected"),
        [(10, "high"), (8, "high"), (7, "mid"), (6, "mid"), (5, "low"), (1, "low")],
    )
    def test_band_of_boundaries(self, importance, expected):
        assert band_of(importance) == expected

    def test_band_of_handles_bad_input(self):
        assert band_of(None) in ("high", "mid", "low")
        assert band_of("not-a-number") in ("high", "mid", "low")

    def test_band_floor_strictly_ordered_and_non_overlapping(self):
        low, mid, high = band_floor("low"), band_floor("mid"), band_floor("high")
        assert low < mid < high

    def test_apply_band_quota_respects_per_band_limits(self):
        buckets = (
            [{"id": f"h{i}", "_band": "high"} for i in range(6)]
            + [{"id": f"m{i}", "_band": "mid"} for i in range(6)]
            + [{"id": f"l{i}", "_band": "low"} for i in range(6)]
        )
        result = apply_band_quota(buckets, {"high": 4, "mid": 4, "low": 2})
        bands = [b["_band"] for b in result]
        assert bands.count("high") == 4
        assert bands.count("mid") == 4
        assert bands.count("low") == 2
        assert bands == ["high"] * 4 + ["mid"] * 4 + ["low"] * 2

    def test_apply_band_quota_empty_band_yields_no_representation(self):
        buckets = [{"id": "h1", "_band": "high"}]
        result = apply_band_quota(buckets, {"high": 4, "mid": 4, "low": 2})
        assert [b["id"] for b in result] == ["h1"]


# ============================================================
# DecayEngine.retention()
# ============================================================
@pytest.mark.usefixtures("every_day")
class TestRetention:
    def test_age_decay_from_created_not_last_active(self, decay_eng):
        now = datetime.now()
        old_created_recent_active = {
            "type": "dynamic", "importance": 7,
            "created": (now - timedelta(days=200)).isoformat(),
            "last_active": now.isoformat(),
        }
        recent_created_old_active = {
            "type": "dynamic", "importance": 7,
            "created": now.isoformat(),
            "last_active": (now - timedelta(days=200)).isoformat(),
        }
        # retention 只看 created；上面两个桶 created 差 200 天，retention 应该
        # 明显不同，尽管 last_active 的新旧关系正好相反。
        r1 = decay_eng.retention(old_created_recent_active)
        r2 = decay_eng.retention(recent_created_old_active)
        assert r1 < r2

    def test_seed_returns_floor_not_age_decayed(self, decay_eng):
        now = datetime.now()
        meta = {
            "type": "dynamic", "seed": True, "importance": 9,
            "created": (now - timedelta(days=1000)).isoformat(),
        }
        assert decay_eng.retention(meta) == decay_eng.seed_floor

    def test_pinned_locks_to_pinned_constant(self, decay_eng):
        meta = {"type": "dynamic", "pinned": True, "importance": 3}
        assert decay_eng.retention(meta) == 999.0

    def test_negative_feedback_grace_before_streak_5(self, decay_eng):
        now = datetime.now()
        base = {"type": "dynamic", "importance": 3, "created": (now - timedelta(days=100)).isoformat()}
        no_streak = decay_eng.retention({**base, "semantic_unused_streak": 0})
        under_grace = decay_eng.retention({**base, "semantic_unused_streak": 4})
        # 都在宽限期内（<5），衰减率打折未取消，两者应该相等。
        assert no_streak == under_grace

    def test_negative_feedback_grace_cancelled_at_streak_5(self, decay_eng):
        now = datetime.now()
        base = {"type": "dynamic", "importance": 3, "created": (now - timedelta(days=100)).isoformat()}
        under_grace = decay_eng.retention({**base, "semantic_unused_streak": 4})
        grace_cancelled = decay_eng.retention({**base, "semantic_unused_streak": 5})
        # 取消宽限 → 衰减率变高（打折取消）→ 同样的年龄，分数应该更低。
        assert grace_cancelled < under_grace

    def test_negative_feedback_extra_decay_at_streak_10(self, decay_eng):
        now = datetime.now()
        base = {"type": "dynamic", "importance": 3, "created": (now - timedelta(days=100)).isoformat()}
        at_grace_cancelled = decay_eng.retention({**base, "semantic_unused_streak": 9})
        extra_decay = decay_eng.retention({**base, "semantic_unused_streak": 10})
        assert extra_decay < at_grace_cancelled
        assert extra_decay == pytest.approx(at_grace_cancelled * 0.875)

    def test_negative_feedback_does_not_apply_to_importance_6_or_above(self, decay_eng):
        now = datetime.now()
        base = {"type": "dynamic", "importance": 6, "created": (now - timedelta(days=100)).isoformat()}
        no_streak = decay_eng.retention({**base, "semantic_unused_streak": 0})
        high_streak = decay_eng.retention({**base, "semantic_unused_streak": 10})
        assert no_streak == high_streak

    def test_negative_feedback_does_not_apply_to_pinned_anchor_seed(self, decay_eng):
        # 这三种桶各自走各自的早返回分支，streak 高低不该有任何影响
        # （pinned/anchor 走锁分常量，seed 走 floor，都在 streak 判断之前返回）。
        now = datetime.now()
        for extra in ({"pinned": True}, {"seed": True}, {"anchor": True}):
            meta = {
                "type": "dynamic", "importance": 3,
                "created": (now - timedelta(days=100)).isoformat(),
                "semantic_unused_streak": 10,
                **extra,
            }
            meta_no_streak = {**meta, "semantic_unused_streak": 0}
            assert decay_eng.retention(meta) == decay_eng.retention(meta_no_streak)

    def test_same_day_import_shares_one_age(self, decay_eng, every_day):
        """整批导入不用另配窗口：同一天进来的，钟数自然相同。"""
        early = {"type": "dynamic", "importance": 5, "created": "2026-07-06T07:09:00"}
        late = {"type": "dynamic", "importance": 5, "created": "2026-07-06T23:33:00"}
        next_day = {"type": "dynamic", "importance": 5, "created": "2026-07-07T07:09:00"}
        assert decay_eng.retention(early) == decay_eng.retention(late) < decay_eng.retention(next_day)


# ============================================================
# DecayEngine.activity_bonus()
# ============================================================
@pytest.mark.usefixtures("every_day")
class TestActivityBonus:
    def test_never_set_returns_zero(self, decay_eng):
        assert decay_eng.activity_bonus({"type": "dynamic", "importance": 5}) == 0.0

    def test_recent_strong_signal_gives_positive_bonus(self, decay_eng):
        now = datetime.now()
        meta = {"type": "dynamic", "importance": 3, "last_meaningful_at": now.isoformat()}
        assert decay_eng.activity_bonus(meta) > 0.0

    def test_bonus_decays_toward_zero_over_time(self, decay_eng):
        now = datetime.now()
        fresh = decay_eng.activity_bonus(
            {"type": "dynamic", "importance": 3, "last_meaningful_at": now.isoformat()}
        )
        stale = decay_eng.activity_bonus(
            {"type": "dynamic", "importance": 3,
             "last_meaningful_at": (now - timedelta(days=30)).isoformat()}
        )
        assert fresh > stale >= 0.0

    def test_general_path_does_not_diminish_at_high_importance(self, decay_eng):
        """Commit E 修正（回归 e，不对称原则）：非种子
        不看 importance 打折——"加分类规则看
        weight（捞沉底）"，importance=10 的非 seed 桶必须拿到全额
        activity_bonus。种子专属的递减曲线见下面
        test_seed_path_diminishes_at_high_importance。"""
        now = datetime.now()
        base = {"type": "dynamic", "last_meaningful_at": now.isoformat()}
        low_imp = decay_eng.activity_bonus({**base, "importance": 1})
        high_imp = decay_eng.activity_bonus({**base, "importance": 10})
        assert high_imp == low_imp > 0.0

    def test_seed_path_diminishes_at_high_importance(self, decay_eng):
        """种子保留设计定稿
        种子条款明写的"activity 仍可小幅正向增益（受高 importance 递减）"，
        与 test_v3_seed_commit_a.py 的
        test_seed_bonus_diminishes_at_high_importance 呼应。"""
        now = datetime.now()
        base = {"type": "dynamic", "last_meaningful_at": now.isoformat()}
        low_imp = decay_eng.activity_bonus({**{**base, "importance": 1}, "seed": True})
        high_imp = decay_eng.activity_bonus({**{**base, "importance": 10}, "seed": True})
        assert high_imp == 0.0, "宪法推论一 × 种子条款：种子 importance=10 时递减到 0"
        assert low_imp > high_imp

    def test_is_not_a_monotonic_counter(self, decay_eng):
        """强信号不构成永久累积优势——同一个 last_meaningful_at，不管"发生过
        多少次"强信号（这个信息本来就没被存下来），值应该完全由新鲜度决定，
        重复调用不应该递增。"""
        now = datetime.now()
        meta = {"type": "dynamic", "importance": 3, "last_meaningful_at": now.isoformat()}
        first = decay_eng.activity_bonus(meta)
        second = decay_eng.activity_bonus(meta)
        third = decay_eng.activity_bonus(meta)
        assert first == second == third


# ============================================================
# DecayEngine.band_ranked()
# ============================================================
@pytest.mark.usefixtures("every_day")
class TestBandRanked:
    def test_bands_never_overlap_in_final_score(self, decay_eng):
        now = datetime.now()
        buckets = [
            {"id": "high1", "metadata": {"type": "dynamic", "importance": 9, "created": now.isoformat()}},
            {"id": "mid1", "metadata": {"type": "dynamic", "importance": 7, "created": now.isoformat()}},
            {"id": "low1", "metadata": {"type": "dynamic", "importance": 2, "created": now.isoformat()}},
        ]
        ranked = decay_eng.band_ranked(buckets)
        by_id = {b["id"]: b for b in ranked}
        assert by_id["high1"]["_rank_score"] > by_id["mid1"]["_rank_score"] > by_id["low1"]["_rank_score"]

    def test_low_retention_high_band_still_outranks_high_retention_low_band(self, decay_eng):
        """band 不可越界的核心断言：哪怕 low band 桶的原始分数远高于 high band
        （比如极新鲜、极高 activity_bonus），band 归一化后 high band 依然
        必须排在前面——这是"检索排序最终分不得越 band"这条不变量的排序面版本。"""
        now = datetime.now()
        buckets = [
            {"id": "high_but_old", "metadata": {
                "type": "dynamic", "importance": 9,
                "created": (now - timedelta(days=900)).isoformat(),
            }},
            {"id": "low_but_fresh", "metadata": {
                "type": "dynamic", "importance": 2,
                "created": now.isoformat(),
                "last_meaningful_at": now.isoformat(),
            }},
        ]
        ranked = decay_eng.band_ranked(buckets)
        assert [b["id"] for b in ranked] == ["high_but_old", "low_but_fresh"]

    def test_within_band_normalization_uses_full_zero_to_range(self, decay_eng):
        now = datetime.now()
        buckets = [
            {"id": "a", "metadata": {"type": "dynamic", "importance": 5, "created": now.isoformat()}},
            {"id": "b", "metadata": {"type": "dynamic", "importance": 5,
                                      "created": (now - timedelta(days=900)).isoformat()}},
        ]
        ranked = decay_eng.band_ranked(buckets)
        low_floor = band_floor("low")
        scores = sorted(b["_rank_score"] for b in ranked)
        assert scores[0] == pytest.approx(low_floor, abs=1e-6)  # 池内最低值归一化到 band floor

    def test_tie_breaker_is_bucket_id_not_age(self, decay_eng):
        now = datetime.now()
        # 两个桶 importance/created 完全一致 → retention/activity_bonus 相等
        # → 归一化后 _rank_score 相等 → tie-breaker 必须是 bucket_id。
        buckets = [
            {"id": "zzz", "metadata": {"type": "dynamic", "importance": 5, "created": now.isoformat()}},
            {"id": "aaa", "metadata": {"type": "dynamic", "importance": 5, "created": now.isoformat()}},
        ]
        ranked = decay_eng.band_ranked(buckets)
        assert [b["id"] for b in ranked] == ["zzz", "aaa"]  # 降序排列，字典序更大的在前

    def test_mutates_input_dicts_in_place(self, decay_eng):
        buckets = [{"id": "a", "metadata": {"type": "dynamic", "importance": 5}}]
        decay_eng.band_ranked(buckets)
        assert "_rank_score" in buckets[0]
        assert "_band" in buckets[0]


# ============================================================
# bucket_manager.record_strong_signal() 推进 last_meaningful_at
# ============================================================
class TestRecordStrongSignalAdvancesLastMeaningfulAt:
    @pytest.mark.asyncio
    async def test_sets_last_meaningful_at(self, bucket_mgr):
        bid = await bucket_mgr.create(content="强信号测试", importance=5, domain=["测试"])
        bucket_before = await bucket_mgr.get(bid)
        assert "last_meaningful_at" not in bucket_before["metadata"]

        await bucket_mgr.record_strong_signal(bid, kind="hold_append")

        bucket_after = await bucket_mgr.get(bid)
        assert bucket_after["metadata"].get("last_meaningful_at")

    @pytest.mark.asyncio
    async def test_advances_on_repeated_signals(self, bucket_mgr):
        bid = await bucket_mgr.create(content="重复强信号", importance=5, domain=["测试"])
        await bucket_mgr.record_strong_signal(bid, kind="hold_append")

        # 人为把值往回拨 5 天，模拟"上次强信号是很久以前"，避免同一秒内两次
        # record_strong_signal() 因为时钟精度看起来"没变化"这种假阳性。
        backdated = (datetime.now() - timedelta(days=5)).isoformat()
        fpath = bucket_mgr._find_bucket_file(bid)
        post = fm.load(fpath)
        post["last_meaningful_at"] = backdated
        with open(fpath, "w", encoding="utf-8") as f:
            f.write(fm.dumps(post))

        await bucket_mgr.record_strong_signal(bid, kind="citation_credit")
        second = (await bucket_mgr.get(bid))["metadata"]["last_meaningful_at"]
        assert second != backdated, "强信号应该把 last_meaningful_at 推进到当下，不是停在5天前的旧值"


# ============================================================
# trace_core: event_at
# ============================================================
class TestTraceEventAt:
    @pytest.mark.asyncio
    async def test_sets_valid_event_at(self, bucket_mgr):
        bid = await bucket_mgr.create(content="有事件时间的记忆", importance=5, domain=["测试"])
        install_runtime(bucket_mgr)

        result = await trace_core(bid, event_at="2026-05-01T12:00:00")

        bucket = await bucket_mgr.get(bid)
        assert bucket["metadata"]["event_at"] == "2026-05-01T12:00:00"
        assert "event_at" in result

    @pytest.mark.asyncio
    async def test_rejects_invalid_event_at(self, bucket_mgr):
        bid = await bucket_mgr.create(content="待测试非法输入", importance=5, domain=["测试"])
        install_runtime(bucket_mgr)

        result = await trace_core(bid, event_at="不是一个日期")

        assert "不是合法" in result
        bucket = await bucket_mgr.get(bid)
        assert "event_at" not in bucket["metadata"]

    @pytest.mark.asyncio
    async def test_clear_event_at(self, bucket_mgr):
        bid = await bucket_mgr.create(content="待清空", importance=5, domain=["测试"])
        install_runtime(bucket_mgr)
        await trace_core(bid, event_at="2026-05-01T12:00:00")

        await trace_core(bid, event_at="\\clear")

        bucket = await bucket_mgr.get(bid)
        assert "event_at" not in bucket["metadata"]

    @pytest.mark.asyncio
    async def test_event_at_does_not_affect_age_decay(self, bucket_mgr, decay_eng):
        """event_at 不进通用 age_decay——retention() 不该
        因为 event_at 是过去还是未来而改变结果。"""
        bid = await bucket_mgr.create(content="event_at 不影响衰减", importance=5, domain=["测试"])
        bucket_before = await bucket_mgr.get(bid)
        retention_before = decay_eng.retention(bucket_before["metadata"])

        install_runtime(bucket_mgr, decay_eng)
        await trace_core(bid, event_at="2020-01-01T00:00:00")  # 很久以前

        bucket_after = await bucket_mgr.get(bid)
        assert decay_eng.retention(bucket_after["metadata"]) == retention_before


# ============================================================
# tools/breath/surface.py：band 配额端到端 + 优雅退化
# ============================================================
class TestSurfaceDefaultBandQuota:
    @pytest.mark.asyncio
    async def test_real_decay_engine_applies_4_4_2_quota(self, bucket_mgr, decay_eng):
        for i in range(6):
            await bucket_mgr.create(content=f"高档桶{i}", importance=9, domain=["测试"])
        for i in range(6):
            await bucket_mgr.create(content=f"中档桶{i}", importance=7, domain=["测试"])
        for i in range(6):
            await bucket_mgr.create(content=f"低档桶{i}", importance=3, domain=["测试"])
        install_runtime(bucket_mgr, decay_eng)

        from tools.breath.surface import surface_default
        result = await surface_default(max_results=100, max_tokens=100000, tag_filter=[])

        # 6 高 + 6 中 + 6 低，主段恰好 4/4/2；翻页在它之外
        main = result.split("=== 浮现记忆 ===")[1].split("=== 翻到的旧页 ===")[0]
        assert [main.count(f"[{band} · ") for band in "高中低"] == [4, 4, 2]


# ============================================================
# tools/breath/search.py：检索排序相邻 band 不可越界
# ============================================================
class TestSearchBandBoundary:
    def test_enforce_band_order_keeps_high_band_first(self):
        from tools.breath.search import _enforce_band_order

        matches = [
            {"id": "low_relevant", "metadata": {"importance": 2}},
            {"id": "high_less_relevant", "metadata": {"importance": 9}},
            {"id": "mid_mid", "metadata": {"importance": 6}},
        ]
        ordered = _enforce_band_order(matches)
        assert [b["id"] for b in ordered] == ["high_less_relevant", "mid_mid", "low_relevant"]

    def test_enforce_band_order_is_stable_within_band(self):
        from tools.breath.search import _enforce_band_order

        matches = [
            {"id": "high_a", "metadata": {"importance": 8}},
            {"id": "high_b", "metadata": {"importance": 10}},
            {"id": "low_a", "metadata": {"importance": 1}},
        ]
        ordered = _enforce_band_order(matches)
        # 稳定排序：high 段内部 high_a/high_b 的相对顺序（search() 给出的
        # 相关度顺序）必须原样保留，不因为 importance 10>8 就交换。
        assert [b["id"] for b in ordered if b["id"].startswith("high")] == ["high_a", "high_b"]


# ============================================================
# tools/migrate_last_meaningful_at.py
# ============================================================
class TestMigrateLastMeaningfulAt:
    def _write_bucket(self, root, subdir, filename, frontmatter_lines, body="正文"):
        d = os.path.join(root, subdir)
        os.makedirs(d, exist_ok=True)
        text = "---\n" + "\n".join(frontmatter_lines) + "\n---\n" + body
        path = os.path.join(d, filename)
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        return path

    def test_dry_run_does_not_write(self, tmp_path):
        from migrate_last_meaningful_at import run

        path = self._write_bucket(
            str(tmp_path), "dynamic", "b1.md",
            ["id: b1", "created: 2026-01-01T00:00:00", "importance: 5"],
        )
        before_mtime = os.path.getmtime(path)

        stats = run(str(tmp_path), apply=False)

        assert os.path.getmtime(path) == before_mtime
        assert stats["filled"] == ["b1"]

    def test_apply_backfills_missing_field_to_created(self, tmp_path):
        from migrate_last_meaningful_at import run
        import frontmatter as fm2

        path = self._write_bucket(
            str(tmp_path), "dynamic", "b1.md",
            ["id: b1", "created: 2026-01-01T00:00:00", "importance: 5"],
        )

        stats = run(str(tmp_path), apply=True)

        assert stats["filled"] == ["b1"]
        post = fm2.load(path)
        # frontmatter 把 ISO 格式值自动解析成 datetime（跟 created 本身的
        # 往返行为一致），不是字符串——两边都转字符串比较。
        assert str(post["last_meaningful_at"]) == str(post["created"])

    def test_apply_skips_bucket_that_already_has_last_meaningful_at(self, tmp_path):
        from migrate_last_meaningful_at import run

        path = self._write_bucket(
            str(tmp_path), "dynamic", "b1.md",
            ["id: b1", "created: 2026-01-01T00:00:00",
             "last_meaningful_at: 2026-06-01T00:00:00", "importance: 5"],
        )
        before_mtime = os.path.getmtime(path)

        stats = run(str(tmp_path), apply=True)

        assert stats["filled"] == []
        assert stats["skipped_already_set"] == 1
        assert os.path.getmtime(path) == before_mtime, "已有值的桶不该被重写，mtime 纪律"

    def test_apply_is_idempotent_second_run_touches_nothing(self, tmp_path):
        from migrate_last_meaningful_at import run

        path = self._write_bucket(
            str(tmp_path), "dynamic", "b1.md",
            ["id: b1", "created: 2026-01-01T00:00:00", "importance: 5"],
        )
        run(str(tmp_path), apply=True)
        after_first_mtime = os.path.getmtime(path)

        stats_second = run(str(tmp_path), apply=True)

        assert stats_second["filled"] == []
        assert stats_second["skipped_already_set"] == 1
        assert os.path.getmtime(path) == after_first_mtime

    def test_bucket_without_created_is_reported_not_crashed(self, tmp_path):
        from migrate_last_meaningful_at import run

        self._write_bucket(str(tmp_path), "dynamic", "b1.md", ["id: b1", "importance: 5"])

        stats = run(str(tmp_path), apply=False)

        assert stats["filled"] == []
        assert stats["skipped_no_created"] == ["b1"]

    def test_import_window_reporting_does_not_change_fill_logic(self, tmp_path):
        from migrate_last_meaningful_at import run

        self._write_bucket(
            str(tmp_path), "dynamic", "in_window.md",
            ["id: in_window", "created: 2026-07-06T02:15:00", "importance: 5"],
        )
        self._write_bucket(
            str(tmp_path), "dynamic", "outside.md",
            ["id: outside", "created: 2026-01-01T00:00:00", "importance: 5"],
        )

        stats = run(
            str(tmp_path), apply=False,
            import_window=("2026-07-06T02:08:37", "2026-07-06T02:33:32"),
        )

        assert set(stats["filled"]) == {"in_window", "outside"}  # 两条都照常回填
        assert stats["filled_in_window"] == ["in_window"]  # 只是报告里额外标注

    def test_scans_permanent_dynamic_and_archive(self, tmp_path):
        from migrate_last_meaningful_at import run

        for sub, bid in (("permanent", "p1"), ("dynamic", "d1"), ("archive", "a1")):
            self._write_bucket(
                str(tmp_path), sub, f"{bid}.md",
                [f"id: {bid}", "created: 2026-01-01T00:00:00", "importance: 5"],
            )

        stats = run(str(tmp_path), apply=False)

        assert set(stats["filled"]) == {"p1", "d1", "a1"}
