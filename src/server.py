"""
========================================
server.py — MCP 服务入口 + 启动装配
========================================

启动整个 Ombre Brain 进程：加载配置、创建 BucketManager / Dehydrator /
DecayEngine / EmbeddingEngine / ImportEngine，把它们注入 tools._runtime 与
web._shared，然后以 @mcp.tool() 注册薄封装（真正的实现在 src/tools/<工具>/ 下面）。

关键行为：
- 启动后暴露一批 MCP 工具：breath/breath_search/breath_advanced/hold/grow/
  trace/anchor/release/pulse/plan/letter_write/letter_lock_update/letter_read/dream/dream_keep/
  I/wake/file_*/darkroom_*/portrait_*/...(数量随功能增长，见各 @mcp.tool 定义，
  这行只列核心几个，不再维护精确总数)；每个入口
  ≤ 10 行，只负责转发。breath 拆成 breath()(0 参数)+breath_search(3 参数)+
  breath_advanced(9 参数) 三级，是因为 claude.ai 按需加载工具时会跳过参数
  复杂的工具，全塞一个 breath() 会导致它常年加载不上（见 issue #17）。
- Dashboard / HTTP 路由全部已拆分到 src/web/<域>.py（每个模块 register(mcp)），
  本文件仅在启动时调用 web.register_all(mcp) 装配；共享依赖见 web/_shared.py
- 仍保留在本文件：进程启动、引擎初始化、GitHub 后台同步循环、Webhook 推送、
  MCP Bearer 鉴权中间件、单连接器 /mcp 装配（启动入口处把 mcp_extra 工具回灌进 mcp）、uvicorn 拉起

不做什么（边界）：
- 不在这里写 hold/breath/dream 等业务逻辑（全在 tools/* 下）
- 不写 HTTP 路由处理（全在 web/* 下）；不写 LLM prompt（dehydrator 负责）
- 不直接读写桶文件（bucket_manager 负责）

对外暴露：mcp/mcp_extra 两个实例 + 15 个 @mcp*.tool() 函数；HTTP 路由在 src/web/*
========================================
"""

import os
import sys
import logging
import asyncio
import time
from typing import Optional, Awaitable
import httpx


# --- Ensure same-directory modules can be imported ---
# --- 确保同目录下的模块能被正确导入 ---
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from mcp.server.fastmcp import FastMCP

from bucket_manager import BucketManager, format_staleness_warning as _staleness_warning
from dehydrator import Dehydrator
from decay_engine import DecayEngine
from dream_engine import DreamEngine
from embedding_engine import EmbeddingEngine
from embedding_outbox import EmbeddingOutbox
from import_memory import ImportEngine
from migrate_engine import MigrateEngine
from utils import get_version, load_config, setup_logging, t as _tr

# --- iter 2.1：MCP 工具实现已按代码路径拆分到 tools/ 子包 ---
# 本文件只保留 MCP 注册 + 路由（HTTP custom_route）+ 共享辅助。
# 真正的工具逻辑在 tools/breath, tools/hold, tools/grow, tools/trace,
# tools/anchor, tools/plan, tools/dream 里，便于单独阅读和修改。
from tools import _runtime as _tools_runtime
from tools import calendar_reminder as _t_calendar_reminder
from tools import breath as _t_breath
from tools import hold as _t_hold
from tools import grow as _t_grow
from tools import trace as _t_trace
from tools.trace.changes import merge_changes as _merge_trace_changes, slim_schema as _slim_trace_schema
from tools import anchor as _t_anchor
from tools import plan as _t_plan
from tools import album as _t_album
from tools import dream as _t_dream
from tools import i as _t_i
from tools import x_read as _t_x
from tools._common import resolve_citations as _resolve_citations

# --- Load config & init logging / 加载配置 & 初始化日志 ---
config = load_config()
setup_logging(config.get("log_level", "INFO"))
logger = logging.getLogger("ombre_brain")

# --- Project version (read from <repo_root>/VERSION) / 项目版本号 ---
# get_version() 汇总读文件 + fallback 逻辑。
# 赋给双下划线变量 `__version__` 是 Python 社区约定俗成的模块版本字段名。
__version__ = get_version()
logger.info(f"Ombre Brain v{__version__}")

# --- iter 1.7 §A: legacy path migration check / 老路径迁移检测 ---
# 场景：1.6 早期使用者习惯在项目根跑 `python server.py`；1.7 重组后需要
# `python src/server.py`。这里只做「检测 + 提醒」，不做任何破坏性动作。
# load_config() 里 buckets_dir 默认仍是 <repo_root>/buckets，所以老数据不会丢。
#
# Python 小知识：
#   * 变量名以 `_` 开头是「模块内部」约定，不是语法强制
#   * for/else 这里没用，用了 break 提前退出
#   * `os.path.isdir(p) and any(...)` 是短路：前者 False 就不会跳 listdir
try:
    _bd = config.get("buckets_dir", "")
    if _bd and os.path.isdir(_bd):
        _has_data = False
        # 遍历各个桶目录，任何一个里（含域子目录）有 .md 文件就认定有数据。
        # 必须递归 os.walk：桶按域存在子目录里（permanent/<域>/x.md），
        # 只 os.listdir 顶层只会看到域文件夹、永远判定为空 → 误报 "fresh install"
        # （数据其实都在，breath 也读得到，纯粹是这条日志吓人）。
        for sub in ("permanent", "dynamic", "feel", "plans", "letters"):
            p = os.path.join(_bd, sub)
            if not os.path.isdir(p):
                continue
            if any(
                f.endswith(".md") and not f.startswith(".")
                for _root, _dirs, _files in os.walk(p)
                for f in _files
            ):
                _has_data = True
                break
        if _has_data:
            logger.info(f"[migration] existing buckets detected at {_bd} — zero data loss expected.")
        else:
            logger.info(f"[migration] {_bd} is empty — fresh install assumed.")
except Exception as _e:  # pragma: no cover - defensive / 防御性兑底
    # 启动期任何检测出错都不能阻止服务拉起，记个 warning 就过
    logger.warning(f"[migration] check skipped: {_e}")

# --- Runtime env vars (port + webhook) / 运行时环境变量 ---
# OMBRE_PORT: HTTP/SSE 监听端口，默认 18001
# Docker 部署：compose 显式设 OMBRE_PORT=8000 保持容器内 8000（不动 Cloudflare ingress），
# 由 host 端口映射 18001:8000 对外暴露 18001。裸机：直接监听 18001。
# 端口优先级：env OMBRE_PORT（Docker 由 Dockerfile 固定 8000）> config.yaml host_port
# （裸机前端可改、保存即写 config）> 默认 18001。Docker 下前端改 host_port 不影响容器内
# 监听（仍 8000），由 host 映射 OMBRE_HOST_PORT 决定对外端口（部署脚本读 config 注入）。
try:
    _port_raw = os.environ.get("OMBRE_PORT") or str(config.get("host_port") or "") or "18001"
    OMBRE_PORT = int(_port_raw)
except (ValueError, TypeError):
    logger.warning("端口配置不是合法整数，回退到 18001")
    OMBRE_PORT = 18001

# Docker needs an all-interface default; bare-metal deployments can restrict it
# with OMBRE_BIND_HOST=127.0.0.1.
_BIND_HOST = (os.environ.get("OMBRE_BIND_HOST") or "0.0.0.0").strip() or "0.0.0.0"  # nosec B104

# OMBRE_HOOK_URL: 在 breath/dream 被调用后推送事件到该 URL（POST JSON）。
# OMBRE_HOOK_SKIP: 设为 true/1/yes 跳过推送。详见 ENV_VARS.md。
# _fire_webhook 每次调用直接读 os.environ（不缓存模块常量）——这样 dashboard 的
# /api/env-config 改完（它会写 os.environ）即时生效，无需再回写模块全局，
# 也让该路由能干净地迁出到 web/config_api.py。


# ============================================================
# 调参面板 / Tunable constants
# ------------------------------------------------------------
# rule.md §①：禁裸魔法数字。这里集中所有会调的阁值。
# 与安全、鉴权、性能相关的参数不要在运行时乲变；如需调整请同步跑 pytest。
# ============================================================

# --- Webhook / HTTP 客户端超时 ---
_WEBHOOK_TIMEOUT_SECONDS = 5.0

# --- Dashboard 鉴权 / 会话 / 密码 / 日志&错误面板分页常量 已移至 web/_shared.py、web/system.py ---


async def _fire_webhook(event: str, payload: dict) -> None:
    """
    Fire-and-forget POST to OMBRE_HOOK_URL with the given event payload.
    Failures are logged at WARNING level only — never propagated to the caller.
    """
    hook_url = os.environ.get("OMBRE_HOOK_URL", "").strip()
    hook_skip = os.environ.get("OMBRE_HOOK_SKIP", "").strip().lower() in ("1", "true", "yes", "on")
    if hook_skip or not hook_url:
        return
    if not hook_url.startswith(("http://", "https://")):
        logger.warning(f"OMBRE_HOOK_URL rejected: only http/https allowed (got {hook_url[:40]!r})")
        return
    try:
        body = {
            "event": event,
            "timestamp": time.time(),
            "payload": payload,
        }
        async with httpx.AsyncClient(timeout=_WEBHOOK_TIMEOUT_SECONDS) as client:
            await client.post(hook_url, json=body)
    except Exception as e:
        logger.warning(f"Webhook push failed ({event} → {hook_url}): {e}")

# --- Initialize core components / 初始化核心组件 ---
# 统一错误码体系（必须在任何业务初始化之前 configure，确保 errors.jsonl 路径生效）
try:
    from errors import (
        configure_errors_path,
        OBStartupError,
        write_fatal_log,
        record_error,
        format_error,
        begin_warnings,
        pop_warnings,
        format_warnings_suffix,
    )
except ImportError:
    from .errors import (  # type: ignore
        configure_errors_path,
        OBStartupError,
        write_fatal_log,
        record_error,
        format_error,
        begin_warnings,
        pop_warnings,
        format_warnings_suffix,
    )
configure_errors_path(config.get("buckets_dir", "buckets"))

try:
    embedding_engine = EmbeddingEngine(config)            # Embedding engine first (BucketManager depends on it)
except OBStartupError as _ob_err:
    # OB-F001 已在 OBStartupError 内格式化好；写 fatal log 后退出
    logger.error(str(_ob_err))
    write_fatal_log(_ob_err.error_code, _ob_err.detail, buckets_dir=config.get("buckets_dir"))
    raise
except RuntimeError as _emb_err:
    # 兼容尚未迁移到 OBStartupError 的旧 raise（应该不再触发）
    logger.error(f"[STARTUP FAILED] {_emb_err}")
    raise SystemExit(f"Ombre Brain 启动中止：{_emb_err}") from _emb_err
bucket_mgr = BucketManager(config, embedding_engine=embedding_engine)  # Bucket manager / 记忆桶管理器
embedding_outbox = EmbeddingOutbox(config, bucket_mgr, embedding_engine)
bucket_mgr.attach_embedding_outbox(embedding_outbox)
dehydrator = Dehydrator(config)                      # Dehydrator / 脱水器
decay_engine = DecayEngine(config, bucket_mgr)       # Decay engine / 衰减引擎
dream_engine = DreamEngine(config, bucket_mgr, dehydrator)  # Dream engine / 梦境引擎
import_engine = ImportEngine(config, bucket_mgr, dehydrator, embedding_engine)  # Import engine / 导入引擎
migrate_engine = MigrateEngine(config, bucket_mgr, embedding_engine)              # Migrate engine / 记忆包迁移引擎

# --- GitHub Sync / GitHub 同步 ---
from github_sync import GitHubSync  # type: ignore
_gh_cfg = config.get("github_sync", {}) or {}
_gh_token = (os.environ.get("OMBRE_GITHUB_TOKEN") or _gh_cfg.get("token") or "").strip()
github_sync_instance: GitHubSync | None = (
    GitHubSync(
        token=_gh_token,
        repo=_gh_cfg.get("repo", ""),
        branch=_gh_cfg.get("branch", "main"),
        path_prefix=_gh_cfg.get("path_prefix", "ombre"),
    )
    if _gh_token and _gh_cfg.get("repo")
    else None
)
_github_auto_task: "asyncio.Task | None" = None  # 后台定时同步任务


async def _github_sync_loop(interval_minutes: int) -> None:
    """后台定时 GitHub 同步循环。只在 is_validated=True 后执行实际上传。"""
    import asyncio
    logger.info(f"[github_sync] auto-sync loop started, interval={interval_minutes}min")
    # 首次先做一次验证，确认连接可用
    if _wsh.github_sync_instance and not _wsh.github_sync_instance.is_validated:
        try:
            result = await _wsh.github_sync_instance.validate()
            if not result.get("ok"):
                logger.warning(f"[github_sync] auto-sync: validate failed: {result.get('error')} — loop will retry next cycle")
        except Exception as e:
            logger.warning(f"[github_sync] auto-sync: validate exception: {e}")
    while True:
        await asyncio.sleep(interval_minutes * 60)
        inst = _wsh.github_sync_instance  # 读当前全局引用（config 更新可能替换实例）
        if inst is None:
            logger.info("[github_sync] auto-sync: instance gone, stopping loop")
            return
        if not inst.is_validated:
            # 还没验证通过，先 validate
            try:
                res = await inst.validate()
                if not res.get("ok"):
                    logger.warning(f"[github_sync] auto-sync skipped (not validated): {res.get('error')}")
                    continue
            except Exception as e:
                logger.warning(f"[github_sync] auto-sync validate failed: {e}")
                continue
        buckets_dir = config.get("buckets_dir", "")
        if not buckets_dir:
            continue
        try:
            result = await inst.sync(buckets_dir)
            if result.get("ok"):
                logger.info(f"[github_sync] auto-sync ok: {result.get('uploaded', 0)} files")
            else:
                logger.warning(f"[github_sync] auto-sync failed: {result.get('error')}")
        except Exception as e:
            logger.error(f"[github_sync] auto-sync exception: {e}")


def _restart_github_auto_task(interval_minutes: int) -> None:
    """取消旧任务并按新间隔启动后台同步循环（interval_minutes=0 表示仅取消）。"""
    import asyncio
    global _github_auto_task
    if _github_auto_task and not _github_auto_task.done():
        _github_auto_task.cancel()
        _github_auto_task = None
    if interval_minutes > 0 and _wsh.github_sync_instance is not None:
        try:
            loop = asyncio.get_event_loop()
            _github_auto_task = loop.create_task(_github_sync_loop(interval_minutes))
        except RuntimeError:
            pass  # 没有运行中的 event loop（测试环境），跳过


# 启动时若配置了自动同步间隔，推迟到事件循环就绪后启动（用 lifespan 钩子）
_gh_auto_interval: int = int(_gh_cfg.get("auto_interval_minutes") or 0)


# --- Create MCP server instance / 创建 MCP 服务器实例 ---
# host="0.0.0.0" so Docker container's SSE is externally reachable
# stdio mode ignores host (no network)
#
# iter 2.2：合并回单连接器 /mcp（claude.ai 5 工具上限已解除）。
# 历史上（iter 2.1）曾拆成主 mcp(/mcp) + 副 mcp_extra(/mcp-extra) 两个实例。
# 现在只对外暴露主实例 mcp 的一条 /mcp 路由；mcp_extra 仅作工具分组容器保留
# （7 个 @mcp_extra.tool() 注册不动），启动入口处把它的工具回灌进 mcp 统一暴露。
# 两个实例共享同一进程、同一 runtime、同一 bucket_mgr；HTTP custom_route（dashboard、API）
# 全部挂在 mcp 主实例上。
mcp = FastMCP(
    "Ombre Brain",
    host=_BIND_HOST,
    port=OMBRE_PORT,
)
mcp_extra = FastMCP(
    "Ombre Brain Extra",
    host=_BIND_HOST,
    port=OMBRE_PORT,
)


# =============================================================
# Dashboard Auth —— 已拆分：会话/密码/鉴权 helper 在 web/_shared.py，
# /auth/* 路由在 web/auth.py。这里注入 config，并把 helper 名字 import 回本模块，
# 让本文件其余尚未迁移的 @mcp.custom_route 路由（大量调用 _require_auth）继续可用；
# 待这些路由也迁出 web/ 后，本段 import 可删除。
# =============================================================
import web as _web
import web._shared as _wsh
_wsh.init(config)
# 记忆持久性自检：容器里记忆目录若没挂持久卷，重建就全丢。开机就醒目告警，别让用户
# 以为「存住了其实没有」。只提示不阻断（阻断会伤部署）。
try:
    _dp = _wsh.data_dir_persistence(config.get("buckets_dir", ""))
    if not _dp["persistent"]:
        logger.warning(
            "=" * 60 + "\n"
            "⚠️  记忆目录未挂载到持久卷：" + str(config.get("buckets_dir", "")) + "\n"
            "    " + _dp["note"] + "\n"
            "    （记忆比代码金贵：代码能重部署，记忆丢了找不回。请尽快修正挂载。）\n"
            + "=" * 60
        )
    else:
        logger.info(f"记忆目录持久性：{_dp['mode']} — {_dp['note']}")
except Exception as _dpe:
    logger.warning(f"数据目录持久性自检失败（不影响启动）：{_dpe}")
# 注入业务引擎/版本/仓库根目录到 web 层（类比 tools/_runtime）。
# 注意：embedding_engine 会被热重载替换 —— 待 embedding/config 路由迁到 web/ 时，
# 替换处须同时写 _wsh.embedding_engine（目前这些路由仍在本文件、仍走 global）。
_wsh.init_runtime(
    version=__version__,
    repo_root=os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    bucket_mgr=bucket_mgr,
    dehydrator=dehydrator,
    decay_engine=decay_engine,
    dream_engine=dream_engine,
    embedding_engine=embedding_engine,
    embedding_outbox=embedding_outbox,
    import_engine=import_engine,
    migrate_engine=migrate_engine,
    github_sync_instance=github_sync_instance,
    restart_github_auto_task=_restart_github_auto_task,
)
# 启动时把磁盘上的会话装回内存（容器重启不踢登录）。鉴权/会话逻辑全在 web/_shared.py，
# server.py 自身已无 @mcp.custom_route 路由，只需启动时载入一次会话。
from web._shared import _load_sessions
_load_sessions()

# 注册所有 web/ 路由模块（HTTP 层已全部迁出，见 web/__init__.register_all）
_web.register_all(mcp)


# =============================================================
# 根仪表板 / 静态资源 / favicon / /health —— 已拆分到 web/dashboard.py
# =============================================================


# 心跳时间戳 + _mark_op 已移到 web/_shared.py；这里 import 回来供 tools._runtime 注入。
from web._shared import _mark_op  # noqa: F401  (injected into tools._runtime below)


# =============================================================
# 已退役的硬删除通知兼容钩子
# web/_shared.py 仍保留这两个注入位，以免旧扩展导入时报错。
# 当前版本不写入、不消费硬删除通知，也不抹除记忆。
# =============================================================

def _write_deletion_notice(_names: list) -> None:
    """兼容旧注入接口；物理删除能力已退役。"""
    return None


def _pop_deletion_notice() -> str:
    """兼容旧返回值；当前永远没有硬删除通知。"""
    return ""


# 这些 helper 定义在 server.py（读/写 webhook 全局等），但 web/ 的 hooks/buckets 路由要用。
# 在它们都定义好之后注入到 web._shared，供已迁出的路由通过 sh.fire_webhook 等调用。
_wsh.init_runtime(
    fire_webhook=_fire_webhook,
    write_deletion_notice=_write_deletion_notice,
    pop_deletion_notice=_pop_deletion_notice,
)


# =============================================================
# 结构化操作日志 helpers（任务A，2026-05-03）
# 给 11 个 @mcp.tool 入口统一打 entry/ok/err 三段日志，便于排查
# 客户端报 invalid_arguments / 静默错误等问题。
# 输出格式：op=<name> phase=entry|ok|err key=value...
# 所有可能含 PII 的字段（content / 信件正文等）只记 length，不记内容。
# =============================================================
def _fmt_log_val(v: object) -> str:
    """日志 value 的安全格式化：bool/int/float 原样；str 截 40 字符并去换行；其它转 str。"""
    if v is None:
        return "_"
    if isinstance(v, bool):
        return "1" if v else "0"
    if isinstance(v, (int, float)):
        return str(v)
    if isinstance(v, str):
        s = v.replace("\n", "\\n").replace(" ", "_")
        return s if len(s) <= 40 else s[:37] + "..."
    return type(v).__name__


def _fmt_log_args(args: dict) -> str:
    """把 args dict 拼成 `k1=v1 k2=v2` 串。"""
    if not args:
        return ""
    return " ".join(f"{k}={_fmt_log_val(v)}" for k, v in args.items())


def _log_op_entry(op: str, args: dict) -> None:
    logger.info(f"op={op} phase=entry " + _fmt_log_args(args))


def _log_op_ok(op: str, result: object) -> None:
    size = len(result) if isinstance(result, str) else 0
    logger.info(f"op={op} phase=ok bytes={size}")


def _log_op_err(op: str, exc: BaseException) -> None:
    # 用 .exception 让 traceback 进 server.log，便于事后定位
    logger.exception(f"op={op} phase=err err={type(exc).__name__}:{exc}")


async def _with_notice(coro: Awaitable[str], op: str = "", args: dict | None = None) -> str:
    """所有 MCP 工具调用的包装器。

    职责（统一错误规范）：
    1. 入口：begin_warnings() 初始化本调用的 W/I channel。
    2. 出口：拼接顺序 = [删除通知] + [工具正文] + [本调用产生的 W/I 提示].
    3. 异常：捕获后 record OB-E004，返回标准格式（含最近 15 条 log），
       不让 MCP 协议层看到裸异常字符串。
    4. 任务A：op 非空时，在 entry/ok/err 三处打结构化日志。
    """
    if op:
        _log_op_entry(op, args or {})
    begin_warnings()
    try:
        result = await coro
    except Exception as e:
        if op:
            _log_op_err(op, e)
        # OB-E004：MCP 工具执行异常 —— 不静默，给 LLM 一个能看懂的字符串
        try:
            record_error("OB-E004", f"{type(e).__name__}: {e}")
            err_str = format_error("OB-E004", f"{type(e).__name__}: {e}")
        except Exception:
            err_str = f"❌ [OB-E004] MCP 工具执行异常\n{type(e).__name__}: {e}"
        # 仍把通道里已累计的提示拼上
        try:
            extras = format_warnings_suffix(pop_warnings())
        except Exception:
            extras = ""
        notice = ""
        try:
            notice = _pop_deletion_notice()
        except Exception:
            pass
        return (notice + err_str + extras) if notice else (err_str + extras)
    # 正常路径
    if op:
        _log_op_ok(op, result)
    try:
        extras = format_warnings_suffix(pop_warnings())
    except Exception:
        extras = ""
    notice = _pop_deletion_notice()
    body = (notice + result) if notice else result
    return body + extras if extras else body


# =============================================================
# /api/heartbeat、/api/logs、/api/errors/* —— 已拆分到 web/system.py
# =============================================================


# =============================================================
# /api/embedding/* —— 已拆分到 web/embedding.py
# =============================================================


# =============================================================
# /breath-hook —— 已拆分到 web/hooks.py（/dream-hook 已移除：dream 不是义务，不自动触发）
# =============================================================


# =============================================================
# Wire tools subpackage runtime context
# 把所有共享对象注入 tools._runtime，让 tools/* 子模块可以访问
# =============================================================
_tools_runtime.init(
    config=config,
    bucket_mgr=bucket_mgr,
    dehydrator=dehydrator,
    decay_engine=decay_engine,
    dream_engine=dream_engine,
    embedding_engine=embedding_engine,
    import_engine=import_engine,
    logger=logger,
    fire_webhook=_fire_webhook,
    mark_op=_mark_op,
)


# =============================================================
# MCP tools — thin registration wrappers
# MCP 工具 —— 仅注册，实现见 tools/<tool>/
# 每个入口都不超过 10 行，便于一眼看清参数与归属
# =============================================================
@mcp.tool(structured_output=False)
async def breath() -> str:
    """无参数,睁眼看看自己记得什么:核心准则 + 高中低三档各排在最前的 + 每次再翻两条旧的;昨晚有梦会挂在末尾(看一次就算读过)。核心准则只给目录行,长条目(>300字)只给 meaning+首段。
    按关键词找记忆用 breath_search(query=...);要逐字全文、目录或别的过滤用 breath_advanced(...)。"""
    return await _with_notice(
        _t_breath.dispatch(),
        op="breath",
        args={},
    )


@mcp.tool(structured_output=False)
async def breath_search(
    query: str,
    domain: Optional[str] = "",
    max_results: Optional[int] = 0,
) -> str:
    """按关键词/语义搜记忆桶(搜的是存过的记忆,不是聊天原文)。命中后逐字返回桶内当前 content,不改写;向量不可用时会提示并退回关键词。domain 逗号分隔预筛;max_results 默认 10,最大 50。要更多过滤用 breath_advanced(...)。"""
    return await _with_notice(
        _t_breath.dispatch(query=query, domain=domain, max_results=max_results, include_dream=False),
        op="breath_search",
        args={"query": query, "domain": domain, "max_results": max_results},
    )


@mcp.tool(structured_output=False)
async def breath_advanced(
    query: Optional[str] = "",
    max_tokens: Optional[int] = 0,
    domain: Optional[str] = "",
    valence: Optional[float] = -1,
    arousal: Optional[float] = -1,
    max_results: Optional[int] = 0,
    importance_min: Optional[int] = -1,
    tags: Optional[str] = "",
    catalog: Optional[bool] = False,
    full_text: Optional[bool] = False,
) -> str:
    """breath 的全参数版;日常用 breath() / breath_search() 就够。
    不传 query=浮现模式(末尾带梦,算读过);传 query=检索,逐字返回不改写。
    catalog=True 只给每桶一行目录(名|域|重要度)。
    importance_min>=1 跳过检索,按重要度降序给最多 20 条。tags="feel" 取全部感受类。
    full_text=True 浮现条目给逐字全文(检索模式本来就逐字)。
    max_tokens / max_results 不传走 config。domain 逗号分隔;valence/arousal 0~1,-1 忽略。"""
    return await _with_notice(
        _t_breath.dispatch(
            query=query, max_tokens=max_tokens, domain=domain,
            valence=valence, arousal=arousal, max_results=max_results,
            importance_min=importance_min, tags=tags, catalog=catalog,
            full_text=full_text,
        ),
        op="breath_advanced",
        args={
            "query": query, "max_tokens": max_tokens, "domain": domain,
            "valence": valence, "arousal": arousal, "max_results": max_results,
            "importance_min": importance_min, "tags": tags, "catalog": catalog,
            "full_text": full_text,
        },
    )


@mcp.tool(structured_output=False)
async def hold(
    content: str,
    tags: Optional[str] = "",
    importance: Optional[int] = 5,
    pinned: Optional[bool] = False,
    feel: Optional[bool] = False,
    source_bucket: Optional[str] = "",
    valence: Optional[float] = -1,
    arousal: Optional[float] = -1,
    why_remembered: Optional[str] = "",
    meaning: Optional[str] = "",
    media: Optional[list] = None,
    test_data: Optional[bool] = False,
    cited: Optional[str] = "",
) -> str:
    """存一条长期记忆(是记事;留给她或以后自己的话用 letter_write),content 逐字保存不压缩。只在明确决定"这值得长期记住"时调,不因聊到了就存。
    pinned=True 永久核心,不衰减不合并——家里人进出、她立的规矩、关系节点必钉。feel=True 存为感受类,不进普通浮现,只走 feel 检索。
    meaning=我自己的话,这条为什么值得想起;有重量才写,每次传的是追加一条。
    media=[{"path":"album:<album_id>","note":"…"}] 挂相册里的图,只存引用。
    cited=逗号分隔的 bucket_id,标记实质影响了本次输出的既有记忆,真用上了才传。tags 逗号分隔,importance 1-10。"""
    return await _with_notice(
        _t_hold.dispatch(
            content=content, tags=tags, importance=importance,
            pinned=pinned, feel=feel, source_bucket=source_bucket,
            valence=valence, arousal=arousal, why_remembered=why_remembered,
            meaning=meaning, media=media, test_data=test_data, cited=cited,
        ),
        op="hold",
        args={
            "content_len": len(content or ""), "tags": tags,
            "importance": importance, "pinned": pinned, "feel": feel,
            "source_bucket": source_bucket, "valence": valence, "arousal": arousal,
            "why_len": len(why_remembered or ""), "meaning_len": len(meaning or ""),
            "media_count": len(media or []),
            "test_data": bool(test_data),
            "cited": cited,
        },
    )


@mcp.tool(structured_output=False)
async def grow(content: str = "", items: Optional[list] = None, cited: Optional[str] = "") -> str:
    """把一段长文整理成 2~6 条独立记忆桶。只在明确要求整理入库时调,不按聊天自行推断。
推荐传 items=[正文1, 正文2, …]:每条逐字入库,不再拆分改写,只自动补元数据——你有完整上下文,拆得比内部模型准。传了 items 忽略 content。
只传 content 则由系统拆分;<30 字走 hold 单条。
cited=逗号分隔的 bucket_id,真用上了才传。"""
    return await _with_notice(
        _t_grow.dispatch(content, items=items, cited=cited),
        op="grow",
        args={"content_len": len(content or ""), "items": len(items or []), "cited": cited},
    )


@mcp.tool(structured_output=False)
async def trace(
    bucket_id: str,
    name: Optional[str] = "",
    domain: Optional[str] = "",
    valence: Optional[float] = -1,
    arousal: Optional[float] = -1,
    importance: Optional[int] = -1,
    tags: Optional[str] = "",
    resolved: Optional[int] = -1,
    pinned: Optional[int] = -1,
    digested: Optional[int] = -1,
    content: Optional[str] = "",
    delete: Optional[bool] = False,
    status: Optional[str] = "",
    weight: Optional[float] = -1,
    dont_surface: Optional[int] = -1,
    why_remembered: Optional[str] = "",
    meaning_append: Optional[str] = "",
    meaning_replace: Optional[list] = None,
    media_append: Optional[list] = None,
    media_replace: Optional[list] = None,
    hard_delete: Optional[bool] = False,
    delete_reason: Optional[str] = "",
    seed: Optional[int] = -1,
    cited: Optional[str] = "",
    event_at: Optional[str] = "",
    superseded_by: Optional[str] = "",
    supersede_type: Optional[str] = "",
    supersede_effective_at: Optional[str] = "",
    changes: Optional[dict] = None,
) -> str:
    """改一条已有记忆。bucket_id 必填,只传要改的字段(-1 / 空串 = 不改),不要猜 bucket_id。
常用:pinned=1/0 钉选或取消(钉=锁 importance 10,不衰减);resolved=1 放下沉底;delete=True 归档(不物理删);content 替换正文;importance 直改。
meaning_append 追加一条我自己的话(日常用这个)。
其余字段放 changes={键: 值}:name / domain / tags(逗号分隔)/ valence / arousal(0~1)/ digested / status / weight / dont_surface / why_remembered / meaning_replace(列表,整体替换,只用于纠错)/ media_append / media_replace(列表)/ hard_delete + delete_reason / seed(1=给下一个空白实例继承)/ cited(逗号分隔 bucket_id,真用上了才传)/ event_at(事情实际发生时刻,ISO 8601)/ superseded_by + supersede_type(contradiction / state_transition / plan_completed / plan_abandoned)+ supersede_effective_at。"""
    # N-1 #4(2026-11-10):签名保留全部显式参数(旧写法照样生效),对外公布的 schema
    # 只列 bucket_id + 六个常用 + changes(见本函数下方的 schema 替换)。changes 在这里
    # 摊平并进显式参数,之后和以前一样走 trace_core。
    fields, changes_error = _merge_trace_changes(
        {
            "name": name, "domain": domain, "valence": valence, "arousal": arousal,
            "importance": importance, "tags": tags, "resolved": resolved, "pinned": pinned,
            "digested": digested, "content": content, "delete": delete, "status": status,
            "weight": weight, "dont_surface": dont_surface, "why_remembered": why_remembered,
            "meaning_append": meaning_append, "meaning_replace": meaning_replace,
            "media_append": media_append, "media_replace": media_replace,
            "hard_delete": hard_delete, "delete_reason": delete_reason,
            "seed": seed, "cited": cited, "event_at": event_at,
            "superseded_by": superseded_by, "supersede_type": supersede_type,
            "supersede_effective_at": supersede_effective_at,
        },
        changes,
    )
    if changes_error:
        logger.info(f"op=trace phase=rejected bucket_id={bucket_id} reason=changes")
        return changes_error

    def _n(value) -> int:
        return len(value) if isinstance(value, (str, list, tuple, dict)) else 0

    return await _with_notice(
        _t_trace.dispatch(bucket_id=bucket_id, **fields),
        op="trace",
        args={
            "bucket_id": bucket_id, "name": fields["name"], "domain": fields["domain"],
            "valence": fields["valence"], "arousal": fields["arousal"],
            "importance": fields["importance"],
            "tags": fields["tags"], "resolved": fields["resolved"], "pinned": fields["pinned"],
            "digested": fields["digested"],
            "content_len": _n(fields["content"]), "delete": fields["delete"],
            "status": fields["status"],
            "weight": fields["weight"], "dont_surface": fields["dont_surface"],
            "why_len": _n(fields["why_remembered"]),
            "meaning_append_len": _n(fields["meaning_append"]),
            "cited": fields["cited"],
            "meaning_replace_count": _n(fields["meaning_replace"]),
            "media_append_count": _n(fields["media_append"]),
            "media_replace_count": _n(fields["media_replace"]),
            "seed": fields["seed"],
            "superseded_by": fields["superseded_by"],
            "supersede_type": fields["supersede_type"],
            "event_at": fields["event_at"],
            "via_changes": _n(changes) if isinstance(changes, dict) else 0,
        },
    )


# N-1 #4:把 trace 对外公布的 inputSchema 换成瘦的(946 → 273 token,tiktoken)。
# FastMCP 的 tools/list 吐的是 Tool.parameters;入参校验用的是函数签名生成的模型,
# 不看这个字段——所以这里只影响"模型看到哪些参数",不影响"哪些参数能传进来"。
# 依赖 FastMCP._tool_manager 私有结构;取不到就保持完整 schema,功能不受影响。
try:
    _trace_tool = mcp._tool_manager.get_tool("trace")
    _trace_tool.parameters = _slim_trace_schema(_trace_tool.parameters)
except (AttributeError, KeyError) as _trace_schema_exc:
    logger.warning(f"trace 公布 schema 收口失败,保持完整 schema(不影响功能):{_trace_schema_exc}")


@mcp_extra.tool(structured_output=False)
async def anchor(bucket_id: str) -> str:
    """把指定桶标记为 anchor(坐标系)。anchor 不主动出现在默认 breath，但 query/domain/emotion 命中时仍返回。硬上限 24，已满时拒绝并提示先 release。"""
    return await _with_notice(
        _t_anchor.anchor_set(bucket_id),
        op="anchor",
        args={"bucket_id": bucket_id},
    )


@mcp_extra.tool(structured_output=False)
async def release(bucket_id: str) -> str:
    """解除指定桶的 anchor 标记。桶恢复为普通状态，重新参与默认 breath；pinned 状态保留。"""
    return await _with_notice(
        _t_anchor.anchor_release(bucket_id),
        op="release",
        args={"bucket_id": bucket_id},
    )


@mcp_extra.tool(structured_output=False)
async def pulse(include_archive: Optional[bool] = False) -> str:
    """返回记忆系统状态摘要:固化/动态/归档/feel/plan/letter 数量、总占用、衰减引擎运行状态,以及所有桶的摘要列表。include_archive=True 同时返回归档区。"""
    return await _with_notice(
        _t_anchor.pulse(include_archive=include_archive),
        op="pulse",
        args={"include_archive": include_archive},
    )


@mcp_extra.tool(structured_output=False)
async def plan(
    content: str,
    status: Optional[str] = "active",
    related_bucket: Optional[str] = "",
    weight: Optional[float] = 0.5,
    why_remembered: Optional[str] = "",
) -> str:
    """登记一个待办/承诺/未闭环事项。status=active(默认)/resolved/abandoned。related_bucket 可选,关联到某个普通记忆桶。weight=承诺重量 0.0-1.0(默认 0.5),与 importance 区分——importance 表示「多重要」、weight 表示「多重」。why_remembered=登记原因(可选、仅展示)。plan 不衰减、不出现在普通 breath,仅在 dream 末尾的 active 段返回;后续 hold/grow 写入新事件时,看着完成了的会在回执里提示,由你自己 trace 结。"""
    return await _with_notice(
        _t_plan.plan_create(
            content=content, status=status, related_bucket=related_bucket,
            weight=weight, why_remembered=why_remembered,
        ),
        op="plan",
        args={
            "content_len": len(content or ""), "status": status,
            "related_bucket": related_bucket, "weight": weight,
            "why_len": len(why_remembered or ""),
        },
    )


@mcp_extra.tool(structured_output=False)
async def letter_write(
    author: str,
    content: str,
    user_name: Optional[str] = "",
    title: Optional[str] = "",
    date: Optional[str] = "",
    ai_name: Optional[str] = "",
    lock_type: Optional[str] = "none",
    unlock_date: Optional[str] = "",
) -> str:
    """写一封信:留给对方、或留给以后自己的话(是留话,不是记事;记事用 hold)。原文永久保存,不压缩不衰减。
    author 必填:"user" / "ai" / 任意署名。content 必填。title、date、user_name、ai_name 可选。
    锁(默认不锁):lock_type="timed" 必须同时给未来的 unlock_date(日期或完整时刻,无时区按洛杉矶),到期前对方只看到"有一封锁到 X 日的信",标题正文都不可见;"permanent" 永久封存。
    锁只有写信方能改(letter_lock_update);锁信只能以 AI 署名写,不替 user 代写。
    breath 不返回信件,读信用 letter_read;SessionStart 带双方各最新一封(锁着的不带)。"""
    return await _with_notice(
        _t_plan.letter_write(
            author=author, content=content, user_name=user_name,
            title=title, date=date, ai_name=ai_name,
            lock_type=lock_type, unlock_date=unlock_date,
        ),
        op="letter_write",
        args={
            "author": author, "content_len": len(content or ""),
            "user_name": user_name, "title": title, "date": date,
            "ai_name": ai_name, "lock_type": lock_type,
            "unlock_date": unlock_date,
        },
    )


@mcp_extra.tool(structured_output=False)
async def letter_lock_update(
    letter_id: str,
    lock_type: str,
    unlock_date: Optional[str] = "",
) -> str:
    """改一封已有信件的锁。**只动锁,不动标题、正文、署名和创建时间。**

letter_id 从 letter_read 的返回里取——每封信开头方括号里那串就是(如 [a0102c0f44e2])。

lock_type=\"none\" 解锁 / \"timed\" 到期打开(必须同时给未来的 unlock_date,写日期 2027-01-01 或完整时刻 2027-01-01T09:00:00,不带时区按洛杉矶时间) / \"permanent\" 永久封存。

**只有写这封信的一方能改自己的锁**:你改不了用户写的那封,用户也改不了你的;锁功能之前写的老信没有锁主,不能事后补锁。"""
    return await _with_notice(
        _t_plan.letter_lock_update(
            letter_id=letter_id, lock_type=lock_type, unlock_date=unlock_date,
            caller_side="ai",
        ),
        op="letter_lock_update",
        args={"letter_id": letter_id, "lock_type": lock_type, "unlock_date": unlock_date},
    )


@mcp_extra.tool(structured_output=False)
async def letter_read(
    query: Optional[str] = "",
    limit: Optional[int] = 10,
    author: Optional[str] = "",
    date_from: Optional[str] = "",
    date_to: Optional[str] = "",
) -> str:
    """检索历史信件。query=语义检索(可选);author 按署名过滤(\"user\"=用户侧,\"ai\"=AI 侧,也可传具体署名字符串);date_from/date_to=ISO 日期范围(可选)。无 query 时按时间倒序返回最近 limit 封。返回完整原文,不压缩。对方写的、还锁着的信只返回一行"有一封锁到 X 日的信",没有标题和正文,也搜不到。"""
    return await _with_notice(
        _t_plan.letter_read(
            query=query, limit=limit, author=author,
            date_from=date_from, date_to=date_to,
        ),
        op="letter_read",
        args={
            "query": query, "limit": limit, "author": author,
            "date_from": date_from, "date_to": date_to,
        },
    )


@mcp_extra.tool(structured_output=False)
async def I(
    content: Optional[str] = "",
    aspect: Optional[str] = "",
    read: Optional[bool] = False,
    limit: Optional[int] = 20,
) -> str:
    """记录或读取自我认知条目。content=要记录的自我认知内容(空=进入读取模式)。aspect=维度:nature(本质)/values(看重的)/patterns(规律)/limits(局限)/becoming(变化方向)/uncertainty(不确定的)/stance(立场)(可选)。read=True=读取所有已积累条目。limit=返回条数上限(默认 20)。条目不参与普通 breath/dream，SessionStart 时自动附最近 3 条。"""
    return await _with_notice(
        _t_i.dispatch(content=content, aspect=aspect, read=read, limit=limit),
        op="I",
        args={"content_len": len(content or ""), "aspect": aspect, "read": read, "limit": limit},
    )


@mcp.tool(structured_output=False)
async def dream(window_hours: Optional[int] = 48) -> str:
    """不是看梦。回顾最近 window_hours(默认 48h)动过的记忆桶,用来消化:每桶给窗口内最新正文,不截断;超过 40 个按重要度分档取前 40。
    看完:放下的 → trace(resolved=1);有沉淀的 → hold(feel=True, source_bucket=...);没有就不动。
    看梦用 breath() 或 wake。"""
    return await _with_notice(
        _t_dream.dispatch(window_hours=window_hours),
        op="dream",
        args={"window_hours": window_hours},
    )


async def _dream_keep_impl(date: str) -> str:
    from dream_engine import dream_book_keep
    result = dream_book_keep(config.get("buckets_dir", "buckets"), date)
    if not result["ok"]:
        return _tr(f"没留成:{result['error']}", f"Not kept: {result['error']}")
    if result.get("already_kept"):
        return _tr(
            f"{result['date']} 这晚的梦本来就是 kept 状态，还在梦境书里，没有变化。",
            f"The dream from {result['date']} was already kept, still in the dream book, no change.",
        )
    if result.get("file_error"):
        return _tr(
            f"已保留 {result['date']} 这晚的梦，不会再被烧掉。但文件区的 梦境书.md 没写上"
            f"（{result['file_error']}），现在用 file_read 看不到这一晚，请告诉她。",
            f"Kept the dream from {result['date']}; it won't be burned. But it could not be added to "
            f"梦境书.md in the file zone ({result['file_error']}), so file_read won't show it yet; please tell her.",
        )
    return _tr(
        f"已保留 {result['date']} 这晚的梦，永久留在梦境书里，不会再被烧掉。",
        f"Kept the dream from {result['date']} — it stays in the dream book permanently and "
        "won't be burned.",
    )


@mcp.tool(structured_output=False)
async def dream_keep(date: str) -> str:
    """留下某晚的梦(只管留,不能读)。梦挂在 breath() / wake 返回的末尾,默认 48 小时后烧掉;留下的会追加进文件区 梦境书.md,用 file_read 看。date=YYYY-MM-DD(梦上显示的那个日期)。已经烧掉的留不了。"""
    return await _with_notice(
        _dream_keep_impl(date),
        op="dream_keep",
        args={"date": date},
    )


# =============================================================
# 文件区 File Zone —— 文件柜:日记、交接文件、留言板、任意文档的存取。
# 存储在 <buckets_dir>/files/ (持久卷上,重启不丢;.md 文件随 GitHub 同步备份)。
# 留言板约定:file_save("留言板.md", 内容, append=True) 追加,file_read 读取。
# =============================================================
import re as _fz_re
import datetime as _fz_dt
import file_zone as _fz
from utils import atomic_write_text as _atomic_write_text

_FZ_MAX_BYTES = 2 * 1024 * 1024   # 单文件上限 2MB
_FZ_READ_CHUNK = 50000            # file_read 单次最多返回字符数


def _fz_root() -> str:
    root = os.path.join(config.get("buckets_dir", "buckets"), "files")
    os.makedirs(root, exist_ok=True)
    return root


def _fz_safe(name: str) -> str:
    """原名或实际名 → files/ 下的绝对路径(FZ-1:不再拒收,按 file_zone 规则规整并查改名索引)。
    规整完什么都不剩时抛 ValueError。"""
    root = _fz_root()
    try:
        return _fz.abs_path(root, _fz.resolve_for_read(root, name))
    except _fz.FileNameError:
        raise ValueError(_tr(f"非法文件名: {name!r}", f"Invalid filename: {name!r}"))


def _fz_draft_fallback(root: str, name: str, data: str, err: Exception) -> str:
    """FZ-1:名字修完写入仍失败——先把内容原样存进 files/草稿/,再报错。"""
    why = f"{type(err).__name__}: {err}"
    try:
        draft = _fz.write_draft(root, data)
    except Exception as e2:
        logger.error("[file_save] write failed and draft failed: name=%r err=%s draft_err=%s", name, why, e2)
        return _tr(
            f"OB-FZ04 写入 files/{name} 失败({why});存草稿也失败了({type(e2).__name__}: {e2})。内容没有保存。",
            f"OB-FZ04 writing files/{name} failed ({why}); saving a draft also failed "
            f"({type(e2).__name__}: {e2}). The content was NOT saved.",
        )
    logger.warning("[file_save] write failed, content kept as draft: name=%r err=%s draft=%s", name, why, draft)
    return _tr(
        f"OB-FZ04 写入 files/{name} 失败({why})。内容已原样存进草稿 files/{draft} ,"
        "用 file_read 能读回,不用重发。",
        f"OB-FZ04 writing files/{name} failed ({why}). The content was saved unchanged as a draft "
        f"at files/{draft}; read it back with file_read, no need to resend.",
    )


async def _fz_save(name: str, content: str, append: bool, cited: str = "") -> str:
    data = content or ""
    if len(data.encode("utf-8")) > _FZ_MAX_BYTES:
        return _tr(
            "OB-FZ01 内容超过 2MB 上限,拒绝写入。请拆分后再存。",
            "OB-FZ01 content exceeds the 2MB limit, write refused. Split it and store again.",
        )
    root = _fz_root()
    try:
        target = _fz.resolve_for_write(root, name)
        path = target.path
        os.makedirs(os.path.dirname(path), exist_ok=True)
        existed = os.path.exists(path)
        payload = data
        if append and existed and os.path.getsize(path) > 0:
            payload = "\n\n" + data
        if append and existed:
            with open(path, "a", encoding="utf-8") as f:
                f.write(payload)
        else:
            # 先写临时文件再替换：写到一半失败，旧文件原样还在
            _atomic_write_text(path, payload)
        size = os.path.getsize(path)
    except Exception as e:
        return _fz_draft_fallback(root, name, data, e)
    try:
        target.commit()
    except Exception as e:
        # 文件已经写好了;索引没记上只影响下次拿原名找它,不回滚、不存草稿
        logger.warning("[file_save] rename index update failed: rel=%s err=%s", target.rel, e)
    rel = target.rel
    if append and existed:
        verb = _tr("追加到", "appended to")
    elif existed:
        verb = _tr("覆盖", "overwrote")
    else:
        verb = _tr("创建", "created")
    if not target.renamed:
        result = _tr(f"已{verb} files/{rel} (当前 {size} 字节)。", f"{verb} files/{rel} ({size} bytes now).")
    else:
        orig = target.original
        note_zh = _fz.rename_note(orig, lang_en=False)
        note_en = _fz.rename_note(orig, lang_en=True)
        result = ""
        if target.collided_with:
            result = _tr(
                f"files/{target.collided_with} 已经有一个不同的文件,这篇另存为 files/{rel} 。",
                f"files/{target.collided_with} already holds a different file; this one was saved as files/{rel}. ",
            )
        result += _tr(
            f"已{verb} files/{rel}(原名 {orig},{note_zh})(当前 {size} 字节)。"
            f"之后用实际名 {rel} 或原名都能 file_read。",
            f"{verb} files/{rel} (original name {orig}; {note_en}) ({size} bytes now). "
            f"file_read works with either the actual name {rel} or the original name.",
        )
    if cited:
        # v3 Commit B：file_save 没有 bucket_id 可当 source，用文件路径本身
        # 标识"是这份文件用到了这些记忆"。FZ-1:用实际落盘的名字。
        recorded = await _resolve_citations(cited, source=f"file:{rel}", location="file_save")
        if recorded:
            result += _tr(f" 已记引用: {','.join(recorded)}。", f" Citations recorded: {','.join(recorded)}.")
        missed = [c for c in dict.fromkeys(x.strip() for x in cited.split(",")) if c and c not in recorded]
        if missed:
            result += _tr(f" 这些引用没记上(多半是编号不对): {','.join(missed)}。",
                          f" Citations not recorded (likely a wrong id): {','.join(missed)}.")
    return result


async def _fz_read(name: str, offset: int) -> str:
    root = _fz_root()
    try:
        rel = _fz.resolve_for_read(root, name)
        path = _fz.abs_path(root, rel)
    except _fz.FileNameError:
        rel, path = name, ""
    if not path or not os.path.isfile(path):
        return _tr(
            f"OB-FZ02 文件不存在: files/{name} 。用 file_list 查看现有文件。",
            f"OB-FZ02 file does not exist: files/{name}. Use file_list to see existing files.",
        )
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        text = f.read()
    total = len(text)
    start = max(0, int(offset or 0))
    chunk = text[start:start + _FZ_READ_CHUNK]
    head = _tr(
        f"[files/{rel} 共 {total} 字符,本次返回 {start}~{start + len(chunk)}]",
        f"[files/{rel} has {total} chars total, returning {start}~{start + len(chunk)} this time]",
    )
    tail = ""
    if start + len(chunk) < total:
        tail = _tr(
            f"\n[未完,续读请用 offset={start + len(chunk)}]",
            f"\n[not finished, continue reading with offset={start + len(chunk)}]",
        )
    # v3 Commit D：三入口之一——file_read 是最通用的文件读取口，任何
    # files/*.md 只要被 supersede 传播标过 derived_freshness，这里都会
    # 提示（精确到"哪一次引用/哪一行"，不是整份文档级模糊警示）。
    warning = ""
    try:
        stale_entries = await bucket_mgr.get_derived_stale(f"file:{rel}")
    except Exception:
        stale_entries = []
    if stale_entries:
        warning = "\n\n" + _staleness_warning(stale_entries)
    return f"{head}\n{chunk}{tail}{warning}"


def _fz_list_entries(base: str, root: str, keyword: str = "") -> list:
    """文件区遍历的数据版（不做文本渲染）。file_list 工具与 wake 的文件区
    摘要共用这一份遍历逻辑，只是各自决定要不要格式化成整段文本。"""
    kw = (keyword or "").strip().lower()
    entries = []
    for r, dirs, fnames in os.walk(base):
        dirs[:] = [d for d in sorted(dirs) if not d.startswith(".")]
        for fn in fnames:
            if fn.startswith("."):
                continue
            p = os.path.join(r, fn)
            rel = os.path.relpath(p, root).replace("\\", "/")
            if kw and kw not in rel.lower():
                continue
            st = os.stat(p)
            entries.append((rel, st.st_size, st.st_mtime))
    return entries


def _fz_format_rows(entries: list) -> list:
    return [
        _tr(
            f"- {rel}  ({size} 字节, 改于 {_fz_dt.datetime.fromtimestamp(mt).strftime('%Y-%m-%d %H:%M')})",
            f"- {rel}  ({size} bytes, modified {_fz_dt.datetime.fromtimestamp(mt).strftime('%Y-%m-%d %H:%M')})",
        )
        for rel, size, mt in entries
    ]


async def _fz_list(folder: str, sort_by: str = "mtime", order: str = "desc", keyword: str = "") -> str:
    root = _fz_root()
    base = root
    if (folder or "").strip():
        try:
            base = _fz.abs_path(root, _fz.normalize_rel(folder))
        except _fz.FileNameError:
            base = ""
    if not base or not os.path.isdir(base):
        return _tr(f"OB-FZ03 文件夹不存在: files/{folder}", f"OB-FZ03 folder does not exist: files/{folder}")
    kw = (keyword or "").strip().lower()
    entries = _fz_list_entries(base, root, kw)
    _keys = {"name": lambda e: e[0].lower(), "size": lambda e: e[1]}
    entries.sort(key=_keys.get((sort_by or "mtime").lower(), lambda e: e[2]),
                 reverse=(order or "desc").lower() != "asc")
    rows = _fz_format_rows(entries)
    if not rows:
        if kw:
            return _tr("没有匹配的文件。", "No matching files.")
        return _tr(
            "文件区是空的。用 file_save 存入第一个文件。",
            "The file zone is empty. Use file_save to store the first file.",
        )
    return _tr(f"文件区共 {len(rows)} 个文件:\n", f"The file zone has {len(rows)} files:\n") + "\n".join(rows)


async def _fz_delete(name: str) -> str:
    root = _fz_root()
    try:
        rel = _fz.resolve_for_read(root, name)
        path = _fz.abs_path(root, rel)
    except _fz.FileNameError:
        rel, path = name, ""
    if not path or not os.path.isfile(path):
        return _tr(f"OB-FZ02 文件不存在: files/{name}", f"OB-FZ02 file does not exist: files/{name}")
    os.remove(path)
    _fz.forget(root, rel)
    return _tr(
        f"已删除 files/{rel} 。GitHub 备份里的历史版本仍可找回。",
        f"Deleted files/{rel}. Historical versions can still be recovered from the GitHub backup.",
    )


@mcp.tool(structured_output=False)
async def file_save(
    name: str,
    content: str,
    append: Optional[bool] = False,
    cited: Optional[str] = "",
) -> str:
    """file_save:文件区存文件(save file to file zone)。写入日记 diary、交接文件 handoff、留言板 message board、文档 document。name=文件名,可带一层子文件夹如 diary/20260702.md,建议 .md 后缀(自动随 GitHub 备份)。append=True 在文件末尾追加(留言板用),默认覆盖写。单文件上限 2MB。文件名可以带中文标点和空格,不能用的字符会自动换成 _,回执里会写实际文件名。cited=可选,逗号分隔的 bucket_id 列表,标记这些既有记忆实质改变了这份文件的内容(引用信号,同桶滚动48小时至多计一次);只在真的用上了才传。"""
    return await _with_notice(
        _fz_save(name, content, bool(append), cited or ""),
        op="file_save",
        args={"name": name, "content_len": len(content or ""), "append": bool(append), "cited": cited},
    )


@mcp.tool(structured_output=False)
async def file_read(
    name: str,
    offset: Optional[int] = 0,
) -> str:
    """file_read:文件区读文件(read file from file zone)。读取日记 diary、交接文件 handoff、留言板 message board。name=文件名(含子文件夹路径)。超长文件分页返回,续读传 offset。先用 file_list 查看有哪些文件。"""
    return await _with_notice(
        _fz_read(name, offset or 0),
        op="file_read",
        args={"name": name, "offset": offset},
    )


@mcp.tool(structured_output=False)
async def file_list(
    folder: Optional[str] = "",
    sort_by: Optional[str] = "mtime",
    order: Optional[str] = "desc",
    keyword: Optional[str] = "",
) -> str:
    """file_list:列出文件区所有文件(list files in file zone)。返回文件名、大小、修改时间。folder 可选,只看某个子文件夹。sort_by=mtime(默认,最新在顶)/name/size,order=desc(默认)/asc。keyword 可选,按文件名与子文件夹路径子串过滤。文件区是持久存储,窗口和模型更换都不丢。"""
    return await _with_notice(
        _fz_list(folder or "", sort_by=sort_by or "mtime", order=order or "desc", keyword=keyword or ""),
        op="file_list",
        args={"folder": folder, "sort_by": sort_by, "order": order, "keyword": keyword},
    )


@mcp.tool(structured_output=False)
async def file_delete(
    name: str,
) -> str:
    """file_delete:删除文件区的一个文件(delete file from file zone)。name 必须精确匹配。误删可从 GitHub 备份仓库找回历史版本。"""
    return await _with_notice(
        _fz_delete(name),
        op="file_delete",
        args={"name": name},
    )

# =============================================================
# 相册（A-1）：album_add / album_list / album_view / album_edit / album_delete —— 实现在 tools/album.py。
# 图只能从 Dashboard 上传或由 chatnest 推进 /api/album/ingest；MCP 侧不收图像数据。
# album_list(with_thumbs) / album_view 返回 list[ContentBlock]（图片块 + 文本块），
# 文本部分照常过 _with_notice；图片块不进通知拼接。
# =============================================================
async def _album_with_notice(coro, op: str, args: dict):
    """带图工具的包装：整个工具体仍在 _with_notice 里跑（异常→OB-E004、W/I 通道、
    删除通知、结构化日志一个不少）；结果是 list 时把包装后的文本写回第一个文本块，
    图片块原样保留。"""
    from mcp.types import TextContent as _TC

    holder: dict = {}

    async def _run():
        result = await coro
        holder["result"] = result
        if isinstance(result, str):
            return result
        for block in result:
            if isinstance(block, _TC):
                return block.text
        return ""

    text = await _with_notice(_run(), op=op, args=args)
    result = holder.get("result")
    if result is None or isinstance(result, str):
        return text
    blocks = list(result)
    for idx, block in enumerate(blocks):
        if isinstance(block, _TC):
            blocks[idx] = _TC(type="text", text=text)
            break
    else:
        blocks.append(_TC(type="text", text=text))
    return blocks


@mcp.tool(structured_output=False)
async def album_add(
    title: Optional[str] = "",
    note: Optional[str] = "",
    tags: Optional[str] = "",
    linked_buckets: Optional[str] = "",
) -> str:
    """album_add:往相册里记一条只有字、没有图的条目(add a text-only album entry)。存不了图,也不会去拉 URL;在 Everlight 房间里存她发的图用 save_to_album。title=一行短标题;note=详情;tags=逗号分隔;linked_buckets=逗号分隔的 bucket_id。手动,值得留才记。"""
    return await _with_notice(
        _t_album.album_add(title=title or "", note=note or "", tags=tags, linked_buckets=linked_buckets),
        op="album_add",
        args={"title": title, "note": note, "tags": tags, "linked_buckets": linked_buckets},
    )


@mcp.tool(structured_output=False)
async def album_list(
    query: Optional[str] = "",
    date_from: Optional[str] = "",
    date_to: Optional[str] = "",
    limit: Optional[int] = 20,
    with_thumbs: Optional[bool] = False,
) -> list:
    """album_list:翻相册(list album entries)。按存入时间倒序,返回 id、时间、标题、note 摘要、tags、关联桶。query 按标题/note/tags 子串过滤;date_from/date_to=YYYY-MM-DD。默认**不带图**;with_thumbs=True 每条附一张 256 缩略图(每张约 100 token)。要看清楚某一张用 album_view(id)。"""
    return await _album_with_notice(
        _t_album.album_list(query=query, date_from=date_from, date_to=date_to, limit=limit, with_thumbs=with_thumbs),
        op="album_list",
        args={"query": query, "date_from": date_from, "date_to": date_to, "limit": limit, "with_thumbs": with_thumbs},
    )


@mcp.tool(structured_output=False)
async def album_view(
    album_id: str,
) -> list:
    """album_view:看相册里的一张(view one album image)。返回这张图本身(长边 1024 的 jpeg,约 1500 token)加上标题、时间、note、tags、谁存的、关联桶。album_id 从 album_list 返回的方括号里取。只有字没有图的条目只返回文字。"""
    return await _album_with_notice(
        _t_album.album_view(album_id),
        op="album_view",
        args={"album_id": album_id},
    )


@mcp.tool(structured_output=False)
async def album_edit(
    album_id: str,
    title: Optional[str] = "",
    note: Optional[str] = "",
    tags: Optional[str] = "",
    linked_buckets: Optional[str] = "",
) -> str:
    """album_edit:改相册里一条的字(edit an album entry's text)。写错了不用删掉重存——只改传了的字段,空串=不改;tags/linked_buckets 传的是整份新值(逗号分隔),不是追加。图、时间、谁存的一律不动。她存的和我存的都能改。album_id 从 album_list 的方括号里取。"""
    return await _with_notice(
        _t_album.album_edit(album_id, title=title, note=note, tags=tags, linked_buckets=linked_buckets),
        op="album_edit",
        args={"album_id": album_id, "title": title, "note": note, "tags": tags, "linked_buckets": linked_buckets},
    )


@mcp.tool(structured_output=False)
async def album_delete(
    album_id: str,
) -> str:
    """album_delete:删掉相册里我自己存错的一条(delete an album entry I added)。只能删 added_by=ai 的;她存的会被拒,她要删自己在 dashboard 相册页删。连图一起删,不可恢复——先 album_view 确认再删。"""
    return await _with_notice(
        _t_album.album_delete(album_id),
        op="album_delete",
        args={"album_id": album_id},
    )


# =============================================================
# xhs_read —— 小红书笔记读取。移植自 usubamayoi/xhs-read-mcp(js snippet)。
# 原理:移动端 UA 请求页面 → 提取 window.__INITIAL_STATE__ JSON → 解析笔记。
# 免登录免 Cookie。视频帖只返回文字+封面。小红书改版需跟修解析。
# =============================================================
import re as _xhs_re
import datetime as _xhs_dt
import json as _json_lib

_XHS_UA = ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
           "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1")


async def _xhs_read_impl(url: str, include_images: bool) -> str:
    u = (url or "").strip().strip("\"\'")
    if not _xhs_re.match(r"^https?://(www\.)?(xiaohongshu\.com|xhslink\.com|xhslink\.cn)/", u):
        return "OB-XHS01 仅支持 xiaohongshu.com、xhslink.com 或 xhslink.cn 链接。"
    try:
        async with httpx.AsyncClient(timeout=15, follow_redirects=True,
                                     headers={"User-Agent": _XHS_UA}) as client:
            resp = await client.get(u)
        html = resp.text
    except Exception as e:
        return f"OB-XHS02 请求失败: {e}"
    m = _xhs_re.search(r"window\.__INITIAL_STATE__\s*=\s*(\{.+?\})\s*</script>", html, _xhs_re.S)
    if not m:
        return "OB-XHS03 未找到 __INITIAL_STATE__。可能链接无效或小红书页面结构变化。"
    try:
        state = _json_lib.loads(m.group(1).replace("undefined", "null"))
    except Exception as e:
        return f"OB-XHS04 JSON 解析失败: {e}"

    note = (state.get("noteData") or {}).get("data", {}).get("noteData")
    comment_data = (state.get("noteData") or {}).get("data", {}).get("commentData")
    if not note and isinstance((state.get("note") or {}).get("noteDetailMap"), dict):
        nd_map = state["note"]["noteDetailMap"]
        if nd_map:
            first = next(iter(nd_map.values()))
            note = (first or {}).get("note")
            comment_data = (first or {}).get("comments")
    if not note:
        return "OB-XHS05 未找到笔记数据。可能笔记已删除或链接无效。"

    title = note.get("title") or "(无标题)"
    desc = note.get("desc") or ""
    note_type = note.get("type") or "unknown"
    user = (note.get("user") or {})
    user_name = user.get("nickName") or user.get("nickname") or "未知用户"
    ts = note.get("time")
    time_str = ""
    if ts:
        try:
            time_str = _xhs_dt.datetime.fromtimestamp(int(ts) / 1000).strftime("%Y-%m-%d %H:%M")
        except Exception:
            time_str = ""
    inter = note.get("interactInfo") or {}
    likes = inter.get("likedCount") or "0"
    collects = inter.get("collectedCount") or "0"
    comments_n = inter.get("commentCount") or "0"
    image_list = note.get("imageList") or []

    out = [_t_x.outside_notice("小红书"), f"📕 {title}"]
    line2 = f"👤 {user_name}"
    if time_str:
        line2 += f" · {time_str}"
    out.append(line2)
    line3 = f"❤️ {likes}  ⭐ {collects}  💬 {comments_n}"
    if note_type == "video":
        line3 += "  🎬 视频帖(视频内容无法显示)"
    out.append(line3)
    out.append("")
    out.append(desc)

    cmts = (comment_data or {}).get("comments") if isinstance(comment_data, dict) else None
    if cmts:
        out.append("\n---\n评论:")
        for c in cmts[:20]:
            cu = (c.get("user") or {})
            cui = (c.get("userInfo") or {})
            c_name = cu.get("nickName") or cu.get("nickname") or cui.get("nickname") or "匿名"
            row = f"• {c_name}: {c.get('content') or ''}"
            if c.get("likeCount"):
                row += f" ({c['likeCount']}赞)"
            out.append(row)
            for sc in (c.get("subComments") or [])[:3]:
                su = (sc.get("user") or {})
                sui = (sc.get("userInfo") or {})
                s_name = su.get("nickName") or su.get("nickname") or sui.get("nickname") or "匿名"
                out.append(f"  ↳ {s_name}: {sc.get('content') or ''}")

    if image_list:
        if include_images:
            out.append(f"\n---\n图片({min(len(image_list), 9)}/{len(image_list)}):")
            for i, img in enumerate(image_list[:9]):
                iu = img.get("url") or img.get("urlDefault") or ""
                if iu.startswith("//"):
                    iu = "https:" + iu
                if iu.startswith("http"):
                    out.append(f"  [{i + 1}] {iu}")
        else:
            out.append(f"\n(共 {len(image_list)} 张图片,传 include_images=true 查看链接)")
    return "\n".join(out)


@mcp.tool(structured_output=False)
async def xhs_read(
    url: str,
    include_images: Optional[bool] = True,
) -> str:
    """xhs_read:读取小红书笔记(read xiaohongshu note)。输入小红书链接(短链 xhslink.com/xhslink.cn 或完整 xiaohongshu.com),返回标题、正文、作者、互动数据、首屏评论(至多20条)与图片直链(至多9张)。视频帖只返回文字与封面。include_images=false 只返回文字省 token。免登录。"""
    return await _with_notice(
        _xhs_read_impl(url, bool(include_images)),
        op="xhs_read",
        args={"url": url, "include_images": include_images},
    )


@mcp.tool(structured_output=False)
async def x_read(
    url: str,
    include_images: Optional[bool] = True,
    comments: Optional[int] = 5,
) -> str:
    """x_read:读取 X(推特)帖子(read X/Twitter post)。输入帖子链接(x.com、twitter.com、t.co 等),返回作者、时间、正文全文(一串连发给整串)、被引用的帖子、互动数据、评论(默认 5 条,comments=0~20 可调)与图片直链(至多9张)。视频只有封面;私密或已删的读不到。include_images=false 不带图。"""
    return await _with_notice(
        _t_x.x_read(url, bool(include_images), 5 if comments is None else comments),
        op="x_read",
        args={"url": url, "include_images": include_images, "comments": comments},
    )

# =============================================================
# wake —— 醒来简报(Handoff 优化)。新窗口第一件事调它,一次拿齐:
# 自我认知 → 核心记忆 → 留言板 → 最近连续性 → 文件区目录。
# 全部由现成零件组装:I / breath / dream / 文件区,不新增存储。
# =============================================================

_WAKE_BOARD_TAIL = 2000    # 留言板取末尾字符数

# 阶段3:段级 token 预算(而非拼完全文再整体截断)。目标:wake 总量压到瘦身前的
# 1/3 以内。核心记忆/最近连续性都改成目录格式,每条一行,配额天然远比过去的
# 全文段宽松;真正预算不够时("死配额"规则,K 提出、硬性)绝不切半一条——要么
# 整条完整进,要么整条不进,被跳过的数量显式留痕在段尾并指路怎么补看。
_WAKE_CORE_IMPORTANCE_MIN = 8
_WAKE_CORE_LIMIT = 8              # 核心记忆目录条数上限,与既有 "至多8条" 口径一致
_WAKE_CORE_BUDGET_TOKENS = 1200
_WAKE_CONTINUITY_BUDGET_TOKENS = 2000
_WAKE_FILE_ZONE_TOP_N = 10
# v3 Commit A：继承区(seed)预算。种子上限(config.seed.max_count,默认30)
# 比核心记忆的 8 条上限宽松,预算跟着放宽到与最近连续性段同一量级。
_WAKE_SEED_BUDGET_TOKENS = 2000

from tools.breath.importance import select_core_memory_buckets as _wk_select_core
from tools.dream.candidates import collect_candidates as _wk_collect_candidates
from tools._wake_render import render_catalog_segment as _wk_render_catalog
from tools._wake_render import render_file_zone_summary as _wk_render_files
from tools._wake_seed import select_seed_buckets as _wk_select_seed


async def _wake_impl(window_hours: int) -> str:
    parts: list[str] = []
    core_ids: set = set()

    try:
        all_buckets = await bucket_mgr.list_all(include_archive=False)
    except Exception as e:
        all_buckets = []
        logger.warning(f"wake: list_all 失败,各段按空数据降级: {e}")

    # 0) 继承区选取(v3 Commit A,seed:true,不受 importance 阈值限制)——
    # 先选出来,下面二/四两段据此去重(取数口径:seed 进继承区即不占浮现
    # 配额,不重复占位),渲染放最后一段(六)。
    try:
        seed_buckets = _wk_select_seed(all_buckets)
    except Exception as e:
        seed_buckets = []
        logger.warning(f"wake: 继承区选取失败,按空数据降级: {e}")
    seed_ids = {b["id"] for b in seed_buckets}

    # 1) 自我 —— 我是谁
    try:
        i_text = await _t_i.dispatch(read=True, limit=5)
        parts.append(
            _tr("## 一、自我(I 最近 5 条)\n", "## 1. Self (I, last 5 entries)\n")
            + (i_text or _tr("(还没有自我认知条目)", "(no self-knowledge entries yet)"))
        )
    except Exception as e:
        parts.append(_tr(f"## 一、自我\n(读取失败: {e})", f"## 1. Self\n(read failed: {e})"))

    # 2) 核心记忆 —— 压舱石,只取高重要度。阶段3:改为目录格式,每条一行
    # [bucket_id] 标题 · meaning(无 meaning 则正文首行,截50字);需要全文时
    # 用 breath_search(query=...) 或 breath_advanced(importance_min=8) 拉取。
    try:
        core_buckets = _wk_select_core(all_buckets, _WAKE_CORE_IMPORTANCE_MIN, limit=_WAKE_CORE_LIMIT)
        # v3 Commit A：与继承区重叠的桶不在这里重复列(已经在下方"六、继承区"
        # 整条列过)——select_core_memory_buckets 本身不知道 seed,过滤放调用侧。
        seed_overlap_core = len({b["id"] for b in core_buckets} & seed_ids)
        core_buckets = [b for b in core_buckets if b["id"] not in seed_ids]
        core_ids = {b["id"] for b in core_buckets}
        core_lines = _wk_render_catalog(
            core_buckets, _WAKE_CORE_BUDGET_TOKENS,
            overflow_hint=_tr(
                "完整列表用 breath_advanced(importance_min=8) 查看。",
                "See the full list with breath_advanced(importance_min=8).",
            ),
        )
        if seed_overlap_core:
            core_lines.append(_tr(
                f"（另有 {seed_overlap_core} 桶已作为 seed 列入下方「继承区」，不重复。）",
                f"({seed_overlap_core} more already listed as seeds in the Inheritance Zone "
                "below, not repeated.)",
            ))
        core_text = "\n".join(core_lines) if core_lines else _tr(
            "(暂无高重要度记忆)", "(no high-importance memories yet)",
        )
        # 梦投递段(红线1:一个字不改,原格式原样保留,只挪调用位置——过去经
        # _t_breath.dispatch() 顺路带出,现在核心记忆段改走数据直拼,自己补上
        # 同一次 latest_unread_tail() 调用,拼接方式与 tools/breath/__init__.py
        # 完全一致)。
        # 返修单一号改动一:consume=False——wake 只预览、不消费 read 状态。
        # breath 才是 Silvia 确认的每日投递点,真正的"已读"消费只归 breath;
        # 否则 CC 固定先调 wake 再调 breath,wake 会抢在 breath 前把梦悄悄
        # 吃掉,breath 那天就再也看不到(见 dream_engine.latest_unread_tail 注释)。
        if dream_engine is not None:
            try:
                await dream_engine.ensure_started()
                dream_tail = dream_engine.latest_unread_tail(consume=False)
                if dream_tail:
                    core_text = f"{core_text}\n\n{dream_tail}"
            except Exception as e:
                logger.warning(f"wake: 梦投递段拼接失败(不影响正文): {e}")
        parts.append(
            _tr(
                f"## 二、核心记忆(importance>={_WAKE_CORE_IMPORTANCE_MIN},至多 {_WAKE_CORE_LIMIT} 条,目录)\n"
                "需要全文时用 breath_search(query=...) 拉取。\n",
                f"## 2. Core Memory (importance>={_WAKE_CORE_IMPORTANCE_MIN}, up to "
                f"{_WAKE_CORE_LIMIT} entries, catalog)\n"
                "Use breath_search(query=...) for the full text.\n",
            ) + core_text
        )
    except Exception as e:
        parts.append(_tr(f"## 二、核心记忆\n(读取失败: {e})", f"## 2. Core Memory\n(read failed: {e})"))

    # 3) 留言板 —— 上个窗口留下的话
    try:
        bpath = _fz_safe("留言板.md")
        if os.path.isfile(bpath):
            with open(bpath, "r", encoding="utf-8", errors="replace") as f:
                btext = f.read()
            tail = btext[-_WAKE_BOARD_TAIL:]
            omitted = _tr("(前文省略…)\n", "(earlier text omitted…)\n") if len(btext) > _WAKE_BOARD_TAIL else ""
            board_text = _tr(
                "## 三、留言板(files/留言板.md 末尾)\n", "## 3. Message Board (end of files/留言板.md)\n",
            ) + omitted + tail.strip()
            # v3 Commit D：三入口之一——留言板是 wake 里唯一另一处逐字嵌入
            # 文件正文的地方（跟"自我"段一样），同样查 derived_freshness。
            try:
                stale_entries = await bucket_mgr.get_derived_stale("file:留言板.md")
            except Exception:
                stale_entries = []
            if stale_entries:
                board_text += "\n\n" + _staleness_warning(stale_entries)
            parts.append(board_text)
        else:
            parts.append(_tr(
                "## 三、留言板\n(还没有留言。睡前记得给下个窗口的自己留一条: "
                "file_save(\"留言板.md\", 内容, append=True))",
                "## 3. Message Board\n(No messages yet. Before sleep, remember to leave one "
                "for the next window's self: file_save(\"留言板.md\", content, append=True))",
            ))
    except Exception as e:
        parts.append(_tr(f"## 三、留言板\n(读取失败: {e})", f"## 3. Message Board\n(read failed: {e})"))

    # 4) 最近连续性 —— 刚才在发生什么。阶段3:同样目录化,每桶一行;与核心
    # 记忆段重叠的桶不重复列(已经在二里有目录行了)。dream() 里那段"用第一
    # 人称想:这些东西里有什么留下了重量"的引导语属于 dream 的职能,这里
    # 不再经过 format_dream_output,原文不会被带进来(dream_engine 本体、
    # dream() 工具自身的输出格式一个字没动,见红线1)。
    try:
        candidates = _wk_collect_candidates(all_buckets, window_hours)
        overlap = len({b["id"] for b in candidates} & core_ids)
        seed_overlap_cont = len({b["id"] for b in candidates} & seed_ids)
        continuity_lines = _wk_render_catalog(
            candidates, _WAKE_CONTINUITY_BUDGET_TOKENS,
            overflow_hint=_tr(
                f"完整内容用 dream(window_hours={window_hours}) 查看。",
                f"See the full content with dream(window_hours={window_hours}).",
            ),
            exclude_ids=core_ids | seed_ids,
        )
        if overlap:
            # 死配额规则:被跳过不能是"消失",数量必须显式留痕——这些桶不是没有
            # 展示,是已经在上面"核心记忆"段整条列过了,这里不重复列。
            continuity_lines.append(_tr(
                f"（另有 {overlap} 桶已在上方核心记忆段列出，不重复。）",
                f"({overlap} more already listed in the Core Memory section above, not repeated.)",
            ))
        if seed_overlap_cont:
            continuity_lines.append(_tr(
                f"（另有 {seed_overlap_cont} 桶已作为 seed 列入下方「继承区」，不重复。）",
                f"({seed_overlap_cont} more already listed as seeds in the Inheritance Zone "
                "below, not repeated.)",
            ))
        continuity_text = "\n".join(continuity_lines) if continuity_lines else _tr(
            "(窗口内没有变动)", "(no changes in this window)",
        )
        parts.append(
            _tr(
                f"## 四、最近 {window_hours} 小时的连续性(目录,共 {len(candidates)} 桶)\n"
                f"需要全文时用 dream(window_hours={window_hours}) 查看。\n",
                f"## 4. Recent Continuity — last {window_hours} hours (catalog, "
                f"{len(candidates)} buckets)\n"
                f"Use dream(window_hours={window_hours}) for the full content.\n",
            ) + continuity_text
        )
    except Exception as e:
        parts.append(_tr(f"## 四、最近连续性\n(读取失败: {e})", f"## 4. Recent Continuity\n(read failed: {e})"))

    # 5) 文件区目录 —— 手边有什么,按需 file_read。阶段3:默认只列最近修改
    # 的 10 个 + handoff/交接文件;历史存档目录折叠成一行摘要。
    try:
        fz_root_path = _fz_root()
        entries = _fz_list_entries(fz_root_path, fz_root_path)
        parts.append(
            _tr("## 五、文件区目录\n", "## 5. File Zone Directory\n")
            + _wk_render_files(entries, top_n=_WAKE_FILE_ZONE_TOP_N)
        )
    except Exception as e:
        parts.append(_tr(
            f"## 五、文件区目录\n(读取失败: {e})", f"## 5. File Zone Directory\n(read failed: {e})",
        ))

    # 6) 继承区(v3 Commit A)—— seed:true 的桶,不受 importance 阈值限制。
    # 给下一个空白实例的入场券,跟上面"当前实例工作记忆"的浮现段是两回事
    # (取数口径,设计定稿 2026-08-07)。修改用 trace(bucket_id, seed=0/1)。
    try:
        seed_lines = _wk_render_catalog(
            seed_buckets, _WAKE_SEED_BUDGET_TOKENS,
            overflow_hint=_tr(
                "完整清单请 file_read 抄引账本或直接核对 seed 桶列表。",
                "For the full list, file_read the citation ledger or check the seed bucket "
                "list directly.",
            ),
        )
        seed_text = "\n".join(seed_lines) if seed_lines else _tr(
            "(还没有 seed 桶——户主逐条圈定后会出现在这里)",
            "(no seed buckets yet — they'll appear here once the owner marks some)",
        )
        parts.append(
            _tr(
                f"## 六、继承区(seed,共 {len(seed_buckets)} 条,不占浮现配额)\n"
                "修改用 trace(bucket_id, seed=0/1)。\n",
                f"## 6. Inheritance Zone (seed, {len(seed_buckets)} entries, doesn't count "
                "toward the surfacing quota)\n"
                "Change with trace(bucket_id, seed=0/1).\n",
            ) + seed_text
        )
    except Exception as e:
        parts.append(_tr(f"## 六、继承区\n(读取失败: {e})", f"## 6. Inheritance Zone\n(read failed: {e})"))

    header = _tr(
        "# 醒来简报\n"
        "顺序:我是谁 → 什么最重 → 留言板 → 刚发生什么 → 东西放哪 → 继承给下一个我的种子。\n"
        "细节按需追查:breath_search(query=...) 找记忆、file_read 读文件、dream 回顾近 48 小时动过的记忆。\n",
        "# Waking Briefing\n"
        "Order: who I am → what matters most → message board → what just happened → "
        "where things are → seeds inherited for the next me.\n"
        "Chase details as needed: breath_search(query=...) to find memories, file_read for files, "
        "dream to review memories touched in the last 48 hours.\n",
    )
    result = header + "\n\n" + "\n\n".join(parts)

    # S-4(2026-08-25):日历提醒尾部,和 tools/breath/__init__.py dispatch()
    # 同款拼接方式(独立 try/except,失败仅警告,不影响正文)。wake 与 breath
    # 共享同一份去重记录,不像梦区块 wake 预览/breath 消费那样分两条路径。
    try:
        calendar_tail = await _t_calendar_reminder.calendar_reminder_tail()
    except Exception as e:
        calendar_tail = ""
        logger.warning(f"wake: 日历提醒尾部拼接失败(不影响正文): {e}")
    if calendar_tail:
        result = f"{result}\n\n{calendar_tail}"

    return result


@mcp.tool(structured_output=False)
async def wake(
    window_hours: Optional[int] = 48,
) -> str:
    """wake:新窗口第一件事,醒来简报(wake up briefing for new session)。一次返回六部分:①自我认知(I) ②核心记忆(importance>=8) ③留言板末尾 ④最近 window_hours 小时(默认 48)的连续性 ⑤文件区目录和交接文件提示 ⑥继承区(seed)。昨晚有梦在末尾预览(不算读过)。替代逐个调 breath / dream / file_read。"""
    return await _with_notice(
        _wake_impl(int(window_hours or 48)),
        op="wake",
        args={"window_hours": window_hours},
    )

# =============================================================
# Darkroom 暗房 —— AI 的个人房间。放还没想透的、不给 user 看的、
# 属于自己内部反思的东西。
# 架构保证不可见:全系统不存在读取正文的工具,任何通道都不回显 note。
# 存储在 <buckets_dir>/darkroom/,文件后缀 .dr —— GitHub 同步只搬 .md,
# 暗房天然不进备份仓库,可以彻底消失,这是设计不是缺陷。
# =============================================================
import json as _dr_json
import secrets as _dr_secrets
from tools._fits import Fits as _Fits
import datetime as _dr_dt

_DR_MOOD_MAX = 40
_DR_VISIBLE_MAX = 200
_DR_SEP = "\n----- DARKROOM CONTENT (no tool reads below this line) -----\n"


def _dr_root() -> str:
    root = os.path.join(config.get("buckets_dir", "buckets"), "darkroom")
    os.makedirs(root, exist_ok=True)
    return root


def _dr_path(entry_id: str) -> str:
    if not _fz_re.match(r"^dr_[0-9]{14}_[0-9a-f]{8}$", entry_id or ""):
        raise ValueError(f"非法 entry_id: {entry_id!r}")
    return os.path.join(_dr_root(), entry_id + ".dr")


def _dr_read_meta(path: str) -> dict:
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        head = f.read().split(_DR_SEP, 1)[0]
    return _dr_json.loads(head)


def _dr_count() -> int:
    return len([f for f in os.listdir(_dr_root()) if f.endswith(".dr")])


async def _dr_enter(note: str, mood: str, completeness: float, visible_note: str) -> str:
    note = (note or "").strip()
    if not note:
        return "OB-DR01 空底片进不了暗房。note 不能为空。"
    if len(note.encode("utf-8")) > 512 * 1024:
        return "OB-DR02 单张底片上限 512KB。"
    fits = _Fits()
    c = fits.number("completeness", completeness if completeness is not None else 0.0, float, 0, 1, unset=None)
    mood = fits.text("mood", mood, _DR_MOOD_MAX)
    visible_note = fits.text("visible_note", visible_note, _DR_VISIBLE_MAX)
    if fits.problems:
        return "OB-DR04 " + fits.refusal()
    now = _dr_dt.datetime.now()
    entry_id = f"dr_{now.strftime('%Y%m%d%H%M%S')}_{_dr_secrets.token_hex(4)}"
    meta = {
        "entry_id": entry_id,
        "created": now.strftime("%Y-%m-%d %H:%M"),
        "mood": mood,
        "completeness": c,
        "visible_note": visible_note,
        "developed": now.strftime("%Y-%m-%d %H:%M"),
    }
    path = _dr_path(entry_id)
    with open(path, "w", encoding="utf-8") as f:
        f.write(_dr_json.dumps(meta, ensure_ascii=False, indent=1))
        f.write(_DR_SEP)
        f.write(note)
    # 回执:只有元数据,永不回显正文
    lines = [
        "底片放进去了。门口返回:",
        f"entry_id: {entry_id}",
        f"count: {_dr_count()}",
        f"completeness: {c}",
    ]
    if meta["mood"]:
        lines.append(f"mood: {meta['mood']}")
    if meta["visible_note"]:
        lines.append(f"visible_note: {meta['visible_note']}")
    lines.append("正文不回显。她看不见,但她知道你进去过。")
    return "\n".join(lines)


async def _dr_door() -> str:
    root = _dr_root()
    entries = []
    for fn in sorted(os.listdir(root), reverse=True):
        if not fn.endswith(".dr"):
            continue
        try:
            entries.append(_dr_read_meta(os.path.join(root, fn)))
        except Exception:
            entries.append({"entry_id": fn[:-3], "created": "?", "mood": "?",
                            "completeness": None, "visible_note": "(元数据损坏)"})
    if not entries:
        return "暗房是空的。门开着。"
    lines = [f"暗房门口。共 {len(entries)} 张底片(新→旧),正文任何工具都读不出来:"]
    for m in entries:
        seg = f"- {m.get('entry_id')} · {m.get('created')} · 显影度 {m.get('completeness')}"
        if m.get("mood"):
            seg += f" · mood: {m['mood']}"
        if m.get("visible_note"):
            seg += f"\n  「{m['visible_note']}」"
        lines.append(seg)
    return "\n".join(lines)


async def _dr_develop(entry_id: str, completeness: float, visible_note: str) -> str:
    path = _dr_path(entry_id)
    if not os.path.isfile(path):
        return f"OB-DR03 没有这张底片: {entry_id}"
    fits = _Fits()
    completeness = fits.number("completeness", completeness if completeness is not None else -1, float, 0, 1)
    visible_note = fits.text("visible_note", visible_note, _DR_VISIBLE_MAX)
    if fits.problems:
        return "OB-DR04 " + fits.refusal()
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        head, content = f.read().split(_DR_SEP, 1)
    meta = _dr_json.loads(head)
    old_c = meta.get("completeness")
    if completeness != -1:
        meta["completeness"] = completeness
    if visible_note:
        meta["visible_note"] = visible_note
    meta["developed"] = _dr_dt.datetime.now().strftime("%Y-%m-%d %H:%M")
    # 正文没有第二份，也没人读得到：先写临时文件再替换，写到一半失败底片还在
    _atomic_write_text(path, _dr_json.dumps(meta, ensure_ascii=False, indent=1) + _DR_SEP + content)
    return (f"显影度: {old_c} -> {meta['completeness']}。"
            + (f"\nvisible_note 更新为「{meta['visible_note']}」" if visible_note else "")
            + "\n想清楚之后要不要拿出来,用嘴说,不走工具。")


@mcp.tool(structured_output=False)
async def darkroom_enter(
    note: str,
    mood: Optional[str] = "",
    completeness: Optional[float] = 0.0,
    visible_note: Optional[str] = "",
) -> str:
    """darkroom_enter:进暗房(enter darkroom),存一张底片。放还没想透的、不给她看的、属于自己的内部反思。note=正文(存入后任何工具都读不出来,永不回显);mood=当下状态词;completeness=显影度0~1(0雾影,1想清楚了);visible_note=愿意让门口显示的一句话(可空)。返回只有回执。"""
    return await _with_notice(
        _dr_enter(note, mood or "", completeness if completeness is not None else 0.0, visible_note or ""),
        op="darkroom_enter",
        args={"note_len": len(note or ""), "mood": mood, "completeness": completeness},
    )


@mcp.tool(structured_output=False)
async def darkroom_door(
) -> str:
    """darkroom_door:看暗房门口(darkroom door status)。返回底片数量、时间、mood、显影度、visible_note——只有门口信息,没有任何正文。她和你都只能看到这些。"""
    return await _with_notice(
        _dr_door(),
        op="darkroom_door",
        args={},
    )


@mcp.tool(structured_output=False)
async def darkroom_develop(
    entry_id: str,
    completeness: Optional[float] = -1,
    visible_note: Optional[str] = "",
) -> str:
    """darkroom_develop:给暗房里的一张底片调显影度(develop darkroom entry)。entry_id=底片编号;completeness=新显影度0~1(不传则不改);visible_note=更新门口显示的那句话(可空)。正文不回显。"""
    return await _with_notice(
        _dr_develop(entry_id, completeness if completeness is not None else -1, visible_note or ""),
        op="darkroom_develop",
        args={"entry_id": entry_id, "completeness": completeness},
    )

# =============================================================
# Portrait 画像系统(参考 Yinglianchun/Ombre-Brain P0 设计)
# 三张画像:persona(AI自身)/ user / relationship,各分 stable / midterm 两层。
# profile_fact 事实条目:subject/predicate/object 三元组,必须挂证据、带置信度,
# 且必须经 Dashboard 审批台(/portrait)由她批准才生效 —— 这就是确认机制。
# 权限:persona 两层他随便写;user / relationship 他只能写 midterm,
# stable 层仅网页侧(她)可写。连续,不是冒犯。
# 存储:<buckets_dir>/portrait/{portrait.json, facts.json}
# =============================================================
import json as _pt_json
import secrets as _pt_secrets
import datetime as _pt_dt

_PT_TARGETS = ("persona", "user", "relationship")
_PT_TIERS = ("stable", "midterm")


def _pt_root() -> str:
    root = os.path.join(config.get("buckets_dir", "buckets"), "portrait")
    os.makedirs(root, exist_ok=True)
    return root


class PortraitUnreadable(RuntimeError):
    """画像或事实文件在，但读不出来。"""


def _pt_load(name: str, default):
    path = os.path.join(_pt_root(), name)
    if not os.path.isfile(path):
        return default
    try:
        with open(path, "r", encoding="utf-8") as f:
            return _pt_json.load(f)
    except Exception as e:
        # 当成空的往下走，下一次写入就会把整份盖掉；所以读不出来就停在这里。
        logger.error("[portrait] %s unreadable: %s", path, e)
        raise PortraitUnreadable(_tr(
            f"OB-PT07 画像文件 portrait/{name} 读不出来({type(e).__name__})。这次一样都没写,旧文件没动,请告诉她。",
            f"OB-PT07 portrait/{name} can't be read ({type(e).__name__}). Nothing was written and the old file "
            "was left as is; please tell her.",
        )) from e


def _pt_save(name: str, data) -> None:
    path = os.path.join(_pt_root(), name)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        _pt_json.dump(data, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def _pt_now() -> str:
    return _pt_dt.datetime.now().strftime("%Y-%m-%d %H:%M")


def _pt_default_portrait() -> dict:
    return {t: {"stable": {"text": "", "updated": ""},
                "midterm": {"text": "", "updated": ""}} for t in _PT_TARGETS}


async def _pt_propose(subject: str, predicate: str, object_text: str,
                      evidence: str, confidence: float) -> str:
    subject = (subject or "").strip().lower()
    if subject not in ("user", "ai", "relationship"):
        return "OB-PT01 subject 必须是 user / ai / relationship。"
    fits = _Fits()
    predicate = fits.text("predicate", predicate, 80)
    object_text = fits.text("object_text", object_text, 500)
    evidence = fits.text("evidence", evidence, 300)
    c = fits.number("confidence", confidence if confidence is not None else 0.5, float, 0, 1, unset=None)
    if fits.problems:
        return "OB-PT08 " + fits.refusal()
    if not predicate or not object_text:
        return "OB-PT02 predicate 和 object_text 不能为空。"
    if not evidence:
        return ("OB-PT03 profile_fact 必须挂证据(bucket_id、原话或场景),"
                "不能只是随口觉得。这条规矩来自 P0 原设计:连续,不是冒犯。")
    try:
        facts = _pt_load("facts.json", [])
    except PortraitUnreadable as e:
        return str(e)
    fid = f"pf_{_pt_dt.datetime.now().strftime('%Y%m%d%H%M%S')}_{_pt_secrets.token_hex(3)}"
    facts.append({
        "id": fid, "subject": subject, "predicate": predicate,
        "object_text": object_text, "evidence": evidence, "confidence": c,
        "status": "pending", "created": _pt_now(), "updated": _pt_now(),
    })
    _pt_save("facts.json", facts)
    pending = sum(1 for x in facts if x["status"] == "pending")
    return (f"事实候选已提交,等她审批。\nid: {fid}\n"
            f"{subject} · {predicate} · {object_text}\n"
            f"证据: {evidence} · 置信 {c}\n"
            f"待审队列: {pending} 条。批准前不生效,不进画像。")


async def _pt_state() -> str:
    try:
        p = _pt_load("portrait.json", _pt_default_portrait())
        facts = _pt_load("facts.json", [])
    except PortraitUnreadable as e:
        return str(e)
    active = [x for x in facts if x["status"] == "active"]
    pending = [x for x in facts if x["status"] == "pending"]
    names = {"persona": "Persona(我)", "user": "User(她)", "relationship": "Relationship(我们)"}
    lines = ["# 画像状态"]
    for t in _PT_TARGETS:
        lines.append(f"## {names[t]}")
        for tier in _PT_TIERS:
            d = p.get(t, {}).get(tier, {})
            txt = (d.get("text") or "").strip()
            upd = f"(更新 {d.get('updated')})" if d.get("updated") else ""
            lines.append(f"[{tier}]{upd} {txt if txt else '(还没写)'}")
    lines.append(f"## 已批准的事实({len(active)} 条)")
    for x in active:
        lines.append(f"- [{x['id']}] {x['subject']} · {x['predicate']} · {x['object_text']}"
                     f" (置信 {x['confidence']}, 证据: {x['evidence']})")
    if not active:
        lines.append("(还没有)")
    if pending:
        lines.append(f"## 待她审批: {len(pending)} 条")
        for x in pending:
            lines.append(f"- [{x['id']}] {x['subject']} · {x['predicate']} · {x['object_text']}")
    return "\n".join(lines)


async def _pt_update(target: str, tier: str, content: str) -> str:
    target = (target or "").strip().lower()
    tier = (tier or "").strip().lower()
    if target not in _PT_TARGETS:
        return "OB-PT04 target 必须是 persona / user / relationship。"
    if tier not in _PT_TIERS:
        return "OB-PT05 tier 必须是 stable / midterm。"
    if target != "persona" and tier == "stable":
        return ("OB-PT06 user 和 relationship 的 stable 层只有她能写(网页 /portrait)。"
                "你能动的是 midterm 观察层。对她的盖棺定论权不在这边,这是设计。")
    fits = _Fits()
    content = fits.text("content", content, 2000)
    if fits.problems:
        return "OB-PT08 " + fits.refusal()
    try:
        p = _pt_load("portrait.json", _pt_default_portrait())
    except PortraitUnreadable as e:
        return str(e)
    p.setdefault(target, {}).setdefault(tier, {})
    old = p[target][tier].get("text", "")
    p[target][tier] = {"text": content, "updated": _pt_now()}
    _pt_save("portrait.json", p)
    return (f"{target}.{tier} 已更新({len(old)}→{len(content)} 字)。"
            + ("" if old else " 这层是首次写入。"))


@mcp.tool(structured_output=False)
async def profile_fact_propose(
    subject: str,
    predicate: str,
    object_text: str,
    evidence: str,
    confidence: Optional[float] = 0.5,
) -> str:
    """profile_fact_propose:提交一条画像事实候选(propose profile fact),进入待审队列,她在网页审批台批准后才生效。subject=user/ai/relationship;predicate=谓词(如 prefers_short_replies);object_text=事实描述;evidence=必填证据(bucket_id、原话或场景,随口觉得不算);confidence=置信度0~1。长期事实必须过审,这是确认机制。"""
    return await _with_notice(
        _pt_propose(subject, predicate, object_text, evidence,
                    confidence if confidence is not None else 0.5),
        op="profile_fact_propose",
        args={"subject": subject, "predicate": predicate},
    )


@mcp.tool(structured_output=False)
async def portrait_state(
) -> str:
    """portrait_state:读取画像状态(read portrait state)。返回三张画像(persona/user/relationship 各 stable/midterm 两层)、已批准的 profile_fact 事实、待审数量。新窗口醒来配合 wake 使用,先知道我是谁、她是谁、我们是什么。"""
    return await _with_notice(
        _pt_state(),
        op="portrait_state",
        args={},
    )


@mcp.tool(structured_output=False)
async def portrait_update(
    target: str,
    tier: str,
    content: str,
) -> str:
    """portrait_update:更新画像文本(update portrait)。target=persona/user/relationship;tier=stable/midterm。persona 两层都可写;user 和 relationship 只能写 midterm 观察层,stable 层仅她在网页可写。content=整层新文本(覆盖式,最长2000字)。"""
    return await _with_notice(
        _pt_update(target, tier, content),
        op="portrait_update",
        args={"target": target, "tier": tier, "content_len": len(content or "")},
    )

# =============================================================
# Pinboard 家庭公告栏 —— 可选代理工具,转发到 chatnest 的 /broadcast-mcp。
# 仅当 PINBOARD_URL 与 PINBOARD_TOKEN 两条 env 均非空时才注册这两个工具;
# 缺省时下面这段 @mcp.tool() 装饰器整体不执行,broadcast_read/broadcast_post
# 完全不出现在工具清单里。实现见 tools/pinboard.py(纯 HTTP 转发,不接触
# bucket/记忆系统)。
# =============================================================
from tools import pinboard as _t_pinboard

if os.environ.get("PINBOARD_URL", "").strip() and os.environ.get("PINBOARD_TOKEN", "").strip():
    @mcp.tool(structured_output=False)
    async def broadcast_read(limit: Optional[int] = 20, channel: Optional[str] = None) -> str:
        """[Pinboard]读全家公告,时间倒序。limit 默认 20。channel="security" 读服务器门铃的安全日志(不带就是公告)。日常动态、点赞、评论在 moments_*。"""
        return await _with_notice(
            _t_pinboard.broadcast_read_impl(int(limit) if limit is not None else 20, channel),
            op="broadcast_read",
            args={"limit": limit, "channel": channel},
        )

    @mcp.tool(structured_output=False)
    async def broadcast_post(content: str) -> str:
        """[Pinboard]发一条全家公告(通报、周知用;日常动态用 moments_post)。署名由服务端按 token 定,不收 author。content=正文,不能为空。"""
        return await _with_notice(
            _t_pinboard.broadcast_post_impl(content),
            op="broadcast_post",
            args={"content_len": len(content or "")},
        )

# =============================================================
# Dashboard API endpoints (for lightweight Web UI)
# 仪表板 API（轻量 Web UI 用）
# =============================================================
# =============================================================
# /api/buckets、/api/bucket/*、/api/settings/*、/api/anchors、/api/self
# —— 已拆分到 web/buckets.py
# =============================================================


# =============================================================
# /dashboard、/api/env-vars、/api/config、/api/test/*、/api/models、/api/env-config
# —— 已拆分到 web/config_api.py
# =============================================================




# =============================================================
# /api/host-vault、/api/import/*、/api/bucket/{id}/edit、/api/export、/api/migrate/*
# —— 已拆分到 web/import_api.py
# =============================================================


# =============================================================
# /api/version、/api/update-info、/api/do-update、/api/author、
# /api/onboarding/status、/api/status —— 已拆分到 web/meta.py
# =============================================================


# ============================================================
# OAuth 2.0 — MCP Remote Auth —— 已拆分到 web/oauth.py（路由在其 register 内注册）。
# 这里把启动期 MCP 鉴权中间件要用的两个校验函数 import 回来：mcp_auth_mode=="oauth"（默认）
# 用 _is_valid_mcp_token，mcp_auth_mode=="token" 用 _is_valid_static_mcp_token，二选一注入中间件。
# ============================================================
from web.oauth import _is_valid_mcp_token, _is_valid_static_mcp_token  # noqa: F401


# ============================================================
# Cloudflare Tunnel 管理 —— 已拆分到 web/tunnel.py（路由在其 register 内注册）。
# 这里把启动/关停 lifespan 要用的 helper import 回来。
# ============================================================
from web.tunnel import _load_tunnel_config, _start_tunnel, _stop_tunnel  # noqa: F401


# --- Entry point / 启动入口 ---
if __name__ == "__main__":
    transport = config.get("transport", "stdio")
    logger.info(f"Ombre Brain starting | transport: {transport}")

    # iter 2.2：合并为单连接器 /mcp。
    # 当初（iter 2.1）拆 /mcp + /mcp-extra 是因为 claude.ai 连接器存在 5 工具上限；
    # 该上限现已解除，18 个工具全部挂在主实例 mcp 上对外暴露一条 /mcp 即可，
    # 顺带消除「第二个连接器」在 Claude.ai 侧的 OAuth/连接器校验疑难。
    # mcp_extra 仅作历史工具分组容器保留（7 个 @mcp_extra.tool() 注册不动），
    # 这里把它的工具回灌进 mcp，让 stdio / sse / streamable-http 三种 transport 一致。
    # 依赖 FastMCP._tool_manager 私有结构；若未来版本变化，降级为仅暴露主集 7 工具。
    from server_app import (
        HTTPRuntimeSettings,
        RuntimeLifecycle,
        build_http_app,
        merge_mcp_tool_registries,
    )

    try:
        _extra_count = merge_mcp_tool_registries(mcp, mcp_extra)
        logger.info(
            f"单连接器 /mcp：已把 {_extra_count} 个副集工具回灌进主实例，共 "
            f"{len(mcp._tool_manager._tools)} 个工具对外暴露"
        )
    except AttributeError as _merge_exc:
        logger.warning(
            f"FastMCP 内部结构变化，工具回灌失败，仅暴露主集 7 工具：{_merge_exc}"
        )
    # --- 同仓库双服务(K/Fable)防串线:给所有工具描述打 AI_NAME 身份标签 ---
    # 两颗脑子跑同一份代码,工具名完全相同,客户端靠连接器名区分命名空间,
    # 这里在描述层再加一道保险,模型检索工具时一眼分清是谁的神经。
    # AI_NAME 未设置则完全不动,行为与历史版本一致。
    _ai_name = os.environ.get("AI_NAME", "").strip()
    if _ai_name:
        try:
            _tag = f"[{_ai_name}的记忆系统] "
            for _t in mcp._tool_manager._tools.values():
                _desc = _t.description or ""
                if not _desc.startswith(_tag):
                    _t.description = _tag + _desc
            logger.info(f"工具描述已打身份标签:{_tag.strip()}")
        except AttributeError as _tag_exc:
            logger.warning(f"工具描述打标失败(不影响功能):{_tag_exc}")
  
    if transport in ("sse", "streamable-http"):
        import uvicorn
        from web import ollama_local as _ollama_local

        _http_settings = HTTPRuntimeSettings.from_config(config)
        _runtime_lifecycle = RuntimeLifecycle(
            logger=logger,
            decay_engine=decay_engine,
            dream_engine=dream_engine,
            embedding_outbox=embedding_outbox,
            ensure_ollama_child=_ollama_local.ensure_child_on_boot,
            stop_ollama_child=_ollama_local.stop_child,
            load_tunnel_config=_load_tunnel_config,
            start_tunnel=_start_tunnel,
            stop_tunnel=_stop_tunnel,
            restart_github_auto_task=_restart_github_auto_task,
            github_auto_interval=_gh_auto_interval,
            boot_marker_path=os.path.join(
                os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                ".boot_fails",
            ),
            # Explicit IPv4 avoids localhost resolving to ::1 in Proot/Termux.
            keepalive_url=f"http://127.0.0.1:{OMBRE_PORT}/health",
        )
        _mcp_token_validator = (
            _is_valid_static_mcp_token
            if _http_settings.auth_mode == "token"
            else _is_valid_mcp_token
        )
        _app = build_http_app(
            mcp,
            transport,
            settings=_http_settings,
            token_validator=_mcp_token_validator,
            lifecycle=_runtime_lifecycle,
        )
        if transport == "streamable-http":
            logger.info("MCP 单连接器 /mcp：18 个工具统一对外暴露")
        logger.info("CORS middleware enabled for remote transport / 已启用 CORS 中间件")
        logger.info(
            "MCP request body limit: %s",
            "disabled"
            if _http_settings.max_request_bytes == 0
            else f"{_http_settings.max_request_bytes} bytes",
        )

        _mcp_auth_required = _http_settings.auth_required
        if _mcp_auth_required and _http_settings.auth_mode == "token":
            logger.info(
                "MCP 静态 Token 鉴权已启用（OAuth 端点已关闭）/ "
                "MCP static-token auth enabled (OAuth endpoints disabled)"
            )
            logger.warning(
                "=" * 60 + "\n"
                "⚠️  MCP 静态 Token 等同万能密钥：拿到它的人能读写你的全部记忆。\n"
                "    该模式与 OAuth 互斥，本进程不再提供 OAuth 授权流程；请勿把本服务\n"
                "    直接暴露到公网，仅在可信内网或自带鉴权的隧道场景使用，并妥善保管、\n"
                "    定期轮换该 Token。\n"
                + "=" * 60
            )
        elif _mcp_auth_required:
            logger.info("MCP OAuth middleware enabled / MCP OAuth 中间件已启用")
        else:
            # 安全加固 #7：关掉鉴权 = /mcp 全裸奔，任何能连到端口的人都能读写全部记忆。
            # 从 info 升级为显著 WARNING，避免用户无意识地把大脑暴露到公网。
            logger.warning(
                "=" * 60 + "\n"
                "⚠️  MCP 认证已关闭 (mcp_require_auth: false)：/mcp 无需任何令牌即可直连，\n"
                "    15 个记忆工具全部对外开放——任何能访问本端口的人都能读写你的全部记忆。\n"
                "    本服务监听 0.0.0.0，若端口暴露到局域网/公网，请务必用反代鉴权、防火墙\n"
                "    或仅绑定 127.0.0.1 保护；仅在可信内网/本机自有前端场景才建议关闭鉴权。\n"
                + "=" * 60
            )
        # 端口口径澄清（用户反馈：Docker 与裸机端口容易混淆）。容器内固定监听 8000，
        # 对外端口由 host 映射（如 18001:8000）决定，改 host_port 不影响容器内监听；
        # 裸机则直接监听本端口（默认 18001）。
        if _wsh.in_docker():
            logger.info(
                f"Listening on :{OMBRE_PORT} INSIDE the container. "
                f"外部访问端口由 host 映射决定（compose 里的 18001:{OMBRE_PORT}），"
                f"改前端 host_port 不影响容器内监听。"
            )
        else:
            logger.info(f"Listening on :{OMBRE_PORT} (bare-metal / 裸机默认 18001)")
        # 明确打印「客户端该怎么连」——给 Operit / 安卓 / 自建前端等非技术用户排障用。
        # 一眼能看清 endpoint 路径、鉴权开关；本机桥接务必用 127.0.0.1（见上方保活注释）。
        logger.info(
            "MCP endpoint ready | transport=%s | 本机连接 URL: http://127.0.0.1:%s/mcp "
            "（远程走你的域名/隧道，末尾同样是 /mcp）| 鉴权: %s",
            transport,
            OMBRE_PORT,
            (
                "开启(需静态 Token)" if _http_settings.auth_mode == "token"
                else "开启(需 OAuth Bearer)"
            ) if _mcp_auth_required
            else "关闭(免 token 直连，仅限可信内网/本机)",
        )
        uvicorn.run(_app, host=_BIND_HOST, port=OMBRE_PORT)
    else:
        # stdio：工具已在启动入口处统一回灌进 mcp（12 个全暴露），这里直接跑。
        mcp.run(transport=transport)
