"""E-17(2026-12-14):Ombre 转发的 broadcast_read 加可选 channel,房间里能读安全日志。

不传 channel 时发给 Pinboard 的参数和以前一样只有 limit;传了就原样带过去(由 Pinboard 校验)。
"""
import asyncio

from tools import pinboard


def _capture(monkeypatch):
    seen = []

    async def fake(name, arguments):
        seen.append((name, arguments))
        return "ok"

    monkeypatch.setattr(pinboard, "_call_tool", fake)
    return seen


def test_default_request_unchanged(monkeypatch):
    seen = _capture(monkeypatch)
    asyncio.run(pinboard.broadcast_read_impl(20))
    assert seen == [("broadcast_read", {"limit": 20})]


def test_security_channel_passed_through(monkeypatch):
    seen = _capture(monkeypatch)
    asyncio.run(pinboard.broadcast_read_impl(5, "security"))
    assert seen == [("broadcast_read", {"limit": 5, "channel": "security"})]


def test_empty_channel_is_omitted(monkeypatch):
    seen = _capture(monkeypatch)
    asyncio.run(pinboard.broadcast_read_impl(5, ""))
    assert seen == [("broadcast_read", {"limit": 5})]
