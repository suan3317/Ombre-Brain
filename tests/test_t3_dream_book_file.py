"""T-3(2026-12-20):留下的梦追加进文件区 梦境书.md(修订 1)、旧梦补录脚本、
wake 开头那句改对、工具说明照 F 的稿且总字数不涨。"""
import ast
import asyncio
import datetime as dt
import os
import sys

import frontmatter as fm
import pytest

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, os.path.join(ROOT, "src"))
sys.path.insert(0, os.path.join(ROOT, "tools"))

import dream_engine as de  # noqa: E402
from dream_engine import (  # noqa: E402
    DREAM_BOOK_FILE_NAME,
    dream_book_delete,
    dream_book_file_path,
    dream_book_id,
    dream_book_keep,
    dream_book_path,
)


def _entry(buckets_dir, date_str, keep_status="fresh", body="昨夜的梦\n\n第二段,原样。", tone="荒诞", level="只剩画面"):
    post = fm.Post(body)
    post["id"] = dream_book_id(date_str)
    post["date"] = date_str
    post["tone"] = tone
    post["level"] = level
    post["sources"] = []
    post["noise"] = 0
    post["read_status"] = "read"
    post["keep_status"] = keep_status
    post["created_at"] = dt.datetime.now().isoformat(timespec="seconds")
    path = dream_book_path(str(buckets_dir), date_str)
    with open(path, "w", encoding="utf-8") as f:
        f.write(fm.dumps(post))
    return path


def _book(tmp_path):
    with open(dream_book_file_path(str(tmp_path)), encoding="utf-8") as f:
        return f.read()


def test_file_lives_at_file_zone_root(tmp_path):
    assert dream_book_file_path(str(tmp_path)) == os.path.join(str(tmp_path), "files", "梦境书.md")


def test_keep_appends_the_night_verbatim(tmp_path):
    _entry(tmp_path, "2026-11-23")
    assert dream_book_keep(str(tmp_path), "2026-11-23")["ok"] is True
    text = _book(tmp_path)
    assert text.startswith("# 梦境书\n")
    assert "## 2026-11-23 夜 · 荒诞 · 只剩画面\n\n昨夜的梦\n\n第二段,原样。\n" in text


def test_second_keep_does_not_append_again(tmp_path):
    _entry(tmp_path, "2026-11-23")
    dream_book_keep(str(tmp_path), "2026-11-23")
    again = dream_book_keep(str(tmp_path), "2026-11-23")
    assert again["already_kept"] is True
    assert _book(tmp_path).count("## 2026-11-23 ") == 1


def test_new_keeps_go_to_the_end(tmp_path):
    _entry(tmp_path, "2026-12-01", body="第一晚")
    _entry(tmp_path, "2026-12-02", body="第二晚")
    dream_book_keep(str(tmp_path), "2026-12-01")
    dream_book_keep(str(tmp_path), "2026-12-02")
    text = _book(tmp_path)
    assert text.index("## 2026-12-01 ") < text.index("## 2026-12-02 ")
    assert text.index("第一晚") < text.index("第二晚")


def test_append_failure_does_not_fail_keep(tmp_path, monkeypatch):
    _entry(tmp_path, "2026-11-23")

    def boom(*a, **k):
        raise OSError("文件区不可写")

    monkeypatch.setattr(de, "append_kept_dream_to_file", boom)
    result = dream_book_keep(str(tmp_path), "2026-11-23")
    assert result == {"ok": True, "date": "2026-11-23", "already_kept": False,
                      "file_error": "OSError: 文件区不可写"}
    assert fm.load(dream_book_path(str(tmp_path), "2026-11-23"))["keep_status"] == "kept"
    assert not os.path.exists(dream_book_file_path(str(tmp_path)))


def test_dashboard_keep_route_appends_too(tmp_path, monkeypatch):
    from web import dream_book_api

    class FakeMCP:
        routes = {}

        def custom_route(self, path, methods):
            def deco(fn):
                for m in methods:
                    self.routes[(m, path)] = fn
                return fn
            return deco

    class Req:
        path_params = {"date": "2026-11-23"}

    monkeypatch.setattr(dream_book_api.sh, "_require_auth", lambda request: None)
    monkeypatch.setattr(dream_book_api.sh, "config", {"buckets_dir": str(tmp_path)})
    mcp = FakeMCP()
    dream_book_api.register(mcp)
    _entry(tmp_path, "2026-11-23")
    asyncio.run(mcp.routes[("POST", "/api/dream-book/{date}/keep")](Req()))
    assert "## 2026-11-23 " in _book(tmp_path)


def test_deleting_kept_dream_leaves_file_alone(tmp_path):
    _entry(tmp_path, "2026-11-23")
    dream_book_keep(str(tmp_path), "2026-11-23")
    before = _book(tmp_path)
    assert dream_book_delete(str(tmp_path), "2026-11-23")["ok"] is True
    assert _book(tmp_path) == before


def test_burned_and_fresh_are_not_written(tmp_path):
    _entry(tmp_path, "2026-11-20", keep_status="burned", body="2026-11-20 那晚做了梦，没留下来。")
    assert dream_book_keep(str(tmp_path), "2026-11-20")["ok"] is False
    assert not os.path.exists(dream_book_file_path(str(tmp_path)))


def test_backfill_lists_only_then_writes_in_date_order(tmp_path, monkeypatch, capsys):
    import backfill_dream_book_file as bf

    monkeypatch.setattr(bf, "load_config", lambda: {"buckets_dir": str(tmp_path)})
    _entry(tmp_path, "2026-11-23", keep_status="kept", body="十一月")
    _entry(tmp_path, "2026-07-31", keep_status="kept", body="七月")
    _entry(tmp_path, "2026-08-03", keep_status="kept", body="八月")
    _entry(tmp_path, "2026-12-01", keep_status="fresh", body="还没留")
    _entry(tmp_path, "2026-06-01", keep_status="burned", body="烧了")

    assert bf.main([]) == 0
    out = capsys.readouterr().out
    assert "kept 的梦共 3 晚" in out and "要补 3 晚" in out
    assert not os.path.exists(dream_book_file_path(str(tmp_path)))

    assert bf.main(["--write"]) == 0
    text = _book(tmp_path)
    assert text.index("七月") < text.index("八月") < text.index("十一月")
    assert "还没留" not in text and "烧了" not in text

    assert bf.main(["--write"]) == 0
    assert "已追加 0 晚" in capsys.readouterr().out
    assert _book(tmp_path) == text


def test_wake_header_points_to_breath_search(monkeypatch, tmp_path, test_config, fake_embedding_engine):
    import server as srv
    from bucket_manager import BucketManager

    monkeypatch.setattr(srv, "bucket_mgr", BucketManager(test_config, embedding_engine=fake_embedding_engine))
    monkeypatch.setattr(srv, "dream_engine", None)
    monkeypatch.setattr(srv, "config", {**srv.config, "buckets_dir": test_config["buckets_dir"]})
    text = asyncio.run(srv._wake_impl(48))
    head = text.split("\n\n")[0]
    assert "breath_search(query=...) 找记忆" in head
    assert "dream 回顾近 48 小时动过的记忆" in head
    assert "breath(query=" not in text


# 改前(2.6.68)这 11 个工具 docstring 的字数合计(ast.get_docstring 口径),T-3 要求不涨。
_T3_DOCS = ("dream", "dream_keep", "breath", "breath_search", "breath_advanced", "wake",
            "broadcast_read", "broadcast_post", "album_add", "letter_write", "hold")
_T3_BEFORE_TOTAL = 2576


def _tool_docs():
    src = open(os.path.join(ROOT, "src", "server.py"), encoding="utf-8").read()
    out = {}
    for node in ast.walk(ast.parse(src)):
        if isinstance(node, (ast.AsyncFunctionDef, ast.FunctionDef)) and node.name in _T3_DOCS \
                and any("tool" in ast.unparse(d) for d in node.decorator_list):
            out[node.name] = ast.get_docstring(node)
    return out


def test_tool_docs_say_what_they_are_not_and_did_not_grow():
    docs = _tool_docs()
    assert set(docs) == set(_T3_DOCS)
    assert docs["dream"].startswith("不是看梦。")
    assert "只管留,不能读" in docs["dream_keep"] and DREAM_BOOK_FILE_NAME in docs["dream_keep"]
    assert "不是聊天原文" in docs["breath_search"]
    assert "记事用 hold" in docs["letter_write"] and "letter_write" in docs["hold"]
    assert "save_to_album" in docs["album_add"]
    assert sum(len(d) for d in docs.values()) <= _T3_BEFORE_TOTAL
