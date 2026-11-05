# -*- coding: utf-8 -*-
"""mcp-reload v2 单元测试：R4 验证节全覆盖 —— 纯标准库，退出码即结论。

覆盖（对照 requirements/requirement-20260928-full-reload.md 验证节）：
1. 指纹检测：connected&&tools==0 → 命中；status=configured → 不命中；tools>0 → 不命中；
   检测异常 → 跳过不崩溃
2. 触发链路：首选路径 create_task 异步化（hook 立即返回、任务异步完成、锁释放）；
   create_task 失败（loop 关闭竞态）→ 降级后台线程
3. 节流：5 分钟窗内第二/三次命中不重复触发（跳过计数与日志）；窗口外再触发
4. 降级：无 gateway → 后台线程 shutdown→reprobe→discover（带 suppress_interactive_oauth），
   不做 refresh；multiplex 进 profile scope 且 scope 正确；profile 不可解析退回 launch 语义
5. 失败容错：官方 reload 抛异常 → WARNING 不崩溃、锁释放；任务取消 → WARNING、锁释放；
   降级三步抛异常 → WARNING、锁释放

运行：``python test_handler.py``（无需 pytest；退出码 0 = 全绿）。
为什么不依赖 pytest：本仓库的测试口径就是"不依赖 pytest、退出码即结论"（见 README
"selfcheck.py 不覆盖的两件事"），而 `selfcheck.py` 解析到的那个 venv 里没装 pytest ——
这层依赖除了让全仓门禁默认红（ty/pyright 双双报 unresolved import）之外，
连 `python test_handler.py` 本身都跑不起来。
只读测试（全部依赖 mock，不触碰真实 MCP 连接/注册表）。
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


# ---------------------------------------------------------------------------
# 基础设施（标准库手段，逐条替代原先的 pytest fixture）
# ---------------------------------------------------------------------------
class _Patcher:
    """最小 monkeypatch 替身：覆盖属性 + 用完还原（不依赖 pytest）。

    还原必须**逆序**弹出：同一 (对象, 属性) 被覆盖两次时，正序还原会把第二次覆盖时
    记下的"原值"（= 第一个替身）写回去，留下替身残留污染后续用例。
    """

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
    """捕获 handler 模块 logger 的记录（替代 pytest 的 caplog）。

    用法：``with _LogCapture(handler_module) as cap: ...`` —— 进入时把该 logger 临时
    降到 DEBUG（否则低级别记录会被 logger 级别挡掉，捕不全），退出时恢复原级别并摘除
    handler。原先 `caplog.set_level(logging.INFO)` 的"放开级别"语义由这里统一承担。
    顺带让 logger 树上"找得到 handler"，避免未配置日志时 WARNING 走 logging.lastResort
    打到 stderr、和用例结论混在一起。
    """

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

    def __exit__(self, *exc: Any) -> Literal[False]:  # 永不吞异常，with 后的断言必定执行
        lg = self._module.logger
        lg.removeHandler(self)
        lg.setLevel(self._saved_level)
        return False

    @property
    def text(self) -> str:
        """已捕获记录的消息拼接（对齐原先 `... in caplog.text` 的子串包含写法）。"""
        return "\n".join(record.getMessage() for record in self.records)


def _make_event(profile: Optional[str] = None) -> Any:
    """最小 MessageEvent 形状（hook 实际只消费 event.source.profile）。"""
    return types.SimpleNamespace(
        text="hello",
        source=types.SimpleNamespace(profile=profile, platform="test", chat_id="c1"),
    )


def _hit(name: str = "router", status: str = "connected", tools: int = 0) -> dict[str, Any]:
    """get_mcp_status() 单条目形状（mcp_tool_discovery.py:714-719）。"""
    return {"name": name, "status": status, "tools": tools, "connected": status == "connected"}


def _join_degraded(handler: Any, timeout: float = 15.0) -> None:
    thread = handler._state.degraded_thread
    assert thread is not None, "应已启动降级后台线程"
    thread.join(timeout=timeout)  # Thread.join 恒返回 None，靠 is_alive 判定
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
    """替身 _profile_scope：记录进入/退出，None 时直接穿透（保留 yield + finally 形状）。"""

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


# ---------------------------------------------------------------------------
# 用例（每个函数一个场景，签名 fn(handler, patch, cap)；抛 AssertionError 即失败）
# ---------------------------------------------------------------------------
# 1. 指纹检测（R1 + 验证节「指纹检测」）
def case_fingerprint_connected_zero_tools_hits(handler: Any, patch: _Patcher, cap: _LogCapture) -> None:
    hit = _hit("router", "connected", 0)
    entries = [hit, _hit("other", "configured", 0), _hit("lazy-srv", "lazy", 5)]
    assert handler._fingerprint_hit(entries) == [hit]


def case_fingerprint_configured_misses(handler: Any, patch: _Patcher, cap: _LogCapture) -> None:
    # 被 park/断开的 server：status=configured、tools=0 —— 与本 bug 可区分，不命中
    assert handler._fingerprint_hit([_hit("router", "configured", 0)]) == []


def case_fingerprint_tools_gt_zero_misses(handler: Any, patch: _Patcher, cap: _LogCapture) -> None:
    assert handler._fingerprint_hit([_hit("router", "connected", 3)]) == []


def case_detect_status_exception_skips(handler: Any, patch: _Patcher, cap: _LogCapture) -> None:
    patch.setattr(handler, "_get_status", lambda: (_ for _ in ()).throw(RuntimeError("status-down")))

    async def _run() -> None:
        result = await handler.on_pre_gateway_dispatch(_make_event(), gateway=object())
        assert result is None  # allow 语义
        assert handler._state.task is None
        assert handler._state.degraded_thread is None
        assert not handler._state.reload_lock.locked()

    asyncio.run(_run())


# 2. 触发链路：异步化（R2 首选路径 + 验证节「触发链路」）
def case_primary_schedules_reload_without_blocking(handler: Any, patch: _Patcher, cap: _LogCapture) -> None:
    calls: list[str] = []

    class FakeGateway:
        async def _execute_mcp_reload(self, event: Any) -> str:
            calls.append("started")
            await asyncio.sleep(0.2)  # 慢重载：验证回调不会等它
            calls.append("done")
            return "ok"

    patch.setattr(handler, "_get_status", lambda: [_hit()])

    async def _run() -> None:
        gateway = FakeGateway()
        t0 = time.monotonic()
        result = await handler.on_pre_gateway_dispatch(_make_event(), gateway=gateway, session_store="s")
        elapsed = time.monotonic() - t0
        assert result is None  # 允许 dispatch 继续
        assert elapsed < 0.05, f"回调应立即返回，实际耗时 {elapsed:.3f}s"
        task = handler._state.task
        assert task is not None  # 强引用已持有
        assert not task.done()  # 任务异步进行中
        assert handler._state.reload_lock.locked()  # 互斥锁持有中（只读断言，不动锁）
        out = await asyncio.wait_for(task, timeout=3)
        assert out == "ok"
        await asyncio.sleep(0)  # 让 done 回调执行
        assert calls == ["started", "done"]
        assert handler._state.task is None
        assert not handler._state.reload_lock.locked()  # done 回调已释放锁

    asyncio.run(_run())
    assert "触发：detect mcp-stale (server=router tools=0 connected) → full reload scheduled" in cap.text


def case_loop_unavailable_falls_back_to_degraded(handler: Any, patch: _Patcher, cap: _LogCapture) -> None:
    """create_task 失败（loop 关闭竞态）→ 关闭协程防泄漏 + 降级后台线程三步。"""
    calls: list[Any] = []
    patch.setattr(handler, "_get_status", lambda: [_hit()])
    _patch_degraded_fns(handler, patch, calls)

    class FakeGateway:
        async def _execute_mcp_reload(self, event: Any) -> str:
            return "ok"

    class _BrokenLoop:
        def create_task(self, coro: Any) -> Any:
            raise RuntimeError("loop is closed")

    # 只替换包级别名 asyncio.get_running_loop：asyncio 内部走 events.get_running_loop（真实函数），
    # 测试骨架不受影响；_Patcher 在每条用例结束后逆序还原。
    patch.setattr(handler.asyncio, "get_running_loop", lambda: _BrokenLoop())

    async def _run() -> None:
        await handler.on_pre_gateway_dispatch(_make_event(), gateway=FakeGateway())
        assert handler._state.task is None  # 未走首选路径

    asyncio.run(_run())
    _join_degraded(handler)
    assert [c[0] for c in calls] == ["shutdown", "reprobe", "discover"]
    assert not handler._state.reload_lock.locked()
    assert "首选路径提交失败: loop 不可用；降级后台线程三步" in cap.text


# 3. 节流（R3 + 验证节「节流」）
def case_throttle_skips_repeat_within_window(handler: Any, patch: _Patcher, cap: _LogCapture) -> None:
    calls: list[str] = []

    class FakeGateway:
        async def _execute_mcp_reload(self, event: Any) -> str:
            calls.append("reload")
            return "ok"

    patch.setattr(handler, "_get_status", lambda: [_hit()])

    async def _run() -> None:
        gateway = FakeGateway()
        # 第一次命中：触发
        await handler.on_pre_gateway_dispatch(_make_event(), gateway=gateway)
        task1 = handler._state.task
        assert task1 is not None
        # 第二次/第三次命中（窗口内）：跳过
        await handler.on_pre_gateway_dispatch(_make_event(), gateway=gateway)
        await handler.on_pre_gateway_dispatch(_make_event(), gateway=gateway)
        assert handler._state.task is task1  # 未创建新任务
        assert handler._state.skip_count == 2  # R3：跳过并计数
        await asyncio.wait_for(task1, timeout=3)
        await asyncio.sleep(0)
        assert calls == ["reload"]  # 只重载了一次
        assert not handler._state.reload_lock.locked()
        # 窗口外（模拟 5 分钟流逝）：再次触发
        handler._state.last_trigger_mono -= handler.THROTTLE_SECONDS + 1
        await handler.on_pre_gateway_dispatch(_make_event(), gateway=gateway)
        task2 = handler._state.task
        assert task2 is not None and task2 is not task1
        assert handler._state.skip_count == 0  # 触发后计数复位
        await asyncio.wait_for(task2, timeout=3)

    asyncio.run(_run())
    assert "跳过：节流窗内（上次 " in cap.text and "累计跳过 2 次" in cap.text


# 4. 降级路径（R2 降级档 + 验证节「降级」）
def case_degraded_three_step_no_refresh(handler: Any, patch: _Patcher, cap: _LogCapture) -> None:
    calls: list[Any] = []
    patch.setattr(handler, "_get_status", lambda: [_hit()])
    _patch_degraded_fns(handler, patch, calls)

    async def _run() -> None:
        await handler.on_pre_gateway_dispatch(_make_event(profile=None), gateway=None, session_store="s")
        assert handler._state.task is None  # 未走首选路径

    asyncio.run(_run())
    _join_degraded(handler)
    # 顺序：shutdown → reprobe → discover，且只有这三步（不做 refresh）
    assert [c[0] for c in calls] == ["shutdown", "reprobe", "discover"]
    assert calls[0][1] == {"scope": None}  # 非 multiplex：官方等价 scope=None（run_turn.py:2590）
    assert not handler._state.reload_lock.locked()  # 锁已释放，下个窗口可再触发
    assert "触发：detect mcp-stale (server=router tools=0 connected) → degraded three-step reload scheduled" in cap.text


def case_degraded_multiplex_enters_profile_scope(handler: Any, patch: _Patcher, cap: _LogCapture) -> None:
    calls: list[Any] = []
    entered: list[str] = []
    exited: list[str] = []
    patch.setattr(handler, "_get_status", lambda: [_hit()])
    patch.setattr(handler, "_resolve_profile_home", lambda name: f"/homes/{name}")
    patch.setattr(handler, "_current_scope_key", lambda: "scope-work")
    patch.setattr(handler, "_profile_scope", _record_scope_factory(entered, exited))
    _patch_degraded_fns(handler, patch, calls)

    async def _run() -> None:
        await handler.on_pre_gateway_dispatch(_make_event(profile="work"), gateway=None)

    asyncio.run(_run())
    _join_degraded(handler)
    # multiplex 下必须先进入 profile 的 home+secret scope（否则 scope=None 通配拆所有 profile）
    assert entered == ["/homes/work"] and exited == ["/homes/work"]
    assert calls[0][1] == {"scope": "scope-work"}  # scope 在 profile 上下文中解析


def case_degraded_profile_unresolvable_falls_back_to_launch(handler: Any, patch: _Patcher, cap: _LogCapture) -> None:
    calls: list[Any] = []
    entered: list[str] = []
    patch.setattr(handler, "_get_status", lambda: [_hit()])
    patch.setattr(handler, "_resolve_profile_home", lambda name: None)
    patch.setattr(handler, "_profile_scope", _record_scope_factory(entered, []))
    _patch_degraded_fns(handler, patch, calls)

    async def _run() -> None:
        await handler.on_pre_gateway_dispatch(_make_event(profile="ghost"), gateway=None)

    asyncio.run(_run())
    _join_degraded(handler)
    assert entered == []  # profile 不可解析 → 不进入 scope，退回 launch-profile 语义
    assert calls[0][1] == {"scope": None}


# 5. 失败容错（R3 + 验证节「失败」）
def case_primary_reload_failure_warns_and_releases_lock(handler: Any, patch: _Patcher, cap: _LogCapture) -> None:
    class FakeGateway:
        async def _execute_mcp_reload(self, event: Any) -> str:
            raise RuntimeError("boom")

    patch.setattr(handler, "_get_status", lambda: [_hit()])

    async def _run() -> None:
        await handler.on_pre_gateway_dispatch(_make_event(), gateway=FakeGateway())
        task = handler._state.task
        assert task is not None
        # 原 pytest.raises(RuntimeError, match="boom") 的等价写法：既断"必须抛"（不抛 = FAIL），
        # 又继续校验具体类型仍是 RuntimeError —— 松成 except Exception 会把别的异常也算通过。
        raised: Optional[RuntimeError] = None
        try:
            await task
        except RuntimeError as exc:
            raised = exc
        assert raised is not None, "await task 应抛 RuntimeError（官方 reload 失败上抛）"
        assert "boom" in str(raised), f"异常消息应含 boom，实得 {raised!r}"
        await asyncio.sleep(0)  # done 回调执行
        assert "失败：reload failed: boom（将在下个窗口重试）" in cap.text
        assert handler._state.task is None
        assert not handler._state.reload_lock.locked()  # 失败也必须释放锁

    asyncio.run(_run())


def case_primary_cancel_warns_and_releases_lock(handler: Any, patch: _Patcher, cap: _LogCapture) -> None:
    class FakeGateway:
        async def _execute_mcp_reload(self, event: Any) -> str:
            await asyncio.sleep(30)  # 挂起直到被取消
            return "ok"

    patch.setattr(handler, "_get_status", lambda: [_hit()])

    async def _run() -> None:
        await handler.on_pre_gateway_dispatch(_make_event(), gateway=FakeGateway())
        task = handler._state.task
        assert task is not None
        task.cancel()
        # CancelledError 是 BaseException（3.8+），不用异常匹配语义，显式捕获
        cancelled = False
        try:
            await task
        except asyncio.CancelledError:
            cancelled = True
        assert cancelled, "任务应被取消"
        await asyncio.sleep(0)
        assert "失败：reload cancelled（将在下个窗口重试）" in cap.text
        assert not handler._state.reload_lock.locked()

    asyncio.run(_run())


def case_degraded_failure_warns_and_releases_lock(handler: Any, patch: _Patcher, cap: _LogCapture) -> None:
    calls: list[Any] = []
    patch.setattr(handler, "_get_status", lambda: [_hit()])
    _patch_degraded_fns(handler, patch, calls, boom_step="discover")

    async def _run() -> None:
        await handler.on_pre_gateway_dispatch(_make_event(), gateway=None)

    asyncio.run(_run())
    _join_degraded(handler)
    assert [c[0] for c in calls] == ["shutdown", "reprobe", "discover"]  # 异常发生在 discover
    assert "失败：reload failed: boom（将在下个窗口重试）" in cap.text
    assert not handler._state.reload_lock.locked()


def case_schedule_exception_releases_lock(handler: Any, patch: _Patcher, cap: _LogCapture) -> None:
    """排程阶段兜底：线程启动失败等异常 → 锁释放 + WARNING，绝不锁泄漏。"""
    patch.setattr(handler, "_get_status", lambda: [_hit()])

    def _broken_spawn(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("can't start new thread")

    patch.setattr(handler, "_spawn_degraded", _broken_spawn)

    async def _run() -> None:
        await handler.on_pre_gateway_dispatch(_make_event(), gateway=None)

    asyncio.run(_run())
    assert not handler._state.reload_lock.locked()
    assert "失败：reload 排程失败: can't start new thread（将在下个窗口重试）" in cap.text


CASES: list[tuple[str, Callable[[Any, _Patcher, _LogCapture], None]]] = [
    # 1. 指纹检测
    ("指纹：connected 且 tools=0 命中（唯一命中条目）", case_fingerprint_connected_zero_tools_hits),
    ("指纹：status=configured 不命中（park/断开可区分）", case_fingerprint_configured_misses),
    ("指纹：tools>0 不命中", case_fingerprint_tools_gt_zero_misses),
    ("检测抛异常 → 跳过不崩溃、零副作用", case_detect_status_exception_skips),
    # 2. 触发链路
    ("首选路径 create_task 异步化（立即返回/锁持有/收尾释放）", case_primary_schedules_reload_without_blocking),
    ("loop 不可用 → 降级后台线程三步", case_loop_unavailable_falls_back_to_degraded),
    # 3. 节流
    ("节流：窗内重复命中跳过并计数，窗外再触发", case_throttle_skips_repeat_within_window),
    # 4. 降级路径
    ("降级三步 shutdown→reprobe→discover 且不做 refresh", case_degraded_three_step_no_refresh),
    ("降级 multiplex：先进 profile scope 且 scope 正确", case_degraded_multiplex_enters_profile_scope),
    ("profile 不可解析 → 退回 launch 语义", case_degraded_profile_unresolvable_falls_back_to_launch),
    # 5. 失败容错
    ("官方 reload 抛异常 → WARNING 且释放锁", case_primary_reload_failure_warns_and_releases_lock),
    ("任务取消 → WARNING 且释放锁", case_primary_cancel_warns_and_releases_lock),
    ("降级三步抛异常 → WARNING 且释放锁", case_degraded_failure_warns_and_releases_lock),
    ("排程异常兜底 → 锁不泄漏 + WARNING", case_schedule_exception_releases_lock),
]


def main() -> int:
    handler = _load_handler()

    failures = 0
    for title, fn in CASES:
        # 替代 pytest 的 autouse fixture：每条用例独立状态（节流时间戳/互斥锁/任务与线程引用）
        handler._state = handler._State()
        patch = _Patcher()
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
        # 降级线程是 daemon、取消用例还会留下挂起任务，等它退出再进下一条，避免跨用例串扰
        thread = handler._state.degraded_thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=15.0)

    passed = len(CASES) - failures
    print(f"\n结论: {passed}/{len(CASES)} 通过" + ("" if failures == 0 else f"，{failures} 条失败，必须排查！"))
    # README 口径：退出码即结论——有用例失败必须非 0，不许打印 FAIL 还以 0 放行。
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
