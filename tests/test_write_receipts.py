"""衰减修订 v1 段 4：回执说写了就真写了；plan 只提示不代判；老化的钟只认强信号。"""
import asyncio
import json
import os
from datetime import datetime, timedelta
from unittest.mock import MagicMock

import frontmatter as fm
import pytest

from tools import _common as common
from tools import _plan_hints as hints
from tools import _runtime as rt
from tools.grow import dispatch as grow
from tools.hold.core import store_core
from tools.plan.core import letter_write, plan_create


class Dehy:
    """拆分结果由测试给；merge 一律不许叫；判 plan 的结果和耗时由测试给。"""

    def __init__(self):
        self.items, self.verdict, self.delay, self.judged = [], {}, 0, 0

    async def analyze(self, _content):
        return {"domain": ["测试"], "valence": 0.5, "arousal": 0.3, "tags": [], "suggested_name": ""}

    async def digest(self, _content):
        return self.items

    async def merge(self, *_a):
        raise AssertionError("合并不许压缩老桶")

    async def judge_plan_resolution(self, _plan, _event):
        self.judged += 1
        await asyncio.sleep(self.delay)
        return self.verdict

    def invalidate_cache(self, _content):
        pass


class Vectors:
    enabled = True

    def __init__(self, score=0.9):
        self.score = score

    async def search_similar(self, _text, top_k=10, allowed_bucket_ids=None):
        return [(bid, self.score) for bid in sorted(allowed_bucket_ids or [])][:top_k]


class Decay:
    is_running = True

    async def ensure_started(self):
        pass


@pytest.fixture
def house(bucket_mgr, monkeypatch):
    dehy = Dehy()
    for key, value in {
        "config": {"limits": {}, "merge_threshold": 75}, "bucket_mgr": bucket_mgr, "dehydrator": dehy,
        "decay_engine": Decay(), "logger": MagicMock(), "fire_webhook": None, "mark_op": None,
        "embedding_engine": None,
    }.items():
        monkeypatch.setattr(rt, key, value, raising=False)
    return bucket_mgr, dehy


def find(monkeypatch, mgr, bucket_id, score=100):
    """让合并检索总是端回这一条。"""
    async def search(*_a, **_k):
        bucket = await mgr.get(bucket_id)
        return [{**bucket, "score": score}] if bucket else []
    monkeypatch.setattr(mgr, "search", search)


def item(content):
    return {"content": content, "name": "", "domain": ["测试"], "tags": [], "importance": 5, "valence": 0.5, "arousal": 0.3}


async def hold(content, why=""):
    return await store_core(content=content, extra_tags=[], importance=5, valence=0.5, arousal=0.3, why_remembered=why)


# ---------------------------------------------------------------- 合并

@pytest.mark.asyncio
async def test_grow_appends_to_a_long_old_bucket(house, monkeypatch):
    mgr, dehy = house
    old = "开头。" + "很长的老正文。" * 600 + "最后一句不能丢。"
    bid = await mgr.create(content=old, domain=["测试"])
    find(monkeypatch, mgr, bid)
    dehy.items = [item("今天又去了一次海边，风很大。")]
    out = await grow("今天又去了一次海边，风很大，后来下雨了我们就跑回车里坐着听雨。" * 2)
    assert "新0合1" in out
    assert (await mgr.get(bid))["content"] == old + "\n\n---\n今天又去了一次海边，风很大。"


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["gone", "write_fails", "raises"])
async def test_merge_that_did_not_land_becomes_a_new_bucket(house, monkeypatch, how):
    mgr, _ = house
    bid = await mgr.create(content="老桶原文", domain=["测试"])
    ghost = {**(await mgr.get(bid)), "score": 100}

    async def search(*_a, **_k):
        return [ghost]
    monkeypatch.setattr(mgr, "search", search)
    if how == "gone":
        await mgr.delete(bid)
    else:
        async def update(*_a, **_k):
            if how == "raises":
                raise OSError("磁盘满")
            return False
        monkeypatch.setattr(mgr, "update", update)
    out = await hold("一条全新的事")
    assert out.startswith("新建→")
    everything = await mgr.list_all(include_archive=False)
    assert [b["content"] for b in everything if b["id"] != bid] == ["一条全新的事"]


@pytest.mark.asyncio
async def test_two_different_writes_into_one_bucket_both_land(house, monkeypatch):
    mgr, _ = house
    bid = await mgr.create(content="老桶原文", domain=["测试"])
    find(monkeypatch, mgr, bid)
    await asyncio.gather(*(hold(f"同时写的第{i}件事") for i in range(5)))
    text = (await mgr.get(bid))["content"]
    assert text.startswith("老桶原文") and all(f"同时写的第{i}件事" in text for i in range(5))


@pytest.mark.asyncio
async def test_why_is_written_or_kept_apart(house, monkeypatch):
    mgr, _ = house
    bid = await mgr.create(content="老桶原文", domain=["测试"])
    find(monkeypatch, mgr, bid)
    assert (await hold("第一次补充", why="因为她笑了")).startswith("合并→")
    assert (await mgr.get(bid))["metadata"]["why_remembered"] == "因为她笑了"
    out = await hold("第二次补充", why="另一个理由")
    assert out.startswith("新建→")
    assert (await mgr.get(bid))["metadata"]["why_remembered"] == "因为她笑了"
    assert "第二次补充" not in (await mgr.get(bid))["content"]
    assert (await hold("第三次没带理由")).startswith("合并→")


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["plan", "letter", "feel", "i"])
async def test_events_are_not_appended_to_other_kinds(house, monkeypatch, kind):
    mgr, _ = house
    bid = await mgr.create(content="各是各的", domain=["测试"], bucket_type=kind)
    find(monkeypatch, mgr, bid)
    assert (await hold("一件事")).startswith("新建→")
    assert (await mgr.get(bid))["content"] == "各是各的"


@pytest.mark.asyncio
async def test_grow_over_the_split_limit_writes_nothing(house):
    mgr, dehy = house
    dehy.items = [item("拆出来的")]
    out = await grow("字" * 5001)
    assert "5001" in out and "超了 1 字" in out and "一样都没写" in out and "items" in out
    assert await mgr.list_all(include_archive=False) == []
    assert "新1合0" in await grow("字" * 5000)


# ---------------------------------------------------------------- plan / letter

@pytest.mark.asyncio
async def test_plan_and_letter_land_in_one_write(house, monkeypatch):
    mgr, _ = house

    async def update(*_a, **_k):
        raise AssertionError("不该再补一次")
    monkeypatch.setattr(mgr, "update", update)
    related = await mgr.create(content="看灯的事")
    out = await plan_create("周末去看灯", status="active", related_bucket=related)
    meta = (await mgr.get(out.split("→")[1].split(" ")[0]))["metadata"]
    assert (meta["status"], meta["related_bucket"], len(meta["change_log"])) == ("active", related, 1)
    await letter_write(author="Silvia", content="信的正文", title="冬天", date="2026-12-23")
    [letter] = [b for b in await mgr.list_all() if b["metadata"]["type"] == "letter"]
    assert letter["metadata"]["title"] == "冬天" and letter["metadata"]["letter_date"] == "2026-12-23"
    assert letter["metadata"]["author"]


@pytest.mark.asyncio
async def test_lifecycle_fields_belong_to_their_own_kind(bucket_mgr):
    with pytest.raises(ValueError):
        await bucket_mgr.create(content="普通事", lifecycle={"status": "active"})


# ---------------------------------------------------------------- plan 提示

GOOD = {"resolved": True, "confidence": 0.9, "quote": "灯已经看完了", "reason": "完成"}


async def _plan(house, monkeypatch, score=0.9):
    mgr, dehy = house
    pid = await mgr.create(content="周末去看灯", bucket_type="plan", lifecycle={"status": "active"})
    monkeypatch.setattr(rt, "embedding_engine", Vectors(score), raising=False)
    find(monkeypatch, mgr, "没有这条")
    dehy.verdict = dict(GOOD)
    return mgr, dehy, pid


def _file(mgr, bid):
    with open(mgr._find_bucket_file(bid), encoding="utf-8") as handle:
        return handle.read()


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["hold", "grow", "items", "short"])
async def test_finished_plan_is_only_mentioned(house, monkeypatch, entry):
    mgr, dehy, pid = await _plan(house, monkeypatch)
    before = _file(mgr, pid)
    text = "灯已经看完了，回来路上买了糖炒栗子。"
    dehy.items = [item(text)]
    out = await {
        "hold": lambda: hold(text),
        "grow": lambda: grow(text * 4),
        "items": lambda: grow(items=[text]),
        "short": lambda: grow(text),
    }[entry]()
    assert pid in out and "“灯已经看完了”" in out and "resolved" in out
    assert _file(mgr, pid) == before


@pytest.mark.asyncio
async def test_same_evidence_is_mentioned_once(house, monkeypatch):
    _, dehy, pid = await _plan(house, monkeypatch)
    assert pid in await hints.plan_hints("灯已经看完了。")
    assert await hints.plan_hints("再说一遍，灯已经看完了。") == ""
    dehy.verdict["quote"] = "昨晚看灯回来了"
    assert pid in await hints.plan_hints("昨晚看灯回来了。")


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [
    {"quote": "灯看完啦"}, {"quote": ""}, {"quote": "灯"}, {"confidence": 0.5}, {"resolved": False},
])
async def test_no_verbatim_evidence_no_hint(house, monkeypatch, change):
    _, dehy, _ = await _plan(house, monkeypatch)
    dehy.verdict.update(change)
    assert await hints.plan_hints("灯已经看完了。") == ""


@pytest.mark.asyncio
async def test_nothing_near_means_nobody_is_asked(house, monkeypatch):
    _, dehy, _ = await _plan(house, monkeypatch, score=0.7)
    assert await hints.plan_hints("灯已经看完了。") == ""
    monkeypatch.setattr(rt, "embedding_engine", None, raising=False)
    assert await hints.plan_hints("灯已经看完了。") == ""
    assert dehy.judged == 0


@pytest.mark.asyncio
async def test_late_answer_rides_on_the_next_receipt(house, monkeypatch):
    mgr, dehy, pid = await _plan(house, monkeypatch)
    monkeypatch.setattr(hints, "WAIT_SECONDS", 0.05)
    dehy.delay = 0.2
    assert await hints.plan_hints("灯已经看完了。") == ""
    await asyncio.sleep(0.3)
    dehy.delay, dehy.verdict = 0, {"resolved": False}
    assert pid in await hints.plan_hints("不相干的一件事。")
    assert await hints.plan_hints("又一件不相干的事。") == ""


@pytest.mark.asyncio
async def test_late_answer_for_a_closed_plan_is_dropped(house, monkeypatch):
    mgr, dehy, pid = await _plan(house, monkeypatch)
    monkeypatch.setattr(hints, "WAIT_SECONDS", 0.05)
    dehy.delay = 0.2
    await hints.plan_hints("灯已经看完了。")
    await asyncio.sleep(0.3)
    await mgr.update(pid, status="resolved")
    assert await hints.plan_hints("不相干的一件事。") == ""


@pytest.mark.asyncio
async def test_hint_trouble_never_costs_the_receipt(house, monkeypatch):
    mgr, dehy, _ = await _plan(house, monkeypatch)

    async def boom(*_a):
        raise RuntimeError("模型挂了")
    dehy.judge_plan_resolution = boom
    assert (await hold("灯已经看完了。")).startswith("新建→")
    with open(os.path.join(mgr.base_dir, hints.FILE_NAME), "w", encoding="utf-8") as handle:
        handle.write("{坏的")
    assert await hints.plan_hints("灯已经看完了。") == ""


# ---------------------------------------------------------------- 老化的钟

@pytest.mark.asyncio
async def test_only_strong_signals_move_last_meaningful_at(bucket_mgr):
    bid = await bucket_mgr.create(content="一件事")
    await bucket_mgr.update(bid, last_meaningful_at="2020-01-01T00:00:00", importance=7)
    meta = (await bucket_mgr.get(bid))["metadata"]
    assert "last_meaningful_at" not in meta and meta["importance"] == 7
    with pytest.raises(ValueError):
        await bucket_mgr.record_strong_signal(bid, kind="resolved")
    for kind in ("hold_append", "meaning_append", "citation_credit"):
        await bucket_mgr.record_strong_signal(bid, kind=kind)
        assert (await bucket_mgr.get(bid))["metadata"]["last_meaningful_at"][:10] == datetime.now().date().isoformat()


def _credits(mgr, bid):
    return [e for e in mgr.citation_ledger.iter_events()
            if e.get("event_type") == "CitationCredit" and e.get("trace_id") == bid]


@pytest.mark.asyncio
async def test_ten_citations_at_once_make_one_credit(bucket_mgr):
    bid = await bucket_mgr.create(content="被引用的")
    got = await asyncio.gather(*(bucket_mgr.record_citation(bid, source=f"hold:{i}") for i in range(10)))
    assert sum(r["credited"] for r in got) == 1
    assert len(_credits(bucket_mgr, bid)) == 1
    assert len(await bucket_mgr.list_citation_events(bid)) == 10


@pytest.mark.asyncio
async def test_credit_that_could_not_be_recorded_does_not_count(bucket_mgr, monkeypatch):
    bid = await bucket_mgr.create(content="被引用的")
    real = bucket_mgr.citation_ledger.append_event

    def broken(**kwargs):
        if kwargs["event_type"] == "CitationCredit":
            raise OSError("账本写不进去")
        return real(**kwargs)
    monkeypatch.setattr(bucket_mgr.citation_ledger, "append_event", broken)
    for i in range(3):
        assert (await bucket_mgr.record_citation(bid, source=f"hold:{i}"))["credited"] is False
    assert "last_meaningful_at" not in (await bucket_mgr.get(bid))["metadata"]
    monkeypatch.setattr(bucket_mgr.citation_ledger, "append_event", real)
    assert (await bucket_mgr.record_citation(bid, source="hold:9"))["credited"] is True


# ---------------------------------------------------------------- 文件区 / 画像 / 梦境书

@pytest.fixture
def srv(tmp_path, monkeypatch):
    monkeypatch.delenv("OMBRE_LANG", raising=False)
    import server
    monkeypatch.setattr(server, "config", {"buckets_dir": str(tmp_path)}, raising=False)
    return server


@pytest.mark.asyncio
async def test_failed_overwrite_keeps_the_old_file(srv, tmp_path, monkeypatch):
    await srv._fz_save("交接.md", "旧内容", False)

    def boom(*_a):
        raise OSError("磁盘满")
    monkeypatch.setattr("utils.os.replace", boom)
    out = await srv._fz_save("交接.md", "新内容", False)
    monkeypatch.undo()
    assert "OB-FZ04" in out
    folder = tmp_path / "files"
    assert (folder / "交接.md").read_text(encoding="utf-8") == "旧内容"
    assert not list(folder.glob("*.tmp"))


@pytest.mark.asyncio
async def test_unreadable_portrait_is_never_overwritten(srv, tmp_path):
    folder = tmp_path / "portrait"
    folder.mkdir()
    for name in ("portrait.json", "facts.json"):
        (folder / name).write_text('{"persona": 坏了一半', encoding="utf-8")
    outs = [
        await srv._pt_update("persona", "midterm", "新的一层"),
        await srv._pt_propose("user", "likes", "Moscato", "原话", 0.9),
        await srv._pt_state(),
    ]
    assert all("OB-PT07" in out for out in outs)
    for name in ("portrait.json", "facts.json"):
        assert (folder / name).read_text(encoding="utf-8") == '{"persona": 坏了一半'


@pytest.mark.asyncio
async def test_portrait_page_does_not_overwrite_either(tmp_path, monkeypatch):
    from web import portrait_api as api
    routes = {}

    class Mcp:
        def custom_route(self, path, methods):
            return lambda fn: routes.setdefault((methods[0], path), fn)

    class Req:
        query_params = {"id": "x", "action": "approve"}

        async def body(self):
            return json.dumps({"target": "persona", "tier": "stable", "content": "新"}).encode()
    monkeypatch.setattr(api.sh, "_require_auth", lambda _r: None)
    monkeypatch.setattr(api.sh, "config", {"buckets_dir": str(tmp_path)}, raising=False)
    folder = tmp_path / "portrait"
    folder.mkdir()
    for name in ("portrait.json", "facts.json"):
        (folder / name).write_text("坏", encoding="utf-8")
    api.register(Mcp())
    for key in (("GET", "/api/portrait/state"), ("POST", "/api/portrait/update"), ("POST", "/api/portrait/fact")):
        assert (await routes[key](Req())).status_code == 500
    assert {(folder / n).read_text(encoding="utf-8") for n in ("portrait.json", "facts.json")} == {"坏"}


@pytest.mark.asyncio
async def test_dream_keep_says_when_the_book_missed_it(srv, tmp_path, monkeypatch):
    import dream_engine as de
    date = (datetime.now() - timedelta(days=1)).date().isoformat()
    path = de.dream_book_path(str(tmp_path), date)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(fm.dumps(fm.Post("梦", date=date, keep_status="fresh")))

    def boom(*_a, **_k):
        raise OSError("不可写")
    monkeypatch.setattr(de, "append_kept_dream_to_file", boom)
    out = await srv._dream_keep_impl(date)
    assert "已保留" in out and "没写上" in out
    assert fm.load(path)["keep_status"] == "kept"
