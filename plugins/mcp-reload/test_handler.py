"""mcp-reload v2 单元测试：R4 验证节全覆盖。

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

运行：D:\\Project\\guwh\\hermes-agent\\venv\\Scripts\\python.exe -m pytest test_handler.py -v
只读测试（全部依赖 mock，不触碰真实 MCP 连接/注册表）。
"""

import asyncio
import contextlib
import importlib.util
import logging
import threading
import time
import types
from pathlib import Path

import pytest

HANDLER_PATH = Path(__file__).resolve().parent / "handler.py"
spec = importlib.util.spec_from_file_location("mcp_reload_handler", str(HANDLER_PATH))
assert spec is not None and spec.loader is not None
handler = importlib.util.module_from_spec(spec)
spec.loader.exec_module(handler)


# ---------------------------------------------------------------------------
# 基础设施
# ---------------------------------------------------------------------------
@pytest.fixture(autouse=True)
def _fresh_state(monkeypatch):
    """每个测试独立状态：重置节流时间戳、互斥锁、任务/线程引用。"""
    monkeypatch.setattr(handler, "_state", handler._State())
    yield


def _make_event(profile=None):
    """最小 MessageEvent 形状（hook 实际只消费 event.source.profile）。"""
    return types.SimpleNamespace(
        text="hello",
        source=types.SimpleNamespace(profile=profile, platform="test", chat_id="c1"),
    )


def _hit(name="router", status="connected", tools=0):
    """get_mcp_status() 单条目形状（mcp_tool_discovery.py:714-719）。"""
    return {"name": name, "status": status, "tools": tools, "connected": status == "connected"}


def _join_degraded(timeout: float = 15.0) -> None:
    thread = handler._state.degraded_thread
    assert thread is not None, "应已启动降级后台线程"
    thread.join(timeout=timeout)  # Thread.join 恒返回 None，靠 is_alive 判定
    assert not thread.is_alive(), "降级线程超时未结束"


def _patch_degraded_fns(monkeypatch, calls, boom_step: str | None = None):
    """把降级三步的间接层替换为记录器；boom_step 指定哪一步抛异常（由 worker 统一捕获）。"""

    def _make(step):
        def _fn(**kw):
            calls.append((step, kw))
            if step == boom_step:
                raise RuntimeError("boom")

        return _fn

    monkeypatch.setattr(handler, "_get_shutdown", lambda: _make("shutdown"))
    monkeypatch.setattr(handler, "_get_reprobe", lambda: _make("reprobe"))
    monkeypatch.setattr(handler, "_get_discover", lambda: _make("discover"))
    monkeypatch.setattr(handler, "_get_suppress_oauth", lambda: contextlib.nullcontext)
    return calls


def _record_scope_factory(entered, exited):
    """替身 _profile_scope：记录进入/退出，None 时直接穿透。"""

    @contextlib.contextmanager
    def _cm(profile_home):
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
# 1. 指纹检测（R1 + 验证节「指纹检测」）
# ---------------------------------------------------------------------------
def test_fingerprint_connected_zero_tools_hits():
    hit = _hit("router", "connected", 0)
    entries = [hit, _hit("other", "configured", 0), _hit("lazy-srv", "lazy", 5)]
    assert handler._fingerprint_hit(entries) == [hit]


def test_fingerprint_configured_misses():
    # 被 park/断开的 server：status=configured、tools=0 —— 与本 bug 可区分，不命中
    assert handler._fingerprint_hit([_hit("router", "configured", 0)]) == []


def test_fingerprint_tools_gt_zero_misses():
    assert handler._fingerprint_hit([_hit("router", "connected", 3)]) == []


def test_detect_status_exception_skips(monkeypatch):
    monkeypatch.setattr(handler, "_get_status", lambda: (_ for _ in ()).throw(RuntimeError("status-down")))

    async def _run():
        result = await handler.on_pre_gateway_dispatch(_make_event(), gateway=object())
        assert result is None  # allow 语义
        assert handler._state.task is None
        assert handler._state.degraded_thread is None
        assert not handler._state.reload_lock.locked()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 2. 触发链路：异步化（R2 首选路径 + 验证节「触发链路」）
# ---------------------------------------------------------------------------
def test_primary_schedules_reload_without_blocking(caplog, monkeypatch):
    caplog.set_level(logging.INFO)  # 测试环境 root logger 默认 WARNING，需放开 INFO 捕获 R4 触发日志
    calls = []

    class FakeGateway:
        async def _execute_mcp_reload(self, event):
            calls.append("started")
            await asyncio.sleep(0.2)  # 慢重载：验证回调不会等它
            calls.append("done")
            return "ok"

    monkeypatch.setattr(handler, "_get_status", lambda: [_hit()])

    async def _run():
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
    assert "触发：detect mcp-stale (server=router tools=0 connected) → full reload scheduled" in caplog.text


def test_loop_unavailable_falls_back_to_degraded(monkeypatch, caplog):
    """create_task 失败（loop 关闭竞态）→ 关闭协程防泄漏 + 降级后台线程三步。"""
    calls = []
    monkeypatch.setattr(handler, "_get_status", lambda: [_hit()])
    _patch_degraded_fns(monkeypatch, calls)

    class FakeGateway:
        async def _execute_mcp_reload(self, event):
            return "ok"

    class _BrokenLoop:
        def create_task(self, coro):  # noqa: D102
            raise RuntimeError("loop is closed")

    # 只替换包级别名 asyncio.get_running_loop：asyncio 内部走 events.get_running_loop（真实函数），
    # 测试骨架不受影响；monkeypatch 自动还原。
    monkeypatch.setattr(handler.asyncio, "get_running_loop", lambda: _BrokenLoop())

    async def _run():
        await handler.on_pre_gateway_dispatch(_make_event(), gateway=FakeGateway())
        assert handler._state.task is None  # 未走首选路径

    asyncio.run(_run())
    _join_degraded()
    assert [c[0] for c in calls] == ["shutdown", "reprobe", "discover"]
    assert not handler._state.reload_lock.locked()
    assert "首选路径提交失败: loop 不可用；降级后台线程三步" in caplog.text


# ---------------------------------------------------------------------------
# 3. 节流（R3 + 验证节「节流」）
# ---------------------------------------------------------------------------
def test_throttle_skips_repeat_within_window(caplog, monkeypatch):
    caplog.set_level(logging.INFO)
    calls = []

    class FakeGateway:
        async def _execute_mcp_reload(self, event):
            calls.append("reload")
            return "ok"

    monkeypatch.setattr(handler, "_get_status", lambda: [_hit()])

    async def _run():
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
    assert "跳过：节流窗内（上次 " in caplog.text and "累计跳过 2 次" in caplog.text


# ---------------------------------------------------------------------------
# 4. 降级路径（R2 降级档 + 验证节「降级」）
# ---------------------------------------------------------------------------
def test_degraded_three_step_no_refresh(monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    calls = []
    monkeypatch.setattr(handler, "_get_status", lambda: [_hit()])
    _patch_degraded_fns(monkeypatch, calls)

    async def _run():
        await handler.on_pre_gateway_dispatch(_make_event(profile=None), gateway=None, session_store="s")
        assert handler._state.task is None  # 未走首选路径

    asyncio.run(_run())
    _join_degraded()
    # 顺序：shutdown → reprobe → discover，且只有这三步（不做 refresh）
    assert [c[0] for c in calls] == ["shutdown", "reprobe", "discover"]
    assert calls[0][1] == {"scope": None}  # 非 multiplex：官方等价 scope=None（run_turn.py:2590）
    assert not handler._state.reload_lock.locked()  # 锁已释放，下个窗口可再触发
    assert "触发：detect mcp-stale (server=router tools=0 connected) → degraded three-step reload scheduled" in caplog.text


def test_degraded_multiplex_enters_profile_scope(monkeypatch):
    calls, entered, exited = [], [], []
    monkeypatch.setattr(handler, "_get_status", lambda: [_hit()])
    monkeypatch.setattr(handler, "_resolve_profile_home", lambda name: f"/homes/{name}")
    monkeypatch.setattr(handler, "_current_scope_key", lambda: "scope-work")
    monkeypatch.setattr(handler, "_profile_scope", _record_scope_factory(entered, exited))
    _patch_degraded_fns(monkeypatch, calls)

    async def _run():
        await handler.on_pre_gateway_dispatch(_make_event(profile="work"), gateway=None)

    asyncio.run(_run())
    _join_degraded()
    # multiplex 下必须先进入 profile 的 home+secret scope（否则 scope=None 通配拆所有 profile）
    assert entered == ["/homes/work"] and exited == ["/homes/work"]
    assert calls[0][1] == {"scope": "scope-work"}  # scope 在 profile 上下文中解析


def test_degraded_profile_unresolvable_falls_back_to_launch(monkeypatch):
    calls, entered = [], []
    monkeypatch.setattr(handler, "_get_status", lambda: [_hit()])
    monkeypatch.setattr(handler, "_resolve_profile_home", lambda name: None)
    monkeypatch.setattr(handler, "_profile_scope", _record_scope_factory(entered, []))
    _patch_degraded_fns(monkeypatch, calls)

    async def _run():
        await handler.on_pre_gateway_dispatch(_make_event(profile="ghost"), gateway=None)

    asyncio.run(_run())
    _join_degraded()
    assert entered == []  # profile 不可解析 → 不进入 scope，退回 launch-profile 语义
    assert calls[0][1] == {"scope": None}


# ---------------------------------------------------------------------------
# 5. 失败容错（R3 + 验证节「失败」）
# ---------------------------------------------------------------------------
def test_primary_reload_failure_warns_and_releases_lock(caplog, monkeypatch):
    class FakeGateway:
        async def _execute_mcp_reload(self, event):
            raise RuntimeError("boom")

    monkeypatch.setattr(handler, "_get_status", lambda: [_hit()])

    async def _run():
        await handler.on_pre_gateway_dispatch(_make_event(), gateway=FakeGateway())
        task = handler._state.task
        assert task is not None
        with pytest.raises(RuntimeError, match="boom"):
            await task
        await asyncio.sleep(0)  # done 回调执行
        assert "失败：reload failed: boom（将在下个窗口重试）" in caplog.text
        assert handler._state.task is None
        assert not handler._state.reload_lock.locked()  # 失败也必须释放锁

    asyncio.run(_run())


def test_primary_cancel_warns_and_releases_lock(caplog, monkeypatch):
    class FakeGateway:
        async def _execute_mcp_reload(self, event):
            await asyncio.sleep(30)  # 挂起直到被取消

    monkeypatch.setattr(handler, "_get_status", lambda: [_hit()])

    async def _run():
        await handler.on_pre_gateway_dispatch(_make_event(), gateway=FakeGateway())
        task = handler._state.task
        assert task is not None
        task.cancel()
        # CancelledError 是 BaseException（3.8+），不用 pytest.raises 的异常语义，显式捕获
        cancelled = False
        try:
            await task
        except asyncio.CancelledError:
            cancelled = True
        assert cancelled, "任务应被取消"
        await asyncio.sleep(0)
        assert "失败：reload cancelled（将在下个窗口重试）" in caplog.text
        assert not handler._state.reload_lock.locked()

    asyncio.run(_run())


def test_degraded_failure_warns_and_releases_lock(monkeypatch, caplog):
    calls = []
    monkeypatch.setattr(handler, "_get_status", lambda: [_hit()])
    _patch_degraded_fns(monkeypatch, calls, boom_step="discover")

    async def _run():
        await handler.on_pre_gateway_dispatch(_make_event(), gateway=None)

    asyncio.run(_run())
    _join_degraded()
    assert [c[0] for c in calls] == ["shutdown", "reprobe", "discover"]  # 异常发生在 discover
    assert "失败：reload failed: boom（将在下个窗口重试）" in caplog.text
    assert not handler._state.reload_lock.locked()


def test_schedule_exception_releases_lock(monkeypatch, caplog):
    """排程阶段兜底：线程启动失败等异常 → 锁释放 + WARNING，绝不锁泄漏。"""
    monkeypatch.setattr(handler, "_get_status", lambda: [_hit()])

    def _broken_spawn(*args, **kwargs):
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(handler, "_spawn_degraded", _broken_spawn)

    async def _run():
        await handler.on_pre_gateway_dispatch(_make_event(), gateway=None)

    asyncio.run(_run())
    assert not handler._state.reload_lock.locked()
    assert "失败：reload 排程失败: can't start new thread（将在下个窗口重试）" in caplog.text