"""mcp-reload v2 handler：检测 MCP 工具丢失指纹并触发官方全量重载（自愈）。

需求：requirements/requirement-20260928-full-reload.md（方案 B，2026-09-28 用户拍板）
架构依据：design/reload-architecture.md §5.0/§5.1、design/feasibility-pathB.md §1/§2/§4

核心事实（全部经源码实读）：
- 丢工具指纹：``tools.mcp_tool_discovery.get_mcp_status()`` 返回 ``status=="connected"`` 且
  ``tools==0``（mcp_tool_discovery.py:709-719）——与本 bug（连接健康、注册表被清空）精确对应，
  与被 park/断开的 server（status=configured/failed，tools=0）可区分。
- 唯一拿得到 runner 的插件入口：``pre_gateway_dispatch`` hook（gateway/run_inbound.py:74-79，
  传 ``gateway=self``）；``gateway._execute_mcp_reload(event)``（run_turn.py:2568-2649）即官方
  /reload-mcp 全量链路：multiplex scope（:2576-2581）→ shutdown（:2600）→ reprobe（:2602）
  → discover（:2605-2607）→ 遍历 ``_agent_cache`` 全量 refresh（:2628）→ transcript（:2641-2643）。
- hook 派发：async 回调在网关主 loop 上被 await（plugins_dispatch.py:504-506）；
  ``pre_gateway_dispatch`` 不在超时名单（plugins_dispatch.py:42-46），但它是 policy gate
  （:29 注释）——回调内严禁 await 重载（会阻塞当前消息派发 15~300s），只做
  create_task / 交后台线程后立即返回。

触发：每次 dispatch 只读检测（纯读、零副作用、不计入 hook 预算）；命中且未在 5 分钟节流窗内才触发。
首选路径：``asyncio.create_task(gateway._execute_mcp_reload(event))``（与 /reload-mcp 执行环境逐位相同）。
降级路径（gateway 不可得 / 主 loop 不可用）：后台 daemon 线程执行三步
``shutdown_mcp_servers(scope)`` + ``reprobe_tool_availability()`` + ``discover_mcp_tools()``
（带 ``suppress_interactive_oauth()``；multiplex 下先进入 profile 的 home+secret scope，
参照 mcp_tool_lifecycle.py:116-130 的官方姿势），不做 refresh（注册表修好后每 turn prologue
自动追回，turn_context.py:526 gate）。

注：``suppress_interactive_oauth`` 的 ContextVar 跨线程传播到 MCP loop 的机制官方也标注为
“background-discovery thread 可传播”（mcp_oauth.py:365-371 docstring，feasibility-pathB §2.4 标注
不确定）——降级路径与官方同姿势使用，并依赖网关非 console stdin 的兜底。
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import threading
import time
from typing import Any, List, Optional

logger = logging.getLogger(__name__)

# R3：同一指纹连续命中时，最多每 5 分钟触发一次全量重载。
THROTTLE_SECONDS = 300.0


class _State:
    """插件进程内单例状态（网关进程内被重复 import/热载时防御性重建）。

    - ``reload_lock``：插件自备互斥锁——网关官方路径无 reload 互斥（TUI 才有
      methods_tools.py:396），防与用户 /reload-mcp、config watcher 并发 shutdown/discover。
    - ``task``：create_task 对 task 是弱引用，必须持强引用防回收。
    """

    def __init__(self) -> None:
        self.lock = threading.Lock()  # 保护节流时间戳/计数与 task 强引用
        self.reload_lock = threading.Lock()  # 互斥：同一时刻只允许一条重载链路
        self.last_trigger_mono = 0.0  # time.monotonic 节流时间戳
        self.last_trigger_wall = ""  # 上次触发的墙钟 HH:MM（R4 跳过日志用）
        self.skip_count = 0  # 节流窗内累计跳过次数（R3 “跳过并计数”）
        self.task: Optional["asyncio.Task[Any]"] = None
        self.degraded_thread: Optional[threading.Thread] = None


_state = _State()


# ---------------------------------------------------------------------------
# 1. 检测（R1）：每次 dispatch 的轻量只读检测，纯读零副作用
# ---------------------------------------------------------------------------
def _get_status() -> List[dict]:
    """只读状态快照：``tools.mcp_tool_discovery.get_mcp_status``（只读缓存，不碰连接）。

    延迟导入：handler 在网关进程内被 importlib 加载，tools 包在进程启动时才可用；
    独立 getter 也便于测试替换为 mock。
    """
    from tools.mcp_tool_discovery import get_mcp_status  # type: ignore[reportMissingImports]

    return get_mcp_status()


def _fingerprint_hit(entries: List[dict]) -> List[dict]:
    """命中指纹的条目：``status == "connected"`` 且 ``tools == 0``（mcp_tool_discovery.py:709-719）。

    对照：被 park/断开的 server 是 ``session is None`` → ``status="configured"``（或 failed/connecting），
    ``tools=0`` —— 与本事故形态可区分，不命中。
    """
    return [e for e in entries if e.get("status") == "connected" and e.get("tools") == 0]


def _detect_stale() -> Optional[List[dict]]:
    """每次 dispatch 的只读检测。返回：命中列表 / [] 未命中 / None 检测异常（按跳过处理）。"""
    try:
        return _fingerprint_hit(_get_status())
    except Exception as exc:  # 检测失败不崩溃：打 DEBUG 跳过，下个 dispatch 再检
        logger.debug("跳过：get_mcp_status 检测失败: %s", exc)
        return None


def _fmt_stale(stale: List[dict]) -> str:
    """R4 触发日志的 server 摘要：``server=router tools=0 connected``。"""
    return ", ".join(
        f"server={e.get('name', '?')} tools={e.get('tools', '?')} {e.get('status', '?')}"
        for e in stale
    )


# ---------------------------------------------------------------------------
# 2. 修复（R2）：首选官方全量链路 / 降级三步
# ---------------------------------------------------------------------------
async def on_pre_gateway_dispatch(
    event: Any, gateway: Any = None, session_store: Any = None, **kwargs: Any
) -> None:
    """``pre_gateway_dispatch`` 回调（payload 官方契约：event/gateway/session_store，
    run_inbound.py:74-79；回调必须声明这些形参才能收到，plugins_dispatch.py:183-196）。

    流程：只读检测 → 节流 + 互斥 → 排程（create_task 或降级后台线程）→ 立即返回。
    纯观察者，恒返回 None（allow 语义，不干预 dispatch 结果）。
    """
    stale = _detect_stale()
    if stale is None:  # 检测异常：跳过（DEBUG 已在 _detect_stale 内打）
        return None
    if not stale:  # 未命中指纹：零动作
        return None

    now = time.monotonic()
    with _state.lock:
        if now - _state.last_trigger_mono < THROTTLE_SECONDS:
            _state.skip_count += 1
            logger.info(
                "跳过：节流窗内（上次 %s，距上次 %ds，累计跳过 %d 次）",
                _state.last_trigger_wall or "--:--",
                int(now - _state.last_trigger_mono),
                _state.skip_count,
            )
            return None
        if not _state.reload_lock.acquire(blocking=False):
            logger.info("跳过：已有重载在进行中（互斥锁占用）")
            return None
        _state.last_trigger_mono = now
        _state.last_trigger_wall = time.strftime("%H:%M")
        _state.skip_count = 0

    try:
        if gateway is not None and _try_schedule_official(stale, gateway, event):
            return None
        _spawn_degraded(stale, event)  # 锁由后台线程 worker 释放
    except Exception as exc:
        # 兜底：排程失败绝不允许互斥锁泄漏（否则后续窗口永远无法自愈）
        _state.reload_lock.release()
        logger.warning("失败：reload 排程失败: %s（将在下个窗口重试）", exc)
    return None


def _try_schedule_official(stale: List[dict], gateway: Any, event: Any) -> bool:
    """首选路径：async 回调内 ``asyncio.create_task(gateway._execute_mcp_reload(event))``，
    回调立即返回（严禁在此 await 重载 —— policy gate 会阻塞消息派发）。

    - 任务在网关主 loop 上执行，与 /reload-mcp 执行环境逐位相同；multiplex scope、
      全会话 refresh、transcript 均由官方函数内部完成（run_turn.py:2576-2649）。
    - event 直接用 hook 入站的 MessageEvent（官方调用点同样直接传入站事件，
      slash_commands.py:1073/1089；``_execute_mcp_reload`` 只用 ``event.source``）。
    - 提交失败关闭协程 —— 与 ``agent.async_utils.safe_schedule_threadsafe`` 的反泄漏
      语义一致（裸 ``run_coroutine_threadsafe``/create_task 在 loop 关闭竞态下会泄漏
      “coroutine was never awaited”，async_utils.py:3-7）。
    """
    try:
        loop = asyncio.get_running_loop()
        coro = gateway._execute_mcp_reload(event)  # 仅创建协程对象，不在回调内 await
    except Exception as exc:
        logger.warning("首选路径提交失败: %s；降级后台线程三步", exc)
        return False
    try:
        task = loop.create_task(coro)
    except RuntimeError:
        # loop 关闭竞态：关闭协程防泄漏，降级后台线程
        if asyncio.iscoroutine(coro):
            coro.close()
        logger.warning("首选路径提交失败: loop 不可用；降级后台线程三步")
        return False
    except Exception as exc:
        if asyncio.iscoroutine(coro):
            coro.close()
        logger.warning("首选路径提交失败: %s；降级后台线程三步", exc)
        return False

    _state.task = task  # asyncio 对 task 弱引用，必须持强引用
    task.add_done_callback(_on_reload_done)  # 消费异常 + 释放互斥锁
    logger.info("触发：detect mcp-stale (%s) → full reload scheduled", _fmt_stale(stale))
    return True


def _on_reload_done(task: "asyncio.Future[Any]") -> None:
    """任务收尾：R3 失败不崩溃、打 WARNING（含异常类型），下个窗口再试；无论如何释放互斥锁。"""
    try:
        exc = task.exception()
        if exc is not None:
            logger.warning("失败：reload failed: %s（将在下个窗口重试）", exc)
            return
        # 官方 _execute_mcp_reload 吞异常只返回本地化文案（run_turn.py:2647-2649），
        # 无法靠 task.exception() 判定失败（LOW-1）；按状态语义复查：重载已完成后再看指纹，
        # 仍命中 = 未恢复 → 补打插件侧失败日志。
        try:
            stale = _fingerprint_hit(_get_status())
        except Exception as status_exc:
            logger.warning("失败：reload 后状态复查异常: %s（将在下个窗口重试）", status_exc)
            return
        if stale:
            logger.warning("失败：reload 完成但指纹仍命中（%s）（将在下个窗口重试）", _fmt_stale(stale))
        else:
            logger.info("成功：full reload 完成，MCP 工具恢复")
    except asyncio.CancelledError:
        logger.warning("失败：reload cancelled（将在下个窗口重试）")
    except Exception as exc:
        logger.warning("失败：reload done 回调异常: %s（将在下个窗口重试）", exc)
    finally:
        with _state.lock:
            _state.task = None
        _state.reload_lock.release()


def _spawn_degraded(stale: List[dict], event: Any) -> None:
    """降级路径：后台 daemon 线程执行三步（参 feasibility-pathB §2：三函数全同步阻塞，
    官方就是从线程池线程调用，run_turn.py:2600/2607）。线程 daemon 且可放弃，绝不放主 loop。"""
    thread = threading.Thread(
        target=_run_degraded, args=(event,), name="mcp-reload-degraded", daemon=True
    )
    _state.degraded_thread = thread
    logger.info("触发：detect mcp-stale (%s) → degraded three-step reload scheduled", _fmt_stale(stale))
    thread.start()


def _run_degraded(event: Any) -> None:
    """降级 worker 主体：失败打 WARNING 不崩溃；互斥锁由 finally 释放。"""
    try:
        _degraded_three_step(event)
    except Exception as exc:
        logger.warning("失败：reload failed: %s（将在下个窗口重试）", exc)
    finally:
        _state.reload_lock.release()


def _degraded_three_step(event: Any) -> None:
    """三步降级：shutdown → reprobe → discover（带 OAuth 抑制与 multiplex 作用域），不做 refresh。

    - 不做 refresh：注册表修复后 ``has_registered_mcp_tools()`` 转 True，运行中会话下个 turn
      prologue 自动追加（turn_context.py:526 gate → :1024），新会话构建期直接拿到
      （reload-architecture.md §5.1 方案 B 降级档）。
    - multiplex：必须先 set_hermes_home_override + 进 profile secret scope，否则
      ``scope=None`` 退化为进程级通配拆所有 profile、且 discover 读空配置
      （feasibility-pathB §2.1/§2.3）。
    - ``suppress_interactive_oauth``：与官方同上下文姿势（run_turn.py:2605-2606）。
    """
    source = getattr(event, "source", None)
    profile_name = (getattr(source, "profile", None) or "").strip() if source is not None else ""
    # 降级路径无 runner 读不到 gateway.config.multiplex_profiles：以 source.profile 为信号
    # （multiplex 下分发自带 profile 标记，run_turn.py:2628 亦用 event.source.profile）。
    multiplex = bool(profile_name)
    profile_home: Optional[str] = None
    if profile_name:
        profile_home = _resolve_profile_home(profile_name)
        if profile_home is None:
            multiplex = False  # 目标 profile 不可解析 → 退回 launch-profile 语义

    with _profile_scope(profile_home):
        reload_scope = _current_scope_key() if multiplex else None
        shutdown = _get_shutdown()
        reprobe = _get_reprobe()
        discover = _get_discover()
        suppress_oauth = _get_suppress_oauth()

        shutdown(scope=reload_scope)  # 同步阻塞 ≤15s；线程安全（内部调度 MCP loop）
        reprobe()  # 纯缓存失效（check_fn verdict + get_tool_definitions memo）
        with suppress_oauth():
            discover()  # 幂等；阻塞：等 discovery 锁 ≤320s + 连接 ≤300s（后台线程专属）


def _resolve_profile_home(profile_name: str) -> Optional[str]:
    """后台线程解析 profile 目录（无 runner，不依赖 runner 私有方法；与 run.py:4495-4506 同向）。"""
    try:
        from hermes_cli.profiles import get_profile_dir, profile_exists  # type: ignore[reportMissingImports]

        if not profile_exists(profile_name):
            return None
        return str(get_profile_dir(profile_name))
    except Exception as exc:
        logger.warning("profile %r 解析失败，退回 launch-profile 语义: %s", profile_name, exc)
        return None


@contextlib.contextmanager
def _profile_scope(profile_home: Optional[str]) -> Any:
    """multiplex 降级：进入 profile 的 hermes-home + secret scope（参照 mcp_tool_lifecycle.py:116-130 的
    官方姿势：set_hermes_home_override + set_secret_scope(build_profile_secret_scope(home), profile_home)）。
    作用域进入后 ``registry.current_scope_key()`` 才解析到本 profile（registry.py:447-448）。"""
    if not profile_home:
        yield
        return
    from hermes_constants import (  # type: ignore[reportMissingImports]
        reset_hermes_home_override,
        set_hermes_home_override,
    )
    from agent.secret_scope import (  # type: ignore[reportMissingImports]
        build_profile_secret_scope,
        reset_secret_scope,
        set_secret_scope,
    )
    from pathlib import Path

    home_token = secret_token = None
    try:
        home_token = set_hermes_home_override(profile_home)
        secret_token = set_secret_scope(
            build_profile_secret_scope(Path(profile_home)), profile_home=profile_home
        )
        yield
    finally:
        if secret_token is not None:
            reset_secret_scope(secret_token)
        if home_token is not None:
            reset_hermes_home_override(home_token)


def _current_scope_key() -> str:
    """官方等价 scope 计算（run_turn.py:2590）：``registry.current_scope_key()``。"""
    from tools.registry import registry  # type: ignore[reportMissingImports]

    return registry.current_scope_key()


# ---------------------------------------------------------------------------
# 3. 降级三步的模块级间接层（延迟导入 + 测试可替换）
# ---------------------------------------------------------------------------
def _get_shutdown() -> Any:
    from tools.mcp_tool_lifecycle import shutdown_mcp_servers  # type: ignore[reportMissingImports]

    return shutdown_mcp_servers


def _get_reprobe() -> Any:
    from tools.mcp_tool_agent import reprobe_tool_availability  # type: ignore[reportMissingImports]

    return reprobe_tool_availability


def _get_discover() -> Any:
    from tools.mcp_tool_discovery import discover_mcp_tools  # type: ignore[reportMissingImports]

    return discover_mcp_tools


def _get_suppress_oauth() -> Any:
    from tools.mcp_oauth import suppress_interactive_oauth  # type: ignore[reportMissingImports]

    return suppress_interactive_oauth