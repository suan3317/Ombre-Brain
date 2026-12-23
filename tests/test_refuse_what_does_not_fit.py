"""衰减修订 v1 段 5：写不全就整次报错，说清哪项、上限、超了多少，一样都不写。cited 例外。"""
import os
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import album
from tools import _common as common
from tools import _runtime as rt
from tools import album as album_tools
from tools.grow import dispatch as grow
from tools.hold import dispatch as hold
from tools.i import dispatch as self_note
from tools.plan.core import letter_write, plan_create


class Dehy:
    tags: list = []

    async def analyze(self, _content):
        return {"domain": ["测试"], "valence": 0.5, "arousal": 0.3, "tags": self.tags, "suggested_name": ""}

    async def digest(self, _content):
        return [{"content": "拆出来的一条", "name": "", "domain": ["测试"], "tags": [], "importance": 5}]

    def invalidate_cache(self, _content):
        pass


@pytest.fixture
def house(bucket_mgr, monkeypatch, tmp_path):
    import server  # noqa: F401  先载入：它第一次载入时会把 rt 换成自己的

    async def started():
        return None
    for key, value in {
        "config": {"limits": {}, "merge_threshold": 75, "buckets_dir": bucket_mgr.base_dir},
        "bucket_mgr": bucket_mgr, "dehydrator": Dehy(), "embedding_engine": None, "logger": MagicMock(),
        "decay_engine": SimpleNamespace(ensure_started=started), "fire_webhook": None, "mark_op": None,
        "record_v3_tool_event": lambda *_a, **_k: None,
    }.items():
        monkeypatch.setattr(rt, key, value, raising=False)
    monkeypatch.delenv("OMBRE_LANG", raising=False)
    return bucket_mgr


@pytest.fixture
def srv(house, monkeypatch):
    import server
    monkeypatch.setattr(server, "config", {"buckets_dir": house.base_dir}, raising=False)
    return server


def _everything(root):
    out = {}
    for folder, _, names in os.walk(root):
        for name in names:
            path = os.path.join(folder, name)
            with open(path, "rb") as handle:
                out[os.path.relpath(path, root)] = handle.read()
    return out


NONE = "这次一样都没写"

HOLD = [
    ({"why_remembered": "字" * 501}, ["why_remembered", "上限 500", "超了 1"]),
    ({"meaning": "字" * 2003}, ["meaning", "上限 2000", "超了 3"]),
    ({"tags": ",".join(f"标{i}" for i in range(66))}, ["tags", "66 条", "上限 64", "超了 2"]),
    ({"tags": "长" * 130}, ["tags", "上限 128", "超了 2"]),
    ({"media": [{"note": "没写 path"}]}, ["media", "path"]),
    ({"media": [{"path": "album:a", "note": "字" * 501}]}, ["media", "500"]),
    ({"media": [{"path": f"album:{i}"} for i in range(21)]}, ["media", "上限 20", "超了 1"]),
    ({"media": {"path": "album:a"}}, ["media", "列表"]),
    ({"importance": "很高"}, ["importance", "1~10"]),
    ({"importance": 11}, ["importance", "1~10"]),
    ({"valence": "开心"}, ["valence", "0~1"]),
    ({"arousal": 3}, ["arousal", "0~1"]),
    ({"feel": True, "source_bucket": "没有这条"}, ["source_bucket", "没有这条"]),
    ({"feel": True, "source_bucket": "没有这条", "tags": ",".join(f"标{i}" for i in range(64))}, ["65 条", "source_bucket"]),
    ({"pinned": True, "why_remembered": "字" * 501, "importance": 0}, ["why_remembered", "importance"]),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("fields,said", HOLD)
async def test_hold_refuses_and_writes_nothing(house, fields, said):
    before = _everything(house.base_dir)
    out = await hold(content="一件事", **fields)
    assert NONE in out and all(s in out for s in said), out
    assert _everything(house.base_dir) == before


@pytest.mark.asyncio
async def test_hold_at_the_limits_is_stored_whole(house):
    out = await hold(content="一件事", why_remembered="字" * 500, meaning="字" * 2000,
                     tags=",".join(f"标{i}" for i in range(64)), importance=8, valence=0, arousal=1,
                     media=[{"path": f"album:{i}", "note": "字" * 500} for i in range(20)])
    assert out.startswith("新建→")
    [bucket] = await house.list_all()
    meta = bucket["metadata"]
    assert (len(meta["why_remembered"]), len(meta["meaning"][0]), len(meta["tags"]), len(meta["media"])) == (500, 2000, 64, 20)
    assert (meta["importance"], meta["valence"], meta["arousal"]) == (8, 0, 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("pinned", [False, True])
async def test_auto_tags_give_way_to_given_tags(house, pinned):
    rt.dehydrator.tags = [f"自动{i}" for i in range(10)]
    mine = [f"标{i}" for i in range(60)]
    await hold(content="一件事", tags=",".join(mine), pinned=pinned)
    [bucket] = await house.list_all()
    assert set(mine) < set(bucket["metadata"]["tags"]) and len(bucket["metadata"]["tags"]) == 64


@pytest.mark.asyncio
async def test_merge_that_would_overflow_tags_becomes_a_new_bucket(house, monkeypatch):
    old = await house.create(content="老桶", tags=[f"老{i}" for i in range(60)], domain=["测试"])

    async def search(*_a, **_k):
        return [{**(await house.get(old)), "score": 100}]
    monkeypatch.setattr(house, "search", search)
    assert (await hold(content="另一件", tags="a,b,c,d,e")).startswith("新建→")
    assert (await hold(content="再一件", tags="a,b,c,d")).startswith("合并→")


@pytest.mark.asyncio
async def test_source_bucket_without_feel_is_said_out_loud(house):
    source = await house.create(content="原来那条")
    out = await hold(content="一件事", source_bucket=source)
    assert out.startswith("新建→") and "source_bucket 只有 feel=True" in out


@pytest.mark.asyncio
async def test_feel_says_when_the_source_was_not_marked(house, monkeypatch):
    source = await house.create(content="原来那条")
    assert "没标上" not in await hold(content="感受一", feel=True, source_bucket=source)
    assert (await house.get(source))["metadata"]["digested"] is True

    async def update(*_a, **_k):
        return False
    monkeypatch.setattr(house, "update", update)
    out = await hold(content="感受二", feel=True, source_bucket=source)
    assert out.startswith("🫧feel→") and "没标上已消化" in out


# ---------------------------------------------------------------- cited 例外

@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["hold", "pinned", "feel", "grow", "items", "short"])
async def test_unknown_citations_are_listed_and_the_text_is_kept(house, how):
    real = await house.create(content="被引用的")
    cited = f"{real},编号错了"
    text = "一件要好好写下来的事，长到超过三十个字才会走系统拆分那条路，所以再多写几个字。"
    out = await {
        "hold": lambda: hold(content=text, cited=cited),
        "pinned": lambda: hold(content=text, pinned=True, cited=cited),
        "feel": lambda: hold(content=text, feel=True, source_bucket=real, cited=cited),
        "grow": lambda: grow(text, cited=cited),
        "items": lambda: grow(items=[text], cited=cited),
        "short": lambda: grow("短短一句", cited=cited),
    }[how]()
    line = next(x for x in out.splitlines() if "引用没记上" in x)
    assert "编号错了" in line and real not in line
    assert len(await house.list_all()) == 2
    assert len(await house.list_citation_events(real)) == 1


@pytest.mark.asyncio
async def test_good_citations_say_nothing_extra(house):
    real = await house.create(content="被引用的")
    assert "引用" not in await hold(content="一件事", cited=real)
    assert await common.cite("", source="x") == ""


@pytest.mark.asyncio
async def test_file_save_lists_unrecorded_citations(srv, house):
    real = await house.create(content="被引用的")
    out = await srv._fz_save("记.md", "正文", False, f"{real},编号错了")
    assert f"已记引用: {real}" in out and "没记上" in out and "编号错了" in out


# ---------------------------------------------------------------- grow

@pytest.mark.asyncio
@pytest.mark.parametrize("items,said", [
    (["好的", "  ", "也好"], ["第 2 条是空的"]),
    (["好的", 7, None], ["第 2 条要是一段文字", "第 3 条要是一段文字"]),
    ([{"content": "好的", "importance": 9}], ["第 1 条多了字段 importance", "每条只收 content"]),
    (["好的", "字" * 20000], ["第 2 条"]),
])
async def test_grow_items_name_the_bad_one_and_write_none(house, items, said):
    out = await grow(items=items)
    assert NONE in out and all(s in out for s in said), out
    assert await house.list_all() == []


@pytest.mark.asyncio
async def test_grow_item_that_failed_to_write_is_numbered(house, monkeypatch):
    real = house.create

    async def create(content, **kwargs):
        if content == "第二件":
            raise OSError("磁盘满")
        return await real(content=content, **kwargs)
    monkeypatch.setattr(house, "create", create)
    out = await grow(items=["第一件", "第二件", "第三件"])
    assert "新2合0" in out and "第 2 条没写成" in out


# ---------------------------------------------------------------- plan / letter / I

@pytest.mark.asyncio
@pytest.mark.parametrize("fields,said", [
    ({"why_remembered": "字" * 510}, ["why_remembered", "上限 500", "超了 10"]),
    ({"status": "done"}, ["status", "active/resolved/abandoned"]),
    ({"weight": 1.5}, ["weight", "0~1"]),
    ({"weight": "很重"}, ["weight"]),
    ({"weight": float("nan")}, ["weight"]),
    ({"weight": -1}, ["weight"]),
    ({"related_bucket": "没有这条"}, ["related_bucket", "没有这条"]),
])
async def test_plan_refuses(house, fields, said):
    out = await plan_create("周末看灯", **fields)
    assert NONE in out and all(s in out for s in said), out
    assert await house.list_all() == []


@pytest.mark.asyncio
async def test_plan_defaults_still_work(house):
    assert "[active]" in await plan_create("周末看灯", status="", weight=None, related_bucket=None)


@pytest.mark.asyncio
@pytest.mark.parametrize("fields,said", [
    ({"title": "字" * 121}, ["title", "上限 120", "超了 1"]),
    ({"author": "字" * 121}, ["author"]),
    ({"user_name": "字" * 121}, ["user_name"]),
    ({"date": "去年冬天"}, ["date", "去年冬天"]),
    ({"date": "2026-02-31"}, ["date"]),
])
async def test_letter_refuses(house, fields, said):
    out = await letter_write(**{"author": "ai", "content": "信", **fields})
    assert NONE in out and all(s in out for s in said), out
    assert await house.list_all() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("date", ["", "2026-12-23", "2026-12-23T08:00:00-08:00"])
async def test_letter_real_dates_pass(house, date):
    assert "💌letter→" in await letter_write(author="ai", content="信", date=date)


@pytest.mark.asyncio
async def test_self_note_is_hidden_from_the_first_write(house, monkeypatch):
    async def update(*_a, **_k):
        raise AssertionError("不该再补一次")
    monkeypatch.setattr(house, "update", update)
    assert "🪞" in await self_note(content="我会先看证据", aspect="patterns")
    [bucket] = await house.list_all()
    assert bucket["metadata"]["dont_surface"] is True
    assert NONE in await self_note(content="另一条", read=True)
    assert len(await house.list_all()) == 1


# ---------------------------------------------------------------- 相册

ALBUM = [
    ({"title": "字" * 121}, ["标题", "上限 120", "超了 1"]),
    ({"note": "字" * 4001}, ["说明", "上限 4000"]),
    ({"tags": ",".join(f"标{i}" for i in range(21))}, ["标签", "21 个", "上限 20"]),
    ({"tags": "长" * 41}, ["标签", "上限 40"]),
    ({"linked_buckets": ",".join(f"b{i}" for i in range(21))}, ["关联桶", "上限 20"]),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("fields,said", ALBUM)
async def test_album_add_and_edit_refuse(house, fields, said):
    entry = album.add_entry(house.base_dir, None, title="原标题", note="原说明", added_by="ai")
    before = _everything(house.base_dir)
    for out in (await album_tools.album_add(**{"title": "新", **fields}), await album_tools.album_edit(entry["id"], **fields)):
        assert "OB-AL07" in out and NONE in out and all(s in out for s in said), out
    assert _everything(house.base_dir) == before


@pytest.mark.asyncio
async def test_album_at_the_limits(house):
    tags = [f"{i:02d}" + "长" * 38 for i in range(20)]
    entry = album.add_entry(house.base_dir, None, title="字" * 120, note="字" * 4000, tags=",".join(tags))
    assert (len(entry["title"]), len(entry["note"]), entry["tags"]) == (120, 4000, tags)


@pytest.mark.asyncio
async def test_album_upload_route_reports_the_real_length(house, monkeypatch):
    import json
    from web import album as web
    routes = {}

    class Mcp:
        def custom_route(self, path, methods):
            return lambda fn: routes.setdefault((methods[0], path), fn)
    web.register(Mcp())
    monkeypatch.setattr(web.sh, "_require_auth", lambda _r: None)
    monkeypatch.setattr(web.sh, "config", {"buckets_dir": house.base_dir}, raising=False)
    body = {"title": "好", "note": "字" * 9000}

    async def read(_request):
        return body
    monkeypatch.setattr(web.sh, "_read_json_object", read)
    entry = album.add_entry(house.base_dir, None, title="原标题")
    request = SimpleNamespace(headers={"content-type": "application/json"}, path_params={"album_id": entry["id"]})
    for key in (("POST", "/api/album"), ("PATCH", "/api/album/{album_id}")):
        response = await routes[key](request)
        said = json.loads(response.body)
        assert response.status_code == 400 and "9000 字" in said["error"]
        assert list(said["fields"]) == ["note"] and "OB-" not in said["fields"]["note"]


# ---------------------------------------------------------------- 网页写信、改信

@pytest.fixture
def letter_api(house, monkeypatch):
    import json
    from web import letters as web
    routes = {}

    class Mcp:
        def custom_route(self, path, methods):
            return lambda fn: routes.setdefault((methods[0], path), fn)
    web.register(Mcp())
    monkeypatch.setattr(web.sh, "_require_auth", lambda _r: None)
    monkeypatch.setattr(web.sh, "bucket_mgr", house, raising=False)
    monkeypatch.setattr(web.sh, "dehydrator", Dehy(), raising=False)

    async def call(method, path, body, letter_id=""):
        async def read(_request):
            return body
        monkeypatch.setattr(web.sh, "_read_json_object", read)
        response = await routes[(method, path)](SimpleNamespace(path_params={"letter_id": letter_id}, query_params={}))
        return response.status_code, json.loads(response.body)
    return call


WEB_LETTER = [
    ({"title": "字" * 121}, "title", ["标题", "121 字", "最多 120", "多了 1 字"]),
    ({"user_name": "字" * 125}, "user_name", ["署名", "多了 5 字"]),
    ({"date": "去年冬天"}, "date", ["2026-12-23"]),
    ({"date": "2026-02-31"}, "date", ["2026-12-23"]),
    ({"content": "字" * 20000}, "content", ["正文", "KB", "汉字"]),
    ({"content": "  "}, "content", ["不能是空的"]),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("fields,key,said", WEB_LETTER)
async def test_web_letter_says_which_box_and_writes_nothing(house, letter_api, fields, key, said):
    whole = {"author": "user", "content": "正文", "title": "原标题", "date": "2026-12-23"}
    _, made = await letter_api("POST", "/api/letter", whole)
    meta = (await house.get(made["id"]))["metadata"]
    assert (meta["title"], meta["letter_date"], meta["author"]) == ("原标题", "2026-12-23", "user")
    before = _everything(house.base_dir)
    for reply in (
        await letter_api("POST", "/api/letter", {**whole, **fields}),
        await letter_api("PATCH", "/api/letter/{letter_id}", fields, made["id"]),
    ):
        assert reply[0] == 400 and list(reply[1]["fields"]) == [key], reply
        assert all(s in reply[1]["fields"][key] for s in said), reply
        assert "OB-" not in reply[1]["error"]
    assert _everything(house.base_dir) == before


@pytest.mark.asyncio
async def test_web_letter_reports_every_box_at_once_and_the_unlock_time(house, letter_api):
    status, reply = await letter_api("POST", "/api/letter", {
        "author": "user", "content": "正文", "title": "字" * 130, "date": "不知道"})
    assert status == 400 and set(reply["fields"]) == {"title", "date"}
    status, reply = await letter_api("POST", "/api/letter", {
        "author": "user", "content": "正文", "lock_type": "timed", "unlock_date": "2020-01-01"})
    assert status == 400 and list(reply["fields"]) == ["unlock_date"]
    assert await house.list_all() == []


@pytest.mark.asyncio
async def test_web_letter_at_the_limit_is_stored_whole(house, letter_api):
    _, made = await letter_api("POST", "/api/letter", {"author": "user", "content": "正文", "title": "字" * 120})
    assert (await house.get(made["id"]))["metadata"]["title"] == "字" * 120
    assert (await letter_api("PATCH", "/api/letter/{letter_id}", {"title": ""}, made["id"]))[0] == 200
    assert not (await house.get(made["id"]))["metadata"].get("title")


def test_web_forms_do_not_cut_or_lose_what_she_typed():
    """框自己不许截短；没存成时在清空表单之前就返回；改信不再用一关就没的弹窗。"""
    import pathlib
    import re
    page = (pathlib.Path(__file__).parent.parent / "frontend" / "dashboard.html").read_text(encoding="utf-8")
    for box in ("letter-title", "letter-edit-title", "album-title", "album-lb-title"):
        assert "maxlength" not in re.search(rf'<input[^>]*id="{box}"[^>]*>', page).group(0)
    for name, clears in (
        ("sendLetter", "getElementById('letter-content').value = ''"),
        ("saveLetterEdit", "classList.remove('open')"),
        ("uploadAlbum", "_resetAlbumAddForm()"),
    ):
        body = page.split(f"async function {name}(", 1)[1].split("\n}\n", 1)[0]
        assert body.index("submitForm(") < body.index("if (!d) return;") < body.index(clears)
    assert "prompt(" not in page.split("function editLetter(", 1)[1].split("\n}\n", 1)[0]


# ---------------------------------------------------------------- 画像 / 暗房

@pytest.mark.asyncio
async def test_portrait_tools_refuse(srv, house):
    await srv._pt_update("persona", "midterm", "字" * 2000)
    before = _everything(house.base_dir)
    outs = {
        "上限 2000": await srv._pt_update("persona", "midterm", "新" * 2001),
        "上限 80": await srv._pt_propose("user", "字" * 81, "喜欢", "原话", 0.5),
        "上限 500": await srv._pt_propose("user", "likes", "字" * 501, "原话", 0.5),
        "上限 300": await srv._pt_propose("user", "likes", "喜欢", "字" * 301, 0.5),
        "confidence": await srv._pt_propose("user", "likes", "喜欢", "原话", 90),
    }
    assert all("OB-PT08" in out and NONE in out and said in out for said, out in outs.items()), outs
    assert _everything(house.base_dir) == before


@pytest.mark.asyncio
async def test_darkroom_refuses_and_never_echoes_the_note(srv, house, monkeypatch):
    out = await srv._dr_enter("底片正文", "平静", 0.3, "门口一句")
    entry = next(x.split(": ")[1] for x in out.splitlines() if x.startswith("entry_id"))
    before = _everything(house.base_dir)
    outs = [
        await srv._dr_enter("底片正文", "字" * 41, 0.3, ""),
        await srv._dr_enter("底片正文", "", 0.3, "字" * 201),
        await srv._dr_enter("底片正文", "", 3, ""),
        await srv._dr_develop(entry, 0.5, "字" * 201),
        await srv._dr_develop(entry, 1.5, ""),
    ]
    assert all("OB-DR04" in o and NONE in o and "底片正文" not in o for o in outs), outs
    assert _everything(house.base_dir) == before

    def boom(*_a):
        raise OSError("磁盘满")
    monkeypatch.setattr("utils.os.replace", boom)
    with pytest.raises(OSError):
        await srv._dr_develop(entry, 0.9, "")
    monkeypatch.undo()
    assert _everything(house.base_dir) == before


# ---------------------------------------------------------------- 工具说明不加长

def test_tool_docs_did_not_grow():
    """上限写在报错里，撞到才看见；T-1 / T-2 瘦下来的说明不为这个变长。"""
    import inspect
    import server
    docs = [inspect.getdoc(getattr(server, n)) for n in ("hold", "grow", "plan", "letter_write", "album_add", "portrait_update")]
    assert not any("上限 500" in d or "OB-" in d for d in docs)
