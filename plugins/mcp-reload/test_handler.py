# -*- coding: utf-8 -*-
"""mcp-reload 单元测试：纯标准库，退出码即结论。

覆盖（对照 requirements/requirement-20260928-full-reload.md 验证节 + 审查报告
D:\\myagent\\workspace\\project\\hermes-plugins-audit\\mcp-reload.md 的 HIGH/MEDIUM）：

1. 检测语义（HIGH-1 / HIGH-3）
   - 合法零工具 server（从未注册过工具）不命中，即使它 connected && tools==0
   - 合法零工具 server 与健康 server 共存时不命中
   - 曾注册过工具、随后 connected && tools==0：单次采样不动作，第二次确认才动作
   - 5s 采样间隔与 30s 最小持续时间是行为约束（不是常量摆设）
   - 连接中间态（一次采样命中后工具立刻回来）不动作且采样清零
   - expected_zero_tool_servers 允许列表生效
   - 连续 3 次重载失败后停止自动重载；指纹消失后自动恢复；节流窗按 profile 隔离
2. 作用域（HIGH-2 / MEDIUM-4）
   - multiplex + source.profile=None（默认 profile）→ scope 必须是 profile key，绝不能是 None
   - 仅 config 为 multiplex、进程标志未置位时也不得通配
   - multiplex 但解析不出 profile home → 拒绝执行，零拆除
   - runner 明确拒绝路由时不得回退到别的 profile
   - 单 profile 进程 → scope=None（保持官方等价语义）
   - 检测与降级修复（含收尾复查）都在同一个 profile scope 内执行
3. 可观测性（MEDIUM-1）：触发/首次节流跳过/成功/放弃均为 WARNING 级
4. 锁（MEDIUM-2）：锁占用超上限被看门狗接管；代际令牌让旧 worker 无法误释放新锁；
   接管次数有上限；被放弃任务的异常必须被取走
5. 收尾复查（MEDIUM-3 / LOW-3）：成功与失败两条分支都可达；仍命中时真的等待 2s 再采样；
   工具回来后旧采样证据作废
6. 能力探测（MEDIUM-5）：缺内核符号 → 一次 WARNING + 自禁用；返回契约不符 → 自禁用
7. 失败容错：官方 reload 抛异常/取消、降级三步抛异常、排程异常 → 不崩溃且释放锁；
   降级路径同样复查结果、计数、3 次后停止

运行：``python test_handler.py``（无需 pytest；退出码 0 = 全绿）。
内核契约（真实 ``tools.mcp_tool_lifecycle`` / ``get_mcp_status``）见 ``test_kernel_contract.py``，
需用 Hermes 运行环境的 python 执行。
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import logging
import sys
import threading
import time
import types
from pathlib import Path
from typing import Any, Callable, Generator, Literal, Optional

HERE = Path(__file__).resolve().parent


def _load_handler() -> Any:
    """按路径加载被测 handler（测自己旁边那份，工程源与部署目录同构）。

    返回类型标 Any 而非 ModuleType：测试要在模块对象上换 `_state`、替换延迟导入的间接层，
    这些成员静态不可知，按 ModuleType 推断会把有意越界的打桩判成非法赋值。
    """
    spec = importlib.util.spec_from_file_location("mcp_reload_handler", str(HERE / "handler.py"))
    assert spec is not None and spec.loader is not None, "无法加载 handler.py"
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _Patcher:
    """最小 monkeypatch 替身：覆盖属性 + 用完逆序还原（不依赖 pytest）。"""

    def __init__(self) -> None:
        self._saved: list[tuple[Any, str, Any]] = []

    def setattr(self, obj: Any, name: str, value: Any) -> None:
        self._saved.append((obj, name, getattr(obj, name)))
        setattr(obj, name, value)

    def undo(self) -> None:
        while self._saved:
            obj, name, old = self._saved.pop()
            setattr(obj, name, old)


class _LogCapture(logging.Handler):
    """捕获 handler 模块 logger 的记录（替代 pytest 的 caplog）。"""

    def __init__(self, module: Any) -> None:
        super().__init__(level=logging.DEBUG)
        self._module = module
        self._saved_level: int = logging.NOTSET
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)

    def __enter__(self) -> "_LogCapture":
        lg = self._module.logger
        self._saved_level = lg.level
        lg.addHandler(self)
        lg.setLevel(logging.DEBUG)
        return self

    def __exit__(self, *exc: Any) -> Literal[False]:
        lg = self._module.logger
        lg.removeHandler(self)
        lg.setLevel(self._saved_level)
        return False

    @property
    def text(self) -> str:
        return "\n".join(record.getMessage() for record in self.records)

    @property
    def warnings(self) -> list[logging.LogRecord]:
        return [r for r in self.records if r.levelno >= logging.WARNING]


def _make_event(profile: Optional[str] = None) -> Any:
    """最小 MessageEvent 形状（hook 只消费 event.source.profile）。"""
    return types.SimpleNamespace(
        text="hello",
        source=types.SimpleNamespace(profile=profile, platform="test", chat_id="c1"),
    )


def _entry(name: str = "router", status: str = "connected", tools: int = 0) -> dict[str, Any]:
    """get_mcp_status() 单条目形状。"""
    return {"name": name, "status": status, "tools": tools, "connected": status == "connected"}


def _seed_baseline(handler: Any, name: str, tools: int) -> None:
    handler._state.known_tool_counts[handler._state_key(handler._scope_identity(), name)] = tools


def _fast_confirm(handler: Any, patch: _Patcher) -> None:
    """把采样/复查等待压到 0（仍保留“第一次只登记、第二次才确认”的语义）。"""
    patch.setattr(handler, "ZERO_TOOL_CONFIRM_GAP", 0.0)
    patch.setattr(handler, "ZERO_TOOL_MIN_AGE", 0.0)
    patch.setattr(handler, "VERIFY_RETRY_DELAY", 0.0)


def _expire_throttle(handler: Any, scope_id: str = "") -> None:
    """清掉某 profile 的节流窗（节流按 scope 记账，改全局观测字段不再影响判定）。"""
    handler._state.last_trigger_mono -= handler.THROTTLE_SECONDS + 1
    handler._state.last_trigger_by_scope.pop(scope_id, None)


async def _settle(handler: Any, rounds: int = 12) -> None:
    """推进 loop 直到 task 与收尾复查都结束（不用 wait 阻塞真实时间）。"""
    for _ in range(rounds):
        await asyncio.sleep(0)
        task = handler._state.task
        if task is not None and not task.done():
            with contextlib.suppress(BaseException):
                await task
        verifier = handler._state.verify_task
        if verifier is not None:
            with contextlib.suppress(BaseException):
                await verifier
        if handler._state.task is None and handler._state.verify_task is None:
            return
    raise AssertionError("任务/收尾复查未在预期轮次内结束")


def _join_degraded(handler: Any, timeout: float = 15.0) -> None:
    thread = handler._state.last_degraded_thread
    assert thread is not None, "应已启动降级后台线程"
    thread.join(timeout=timeout)
    assert not thread.is_alive(), "降级线程超时未结束"


def _patch_degraded_fns(handler: Any, patch: _Patcher, calls: list[Any],
                        boom_step: Optional[str] = None) -> list[Any]:
    """把降级三步的间接层替换为记录器；boom_step 指定哪一步抛异常（由 worker 统一捕获）。"""

    def _make(step: str) -> Any:
        def _fn(**kw: Any) -> None:
            calls.append((step, kw))
            if step == boom_step:
                raise RuntimeError("boom")

        return _fn

    patch.setattr(handler, "_get_shutdown", lambda: _make("shutdown"))
    patch.setattr(handler, "_get_reprobe", lambda: _make("reprobe"))
    patch.setattr(handler, "_get_discover", lambda: _make("discover"))
    patch.setattr(handler, "_get_suppress_oauth", lambda: contextlib.nullcontext)
    return calls


def _record_scope_factory(entered: list[str], exited: list[str]) -> Any:
    """替身 _profile_scope：记录进入/退出，None 时直接穿透。"""

    @contextlib.contextmanager
    def _cm(profile_home: Optional[str]) -> Generator[None, None, None]:
        if profile_home is None:
            yield
            return
        entered.append(profile_home)
        try:
            yield
        finally:
            exited.append(profile_home)

    return _cm


class FakeGateway:
    """最小 runner 形状：config.multiplex_profiles + 官方 reload 协程。"""

    def __init__(self, multiplex: bool = False, fail: bool = False, with_official: bool = True) -> None:
        self.config = types.SimpleNamespace(multiplex_profiles=multiplex)
        self.fail = fail
        self.calls = 0
        if with_official:
            self._execute_mcp_reload = self._reload

    async def _reload(self, event: Any) -> str:
        self.calls += 1
        if self.fail:
            raise RuntimeError("boom")
        await asyncio.sleep(0)
        return "ok"


# ---------------------------------------------------------------------------
# 1. 检测语义（HIGH-1 / HIGH-3）
# ---------------------------------------------------------------------------
def case_legit_zero_tool_server_not_hit(handler: Any, patch: _Patcher, cap: _LogCapture) -> None:
    """合法零工具 server（从未注册过工具）不得被当成丢工具。"""
    patch.setattr(handler, "_get_status", lambda: [_entry("docs", "connected", 0)])

    async def _run() -> None:
        await handler.on_pre_gateway_dispatch(_make_event(), gateway=None)
        assert handler._state.task is None
        assert handler._state.degraded_thread is None
        assert not handler._state.reload_lock.locked()
        assert handler._state.pending == {}

    asyncio.run(_run())
    assert "触发" not in cap.text


def case_legit_zero_coexists_with_healthy(handler: Any, patch: _Patcher, cap: _LogCapture) -> None:
    """健康 server 有工具、另一个 server 本来无工具：不应触发。"""
    entries = [_entry("router", tools=30), _entry("docs", tools=0)]
    patch.setattr(handler, "_get_status", lambda: entries)
    _fast_confirm(handler, patch)

    async def _run() -> None:
        await handler.on_pre_gateway_dispatch(_make_event(), gateway=None)
        await handler.on_pre_gateway_dispatch(_make_event(), gateway=None)
        assert handler._state.task is None
        assert handler._state.degraded_thread is None
        assert handler._state.known_tool_counts.get(
            handler._state_key(handler._scope_identity(), "router")
        ) == 30

    asyncio.run(_run())
    assert "触发" not in cap.text


def case_baseline_then_zero_needs_two_samples(handler: Any, patch: _Patcher, cap: _LogCapture) -> None:
    """曾注册过工具 → 现在 connected 且 tools==0：第一次只登记，第二次才触发。"""
    _seed_baseline(handler, "router", 30)
    _fast_confirm(handler, patch)
    calls = {"n": 0}

    def _status() -> list[dict[str, Any]]:
        calls["n"] += 1
        return [_entry("router", tools=0)] if calls["n"] <= 2 else [_entry("router", tools=30)]

    patch.setattr(handler, "_get_status", _status)

    async def _run() -> None:
        gateway = FakeGateway()
        await handler.on_pre_gateway_dispatch(_make_event(), gateway=gateway)
        assert handler._state.task is None, "单次采样不得直接触发"
        assert handler._state_key(handler._scope_identity(), "router") in handler._state.pending
        await handler.on_pre_gateway_dispatch(_make_event(), gateway=gateway)
        assert handler._state.task is not None, "第二次确认后应触发"
        await _settle(handler)
        assert gateway.calls == 1
        assert not handler._state.reload_lock.locked()

    asyncio.run(_run())
    assert any("触发：detect mcp-stale" in r.getMessage() for r in cap.warnings)


def case_transient_zero_window_not_hit(handler: Any, patch: _Patcher, cap: _LogCapture) -> None:
    """连接中间态：一次采样命中后工具立刻回来 → 不动作且采样清零。"""
    _seed_baseline(handler, "router", 30)
    _fast_confirm(handler, patch)
    calls = {"n": 0}

    def _status() -> list[dict[str, Any]]:
        calls["n"] += 1
        return [_entry("router", tools=0)] if calls["n"] == 1 else [_entry("router", tools=30)]

    patch.setattr(handler, "_get_status", _status)

    async def _run() -> None:
        await handler.on_pre_gateway_dispatch(_make_event(), gateway=None)
        assert handler._state_key(handler._scope_identity(), "router") in handler._state.pending
        await handler.on_pre_gateway_dispatch(_make_event(), gateway=None)
        assert handler._state.task is None
        assert handler._state.degraded_thread is None
        assert handler._state.pending == {}
        assert not handler._state.reload_lock.locked()

    asyncio.run(_run())
    assert "触发" not in cap.text


def case_sampling_time_invariants(handler: Any, patch: _Patcher, cap: _LogCapture) -> None:
    """5s 采样间隔与 30s 最小持续时间是行为约束，不是常量摆设。"""
    _seed_baseline(handler, "router", 30)
    patch.setattr(handler, "_get_status", lambda: [_entry("router", tools=0)])
    patch.setattr(handler, "_process_serves_routed_profiles", lambda: False)
    key = handler._state_key(handler._scope_identity(), "router")

    async def _run() -> None:
        t0 = 1000.0
        assert handler._detect_stale(now=t0) == []
        assert handler._state.pending[key].samples == 1
        assert handler._detect_stale(now=t0 + 4.9) == [], "间隔不足 5s 不得累加采样"
        assert handler._state.pending[key].samples == 1, "间隔不足 5s 却累加了采样"
        assert handler._detect_stale(now=t0 + 6.0) == [], "持续 6s 不得确认"
        assert handler._state.pending[key].samples == 2
        assert handler._detect_stale(now=t0 + 29.0) == [], "持续 29s 不得确认"
        hits = handler._detect_stale(now=t0 + 30.5)
        assert [e["name"] for e in hits] == ["router"], f"持续 30.5s 应确认: {hits}"

    asyncio.run(_run())


def case_expected_zero_allowlist(handler: Any, patch: _Patcher, cap: _LogCapture) -> None:
    """允许列表里的 server 即使曾有工具、现在为 0，也不触发。"""
    handler.configure(expected_zero_tool_servers=["docs"])
    _seed_baseline(handler, "docs", 5)
    _fast_confirm(handler, patch)
    patch.setattr(handler, "_get_status", lambda: [_entry("docs", tools=0)])

    async def _run() -> None:
        await handler.on_pre_gateway_dispatch(_make_event(), gateway=None)
        await handler.on_pre_gateway_dispatch(_make_event(), gateway=None)
        assert handler._state.task is None
        assert handler._state.degraded_thread is None

    asyncio.run(_run())
    assert "触发" not in cap.text


def case_give_up_after_max_failures(handler: Any, patch: _Patcher, cap: _LogCapture) -> None:
    """连续 MAX 次重载后仍命中 → 停止自动重载；指纹消失后自动恢复。"""
    _seed_baseline(handler, "router", 30)
    _fast_confirm(handler, patch)
    holder = {"entries": [_entry("router", tools=0)]}
    patch.setattr(handler, "_get_status", lambda: list(holder["entries"]))

    async def _run() -> None:
        gateway = FakeGateway()
        for _ in range(handler.MAX_CONSECUTIVE_FAILURES):
            await handler.on_pre_gateway_dispatch(_make_event(), gateway=gateway)
            if not handler._state.reload_lock.locked():
                # 第一次循环需要第二次采样完成确认；此后 pending 仍保留确认证据。
                await handler.on_pre_gateway_dispatch(_make_event(), gateway=gateway)
            assert handler._state.reload_lock.locked(), "应已触发重载"
            await _settle(handler)
            _expire_throttle(handler)
        assert "" in handler._state.auto_disabled_scopes
        assert handler._state.failures.get("", 0) >= handler.MAX_CONSECUTIVE_FAILURES
        before = gateway.calls
        await handler.on_pre_gateway_dispatch(_make_event(), gateway=gateway)
        assert handler._state.task is None
        assert gateway.calls == before, "停止后不得再发起重载"
        # 工具回来 → 自动恢复
        holder["entries"] = [_entry("router", tools=30)]
        await handler.on_pre_gateway_dispatch(_make_event(), gateway=gateway)
        assert "" not in handler._state.auto_disabled_scopes
        assert handler._state.failures.get("", 0) == 0

    asyncio.run(_run())
    assert "停止：" in cap.text
    assert "恢复：丢工具指纹已消失" in cap.text


def case_baseline_isolated_per_profile(handler: Any, patch: _Patcher, cap: _LogCapture) -> None:
    """不同 profile 的同名 server 基线必须隔离（A 有 30 工具不代表 B 丢工具）。"""
    _fast_confirm(handler, patch)
    scope = {"id": ""}
    patch.setattr(handler, "_scope_identity", lambda: scope["id"])
    patch.setattr(handler, "_resolve_profile_home", lambda name: f"/homes/{name}")
    patch.setattr(handler, "_profile_scope", _record_scope_factory([], []))
    entries = {"value": [_entry("router", tools=30)]}
    patch.setattr(handler, "_get_status", lambda: list(entries["value"]))

    async def _run() -> None:
        # profile A：观测到 30 个工具 → 建立 A 的基线
        scope["id"] = "A"
        await handler.on_pre_gateway_dispatch(_make_event(profile="a"), gateway=None)
        assert handler._state.known_tool_counts.get(("A", "router")) == 30
        # profile B：同名 server 合法 0 工具 → 不得继承 A 的基线
        scope["id"] = "B"
        entries["value"] = [_entry("router", tools=0)]
        await handler.on_pre_gateway_dispatch(_make_event(profile="b"), gateway=None)
        await handler.on_pre_gateway_dispatch(_make_event(profile="b"), gateway=None)
        assert handler._state.task is None
        assert handler._state.degraded_thread is None
        assert ("B", "router") not in handler._state.pending

    asyncio.run(_run())
    assert "触发" not in cap.text


def case_failure_counters_per_scope(handler: Any, patch: _Patcher, cap: _LogCapture) -> None:
    """失败计数/停止状态按 profile 隔离：B 的成功不得解除 A 的停止。"""
    for _ in range(handler.MAX_CONSECUTIVE_FAILURES):
        handler._record_reload_failure([_entry("router", tools=0)], "A")
    assert "A" in handler._state.auto_disabled_scopes
    handler._record_reload_success("B")
    assert "A" in handler._state.auto_disabled_scopes, "B 的成功不得解除 A 的停止"
    assert handler._state.failures.get("A") == handler.MAX_CONSECUTIVE_FAILURES
    assert "B" not in handler._state.auto_disabled_scopes
    assert "停止：" in cap.text


def case_throttle_isolated_per_scope(handler: Any, patch: _Patcher, cap: _LogCapture) -> None:
    """multiplex：A 的重载不得把 B 的自愈压后 5 分钟（节流必须按 profile 记账）。"""
    _fast_confirm(handler, patch)
    state: dict[str, Any] = {"scope": "A", "entries": [_entry("router", tools=30)]}
    patch.setattr(handler, "_scope_identity", lambda: state["scope"])
    patch.setattr(handler, "_get_status", lambda: [dict(e) for e in state["entries"]])
    patch.setattr(handler, "_resolve_profile_home", lambda name: f"/homes/{name or 'default'}")
    patch.setattr(handler, "_profile_scope", _record_scope_factory([], []))

    async def _run() -> None:
        gateway = FakeGateway(multiplex=True)
        await handler.on_pre_gateway_dispatch(_make_event(), gateway=gateway)  # A 建基线
        state["entries"] = [_entry("router", tools=0)]
        await handler.on_pre_gateway_dispatch(_make_event(), gateway=gateway)  # 采样
        await handler.on_pre_gateway_dispatch(_make_event(), gateway=gateway)  # 确认 → 触发
        await _settle(handler)
        assert gateway.calls == 1, "A 应触发一次"
        # B 仍在 A 的 300s 窗内：自己命中时必须能自己触发
        state["scope"] = "B"
        state["entries"] = [_entry("router", tools=30)]
        await handler.on_pre_gateway_dispatch(_make_event(profile="b"), gateway=gateway)
        state["entries"] = [_entry("router", tools=0)]
        await handler.on_pre_gateway_dispatch(_make_event(profile="b"), gateway=gateway)
        await handler.on_pre_gateway_dispatch(_make_event(profile="b"), gateway=gateway)
        assert handler._state.task is not None, "B 被 A 的节流窗压住了"
        await _settle(handler)
        assert gateway.calls == 2, "B 应各自触发一次"

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 2. 作用域（HIGH-2 / MEDIUM-4）
# ---------------------------------------------------------------------------
def case_multiplex_default_profile_gets_scope(handler: Any, patch: _Patcher, cap: _LogCapture) -> None:
    """multiplex + source.profile=None（默认 profile）→ 必须按默认 profile 的 scope 拆除。"""
    _seed_baseline(handler, "router", 30)
    _fast_confirm(handler, patch)
    calls = {"n": 0}

    def _status() -> list[dict[str, Any]]:
        calls["n"] += 1
        return [_entry("router", tools=0)] if calls["n"] <= 2 else [_entry("router", tools=30)]

    patch.setattr(handler, "_get_status", _status)
    patch.setattr(handler, "_process_serves_routed_profiles", lambda: True)
    patch.setattr(handler, "_resolve_profile_home", lambda name: "/homes/default")
    patch.setattr(handler, "_current_scope_key", lambda: "scope-default")
    entered: list[str] = []
    patch.setattr(handler, "_profile_scope", _record_scope_factory(entered, []))
    steps: list[Any] = []
    _patch_degraded_fns(handler, patch, steps)

    async def _run() -> None:
        await handler.on_pre_gateway_dispatch(_make_event(profile=None), gateway=None)
        await handler.on_pre_gateway_dispatch(_make_event(profile=None), gateway=None)

    asyncio.run(_run())
    _join_degraded(handler)
    assert entered == ["/homes/default"] * 4, "检测两次 + 降级三步一次 + 收尾复查一次"
    assert [step[0] for step in steps] == ["shutdown", "reprobe", "discover"]
    assert steps[0][1] == {"scope": "scope-default"}, "multiplex 下绝不能传 scope=None"
    assert steps[0][1]["scope"] is not None


def case_multiplex_config_only_uses_profile_key(handler: Any, patch: _Patcher, cap: _LogCapture) -> None:
    """gateway.config.multiplex_profiles=True 但进程标志未置位：也必须给 profile key，不能通配。"""
    _seed_baseline(handler, "router", 30)
    _fast_confirm(handler, patch)
    patch.setattr(handler, "_get_status", lambda: [_entry("router", tools=0)])
    patch.setattr(handler, "_resolve_profile_home", lambda name: "/homes/default")
    patch.setattr(handler, "_current_scope_key", lambda: "scope-cfg")
    patch.setattr(handler, "_profile_scope", _record_scope_factory([], []))
    steps: list[Any] = []
    _patch_degraded_fns(handler, patch, steps)

    async def _run() -> None:
        gateway = FakeGateway(multiplex=True, with_official=False)
        await handler.on_pre_gateway_dispatch(_make_event(profile=None), gateway=gateway)
        await handler.on_pre_gateway_dispatch(_make_event(profile=None), gateway=gateway)

    asyncio.run(_run())
    _join_degraded(handler)
    assert steps[0][1] == {"scope": "scope-cfg"}, steps[0]


def case_multiplex_unresolvable_home_refuses(handler: Any, patch: _Patcher, cap: _LogCapture) -> None:
    """multiplex 但解析不出 profile home → 拒绝执行，零拆除。"""
    patch.setattr(handler, "_process_serves_routed_profiles", lambda: True)
    patch.setattr(handler, "_resolve_profile_home", lambda name: None)
    # 必须让 scope key 可计算：否则「拒绝」可能只是导入失败造成的假绿灯，测不到显式拒绝语义。
    patch.setattr(handler, "_current_scope_key", lambda: "scope-launch")
    status_calls: list[int] = []

    def _status() -> list[dict[str, Any]]:
        status_calls.append(1)
        return [_entry("router", tools=0)]

    patch.setattr(handler, "_get_status", _status)
    steps: list[Any] = []
    _patch_degraded_fns(handler, patch, steps)

    async def _run() -> None:
        await handler.on_pre_gateway_dispatch(_make_event(profile="ghost"), gateway=None)

    asyncio.run(_run())
    assert status_calls == [], "解析不出 scope 时连检测都不该做"
    assert steps == []
    assert handler._state.task is None and handler._state.degraded_thread is None
    assert not handler._state.reload_lock.locked()
    assert "无法解析目标 profile scope" in cap.text

    # 直接调降级入口也必须拒绝（不能因为 hook 层挡住了就假设内部安全）
    refused = False
    try:
        handler._degraded_three_step(None, _make_event(profile="ghost"))
    except handler._ScopeRefused:
        refused = True
    assert refused, "降级三步在 scope 不可证明时必须抛 _ScopeRefused"
    assert steps == []


def case_route_rejected_refuses(handler: Any, patch: _Patcher, cap: _LogCapture) -> None:
    """runner 明确拒绝路由时不得按 profile 名回退到另一个 home 做检测/拆除。"""
    class ProfileRouteRejected(Exception):
        pass

    def _resolver(source: Any) -> str:
        raise ProfileRouteRejected("denied")

    gateway = types.SimpleNamespace(
        config=types.SimpleNamespace(multiplex_profiles=True),
        _resolve_profile_home_for_source=_resolver,
    )
    seen: list[int] = []
    patch.setattr(handler, "_get_status", lambda: seen.append(1) or [])

    async def _run() -> None:
        await handler.on_pre_gateway_dispatch(_make_event(profile="work"), gateway=gateway)

    asyncio.run(_run())
    assert seen == [], "路由拒绝后仍做检测"
    assert handler._state.task is None and handler._state.degraded_thread is None
    assert "被路由拒绝" in cap.text


def case_single_profile_scope_none(handler: Any, patch: _Patcher, cap: _LogCapture) -> None:
    """单 profile 进程：保持官方等价语义 scope=None（launch profile 连接是裸 key）。"""
    _seed_baseline(handler, "router", 30)
    _fast_confirm(handler, patch)
    calls = {"n": 0}

    def _status() -> list[dict[str, Any]]:
        calls["n"] += 1
        return [_entry("router", tools=0)] if calls["n"] <= 2 else [_entry("router", tools=30)]

    patch.setattr(handler, "_get_status", _status)
    patch.setattr(handler, "_process_serves_routed_profiles", lambda: False)
    steps: list[Any] = []
    _patch_degraded_fns(handler, patch, steps)

    async def _run() -> None:
        await handler.on_pre_gateway_dispatch(_make_event(profile=None), gateway=None)
        await handler.on_pre_gateway_dispatch(_make_event(profile=None), gateway=None)

    asyncio.run(_run())
    _join_degraded(handler)
    assert steps[0][1] == {"scope": None}


def case_detection_and_repair_same_scope(handler: Any, patch: _Patcher, cap: _LogCapture) -> None:
    """MEDIUM-4：检测与降级修复都必须进入目标 profile scope（webhook/relay 入口）。"""
    _seed_baseline(handler, "router", 30)
    _fast_confirm(handler, patch)
    depth = {"in": 0}
    entered: list[str] = []

    @contextlib.contextmanager
    def _scope(profile_home: Optional[str]) -> Generator[None, None, None]:
        if profile_home is None:
            yield
            return
        entered.append(profile_home)
        depth["in"] += 1
        try:
            yield
        finally:
            depth["in"] -= 1

    def _status() -> list[dict[str, Any]]:
        assert depth["in"] == 1, "检测必须在目标 profile scope 内执行"
        return [_entry("router", tools=0)]

    patch.setattr(handler, "_profile_scope", _scope)
    patch.setattr(handler, "_get_status", _status)
    patch.setattr(handler, "_process_serves_routed_profiles", lambda: True)
    patch.setattr(handler, "_resolve_profile_home", lambda name: f"/homes/{name}")
    patch.setattr(handler, "_current_scope_key", lambda: "scope-work")
    steps: list[Any] = []
    _patch_degraded_fns(handler, patch, steps)

    async def _run() -> None:
        await handler.on_pre_gateway_dispatch(_make_event(profile="work"), gateway=None)
        await handler.on_pre_gateway_dispatch(_make_event(profile="work"), gateway=None)

    asyncio.run(_run())
    _join_degraded(handler)
    assert entered == ["/homes/work"] * 4, "检测两次 + 降级三步一次 + 收尾复查一次"
    assert steps[0][1] == {"scope": "scope-work"}


# ---------------------------------------------------------------------------
# 3. 可观测性（MEDIUM-1）
# ---------------------------------------------------------------------------
def case_trigger_and_skip_are_warning(handler: Any, patch: _Patcher, cap: _LogCapture) -> None:
    """logging.level=WARNING 时仍必须能看见触发、首次节流跳过、成功。"""
    _seed_baseline(handler, "router", 30)
    _fast_confirm(handler, patch)
    seq = [_entry("router", tools=0), _entry("router", tools=0), _entry("router", tools=30),
           _entry("router", tools=0), _entry("router", tools=0), _entry("router", tools=0)]

    def _status() -> list[dict[str, Any]]:
        return [seq.pop(0)] if len(seq) > 1 else [seq[0]]

    patch.setattr(handler, "_get_status", _status)

    async def _run() -> None:
        gateway = FakeGateway()
        await handler.on_pre_gateway_dispatch(_make_event(), gateway=gateway)  # 采样
        await handler.on_pre_gateway_dispatch(_make_event(), gateway=gateway)  # 确认 → 触发
        await _settle(handler)                                                # 复查看到工具回来 → 成功
        await handler.on_pre_gateway_dispatch(_make_event(), gateway=gateway)  # 再次采样
        await handler.on_pre_gateway_dispatch(_make_event(), gateway=gateway)  # 确认 → 节流跳过
        await handler.on_pre_gateway_dispatch(_make_event(), gateway=gateway)  # 重复跳过 → DEBUG

    asyncio.run(_run())
    warning_text = "\n".join(record.getMessage() for record in cap.warnings)
    assert "触发：detect mcp-stale" in warning_text
    assert "跳过：节流窗内" in warning_text
    assert "成功：full reload 完成" in warning_text
    # 首次跳过之后，同一窗口的重复跳过降为 DEBUG（不刷 WARNING）
    assert warning_text.count("跳过：节流窗内") == 1


def case_detect_failure_warns_once(handler: Any, patch: _Patcher, cap: _LogCapture) -> None:
    patch.setattr(
        handler, "_get_status", lambda: (_ for _ in ()).throw(RuntimeError("status-down"))
    )

    async def _run() -> None:
        await handler.on_pre_gateway_dispatch(_make_event(), gateway=None)
        await handler.on_pre_gateway_dispatch(_make_event(), gateway=None)

    asyncio.run(_run())
    assert handler._state.detect_failures == 2
    assert "检测失败（第 1 次）" in cap.text
    assert cap.warnings, "检测失败必须至少有一条 WARNING"


# ---------------------------------------------------------------------------
# 4. 能力探测 / 契约（MEDIUM-5）
# ---------------------------------------------------------------------------
def case_capability_missing_disables(handler: Any, patch: _Patcher, cap: _LogCapture) -> None:
    status_calls: list[int] = []
    patch.setattr(handler, "_get_status", lambda: status_calls.append(1) or [])

    def _probe(module_name: str, attr: str) -> Any:
        if module_name == "tools.mcp_tool_lifecycle":
            raise ImportError("module moved")
        return object()

    patch.setattr(handler, "_probe_symbol", _probe)

    async def _run() -> None:
        await handler.on_pre_gateway_dispatch(_make_event(), gateway=None)
        assert handler._state.disabled is True
        assert "tools.mcp_tool_lifecycle.shutdown_mcp_servers" in handler._state.disabled_reason
        await handler.on_pre_gateway_dispatch(_make_event(), gateway=None)

    asyncio.run(_run())
    assert status_calls == [], "能力缺失后不得再检测"
    assert "禁用：缺少内核符号" in cap.text


def case_status_contract_mismatch_disables(handler: Any, patch: _Patcher, cap: _LogCapture) -> None:
    patch.setattr(handler, "_get_status", lambda: [{"name": "router", "status": "connected"}])

    async def _run() -> None:
        await handler.on_pre_gateway_dispatch(_make_event(), gateway=None)

    asyncio.run(_run())
    assert handler._state.disabled is True
    assert "契约不匹配" in cap.text
    assert handler._state.task is None


# ---------------------------------------------------------------------------
# 5. 锁看门狗（MEDIUM-2）
# ---------------------------------------------------------------------------
def case_watchdog_reclaims_stale_lock(handler: Any, patch: _Patcher, cap: _LogCapture) -> None:
    _seed_baseline(handler, "router", 30)
    _fast_confirm(handler, patch)
    patch.setattr(handler, "_get_status", lambda: [_entry("router", tools=0)])

    handler._state.reload_lock.acquire()
    handler._state.reload_started_mono = time.monotonic() - handler.RELOAD_STALE_DEADLINE - 10
    handler._state.reload_owner = "official"
    handler._state.reload_token = 1
    old_lock = handler._state.reload_lock
    old_token = 1

    async def _run() -> None:
        gateway = FakeGateway()
        await handler.on_pre_gateway_dispatch(_make_event(), gateway=gateway)
        await handler.on_pre_gateway_dispatch(_make_event(), gateway=gateway)
        assert handler._state.reload_lock is not old_lock, "看门狗应换新锁对象"
        assert handler._state.reload_lock.locked()
        handler._release_reload(old_token)  # 旧 worker 的释放不得影响新锁
        assert handler._state.reload_lock.locked(), "过期令牌必须无效"
        await _settle(handler)
        assert not handler._state.reload_lock.locked()

    asyncio.run(_run())
    assert "接管：上一轮重载占用互斥锁" in cap.text


def case_abandoned_task_result_ignored(handler: Any, patch: _Patcher, cap: _LogCapture) -> None:
    """MEDIUM-2：被看门狗放弃的旧任务结束后，结果不得计数、异常必须被取走（否则 GC 打 ERROR）。"""
    async def _run() -> None:
        async def _boom() -> None:
            raise RuntimeError("stale-boom")

        task = asyncio.ensure_future(_boom())
        await asyncio.sleep(0)  # 让任务以异常结束，但**不 await**（await 会顺带取走异常）
        handler._state.reload_token = 7  # 看门狗接管后的新代际
        handler._on_reload_done(task, token=3)
        assert getattr(task, "_log_traceback", False) is False, "过期任务的异常未被 retrieve"
        assert handler._state.failures == {}, "过期任务的结果被计入连续失败"

    asyncio.run(_run())
    assert "忽略：过期重载任务收尾" in cap.text


def case_watchdog_takeovers_bounded(handler: Any, patch: _Patcher, cap: _LogCapture) -> None:
    """接管次数有上限：挂死 worker 每次接管都起新线程，3 次后必须停手（不能无限接管）。"""
    _seed_baseline(handler, "router", 30)
    _fast_confirm(handler, patch)
    patch.setattr(handler, "_get_status", lambda: [_entry("router", tools=0)])

    async def _run() -> None:
        gateway = FakeGateway()
        for cycle in range(handler.MAX_CONSECUTIVE_FAILURES - 1):
            lock = handler._state.reload_lock
            lock.acquire()
            handler._state.reload_started_mono = time.monotonic() - handler.RELOAD_STALE_DEADLINE - 1
            handler._state.reload_owner = "hung"
            _expire_throttle(handler)
            await handler.on_pre_gateway_dispatch(_make_event(), gateway=gateway)
            await handler.on_pre_gateway_dispatch(_make_event(), gateway=gateway)
            assert handler._state.reload_lock is not lock, f"第 {cycle + 1} 轮未接管"
            assert handler._state.reload_lock.locked()
            await _settle(handler)
        # 第 MAX 次：只停止，不再接管（不再起新 worker）
        lock = handler._state.reload_lock
        lock.acquire()
        handler._state.reload_started_mono = time.monotonic() - handler.RELOAD_STALE_DEADLINE - 1
        handler._state.reload_owner = "hung"
        _expire_throttle(handler)
        await handler.on_pre_gateway_dispatch(_make_event(), gateway=gateway)
        await handler.on_pre_gateway_dispatch(_make_event(), gateway=gateway)
        assert handler._state.reload_lock is lock, "第 MAX 次仍接管（应停止）"
        assert "" in handler._state.auto_disabled_scopes
        before = gateway.calls
        await handler.on_pre_gateway_dispatch(_make_event(), gateway=gateway)
        await asyncio.sleep(0)
        assert gateway.calls == before, "停止后仍发起重载"
        lock.release()

    asyncio.run(_run())
    assert "停止：该 profile 连续" in cap.text


def case_lock_busy_skips_and_warns(handler: Any, patch: _Patcher, cap: _LogCapture) -> None:
    _seed_baseline(handler, "router", 30)
    _fast_confirm(handler, patch)
    patch.setattr(handler, "_get_status", lambda: [_entry("router", tools=0)])
    handler._state.reload_lock.acquire()
    handler._state.reload_started_mono = time.monotonic()
    handler._state.reload_owner = "degraded"

    async def _run() -> None:
        await handler.on_pre_gateway_dispatch(_make_event(), gateway=None)
        await handler.on_pre_gateway_dispatch(_make_event(), gateway=None)
        assert handler._state.task is None
        assert handler._state.degraded_thread is None
        assert handler._state.reload_lock.locked()

    asyncio.run(_run())
    handler._state.reload_lock.release()
    assert "跳过：已有重载进行中" in cap.text


# ---------------------------------------------------------------------------
# 6. 收尾复查（MEDIUM-3 / LOW-3）
# ---------------------------------------------------------------------------
def case_verify_success_branch(handler: Any, patch: _Patcher, cap: _LogCapture) -> None:
    _seed_baseline(handler, "router", 30)
    _fast_confirm(handler, patch)
    seq = [_entry("router", tools=0), _entry("router", tools=0),
           _entry("router", tools=0), _entry("router", tools=30)]

    def _status() -> list[dict[str, Any]]:
        return [seq.pop(0)] if len(seq) > 1 else [seq[0]]

    patch.setattr(handler, "_get_status", _status)

    async def _run() -> None:
        gateway = FakeGateway()
        await handler.on_pre_gateway_dispatch(_make_event(), gateway=gateway)
        await handler.on_pre_gateway_dispatch(_make_event(), gateway=gateway)
        await _settle(handler)
        assert handler._state.failures.get("", 0) == 0
        assert not handler._state.reload_lock.locked()
        assert handler._state.pending == {}, "工具回来后旧采样证据未作废"

    asyncio.run(_run())
    assert "成功：full reload 完成" in cap.text
    assert "失败：reload 完成但丢工具指纹仍命中" not in cap.text


def case_verify_failure_branch(handler: Any, patch: _Patcher, cap: _LogCapture) -> None:
    _seed_baseline(handler, "router", 30)
    _fast_confirm(handler, patch)
    patch.setattr(handler, "_get_status", lambda: [_entry("router", tools=0)])

    async def _run() -> None:
        gateway = FakeGateway()
        await handler.on_pre_gateway_dispatch(_make_event(), gateway=gateway)
        await handler.on_pre_gateway_dispatch(_make_event(), gateway=gateway)
        await _settle(handler)
        assert handler._state.failures.get("", 0) == 1
        assert not handler._state.reload_lock.locked()

    asyncio.run(_run())
    assert "失败：reload 完成但丢工具指纹仍命中" in cap.text
    assert "成功：full reload 完成" not in cap.text


def case_verify_waits_delay(handler: Any, patch: _Patcher, cap: _LogCapture) -> None:
    """2s 二次采样必须真的等待（把 VERIFY_RETRY_DELAY 删掉/改 0 之外的行为锁住）。"""
    _seed_baseline(handler, "router", 30)
    patch.setattr(handler, "ZERO_TOOL_CONFIRM_GAP", 0.0)
    patch.setattr(handler, "ZERO_TOOL_MIN_AGE", 0.0)
    patch.setattr(handler, "_process_serves_routed_profiles", lambda: False)
    patch.setattr(handler, "_get_status", lambda: [_entry("router", tools=0)])
    sleeps: list[float] = []

    class _AsyncioShim:
        def __init__(self, real: Any) -> None:
            self._real = real

        def __getattr__(self, name: str) -> Any:
            return getattr(self._real, name)

        async def sleep(self, delay: float) -> None:
            sleeps.append(delay)

    patch.setattr(handler, "asyncio", _AsyncioShim(handler.asyncio))

    async def _run() -> None:
        gateway = FakeGateway()
        await handler.on_pre_gateway_dispatch(_make_event(), gateway=gateway)
        await handler.on_pre_gateway_dispatch(_make_event(), gateway=gateway)
        await _settle(handler)

    asyncio.run(_run())
    assert sleeps == [handler.VERIFY_RETRY_DELAY], f"复查未按 {handler.VERIFY_RETRY_DELAY}s 二次采样: {sleeps}"
    assert "失败：reload 完成但丢工具指纹仍命中" in cap.text


# ---------------------------------------------------------------------------
# 7. 失败容错
# ---------------------------------------------------------------------------
def case_primary_schedules_reload_without_blocking(handler: Any, patch: _Patcher, cap: _LogCapture) -> None:
    _seed_baseline(handler, "router", 30)
    _fast_confirm(handler, patch)
    patch.setattr(handler, "_get_status", lambda: [_entry("router", tools=0)])

    async def _run() -> None:
        gateway = FakeGateway()
        await handler.on_pre_gateway_dispatch(_make_event(), gateway=gateway)  # 采样
        t0 = time.monotonic()
        await handler.on_pre_gateway_dispatch(_make_event(), gateway=gateway)  # 确认 + 排程
        elapsed = time.monotonic() - t0
        assert elapsed < 0.05, f"回调应立即返回，实际耗时 {elapsed:.3f}s"
        task = handler._state.task
        assert task is not None
        assert handler._state.reload_lock.locked()
        await _settle(handler)
        assert gateway.calls == 1
        assert not handler._state.reload_lock.locked()

    asyncio.run(_run())
    assert "触发：detect mcp-stale (server=router tools=0 connected) → full reload scheduled" in cap.text


def case_loop_unavailable_falls_back_to_degraded(handler: Any, patch: _Patcher, cap: _LogCapture) -> None:
    _seed_baseline(handler, "router", 30)
    _fast_confirm(handler, patch)
    patch.setattr(handler, "_get_status", lambda: [_entry("router", tools=0)])
    steps: list[Any] = []
    _patch_degraded_fns(handler, patch, steps)

    class _BrokenLoop:
        def create_task(self, coro: Any) -> Any:
            raise RuntimeError("loop is closed")

    patch.setattr(handler.asyncio, "get_running_loop", lambda: _BrokenLoop())

    async def _run() -> None:
        gateway = FakeGateway()
        await handler.on_pre_gateway_dispatch(_make_event(), gateway=gateway)
        await handler.on_pre_gateway_dispatch(_make_event(), gateway=gateway)
        assert handler._state.task is None

    asyncio.run(_run())
    _join_degraded(handler)
    assert [step[0] for step in steps] == ["shutdown", "reprobe", "discover"]
    assert "首选路径提交失败: loop 不可用" in cap.text
    assert not handler._state.reload_lock.locked()
    assert handler._state.degraded_thread is None


def case_primary_reload_failure_warns_and_releases(handler: Any, patch: _Patcher, cap: _LogCapture) -> None:
    _seed_baseline(handler, "router", 30)
    _fast_confirm(handler, patch)
    patch.setattr(handler, "_get_status", lambda: [_entry("router", tools=0)])

    async def _run() -> None:
        gateway = FakeGateway(fail=True)
        await handler.on_pre_gateway_dispatch(_make_event(), gateway=gateway)
        await handler.on_pre_gateway_dispatch(_make_event(), gateway=gateway)
        task = handler._state.task
        assert task is not None
        raised: Optional[RuntimeError] = None
        try:
            await task
        except RuntimeError as exc:
            raised = exc
        assert raised is not None and "boom" in str(raised)
        await asyncio.sleep(0)
        assert "失败：reload failed: boom" in cap.text
        assert not handler._state.reload_lock.locked()

    asyncio.run(_run())


def case_primary_cancel_warns_and_releases(handler: Any, patch: _Patcher, cap: _LogCapture) -> None:
    _seed_baseline(handler, "router", 30)
    _fast_confirm(handler, patch)
    patch.setattr(handler, "_get_status", lambda: [_entry("router", tools=0)])

    class _SlowGateway(FakeGateway):
        async def _execute_mcp_reload(self, event: Any) -> str:
            await asyncio.sleep(30)
            return "ok"

    async def _run() -> None:
        await handler.on_pre_gateway_dispatch(_make_event(), gateway=_SlowGateway())
        await handler.on_pre_gateway_dispatch(_make_event(), gateway=_SlowGateway())
        task = handler._state.task
        assert task is not None
        task.cancel()
        cancelled = False
        try:
            await task
        except asyncio.CancelledError:
            cancelled = True
        assert cancelled
        await asyncio.sleep(0)
        assert "失败：reload cancelled" in cap.text
        assert not handler._state.reload_lock.locked()

    asyncio.run(_run())


def case_degraded_failure_warns_and_releases(handler: Any, patch: _Patcher, cap: _LogCapture) -> None:
    _seed_baseline(handler, "router", 30)
    _fast_confirm(handler, patch)
    patch.setattr(handler, "_get_status", lambda: [_entry("router", tools=0)])
    steps: list[Any] = []
    _patch_degraded_fns(handler, patch, steps, boom_step="discover")

    async def _run() -> None:
        await handler.on_pre_gateway_dispatch(_make_event(), gateway=None)
        await handler.on_pre_gateway_dispatch(_make_event(), gateway=None)

    asyncio.run(_run())
    _join_degraded(handler)
    assert [step[0] for step in steps] == ["shutdown", "reprobe", "discover"]
    assert "失败：reload failed: boom" in cap.text
    assert not handler._state.reload_lock.locked()


def case_degraded_outcome_counted(handler: Any, patch: _Patcher, cap: _LogCapture) -> None:
    """降级路径也必须复查结果、计数、3 次后停止（HIGH-1 的有界性不能只在首选路径成立）。"""
    _seed_baseline(handler, "router", 30)
    _fast_confirm(handler, patch)
    patch.setattr(handler, "_get_status", lambda: [_entry("router", tools=0)])
    steps: list[Any] = []
    _patch_degraded_fns(handler, patch, steps)
    sleeps: list[float] = []

    class _TimeShim:
        def __init__(self, real: Any) -> None:
            self._real = real

        def __getattr__(self, name: str) -> Any:
            return getattr(self._real, name)

        def sleep(self, delay: float) -> None:
            sleeps.append(delay)

    patch.setattr(handler, "time", _TimeShim(handler.time))

    async def _run() -> None:
        for i in range(handler.MAX_CONSECUTIVE_FAILURES):
            before_thread = handler._state.last_degraded_thread
            await handler.on_pre_gateway_dispatch(_make_event(), gateway=None)
            await handler.on_pre_gateway_dispatch(_make_event(), gateway=None)
            assert handler._state.last_degraded_thread is not before_thread, \
                f"第 {i + 1} 轮未触发降级三步"
            await asyncio.sleep(0)
            _join_degraded(handler)
            assert handler._state.failures.get("", 0) == i + 1, handler._state.failures
            _expire_throttle(handler)
        assert "" in handler._state.auto_disabled_scopes
        before_thread = handler._state.last_degraded_thread
        before_steps = len(steps)
        await handler.on_pre_gateway_dispatch(_make_event(), gateway=None)
        await asyncio.sleep(0)
        assert handler._state.last_degraded_thread is before_thread, "停止后仍走降级三步"
        assert len(steps) == before_steps

    asyncio.run(_run())
    assert sleeps == [handler.VERIFY_RETRY_DELAY] * handler.MAX_CONSECUTIVE_FAILURES, \
        f"降级复查未按 {handler.VERIFY_RETRY_DELAY}s 二次采样: {sleeps}"
    assert "失败：reload 完成但丢工具指纹仍命中" in cap.text
    assert "停止：" in cap.text


def case_schedule_exception_releases_lock(handler: Any, patch: _Patcher, cap: _LogCapture) -> None:
    _seed_baseline(handler, "router", 30)
    _fast_confirm(handler, patch)
    patch.setattr(handler, "_get_status", lambda: [_entry("router", tools=0)])

    def _broken_spawn(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("can't start new thread")

    patch.setattr(handler, "_spawn_degraded", _broken_spawn)

    async def _run() -> None:
        await handler.on_pre_gateway_dispatch(_make_event(), gateway=None)
        await handler.on_pre_gateway_dispatch(_make_event(), gateway=None)

    asyncio.run(_run())
    assert not handler._state.reload_lock.locked()
    assert "失败：reload 排程失败: can't start new thread" in cap.text


# ---------------------------------------------------------------------------
# 8. 常量/清单自检
# ---------------------------------------------------------------------------
def case_constants_sane(handler: Any, patch: _Patcher, cap: _LogCapture) -> None:
    assert handler.ZERO_TOOL_CONFIRM_SAMPLES >= 2
    assert handler.ZERO_TOOL_CONFIRM_GAP >= 5.0
    assert handler.ZERO_TOOL_MIN_AGE >= handler.ZERO_TOOL_CONFIRM_GAP
    assert handler.MAX_CONSECUTIVE_FAILURES >= 2
    assert handler.VERIFY_RETRY_DELAY >= 2.0
    assert handler.RELOAD_STALE_DEADLINE > handler.THROTTLE_SECONDS
    assert handler.THROTTLE_SECONDS == 300.0


def case_plugin_yaml_declares_hook(handler: Any, patch: _Patcher, cap: _LogCapture) -> None:
    text = (HERE / "plugin.yaml").read_text(encoding="utf-8")
    assert "name: mcp-reload" in text
    assert "pre_gateway_dispatch" in text
    assert "scope=None" in text or "通配拆除" in text


CASES: list[tuple[str, Callable[[Any, _Patcher, _LogCapture], None]]] = [
    # 1. 检测语义
    ("HIGH-1 合法零工具 server（无基线）不命中", case_legit_zero_tool_server_not_hit),
    ("HIGH-1 合法零工具与健康 server 共存不命中", case_legit_zero_coexists_with_healthy),
    ("HIGH-1/HIGH-3 有基线后归零：两次采样才触发", case_baseline_then_zero_needs_two_samples),
    ("HIGH-3 连接中间态：单次采样后恢复不动作", case_transient_zero_window_not_hit),
    ("HIGH-1/HIGH-3 5s 间隔与 30s 持续是行为约束", case_sampling_time_invariants),
    ("HIGH-1 expected_zero_tool_servers 允许列表", case_expected_zero_allowlist),
    ("HIGH-1 基线按 profile 隔离（同名 server 不串味）", case_baseline_isolated_per_profile),
    ("HIGH-1 连续失败后停止自动重载并可恢复", case_give_up_after_max_failures),
    ("HIGH-1 失败计数/停止状态按 profile 隔离", case_failure_counters_per_scope),
    ("HIGH-1 节流窗按 profile 隔离（A 不压 B）", case_throttle_isolated_per_scope),
    # 2. 作用域
    ("HIGH-2 multiplex 默认 profile 用 profile scope 而非通配", case_multiplex_default_profile_gets_scope),
    ("HIGH-2 仅配置 multiplex 且进程标志未置位也不得通配", case_multiplex_config_only_uses_profile_key),
    ("HIGH-2 multiplex 解析不出 home → 拒绝零拆除", case_multiplex_unresolvable_home_refuses),
    ("HIGH-2 路由被 runner 拒绝 → 不回退别的 profile", case_route_rejected_refuses),
    ("HIGH-2 单 profile 进程 scope=None（官方等价）", case_single_profile_scope_none),
    ("MEDIUM-4 检测与降级修复同一 scope", case_detection_and_repair_same_scope),
    # 3. 可观测性
    ("MEDIUM-1 触发/首次跳过/成功均 WARNING 可核对", case_trigger_and_skip_are_warning),
    ("MEDIUM-1 检测异常首次 WARNING", case_detect_failure_warns_once),
    # 4. 能力探测
    ("MEDIUM-5 缺内核符号 → 自禁用", case_capability_missing_disables),
    ("MEDIUM-5 返回契约不符 → 自禁用", case_status_contract_mismatch_disables),
    # 5. 锁
    ("MEDIUM-2 看门狗接管超时锁且旧令牌失效", case_watchdog_reclaims_stale_lock),
    ("MEDIUM-2 接管次数有上限（3 次后停止）", case_watchdog_takeovers_bounded),
    ("MEDIUM-2 被放弃任务的异常被取走且不计数", case_abandoned_task_result_ignored),
    ("MEDIUM-2 锁占用未超限 → 跳过并 WARNING", case_lock_busy_skips_and_warns),
    # 6. 收尾复查
    ("LOW-3 收尾复查成功分支可达", case_verify_success_branch),
    ("LOW-3 收尾复查失败分支可达", case_verify_failure_branch),
    ("MEDIUM-3 复查真的等待 2s 再采样", case_verify_waits_delay),
    # 7. 失败容错
    ("首选路径 create_task 异步化（立即返回/锁持有/收尾释放）", case_primary_schedules_reload_without_blocking),
    ("loop 不可用 → 降级后台线程三步", case_loop_unavailable_falls_back_to_degraded),
    ("官方 reload 抛异常 → WARNING 且释放锁", case_primary_reload_failure_warns_and_releases),
    ("任务取消 → WARNING 且释放锁", case_primary_cancel_warns_and_releases),
    ("降级三步抛异常 → WARNING 且释放锁", case_degraded_failure_warns_and_releases),
    ("降级路径也复查结果/计数/3 次后停止", case_degraded_outcome_counted),
    ("排程异常兜底 → 锁不泄漏", case_schedule_exception_releases_lock),
    # 8. 清单
    ("常量下界合理", case_constants_sane),
    ("plugin.yaml 声明 hook 与通配红线", case_plugin_yaml_declares_hook),
]


def main() -> int:
    handler = _load_handler()

    failures = 0
    for title, fn in CASES:
        handler._state = handler._State()
        handler.configure(expected_zero_tool_servers=())
        patch = _Patcher()
        # 默认打桩：能力探测不依赖真实内核；除显式标注的用例外按单 profile 进程处理。
        patch.setattr(handler, "_probe_symbol", lambda module_name, attr: object())
        patch.setattr(handler, "_process_serves_routed_profiles", lambda: False)
        try:
            with _LogCapture(handler) as cap:
                fn(handler, patch, cap)
        except AssertionError as exc:
            failures += 1
            print(f"[FAIL] {title}: {exc}")
        except Exception as exc:  # noqa: BLE001 - 测试脚本需把任何异常算失败
            failures += 1
            print(f"[FAIL] {title}: 意外异常 {type(exc).__name__}: {exc}")
        else:
            print(f"[PASS] {title}")
        finally:
            patch.undo()
        thread = handler._state.last_degraded_thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=15.0)

    passed = len(CASES) - failures
    print(f"\n结论: {passed}/{len(CASES)} 通过" + ("" if failures == 0 else f"，{failures} 条失败，必须排查！"))
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
