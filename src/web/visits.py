"""
========================================
web/visits.py — "来过的日子":报到、补记、看钟
========================================

- POST /api/visits         chatnest 报"她今天来过这家"。鉴权 = 房间连 Ombre 的同一把
                           Bearer token(同 /api/album/ingest),不新增密钥。
- GET  /api/visits         后台看这家的钟:一共几天、各来源几天、最近几天。
- POST /api/visits/manual  后台"补记一天",只收日期(给官端用)。
- POST /api/visits/manual/undo  撤回一天补记,只撤得动来源是"补记"的。

不是 MCP 工具,住户的工具调用走不到这里。规则见 visit_clock.py。
对外暴露:register(mcp)。
========================================
"""

from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from visit_clock import CONFIRMED, MANUAL, VisitClockError

from . import _shared as sh
from .album import _ingest_authorized as _bearer_ok

_REPORT_VIA = ("room", "notebook")
_MAX_DAYS_PER_REPORT = 60


def _bad(message: str, status: int = 400) -> Response:
    return JSONResponse({"error": message}, status_code=status)


def register(mcp) -> None:

    @mcp.custom_route("/api/visits", methods=["POST"])
    async def visits_report(request: Request) -> Response:
        if not _bearer_ok(request):
            return _bad("Unauthorized", 401)
        try:
            body = await sh._read_json_object(request)
        except Exception:
            return _bad("invalid JSON")
        days, via = body.get("days"), body.get("via")
        if not isinstance(days, list) or not 0 < len(days) <= _MAX_DAYS_PER_REPORT:
            return _bad("days 要是一串日期")
        if via not in _REPORT_VIA:
            return _bad("via 不认识")
        try:
            added = sh.bucket_mgr.visit_clock.record_days([str(d) for d in days], CONFIRMED, via)
        except ValueError as exc:
            return _bad(str(exc))
        except VisitClockError as exc:
            return _bad(str(exc), 503)
        return JSONResponse({"ok": True, "added": added})

    @mcp.custom_route("/api/visits", methods=["GET"])
    async def visits_summary(request: Request) -> Response:
        err = sh._require_auth(request)
        if err:
            return err
        try:
            return JSONResponse(sh.bucket_mgr.visit_clock.summary())
        except VisitClockError as exc:
            return _bad(str(exc), 503)

    @mcp.custom_route("/api/visits/manual", methods=["POST"])
    async def visits_manual(request: Request) -> Response:
        err = sh._require_auth(request)
        if err:
            return err
        try:
            body = await sh._read_json_object(request)
        except Exception:
            return _bad("invalid JSON")
        clock = sh.bucket_mgr.visit_clock
        try:
            added = clock.record_days([str(body.get("date") or "")], MANUAL, "dashboard")
            return JSONResponse({"ok": True, "added": bool(added), "summary": clock.summary()})
        except ValueError as exc:
            return _bad(str(exc))
        except VisitClockError as exc:
            return _bad(str(exc), 503)

    @mcp.custom_route("/api/visits/manual/undo", methods=["POST"])
    async def visits_manual_undo(request: Request) -> Response:
        err = sh._require_auth(request)
        if err:
            return err
        try:
            body = await sh._read_json_object(request)
        except Exception:
            return _bad("invalid JSON")
        clock = sh.bucket_mgr.visit_clock
        try:
            if not clock.undo_manual(str(body.get("date") or "")):
                return _bad("这天不是补记的,撤不了", 409)
            return JSONResponse({"ok": True, "summary": clock.summary()})
        except ValueError as exc:
            return _bad(str(exc))
        except VisitClockError as exc:
            return _bad(str(exc), 503)
