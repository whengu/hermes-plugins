"""mcp-reload handler：会话开始与压缩后自动强制重载 MCP 工具表。

技术路径（需求文档 requirement-20260927-mcp-reload.md）：
1. on_session_start hook（agent/conversation_loop.py 触发，每会话一次）
2. post_auxiliary_call hook（aux_task == "compression" 时触发）
3. 强制重载：shutdown → discover → refresh（同 /reload-mcp 的强制路径，非幂等）

agent 获取途径（源码依据）：
- CLI 进程：cli._active_agent_ref（hermes_cli/cli_agent_setup_mixin.py:703 设置）
- TUI gateway 进程：tui_gateway.server._sessions[session_id]["agent"]
  （tui_gateway/server.py:90 _sessions dict，_attach_built_agent 写入）

重载在后台 daemon 线程执行，不阻塞会话流程；按 session_id 去抖，
避免 post_auxiliary_call 重试时重复触发。
"""

import logging
import threading
import time
from typing import Any, Optional

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# MCP 工具函数（模块级导入，测试时可替换为 mock）
# 生产环境：hermes-agent 进程内 tools 包可用；测试环境：ImportError → None
# ---------------------------------------------------------------------------
try:
    from tools.mcp_tool_lifecycle import shutdown_mcp_servers as _shutdown_mcp_servers  # type: ignore[reportMissingImports]
    from tools.mcp_tool_discovery import discover_mcp_tools as _discover_mcp_tools  # type: ignore[reportMissingImports]
    from tools.mcp_tool_agent import refresh_agent_mcp_tools as _refresh_agent_mcp_tools  # type: ignore[reportMissingImports]
except ImportError:  # pragma: no cover - 测试环境无 tools 包
    _shutdown_mcp_servers = None  # type: ignore[assignment]
    _discover_mcp_tools = None  # type: ignore[assignment]
    _refresh_agent_mcp_tools = None  # type: ignore[assignment]

# ---------------------------------------------------------------------------
# 去抖状态：正在重载的 session_id 集合
# ---------------------------------------------------------------------------
_reload_in_progress: set = set()
_reload_lock = threading.Lock()

# 测试开关：False 时同步执行（测试用）
_async_execution = True


# ---------------------------------------------------------------------------
# agent 解析
# ---------------------------------------------------------------------------
def _resolve_agent(session_id: str = "") -> Optional[Any]:
    """解析当前会话的 agent 对象。

    策略 1（CLI 进程）：cli._active_agent_ref
        源码：cli.py:409 定义，hermes_cli/cli_agent_setup_mixin.py:703 赋值。
        仅在 CLI 进程可用；TUI gateway 进程不导入 cli 模块。

    策略 2（TUI gateway 进程）：tui_gateway.server._sessions[session_id]["agent"]
        源码：tui_gateway/server.py:90 _sessions dict，
        _attach_built_agent（server.py:1033）写入 current["agent"] = agent。
        仅在 TUI gateway 进程可用。

    返回 agent 对象，或 None（无法解析时调用方跳过 refresh 步骤）。
    """
    # 策略 1：CLI 进程
    try:
        import cli  # type: ignore[reportMissingImports]

        agent = getattr(cli, "_active_agent_ref", None)
        if agent is not None:
            sid = str(getattr(agent, "session_id", "") or "")
            if not session_id or sid == session_id:
                return agent
    except Exception:
        pass

    # 策略 2：TUI gateway 进程
    if session_id:
        try:
            from tui_gateway import server as tui_server  # type: ignore[reportMissingImports]

            with tui_server._sessions_lock:
                sess = tui_server._sessions.get(session_id)
            if sess and sess.get("agent"):
                return sess["agent"]
        except Exception:
            pass

    return None


# ---------------------------------------------------------------------------
# 强制重载逻辑
# ---------------------------------------------------------------------------
def _do_reload(session_id: str = "") -> None:
    """执行强制 MCP 重载：shutdown → discover → refresh。

    必须走强制路径（非幂等）：普通 discover_mcp_tools 在连接存在时跳过，
    不能用作重载。shutdown 关闭现有连接后，discover 会重新连接并拉取
    tools/list，refresh 刷新会话 agent 的工具快照。

    与 /reload-mcp 的 parity 差异（PM 决策不补齐）：
    - 不调用 reprobe_tool_availability()：插件核心目标（注册表与服务端一致）
      已由 shutdown+discover 达成；check_fn 可用性重探测由 /reload-mcp 显式触发。
    - 不传 enabled_override：配置变更由既存 config watcher
      （_check_config_mcp_changes → 完整 _reload_mcp）处理，
      插件只覆盖会话开始/压缩触发场景。
    """
    if (
        _shutdown_mcp_servers is None
        or _discover_mcp_tools is None
        or _refresh_agent_mcp_tools is None
    ):
        logger.warning("mcp-reload: MCP tools 包不可用，跳过重载 (session=%s)", session_id)
        return

    logger.info("mcp-reload: 开始强制 MCP 重载 (session=%s)", session_id)

    # 步骤 1：关闭现有 MCP 连接
    _shutdown_mcp_servers()  # type: ignore[operator]

    # 步骤 2：重新 discover（重新连接 + 拉取 tools/list）
    _discover_mcp_tools()  # type: ignore[operator]

    # 步骤 3：刷新会话 agent 工具
    agent = _resolve_agent(session_id)
    if agent is not None:
        _refresh_agent_mcp_tools(agent, quiet_mode=True)  # type: ignore[operator]
        logger.info("mcp-reload: agent 工具已刷新 (session=%s)", session_id)
    else:
        logger.warning(
            "mcp-reload: 无法解析 agent，跳过 refresh（shutdown+discover 仍已执行）(session=%s)",
            session_id,
        )

    logger.info("mcp-reload: 强制 MCP 重载完成 (session=%s)", session_id)


# ---------------------------------------------------------------------------
# 触发重载（去抖 + 异步）
# ---------------------------------------------------------------------------
def _trigger_reload(session_id: str = "") -> None:
    """触发去抖后的异步重载。

    去抖：同一 session_id 的重载进行中时跳过（处理 post_auxiliary_call
    按物理 attempt 触发、重试时重复触发的问题）。

    异步：重载在后台 daemon 线程执行，不阻塞会话流程
    （shutdown/discover 是重量级同步操作，可阻塞 15-60s）。
    """
    with _reload_lock:
        if session_id in _reload_in_progress:
            logger.debug(
                "mcp-reload: 重载进行中，跳过 (session=%s)", session_id
            )
            return
        _reload_in_progress.add(session_id)

    def _run() -> None:
        try:
            _do_reload(session_id)
        except Exception:
            logger.exception("mcp-reload: 重载失败 (session=%s)", session_id)
        finally:
            with _reload_lock:
                _reload_in_progress.discard(session_id)

    if _async_execution:
        threading.Thread(
            target=_run, daemon=True, name=f"mcp-reload-{session_id}"
        ).start()
    else:
        _run()


# ---------------------------------------------------------------------------
# Hook 回调
# ---------------------------------------------------------------------------
def on_session_start(
    session_id: str = "", model: str = "", platform: str = "", **kwargs: Any
) -> None:
    """on_session_start hook：新会话首次 turn 触发（每会话一次）。

    触发时机：agent/conversation_loop.py:792，系统提示构建后、工具循环前。
    返回值：忽略（observer-only）。
    """
    logger.info(
        "mcp-reload: on_session_start (session=%s, model=%s, platform=%s)",
        session_id,
        model,
        platform,
    )
    _trigger_reload(session_id)
    return None


def on_post_auxiliary_call(
    aux_task: str = "", session_id: str = "", **kwargs: Any
) -> None:
    """post_auxiliary_call hook：辅助模型调用完成后触发。

    仅 aux_task == "compression" 时触发重载（压缩完成后工具表可能因
    服务端状态变化而脱节）。其他辅助任务（title_generation、moa_aggregator
    等）不触发。

    触发时机：agent/auxiliary_hooks.py:177 _fire(POST_AUXILIARY_CALL, **payload)，
    每次物理 provider attempt 触发（含重试）。去抖逻辑处理重试场景。
    返回值：忽略（observer-only）。
    """
    if aux_task != "compression":
        logger.debug(
            "mcp-reload: aux_task=%s 非 compression，跳过", aux_task
        )
        return None
    logger.info(
        "mcp-reload: post_auxiliary_call compression (session=%s)", session_id
    )
    _trigger_reload(session_id)
    return None


# ---------------------------------------------------------------------------
# 测试辅助
# ---------------------------------------------------------------------------
def _wait_for_reload_complete(timeout: float = 5.0) -> bool:
    """等待所有进行中的重载完成。测试用。

    返回 True 表示所有重载已完成，False 表示超时。
    """
    start = time.time()
    while time.time() - start < timeout:
        with _reload_lock:
            if not _reload_in_progress:
                return True
        time.sleep(0.01)
    return False
