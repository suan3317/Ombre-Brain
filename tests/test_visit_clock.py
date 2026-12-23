"""衰减修订 v1 段 1:来过的日子这口钟(G 验收表"钟"那几行)。"""
import asyncio
import json
import sqlite3
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))

import backfill_visit_days as backfill  # noqa: E402
import visit_clock as vc  # noqa: E402
from visit_clock import APPROX, CONFIRMED, LA, MANUAL, VisitClock, VisitClockError, visit_day  # noqa: E402
from web import _shared as sh  # noqa: E402
from web import files_api, letters, visits  # noqa: E402


@pytest.fixture
def clock(tmp_path):
    return VisitClock(str(tmp_path))


# ---------------------------------------------------------------- 划日

def test_day_is_cut_at_seven_in_los_angeles():
    assert visit_day("2026-12-22T06:59:59") == date(2026, 12, 21)
    assert visit_day("2026-12-22T07:00:00") == date(2026, 12, 22)
    # 同一时刻换成 UTC 写,结果一样
    assert visit_day("2026-12-22T14:59:59Z") == date(2026, 12, 21)
    assert visit_day("2026-12-22T15:00:00+00:00") == date(2026, 12, 22)


@pytest.mark.parametrize("before,after,day", [
    # 春天拨快(3-08 凌晨 2 点):那天早上 7 点 = UTC 14:00
    ("2026-03-08T13:59:00+00:00", "2026-03-08T14:00:00+00:00", date(2026, 3, 8)),
    # 秋天拨慢(11-01 凌晨 2 点):那天早上 7 点 = UTC 15:00
    ("2026-11-01T14:59:00+00:00", "2026-11-01T15:00:00+00:00", date(2026, 11, 1)),
])
def test_daylight_saving_days_still_cut_at_seven(before, after, day):
    assert visit_day(before) == day - timedelta(days=1)
    assert visit_day(after) == day


# ---------------------------------------------------------------- 走钟

def test_empty_days_do_not_advance_and_ninety_messages_count_once(clock):
    clock.record_days(["2026-12-01"], CONFIRMED, "room")
    assert clock.days_after("2026-12-01T09:00:00") == 0
    for _ in range(90):
        clock.record_days(["2026-12-15"], CONFIRMED, "room")
    # 中间空了 13 天,只 +1
    assert clock.total() == 2
    assert clock.days_after("2026-12-01T09:00:00") == 1


def test_birth_day_itself_is_not_counted_before_or_after_she_speaks(clock):
    clock.record_days(["2026-12-10", "2026-12-12"], CONFIRMED, "room")
    assert clock.days_after("2026-12-10T08:00:00") == clock.days_after("2026-12-10T23:00:00") == 1
    # 12-11 早上 6 点还算 12-10
    assert clock.days_after("2026-12-11T06:00:00") == 1
    assert clock.days_after("2026-12-12T07:00:00") == 0


def test_houses_are_separate(tmp_path):
    a, b = VisitClock(str(tmp_path / "a")), VisitClock(str(tmp_path / "b"))
    a.record_days(["2026-12-10"], CONFIRMED, "room")
    assert (a.total(), b.total()) == (1, 0)


def test_manual_day_is_idempotent_and_takes_effect_on_old_buckets(clock):
    clock.record_days(["2026-12-20"], CONFIRMED, "room")
    born = "2026-12-01T10:00:00"
    assert clock.days_after(born) == 1
    assert clock.record_days(["2026-12-05"], MANUAL, "dashboard") == ["2026-12-05"]
    assert clock.record_days(["2026-12-05"], MANUAL, "dashboard") == []
    assert clock.days_after(born) == 2


def test_more_trusted_source_wins_and_never_the_other_way(clock):
    clock.record_days(["2026-12-05"], APPROX, "backfill")
    clock.record_days(["2026-12-05"], CONFIRMED, "room")
    clock.record_days(["2026-12-05"], APPROX, "backfill")
    clock.record_days(["2026-12-05"], MANUAL, "dashboard")
    summary = clock.summary()
    assert summary["total"] == 1 and summary["counts"] == {CONFIRMED: 1, MANUAL: 0, APPROX: 0}


def test_future_or_malformed_day_is_refused_and_nothing_is_written(clock):
    tomorrow = visit_day(datetime.now(timezone.utc)) + timedelta(days=1)
    for bad in ([tomorrow.isoformat()], ["2026-12-01", tomorrow.isoformat()], ["2026-02-30"], ["12/01"]):
        with pytest.raises(ValueError):
            clock.record_days(bad, CONFIRMED, "room")
    assert not Path(clock.path).exists()


def test_survives_restart_and_sees_other_process_writes(clock, tmp_path):
    clock.record_days(["2026-12-01"], CONFIRMED, "room")
    other = VisitClock(str(tmp_path))
    assert other.total() == 1
    other.record_days(["2026-12-02"], CONFIRMED, "backfill")
    assert clock.total() == 2


def test_broken_file_keeps_last_copy_and_is_never_zero_or_overwritten(clock, tmp_path):
    clock.record_days(["2026-12-01", "2026-12-02"], CONFIRMED, "room")
    Path(clock.path).write_text("{坏了", encoding="utf-8")
    assert clock.total() == 2
    with pytest.raises(VisitClockError):
        clock.record_days(["2026-12-03"], CONFIRMED, "room")
    assert Path(clock.path).read_text(encoding="utf-8") == "{坏了"
    with pytest.raises(VisitClockError):
        VisitClock(str(tmp_path)).total()
    assert clock.record_now("board") is False


def test_vanished_file_is_not_zero_days(clock):
    clock.record_days(["2026-12-01"], CONFIRMED, "room")
    Path(clock.path).unlink()
    assert clock.total() == 1
    with pytest.raises(VisitClockError):
        clock.record_days(["2026-12-03"], CONFIRMED, "room")


# ---------------------------------------------------------------- 接口

class FakeMCP:
    def __init__(self):
        self.routes = {}

    def custom_route(self, path, methods):
        def keep(fn):
            for method in methods:
                self.routes[(method, path)] = fn
            return fn
        return keep


class FakeRequest:
    def __init__(self, body=None, headers=None, query=None, raw=b""):
        self._body, self.headers, self.query_params, self._raw = body, headers or {}, query or {}, raw

    async def json(self):
        return self._body

    async def body(self):
        return self._raw


@pytest.fixture
def api(clock, tmp_path, monkeypatch):
    mcp = FakeMCP()
    for module in (visits, files_api, letters):
        module.register(mcp)

    async def create(**_kw):
        return "abc123abc123"

    async def update(*_a, **_kw):
        return True

    monkeypatch.setattr(sh, "bucket_mgr", SimpleNamespace(visit_clock=clock, create=create, update=update))
    monkeypatch.setattr(sh, "config", {"buckets_dir": str(tmp_path)})
    monkeypatch.setattr(sh, "_require_auth", lambda _r: None)
    monkeypatch.setattr(visits, "_bearer_ok", lambda r: r.headers.get("authorization") == "Bearer good")

    def call(method, path, **kw):
        response = asyncio.run(mcp.routes[(method, path)](FakeRequest(**kw)))
        return response.status_code, json.loads(response.body)
    return call


GOOD = {"authorization": "Bearer good"}


def test_report_needs_the_room_token(api, clock):
    body = {"days": ["2026-12-01"], "via": "room"}
    assert api("POST", "/api/visits", body=body)[0] == 401
    assert api("POST", "/api/visits", body=body, headers=GOOD) == (200, {"ok": True, "added": ["2026-12-01"]})
    assert api("POST", "/api/visits", body=body, headers=GOOD) == (200, {"ok": True, "added": []})
    assert clock.total() == 1


@pytest.mark.parametrize("body", [
    {"days": [], "via": "room"}, {"days": "2026-12-01", "via": "room"},
    {"days": ["2026-12-01"], "via": "dream"}, {"days": ["2026-12-01"]}, {"days": ["2999-01-01"], "via": "room"},
])
def test_report_refuses_bad_bodies(api, clock, body):
    assert api("POST", "/api/visits", body=body, headers=GOOD)[0] == 400
    assert clock.total() == 0


def test_dashboard_manual_day_and_summary(api):
    status, body = api("POST", "/api/visits/manual", body={"date": "2026-12-03"})
    assert status == 200 and body["added"] is True and body["summary"]["counts"][MANUAL] == 1
    assert api("POST", "/api/visits/manual", body={"date": "2026-12-03"})[1]["added"] is False
    assert api("POST", "/api/visits/manual", body={"date": ""})[0] == 400
    assert api("GET", "/api/visits")[1]["recent"][0]["day"] == "2026-12-03"


def test_board_counts_only_her_signature(api, clock):
    assert api("POST", "/api/files/board", query={"author": "Flint"}, raw="回信".encode())[0] == 200
    assert clock.total() == 0
    assert api("POST", "/api/files/board", query={"author": "Silv"}, raw="来了".encode())[0] == 200
    assert clock.total() == 1


def test_dashboard_letter_counts_only_her_own(api, clock):
    assert api("POST", "/api/letter", body={"author": "ai", "content": "代存"})[0] == 200
    assert clock.total() == 0
    assert api("POST", "/api/letter", body={"author": "user", "content": "我写的"})[0] == 200
    assert clock.total() == 1


def test_clock_failure_never_breaks_her_message(api, clock):
    Path(clock.path).write_text("坏", encoding="utf-8")
    assert api("POST", "/api/files/board", query={"author": "Silv"}, raw="字".encode())[0] == 200
    assert api("GET", "/api/visits")[0] == 503


# ---------------------------------------------------------------- 不影响排序、不加工具

def test_undo_only_takes_back_manual_days(clock):
    clock.record_days(["2026-12-01"], CONFIRMED, "room")
    clock.record_days(["2026-12-02"], APPROX, "backfill")
    clock.record_days(["2026-12-02", "2026-12-03"], MANUAL, "dashboard")  # 02 盖在近似上
    assert clock.summary()["manual"] == ["2026-12-03", "2026-12-02"]
    assert not clock.undo_manual("2026-12-01")   # 确证的撤不动
    assert not clock.undo_manual("2026-12-05")   # 没有的
    assert clock.undo_manual("2026-12-03") and clock.undo_manual("2026-12-02")
    fresh = VisitClock(str(Path(clock.path).parent))
    assert fresh.summary()["counts"] == {CONFIRMED: 1, APPROX: 1, MANUAL: 0}, "近似那行还得还回去"
    assert not clock.undo_manual("2026-12-02")   # 还回去的近似也撤不动


# ---------------------------------------------------------------- 回填

def _jsonl(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")


@pytest.fixture
def house(tmp_path):
    root = tmp_path / "house"
    _jsonl(root / "_ledger" / "events.jsonl", [
        {"recorded_at": "2026-07-10T20:00:00+00:00", "event_type": "TraceCreated", "payload": {"source_tool": "hold"}},
        {"recorded_at": "2026-07-11T20:00:00+00:00", "event_type": "TraceCreated", "payload": {"source_tool": "dream"}},
        {"recorded_at": "2026-07-12T20:00:00+00:00", "event_type": "TraceUpdated", "payload": {"source_tool": "hold"}},
        {"recorded_at": "2026-12-05T20:00:00+00:00", "event_type": "TraceCreated", "payload": {"source_tool": "grow"}},
    ])
    _jsonl(root / "_ledger" / "citations.jsonl", [
        {"recorded_at": "2026-07-14T20:00:00+00:00", "event_type": "StrongSignal", "payload": {"kind": "meaning_append"}},
        {"recorded_at": "2026-07-15T20:00:00+00:00", "event_type": "StrongSignal", "payload": {"kind": "citation_credit"}},
    ])
    for i, created in enumerate(["2026-07-03T12:00:00", "2026-07-05T12:00:00", "2026-07-20T12:00:00"]):
        path = root / "dynamic" / "x" / f"{i}.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"---\nid: b{i}\ncreated: '{created}'\n---\n正文\n", encoding="utf-8")
    return root


def test_backfill_rules(house):
    plan = backfill.build_plan(str(house), [], "2026-12-22", {"2026-07-05"})
    assert plan["approx"] == ["2026-07-03", "2026-07-10", "2026-07-14", "2026-12-05"]
    plan = backfill.build_plan(str(house), ["2026-12-01", "2026-12-05"], None, {"2026-07-05"})
    assert plan["approx"] == ["2026-07-03", "2026-07-10", "2026-07-14"] and plan["total"] == 5


def test_backfill_dry_run_writes_nothing_then_apply_is_repeatable(house, tmp_path, capsys):
    found = tmp_path / "found.json"
    found.write_text(json.dumps({"rio": ["2026-12-01"]}), encoding="utf-8")
    args = ["plan", "rio", "--buckets", str(house), "--confirmed", str(found), "--import-day", "2026-07-05"]
    backfill.main(args)
    assert not (house / vc.FILE_NAME).exists()
    # 回填前她已经来过一天(先发版、后回填):保留
    VisitClock(str(house)).record_days(["2026-12-02"], CONFIRMED, "room")
    backfill.main(args + ["--apply"])
    backfill.main(args + ["--apply"])
    summary = VisitClock(str(house)).summary()
    assert summary["total"] == 5 and summary["counts"] == {CONFIRMED: 2, MANUAL: 0, APPROX: 3}
    assert "正文" not in capsys.readouterr().out


def test_confirmed_days_come_from_her_messages_in_owned_rooms(tmp_path):
    db = sqlite3.connect(tmp_path / "chat.db")
    db.executescript("CREATE TABLE conversations(conv_id TEXT, persona_id TEXT);"
                     "CREATE TABLE messages(conv_id TEXT, role TEXT, timestamp TEXT);"
                     "INSERT INTO conversations VALUES('a','rio'),('b',NULL);")
    db.executemany("INSERT INTO messages VALUES(?,?,?)", [
        ("a", "user", "2026-12-02T14:30:00+00:00"), ("a", "user", "2026-12-02T16:00:00"),
        ("a", "assistant", "2026-12-08T20:00:00+00:00"), ("b", "user", "2026-12-09T20:00:00+00:00"),
    ])
    db.commit()
    db.close()
    assert backfill.days_from_chat(str(tmp_path / "chat.db")) == {"rio": ["2026-12-01", "2026-12-02"]}


def test_los_angeles_zone_is_available():
    assert datetime(2026, 12, 22, tzinfo=LA).utcoffset() == timedelta(hours=-8)
