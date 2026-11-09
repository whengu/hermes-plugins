"""mcp-reload handler：检测 MCP 工具丢失指纹并触发官方全量重载（自愈）。

需求：requirements/requirement-20260928-full-reload.md（方案 B，2026-09-28 用户拍板）
架构依据：design/reload-architecture.md §5.0/§5.1、design/feasibility-pathB.md §1/§2/§4

检测语义（v2.1，修 HIGH-1/HIGH-3）
--------------------------------
``connected && tools==0`` 本身不是事故指纹：它同时是「合法零工具 server」和「连接建立中
间态（session 已发布、工具名尚未写入）」的形态。因此命中必须同时满足：

1. **有基线**：本进程内曾观测到该 server 注册过 ≥1 个工具（``_state.known_tool_counts``）。
   从未注册过工具的相连 server 视为合法零工具（resources-only、工具名全被过滤/冲突），
   不触发；可用插件配置 ``expected_zero_tool_servers`` 显式放行。
2. **连续采样确认**：同一 server 的零工具状态至少跨 ``ZERO_TOOL_CONFIRM_GAP`` 秒被采样
   到 ``ZERO_TOOL_CONFIRM_SAMPLES`` 次，且从首次观测起已持续 ``ZERO_TOOL_MIN_AGE`` 秒。
   任何一次采样不命中即清零——首次连接/park 复活/reload 后的「session 有、名字空」窗口
   不会被放大成全量拆建。
3. **失败退避**：连续 ``MAX_CONSECUTIVE_FAILURES`` 次重载后指纹仍命中 → 停止自动重载并
   WARNING 要求人工介入，把「每 5 分钟自伤」变成一次明确上报。

核心事实（符号引用，行号会漂移）：
- 丢工具指纹取自 ``tools.mcp_tool_discovery.get_mcp_status()`` 的 ``status``/``tools``
  （``status`` 由 ``session is not None`` 决定，``tools`` 来自 ``_registered_tool_names``）。
- 唯一拿得到 runner 的插件入口：``pre_gateway_dispatch`` hook（传 ``gateway=self``）；
  ``gateway._execute_mcp_reload(event)`` 即官方 /reload-mcp 全量链路：
  multiplex scope → shutdown → reprobe → discover → 遍历 ``_agent_cache`` 全量 refresh →
  transcript。该函数吞异常只返回本地化文案，故「任务无异常」不等于「成功」，收尾必须按
  状态语义复查。
- ``pre_gateway_dispatch`` 是 policy gate：回调内严禁 await 重载（会阻塞当前消息派发
  15~300s），只做 create_task / 交后台线程后立即返回。

触发：每次 dispatch 只读检测（只读缓存，不碰连接；会触发一次 config 读取与 profile
secret 映射构建，均带缓存，不改变任何连接/注册表状态）；确认命中且未在 5 分钟节流窗内才触发。
首选路径：``asyncio.create_task(gateway._execute_mcp_reload(event))``（与 /reload-mcp 执行环境逐位相同）。
降级路径（gateway 不可得 / 主 loop 不可用）：后台 daemon 线程执行三步
``shutdown_mcp_servers(scope)`` + ``reprobe_tool_availability()`` + ``discover_mcp_tools()``
（带 ``suppress_interactive_oauth()``；进程按 scope 记账、或 ``gateway.config.multiplex_profiles``
为真时先进入目标 profile 的 home+secret scope，并以 ``registry.current_scope_key()`` 作为拆除
作用域——**绝不在 multiplex 进程里传 ``scope=None``**，那会拆掉所有 profile 的连接并停掉共享
MCP loop），不做 refresh（注册表修好后每 turn prologue 自动追回）。三步返回后与首选路径共用
同一套收尾复查（``_known_loss`` + 2s 二次采样 + 连续失败停止），所以降级路径同样有界。

注：``suppress_interactive_oauth`` 的 ContextVar 跨线程传播到 MCP loop 的机制官方也标注为
“background-discovery thread 可传播”——降级路径与官方同姿势使用，并依赖网关非 console
stdin 的兜底。
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import importlib
import logging
import threading
import time
from typing import Any, Dict, FrozenSet, List, Optional

logger = logging.getLogger(__name__)

# R3：同一指纹连续命中时，最多每 5 分钟触发一次全量重载。
THROTTLE_SECONDS = 300.0

# HIGH-3：连续采样确认。相邻采样至少间隔 5s，且零工具状态需持续 30s（远大于 tools/list 往返）。
ZERO_TOOL_CONFIRM_SAMPLES = 2
ZERO_TOOL_CONFIRM_GAP = 5.0
ZERO_TOOL_MIN_AGE = 30.0

# HIGH-1：连续 K 次重载后指纹仍命中 → 停止自动重载（指纹自然消失后自动恢复）。
MAX_CONSECUTIVE_FAILURES = 3

# MEDIUM-2：单次重载占用互斥锁的硬上限；超过即视为上一轮已挂死，放弃并允许新尝试。
RELOAD_STALE_DEADLINE = 900.0

# MEDIUM-3：收尾复查抗并发噪声——首次仍命中时 2s 后再采一次，两次都命中才判失败。
VERIFY_RETRY_DELAY = 2.0

# MEDIUM-1：检测异常按次数节流 WARNING（首次 + 每 N 次）。
DETECT_FAILURE_WARN_EVERY = 50

# HIGH-1：合法零工具 server 允许列表（由 ``configure()`` 从插件配置注入）。
_config: Dict[str, FrozenSet[str]] = {"expected_zero_tool_servers": frozenset()}


def configure(*, expected_zero_tool_servers: Any = ()) -> None:
    """注入插件配置（``plugins.entries.mcp-reload.settings.*``）。幂等，可在注册期调用。"""
    if isinstance(expected_zero_tool_servers, str):
        candidates = [part.strip() for part in expected_zero_tool_servers.split(",")]
    elif isinstance(expected_zero_tool_servers, (list, tuple, set, frozenset)):
        candidates = [str(item).strip() for item in expected_zero_tool_servers]
    else:
        candidates = []
    names = frozenset(item for item in candidates if item)
    _config["expected_zero_tool_servers"] = names
    _state.expected_zero_tool_servers = names


class _Pending:
    """某 server 的零工具采样状态。``first_mono`` 是首次观测时刻，用于最小持续时间判定。"""

    __slots__ = ("first_mono", "last_mono", "samples")

    def __init__(self, now: float) -> None:
        self.first_mono = now
        self.last_mono = now
        self.samples = 1


class _ScopeRefused(RuntimeError):
    """无法证明正确的拆除作用域：拒绝执行，绝不退化成进程级通配拆除。"""


class _State:
    """插件进程内单例状态（网关进程内被重复 import/热载时防御性重建）。

    - ``reload_lock``：插件自备互斥锁——**仅**串行化插件自身发起的重载；用户 /reload-mcp、
      config watcher、TUI RPC 不经过它（已知残留，内核内部锁保证数据结构安全）。
    - ``task``：create_task 对 task 是弱引用，必须持强引用防回收；读写都在网关主 loop 线程。
    - ``reload_token``：互斥锁的代际令牌。看门狗接管或正常释放都会推进令牌，旧 worker 的
      ``finally`` 因此不会误释放新持有者的锁。
    """

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.reload_lock = threading.Lock()
        # 节流按 profile scope 记账：multiplex 下 A 的一次重载不得把 B 的自愈压后 5 分钟。
        self.last_trigger_by_scope: Dict[str, float] = {}
        self.last_trigger_wall_by_scope: Dict[str, str] = {}
        # 最近一次任意 scope 的触发（观测字段，不参与节流判定）。
        self.last_trigger_mono = 0.0
        self.last_trigger_wall = ""
        self.skip_count = 0
        self.throttle_warned = False
        self.lock_busy_warned = False
        self.task: Optional["asyncio.Task[Any]"] = None
        self.verify_task: Optional["asyncio.Task[Any]"] = None
        self.degraded_thread: Optional[threading.Thread] = None
        self.last_degraded_thread: Optional[threading.Thread] = None
        self.reload_started_mono = 0.0
        self.reload_token = 0
        self.reload_owner = ""
        self.pending: Dict[tuple[str, str], _Pending] = {}
        self.known_tool_counts: Dict[tuple[str, str], int] = {}
        self.failures: Dict[str, int] = {}
        self.takeovers_by_scope: Dict[str, int] = {}
        self.auto_disabled_scopes: set[str] = set()
        self.detect_failures = 0
        self.capability_checked = False
        self.disabled = False
        self.disabled_reason = ""
        self.scope_warned = False
        self.expected_zero_tool_servers: FrozenSet[str] = _config["expected_zero_tool_servers"]


_state = _State()


# ---------------------------------------------------------------------------
# 1. 能力探测（MEDIUM-5）：缺失内核符号时一次 WARNING + 自禁用，绝不每窗口走降级
# ---------------------------------------------------------------------------
def _probe_symbol(module_name: str, attr: str) -> Any:
    """延迟导入 + getattr；独立函数便于测试模拟内核改名/移模块。"""
    module = importlib.import_module(module_name)
    return getattr(module, attr)


_CORE_SYMBOLS = (
    ("tools.mcp_tool_discovery", "get_mcp_status"),
    ("tools.mcp_tool_lifecycle", "shutdown_mcp_servers"),
    ("tools.mcp_tool_agent", "reprobe_tool_availability"),
    ("tools.mcp_tool_discovery", "discover_mcp_tools"),
    ("tools.mcp_oauth", "suppress_interactive_oauth"),
)


def _disable(reason: str) -> None:
    if not _state.disabled:
        _state.disabled = True
        _state.disabled_reason = reason
        logger.warning("禁用：%s；mcp-reload 不再检测/重载（需升级插件或回退内核）", reason)


def _ensure_capabilities(gateway: Any) -> bool:
    """首次 hook 调用做一次性能力探测。True = 继续；False = 已自禁用。"""
    if _state.capability_checked:
        return not _state.disabled
    _state.capability_checked = True
    missing: List[str] = []
    for module_name, attr in _CORE_SYMBOLS:
        try:
            if _probe_symbol(module_name, attr) is None:
                missing.append(f"{module_name}.{attr}")
        except Exception:  # noqa: BLE001 - 任何导入/shape 失败都算能力缺失
            missing.append(f"{module_name}.{attr}")
    if missing:
        _disable("缺少内核符号: " + ", ".join(missing))
        return False
    if gateway is not None and not callable(getattr(gateway, "_execute_mcp_reload", None)):
        # 降级三步仍是受支持路径（scope 已修正），所以不整体禁用；但必须让人看见首选路径缺失。
        logger.warning(
            "降级：gateway 无 _execute_mcp_reload（内核改名/移除？），首选路径不可用；"
            "后续命中将走降级三步（按目标 profile scope 拆除）"
        )
    return True


def _validate_entries(entries: Any) -> Optional[str]:
    """把 ``get_mcp_status()`` 返回值当外部契约校验（MEDIUM-5）。返回问题描述或 None。"""
    if not isinstance(entries, list):
        return f"返回值类型 {type(entries).__name__}，期望 list"
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict):
            return f"第 {index} 条不是 dict"
        if not isinstance(entry.get("name"), str) or not entry.get("name"):
            return f"第 {index} 条缺 name"
        if not isinstance(entry.get("status"), str):
            return f"第 {index} 条缺 status"
        tools = entry.get("tools")
        if not isinstance(tools, int) or isinstance(tools, bool):
            return f"第 {index} 条 tools 非 int（{type(tools).__name__}）"
    return None


# ---------------------------------------------------------------------------
# 2. 检测（R1）：只读快照 + 基线 + 连续采样确认
# ---------------------------------------------------------------------------
def _get_status() -> List[dict]:
    """只读状态快照：``tools.mcp_tool_discovery.get_mcp_status``（只读缓存，不碰连接）。

    延迟导入：handler 在网关进程内被 importlib 加载，tools 包在进程启动时才可用；
    独立 getter 也便于测试替换为 mock。
    """
    from tools.mcp_tool_discovery import get_mcp_status

    return get_mcp_status()


def _event_profile(event: Any) -> str:
    source = getattr(event, "source", None)
    if source is None:
        return ""
    return (getattr(source, "profile", None) or "").strip()


def _scope_identity() -> str:
    """当前 profile 作用域标识（用于把「曾经有工具」的基线按 profile 隔离）。

    multiplex 下不同 profile 可能有同名 server（一个 30 工具、一个合法 0 工具）；按裸名字
    记基线会让 B 继承 A 的基线并误判为丢工具。HOME override 是当前 profile 视图的既有事实，
    单 profile 进程为空串。
    """
    try:
        from hermes_constants import get_hermes_home_override, hermes_home_key

        override = get_hermes_home_override()
        return hermes_home_key(override) if override else ""
    except Exception:
        return ""


def _state_key(scope_id: str, name: str) -> tuple[str, str]:
    return (scope_id, name)


def _note_detect_failure(exc: BaseException) -> None:
    with _state.lock:
        _state.detect_failures += 1
        count = _state.detect_failures
    if count == 1 or count % DETECT_FAILURE_WARN_EVERY == 0:
        logger.warning(
            "跳过：get_mcp_status 检测失败（第 %d 次）: %s: %s", count, type(exc).__name__, exc
        )
    else:
        logger.debug("跳过：get_mcp_status 检测失败（第 %d 次）: %s", count, exc)


def _evaluate_locked(entries: List[dict], now: float, scope_id: str) -> List[dict]:
    """在 ``_state.lock`` 内执行：更新基线 → 采样确认 → 返回已确认的丢工具条目。"""
    # 1) 任何「connected 且 tools>0」的观测都刷新基线，并清掉该 server 的待确认采样。
    for entry in entries:
        key = _state_key(scope_id, entry["name"])
        if entry["status"] == "connected" and entry["tools"] > 0:
            _state.known_tool_counts[key] = entry["tools"]
            _state.pending.pop(key, None)

    confirmed: List[dict] = []
    seen: set[tuple[str, str]] = set()
    zero_seen: set[tuple[str, str]] = set()
    for entry in entries:
        key = _state_key(scope_id, entry["name"])
        name = entry["name"]
        seen.add(key)
        zero = entry["status"] == "connected" and entry["tools"] == 0
        if not zero:
            _state.pending.pop(key, None)
            continue
        if name in _state.expected_zero_tool_servers:
            _state.pending.pop(key, None)
            continue
        if not _state.known_tool_counts.get(key):
            # 从未观测到工具：合法零工具 server（resources-only / 名字全被过滤），不是丢工具。
            _state.pending.pop(key, None)
            continue
        zero_seen.add(key)
        pending = _state.pending.get(key)
        if pending is None:
            _state.pending[key] = _Pending(now)
            logger.debug(
                "采样：%s connected 且 tools=0（1/%d），等待至少 %.0fs 后复核",
                name, ZERO_TOOL_CONFIRM_SAMPLES, ZERO_TOOL_CONFIRM_GAP,
            )
            continue
        if now - pending.last_mono >= ZERO_TOOL_CONFIRM_GAP:
            pending.samples += 1
            pending.last_mono = now
        if (
            pending.samples >= ZERO_TOOL_CONFIRM_SAMPLES
            and now - pending.first_mono >= ZERO_TOOL_MIN_AGE
        ):
            confirmed.append(entry)

    # 2) 本 profile 已不在快照里的 server 不保留采样状态（不能误清其它 profile 的 pending）。
    for key in [item for item in _state.pending if item[0] == scope_id and item not in seen]:
        _state.pending.pop(key, None)

    # 3) 本 profile 的指纹自然消失（工具回来了）时恢复自动重载：给出限次失败后的自愈出口。
    if scope_id in _state.auto_disabled_scopes and not zero_seen:
        _state.auto_disabled_scopes.discard(scope_id)
        _state.failures.pop(scope_id, None)
        _state.takeovers_by_scope.pop(scope_id, None)
        logger.warning("恢复：丢工具指纹已消失，重新启用自动重载（scope=%s）", scope_id or "default")
    return confirmed


def _detect_stale(now: Optional[float] = None, scope_id: Optional[str] = None) -> Optional[List[dict]]:
    """每次 dispatch 的只读检测。返回：已确认命中列表 / [] 未确认 / None 检测异常。"""
    now = time.monotonic() if now is None else now
    if scope_id is None:
        scope_id = _scope_identity()
    try:
        entries = _get_status()
    except Exception as exc:  # 检测失败不崩溃：计数 + 周期 WARNING，下个 dispatch 再检
        _note_detect_failure(exc)
        return None
    with _state.lock:
        _state.detect_failures = 0
    problem = _validate_entries(entries)
    if problem is not None:
        _disable("get_mcp_status 返回契约不匹配: " + problem)
        return None
    with _state.lock:
        return _evaluate_locked(entries, now, scope_id)


def _known_loss() -> List[dict]:
    """收尾复查用：已建立基线的 server 现在 connected 且 tools==0（不做采样确认）。

    检查本身也会刷新基线，使「重载成功」后的下一次判定以新工具数为准。
    """
    entries = _get_status()
    problem = _validate_entries(entries)
    if problem is not None:
        raise RuntimeError(problem)
    scope_id = _scope_identity()
    with _state.lock:
        for entry in entries:
            key = _state_key(scope_id, entry["name"])
            if entry["status"] == "connected" and entry["tools"] > 0:
                _state.known_tool_counts[key] = entry["tools"]
                # 工具回来了：旧采样证据必须作废，否则一次成功重载后残留的 pending
                # （samples≥2、first_mono 很旧）会让下一个瞬时零采样直接确认（HIGH-3 回流）。
                _state.pending.pop(key, None)
        lost = [
            entry for entry in entries
            if entry["status"] == "connected"
            and entry["tools"] == 0
            and _state.known_tool_counts.get(_state_key(scope_id, entry["name"]))
            and entry["name"] not in _state.expected_zero_tool_servers
        ]
    return lost


def _fmt_stale(stale: List[dict]) -> str:
    """R4 触发日志的 server 摘要：``server=router tools=0 connected``。"""
    return ", ".join(
        f"server={e.get('name', '?')} tools={e.get('tools', '?')} {e.get('status', '?')}"
        for e in stale
    )


# ---------------------------------------------------------------------------
# 3. 作用域判定（HIGH-2 / MEDIUM-4）：检测与修复必须落在同一个 profile scope
# ---------------------------------------------------------------------------
def _multiplex_flag(gateway: Any) -> bool:
    config = getattr(gateway, "config", None) if gateway is not None else None
    return bool(getattr(config, "multiplex_profiles", False))


def _process_serves_routed_profiles() -> bool:
    """进程是否按 profile scope 记账 MCP 连接（multiplex 或外来的 HERMES_HOME override）。

    导入失败时 **fail closed**（返回 True）：宁可要求一个可证明的 scope，也不退化成通配拆除。
    """
    try:
        from agent.secret_scope import is_multiplex_active, serves_routed_profile

        return bool(is_multiplex_active() or serves_routed_profile())
    except Exception:
        return True


def _requires_scoped_teardown(gateway: Any) -> bool:
    return _multiplex_flag(gateway) or _process_serves_routed_profiles()


def _resolve_profile_home(profile_name: Optional[str]) -> Optional[str]:
    """解析目标 profile 目录；``None``/空名 → 当前 active profile（默认即 default）。"""
    try:
        from hermes_cli.profiles import get_active_profile_name, get_profile_dir, profile_exists

        name = (profile_name or "").strip() or (get_active_profile_name() or "default")
        if not profile_exists(name):
            logger.warning("profile %r 不存在，拒绝按该 profile 拆除", name)
            return None
        return str(get_profile_dir(name))
    except Exception as exc:  # noqa: BLE001 - 解析失败由调用方拒绝执行
        logger.warning("profile %r 解析失败: %s", profile_name, exc)
        return None


def _target_scope_home(event: Any, gateway: Any, *, needs_scope: Optional[bool] = None) -> Optional[str]:
    """目标 profile home：优先用 runner 的官方解析（含 pinned identity），否则按 profiles 解析。"""
    profile_name = _event_profile(event)
    if needs_scope is None:
        needs_scope = _requires_scoped_teardown(gateway) or bool(profile_name)
    if not needs_scope and not profile_name:
        return None
    resolver = getattr(gateway, "_resolve_profile_home_for_source", None) if gateway is not None else None
    source = getattr(event, "source", None)
    if callable(resolver) and source is not None:
        try:
            return str(resolver(source))
        except Exception as exc:  # noqa: BLE001 - 回退到本地解析
            if type(exc).__name__ == "ProfileRouteRejected":
                # runner 明确拒绝了这个路由：绝不能再按 profile 名回退到另一个 home。
                logger.warning("跳过：目标 profile 被路由拒绝（%s），拒绝检测与拆除", exc)
                return None
            logger.debug("runner profile 解析失败，回退 profiles 解析: %s", exc)
    return _resolve_profile_home(profile_name)


def _scope_key_for_teardown(requires_scope: bool = False) -> Optional[str]:
    """在目标 scope 上下文内决定 ``shutdown_mcp_servers(scope=...)`` 的取值。

    ``requires_scope`` 由调用方按 ``gateway.config.multiplex_profiles`` + 进程标志算出：
    配置说 multiplex 时，即使 ``is_multiplex_active()`` 尚未置位（嵌入宿主/非标准启动），
    也必须给出 profile key——不能因为进程标志缺席就退回 ``None`` 通配。
    只有确认是单 profile 进程才返回 ``None``（launch profile 的连接就是裸 key）。
    任何无法判定都抛 ``_ScopeRefused``。
    """
    if not requires_scope and not _process_serves_routed_profiles():
        return None
    try:
        key = _current_scope_key()
    except Exception as exc:  # noqa: BLE001 - 宁可拒绝，不传 None
        raise _ScopeRefused(f"无法计算当前 profile scope: {exc}") from exc
    if not key:
        raise _ScopeRefused("当前 profile scope 为空")
    return key


@contextlib.contextmanager
def _profile_scope(profile_home: Optional[str]) -> Any:
    """进入 profile 的 hermes-home + secret scope。

    与官方 ``gateway.run._profile_runtime_scope`` 的 MCP 相关部分同姿势：
    ``set_hermes_home_override`` + ``set_secret_scope(build_profile_secret_scope(home), profile_home)``。
    已绑定到同一 home 时直接穿透（主适配器路径已在 hook 之前绑定，避免每消息重复建映射）。
    """
    if not profile_home:
        yield
        return
    from hermes_constants import (
        get_hermes_home_override,
        hermes_home_key,
        reset_hermes_home_override,
        set_hermes_home_override,
    )

    try:
        bound = get_hermes_home_override()
        if bound and hermes_home_key(bound) == hermes_home_key(profile_home):
            yield
            return
    except Exception:
        pass

    from pathlib import Path

    from agent.secret_scope import (
        build_profile_secret_scope,
        reset_secret_scope,
        set_secret_scope,
    )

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
    """官方等价 scope 计算：``tools.registry.registry.current_scope_key()``。"""
    from tools.registry import registry

    return registry.current_scope_key()


# ---------------------------------------------------------------------------
# 4. 节流 / 互斥 / 看门狗（R3 + MEDIUM-2）
# ---------------------------------------------------------------------------
def _begin_reload(now: float, owner: str, scope_id: str) -> Optional[int]:
    """节流 + 互斥 + 看门狗。返回 token 表示获准执行；``None`` 表示跳过。"""
    with _state.lock:
        if scope_id in _state.auto_disabled_scopes:
            logger.debug("跳过：该 profile 连续失败后已停止自动重载（等待人工介入）")
            return None

        last_mono = _state.last_trigger_by_scope.get(scope_id, 0.0)
        since = now - last_mono
        if last_mono and since < THROTTLE_SECONDS:
            _state.skip_count += 1
            warned = _state.throttle_warned
            _state.throttle_warned = True
            last_wall = _state.last_trigger_wall_by_scope.get(scope_id, "--:--")
            if not warned:
                logger.warning(
                    "跳过：节流窗内（上次 %s，距上次 %ds，累计跳过 %d 次；后续同类跳过降为 DEBUG）",
                    last_wall, int(since), _state.skip_count,
                )
            else:
                logger.debug(
                    "跳过：节流窗内（上次 %s，距上次 %ds，累计跳过 %d 次）",
                    last_wall, int(since), _state.skip_count,
                )
            return None

        if _state.reload_lock.locked():
            held = now - _state.reload_started_mono if _state.reload_started_mono else 0.0
            if held <= RELOAD_STALE_DEADLINE:
                if not _state.lock_busy_warned:
                    _state.lock_busy_warned = True
                    logger.warning(
                        "跳过：已有重载进行中（owner=%s，已持续 %.0fs，上限 %.0fs）",
                        _state.reload_owner or "?", held, RELOAD_STALE_DEADLINE,
                    )
                else:
                    logger.debug("跳过：重载互斥锁仍被占用（%.0fs）", held)
                return None
            takeovers = _state.takeovers_by_scope.get(scope_id, 0) + 1
            _state.takeovers_by_scope[scope_id] = takeovers
            if takeovers >= MAX_CONSECUTIVE_FAILURES:
                # 每一轮接管都会再起一个 worker；若底层调用真的永久挂死，无限接管等于无限线程。
                # 与连续失败同一上限：3 次后停手，把"无限"变成一次明确上报。
                _state.auto_disabled_scopes.add(scope_id)
                logger.warning(
                    "停止：该 profile 连续 %d 次接管挂死的重载（疑似底层调用永久阻塞），"
                    "已停止自动重载；请人工检查 MCP server 后执行 /reload-mcp（指纹消失后自动恢复）",
                    takeovers,
                )
                return None
            logger.warning(
                "接管：上一轮重载占用互斥锁 %.0fs 超过上限 %.0fs（owner=%s，第 %d/%d 次），"
                "放弃该轮并重新尝试",
                held, RELOAD_STALE_DEADLINE, _state.reload_owner or "?",
                takeovers, MAX_CONSECUTIVE_FAILURES,
            )
            stale_task = _state.task
            if stale_task is not None and not stale_task.done():
                # 首选路径的任务可以被取消；旧任务的 finally/回调因令牌过期不会碰新锁。
                with contextlib.suppress(Exception):
                    stale_task.cancel()
            # 换新锁对象：旧 worker 之后 release 的是旧对象，不可能释放新持有者的锁。
            _state.reload_token += 1
            _state.reload_lock = threading.Lock()
            _state.task = None
            _state.degraded_thread = None
            _state.lock_busy_warned = False

        if not _state.reload_lock.acquire(blocking=False):
            return None
        _state.reload_token += 1
        token = _state.reload_token
        _state.reload_started_mono = now
        _state.reload_owner = owner
        _state.last_trigger_mono = now
        _state.last_trigger_wall = time.strftime("%H:%M")
        _state.last_trigger_by_scope[scope_id] = now
        _state.last_trigger_wall_by_scope[scope_id] = _state.last_trigger_wall
        _state.skip_count = 0
        _state.throttle_warned = False
        _state.lock_busy_warned = False
        return token


def _release_reload(token: int) -> None:
    """按代际令牌释放互斥锁；过期令牌（看门狗已接管）静默作废。"""
    with _state.lock:
        if token != _state.reload_token:
            return
        _state.reload_token += 1
        _state.reload_started_mono = 0.0
        _state.reload_owner = ""
        try:
            _state.reload_lock.release()
        except RuntimeError:
            pass


# ---------------------------------------------------------------------------
# 5. 入口（R2）：只读检测 → 节流/互斥 → 排程 → 立即返回
# ---------------------------------------------------------------------------
async def on_pre_gateway_dispatch(
    event: Any, gateway: Any = None, session_store: Any = None, **kwargs: Any
) -> None:
    """``pre_gateway_dispatch`` 回调（payload 官方契约：event/gateway/session_store）。

    流程：能力探测 → 解析目标 scope → 在该 scope 内只读检测 → 节流 + 互斥 → 排程 → 立即返回。
    纯观察者，恒返回 None（allow 语义，不干预 dispatch 结果）。
    """
    if _state.disabled:
        return None
    if not _ensure_capabilities(gateway):
        return None

    now = time.monotonic()
    needs_scope = _requires_scoped_teardown(gateway) or bool(_event_profile(event))
    scope_home = _target_scope_home(event, gateway, needs_scope=needs_scope)
    if needs_scope and not scope_home:
        # 检测与修复都必须落在同一个可证明的 profile scope；解析不出来就拒绝，绝不通配。
        with _state.lock:
            first = not _state.scope_warned
            _state.scope_warned = True
        if first:
            logger.warning(
                "跳过：multiplex 进程无法解析目标 profile scope（source.profile=%r），"
                "拒绝执行以避免进程级通配拆除",
                _event_profile(event),
            )
        else:
            logger.debug("跳过：目标 profile scope 仍不可解析")
        return None
    with _state.lock:
        _state.scope_warned = False

    with _profile_scope(scope_home):
        scope_id = _scope_identity()
        stale = _detect_stale(now, scope_id)
        if not stale:  # None=检测异常（已计数告警）；[]=未确认/未命中 → 零动作
            return None

        use_official = gateway is not None and callable(getattr(gateway, "_execute_mcp_reload", None))
        token = _begin_reload(now, "official" if use_official else "degraded", scope_id)
        if token is None:
            return None
        try:
            if use_official and _try_schedule_official(stale, gateway, event, token):
                return None
            _spawn_degraded(stale, gateway, event, token)  # 锁由 worker 释放
        except Exception as exc:
            # 兜底：排程失败绝不允许互斥锁泄漏（否则后续窗口永远无法自愈）
            _release_reload(token)
            logger.warning("失败：reload 排程失败: %s（将在下个窗口重试）", exc)
    return None


def _try_schedule_official(stale: List[dict], gateway: Any, event: Any, token: int) -> bool:
    """首选路径：``asyncio.create_task(gateway._execute_mcp_reload(event))``，回调立即返回。

    - 任务在网关主 loop 上执行，与 /reload-mcp 执行环境逐位相同；multiplex scope、全会话
      refresh、transcript 均由官方函数内部完成。
    - ``add_done_callback`` 会复制当前 contextvars（含 profile scope），收尾复查因此仍在
      同一个 profile 视图里。
    - 提交失败关闭协程 —— 避免 loop 关闭竞态下泄漏 "coroutine was never awaited"。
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
        if asyncio.iscoroutine(coro):
            coro.close()
        logger.warning("首选路径提交失败: loop 不可用；降级后台线程三步")
        return False
    except Exception as exc:
        if asyncio.iscoroutine(coro):
            coro.close()
        logger.warning("首选路径提交失败: %s；降级后台线程三步", exc)
        return False

    task.add_done_callback(functools.partial(_on_reload_done, token=token))
    with _state.lock:
        _state.task = task  # asyncio 对 task 弱引用，必须持强引用
    logger.warning("触发：detect mcp-stale (%s) → full reload scheduled", _fmt_stale(stale))
    return True


def _record_reload_failure(stale: List[dict], scope_id: str) -> None:
    with _state.lock:
        count = _state.failures.get(scope_id, 0) + 1
        _state.failures[scope_id] = count
        reached = count >= MAX_CONSECUTIVE_FAILURES
        if reached:
            _state.auto_disabled_scopes.add(scope_id)
    logger.warning(
        "失败：reload 完成但丢工具指纹仍命中（%s）（scope=%s，连续 %d/%d 次%s）",
        _fmt_stale(stale), scope_id or "default", count, MAX_CONSECUTIVE_FAILURES,
        "，已停止自动重载" if reached else "，将在下个窗口重试",
    )
    if reached:
        logger.warning(
            "停止：该 profile 连续 %d 次重载后仍命中，已停止自动重载；请人工执行 /reload-mcp 并检查该 "
            "server 是否本来就无工具（可加入 expected_zero_tool_servers）；指纹自然消失后会自动恢复",
            count,
        )


def _record_reload_success(scope_id: str) -> None:
    with _state.lock:
        _state.failures.pop(scope_id, None)
        _state.auto_disabled_scopes.discard(scope_id)
    # 故意用 WARNING：logging.level=WARNING 时 INFO 不落盘，而「跑过且成功」是验收证据。
    logger.warning("成功：full reload 完成，MCP 工具恢复（scope=%s）", scope_id or "default")


def _verify_reload_outcome_sync(token: int) -> None:
    """降级路径的收尾复查（后台线程）：与官方路径同一口径，首次仍命中则等 2s 再采一次。"""
    scope_id = _scope_identity()
    try:
        stale = _known_loss()
        if stale:
            time.sleep(VERIFY_RETRY_DELAY)
            stale = _known_loss()
        if stale:
            _record_reload_failure(stale, scope_id)
        else:
            _record_reload_success(scope_id)
    except Exception as exc:  # noqa: BLE001
        logger.warning("失败：reload 后状态复查异常: %s（将在下个窗口重试）", exc)
    finally:
        _release_reload(token)


async def _verify_reload_outcome(token: int) -> None:
    """收尾复查：首次仍命中则 2s 后再采一次（过滤与官方 /reload-mcp 的并发中间态）。"""
    scope_id = _scope_identity()
    try:
        stale = _known_loss()
        if stale:
            await asyncio.sleep(VERIFY_RETRY_DELAY)
            stale = _known_loss()
        if stale:
            _record_reload_failure(stale, scope_id)
        else:
            _record_reload_success(scope_id)
    except Exception as exc:  # noqa: BLE001
        logger.warning("失败：reload 后状态复查异常: %s（将在下个窗口重试）", exc)
    finally:
        with _state.lock:
            _state.verify_task = None
        _release_reload(token)


def _on_reload_done(task: "asyncio.Future[Any]", *, token: int) -> None:
    """任务收尾：失败 → WARNING + 释放锁；成功 → 排程一次状态复查（不阻塞 loop）。

    无论令牌是否仍然有效，都先 ``task.exception()`` 取一次结果：被看门狗放弃的任务若以异常
    结束而没人取异常，asyncio 会在 GC 时打 ``Task exception was never retrieved``（ERROR 级，
    会落进 agent.log），把一次有意的放弃变成一条无法解释的错误。
    """
    cancelled = False
    exc: Optional[BaseException] = None
    try:
        exc = task.exception()
    except asyncio.CancelledError:
        cancelled = True
    except Exception as retrieve_error:  # 取结果本身失败也要走完释放路径
        exc = retrieve_error
    if token != _state.reload_token:
        # 看门狗已放弃这一轮：它的结果不再计入连续失败，也不得碰新持有者的锁。
        logger.debug("忽略：过期重载任务收尾（token=%d，cancelled=%s）", token, cancelled)
        return
    if cancelled:
        logger.warning("失败：reload cancelled（将在下个窗口重试）")
        _release_reload(token)
        return
    if exc is not None:
        logger.warning("失败：reload failed: %s（将在下个窗口重试）", exc)
        _release_reload(token)
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        _verify_reload_outcome_sync(token)
        return
    with _state.lock:
        _state.task = None
    try:
        verifier = loop.create_task(_verify_reload_outcome(token))
    except Exception as exc:  # noqa: BLE001 - loop 关闭竞态
        logger.warning("失败：reload 收尾复查排程异常: %s", exc)
        _release_reload(token)
        return
    with _state.lock:
        _state.verify_task = verifier


# ---------------------------------------------------------------------------
# 6. 降级三步（R2 降级档）：scope 由证据决定，拿不到就拒绝
# ---------------------------------------------------------------------------
def _spawn_degraded(stale: List[dict], gateway: Any, event: Any, token: int) -> None:
    """后台 daemon 线程执行三步（三函数全同步阻塞，官方也从线程池线程调用）。"""
    thread = threading.Thread(
        target=_run_degraded, args=(gateway, event, token), name="mcp-reload-degraded", daemon=True
    )
    with _state.lock:
        _state.degraded_thread = thread
        _state.last_degraded_thread = thread
    logger.warning(
        "触发：detect mcp-stale (%s) → degraded three-step reload scheduled", _fmt_stale(stale)
    )
    thread.start()


def _run_degraded(gateway: Any, event: Any, token: int) -> None:
    """降级 worker 主体：失败/拒绝打 WARNING 不崩溃；互斥锁与线程引用由 finally 清理。

    三步成功返回不等于工具回来了：与官方路径共用同一套收尾复查（``_known_loss`` +
    失败计数 + 连续失败停止），否则 HIGH-1 的"有限次后停手"只在首选路径成立。
    """
    verified = False
    try:
        profile_home = _degraded_three_step(gateway, event)
        # 复查必须回到同一个 profile 视图：线程不继承 hook 的 contextvars，三步退出后
        # override 已复位，直接复查会去读 launch profile 的状态（拆 B 却验 A）。
        with _profile_scope(profile_home):
            _verify_reload_outcome_sync(token)
        verified = True  # 复查内部已释放锁
    except _ScopeRefused as exc:
        logger.warning("拒绝：%s；本轮未执行任何拆除（绝不通配拆所有 profile）", exc)
    except Exception as exc:  # noqa: BLE001
        logger.warning("失败：reload failed: %s（将在下个窗口重试）", exc)
    finally:
        with _state.lock:
            if _state.degraded_thread is threading.current_thread():
                _state.degraded_thread = None
        if not verified:
            _release_reload(token)


def _degraded_three_step(gateway: Any, event: Any) -> Optional[str]:
    """三步降级：shutdown → reprobe → discover（带 OAuth 抑制与 profile 作用域），不做 refresh。

    - 作用域：``_requires_scoped_teardown`` 为真时必须解析出目标 profile home；解析失败或
      scope key 为空 → ``_ScopeRefused``，绝不传 ``scope=None``（那等于拆全进程并停共享 loop）。
    - 不做 refresh：注册表修复后运行中会话下个 turn prologue 自动追加，新会话构建期直接拿到。
    - 返回实际进入的 profile home（供调用方在**同一 scope** 内做收尾复查；单 profile 为 None）。
    """
    needs_scope = _requires_scoped_teardown(gateway) or bool(_event_profile(event))
    profile_home = _target_scope_home(event, gateway, needs_scope=needs_scope)
    if needs_scope and not profile_home:
        raise _ScopeRefused(f"无法解析目标 profile home（source.profile={_event_profile(event)!r}）")

    with _profile_scope(profile_home):
        process_scoped = _process_serves_routed_profiles()
        reload_scope = _scope_key_for_teardown(requires_scope=needs_scope)
        if (needs_scope or process_scoped) and reload_scope is None:
            raise _ScopeRefused("需要 profile scope，但未能得到 profile scope key")

        shutdown = _get_shutdown()
        reprobe = _get_reprobe()
        discover = _get_discover()
        suppress_oauth = _get_suppress_oauth()

        logger.debug("降级三步开始：scope=%r profile_home=%r", reload_scope, profile_home)
        shutdown(scope=reload_scope)  # 同步阻塞 ≤15s；线程安全（内部调度 MCP loop）
        reprobe()  # 纯缓存失效（check_fn verdict + get_tool_definitions memo）
        with suppress_oauth():
            discover()  # 幂等；阻塞：等 discovery 锁 ≤320s + 连接 ≤300s（后台线程专属）
    return profile_home


# ---------------------------------------------------------------------------
# 7. 降级三步的模块级间接层（延迟导入 + 测试可替换）
# ---------------------------------------------------------------------------
def _get_shutdown() -> Any:
    from tools.mcp_tool_lifecycle import shutdown_mcp_servers

    return shutdown_mcp_servers


def _get_reprobe() -> Any:
    from tools.mcp_tool_agent import reprobe_tool_availability

    return reprobe_tool_availability


def _get_discover() -> Any:
    from tools.mcp_tool_discovery import discover_mcp_tools

    return discover_mcp_tools


def _get_suppress_oauth() -> Any:
    from tools.mcp_oauth import suppress_interactive_oauth

    return suppress_interactive_oauth
