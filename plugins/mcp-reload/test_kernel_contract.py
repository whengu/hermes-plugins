# -*- coding: utf-8 -*-
"""mcp-reload 内核契约集成测试：加载真实内核模块 + 构造真实数据结构，验证插件依赖的语义。

与 ``test_handler.py`` 的分工：
- ``test_handler.py``：纯标准库单测，打桩内核，验证插件自己的判定/分支逻辑。
- 本文件：**不启动任何服务进程**，直接 import 当前运行内核的 ``tools.mcp.models``（typed
  ``MCPRuntimeStore`` 单例）/ ``tools.mcp.manager`` / ``tools.mcp.runtime`` /
  ``tools.registry``，用真实的 ``servers`` / ``scope_keys`` 数据结构调用真实函数，验证：
  1. ``get_mcp_status()`` 在「session 已发布、工具名未写入」时确实返回 connected && tools==0
     （HIGH-3 的中间态前提）；
  2. ``shutdown_mcp_servers(scope=...)`` 只拆该 scope 的连接，另一个 profile 不受影响
     （HIGH-2 的修复目标）；
  3. 裸调用 ``shutdown_mcp_servers()`` 才是进程级通配（插件绝不能在 multiplex 下这样调用）；
  4. ``registry.current_scope_key()`` 随 ``set_hermes_home_override`` 变化
     （降级路径 scope 计算的真实语义）。

运行（必须用 Hermes 运行环境的 python，普通 python 会打印 SKIP 并返回 2）：

    <venv>/Scripts/python.exe test_kernel_contract.py

退出码 0 = 全绿；1 = 有失败；2 = 环境不适用（打印 [SKIP]，一个用例都没跑，不得 exit 0）。
"""

from __future__ import annotations

import asyncio
import shutil
import sys
import tempfile
import traceback
import types
from pathlib import Path
from typing import Any, Callable, Optional


class FakeServer:
    """最小 ``MCPServerTask`` 形状：真实内核只读 ``name``/``session``/``_registered_tool_names``
    等属性，``shutdown()`` 由真实 ``shutdown_mcp_servers`` 在 MCP loop 上 await。"""

    def __init__(self, name: str, tools: tuple[str, ...] = ()) -> None:
        self.name = name
        self.session: Any = object()
        self._registered_tool_names: set[str] = set(tools)
        self._park_reason: Optional[str] = None
        self._auth_park: Any = None
        self._sampling: Any = None
        self.shutdown_calls = 0

    async def shutdown(self) -> None:
        self.shutdown_calls += 1
        self.session = None


class _CoreAdapter:
    """把新内核 typed ``MCPRuntimeStore`` 映射回本文件用例熟悉的旧名。

    新内核把 former ``tools.mcp_tool`` 的模块全局（``_servers`` 等）收进
    ``tools.mcp.models.get_runtime_store()`` 单例：``servers`` / ``scope_keys`` /
    ``tool_scopes`` / ``connecting`` / ``connect_errors`` / ``lock``。本适配器只做
    属性转发（返回同一 dict/set/lock 对象），用例对账本的写入与真实
    ``get_mcp_status`` / ``shutdown_mcp_servers`` 读到的是同一份数据，判定不变。
    """

    def __init__(self, store: Any) -> None:
        self._store = store

    @property
    def _lock(self) -> Any:
        return self._store.lock

    @property
    def _servers(self) -> Any:
        return self._store.servers

    @property
    def _server_scope_keys(self) -> Any:
        return self._store.scope_keys

    @property
    def _server_tool_scopes(self) -> Any:
        return self._store.tool_scopes

    @property
    def _server_connecting(self) -> Any:
        return self._store.connecting

    @property
    def _server_connect_errors(self) -> Any:
        return self._store.connect_errors


def _kernel_modules() -> tuple[Any, Any, Any, Any]:
    from tools.mcp.manager import get_mcp_status
    from tools.mcp.models import get_runtime_store
    from tools.mcp.runtime import _ensure_mcp_loop, _stop_mcp_loop, shutdown_mcp_servers

    core = _CoreAdapter(get_runtime_store())
    return core, get_mcp_status, shutdown_mcp_servers, (_ensure_mcp_loop, _stop_mcp_loop)


def _snapshot(core: Any) -> dict[str, Any]:
    with core._lock:
        return {
            "_servers": dict(core._servers),
            "_server_scope_keys": dict(core._server_scope_keys),
            "_server_tool_scopes": {k: set(v) for k, v in core._server_tool_scopes.items()},
            "_server_connecting": set(core._server_connecting),
            "_server_connect_errors": dict(core._server_connect_errors),
        }


def _restore(core: Any, snap: dict[str, Any]) -> None:
    with core._lock:
        core._servers.clear()
        core._servers.update(snap["_servers"])
        core._server_scope_keys.clear()
        core._server_scope_keys.update(snap["_server_scope_keys"])
        core._server_tool_scopes.clear()
        core._server_tool_scopes.update(snap["_server_tool_scopes"])
        core._server_connecting.clear()
        core._server_connecting.update(snap["_server_connecting"])
        core._server_connect_errors.clear()
        core._server_connect_errors.update(snap["_server_connect_errors"])


def _reset_ledgers(core: Any) -> None:
    with core._lock:
        core._servers.clear()
        core._server_scope_keys.clear()
        core._server_tool_scopes.clear()
        core._server_connecting.clear()
        core._server_connect_errors.clear()


def case_status_midconnect_shape(core: Any, get_status: Any, _shutdown: Any, _loop: Any) -> None:
    """session 已发布、工具名未写入 → connected && tools==0（这是中间态，不是事故）。"""
    _reset_ledgers(core)
    server = FakeServer("mid", tools=())
    with core._lock:
        core._servers[("scope-a", "mid")] = server
        core._server_scope_keys[("scope-a", "mid")] = "scope-a"
    entries = get_status({"mid": {"url": "http://127.0.0.1:1/mcp"}})
    entry = next(e for e in entries if e["name"] == "mid")
    assert entry["status"] == "connected", entry
    assert entry["tools"] == 0, entry

    server._registered_tool_names = {"t1", "t2"}
    entries = get_status({"mid": {"url": "http://127.0.0.1:1/mcp"}})
    entry = next(e for e in entries if e["name"] == "mid")
    assert entry["tools"] == 2, entry


def case_shutdown_scope_isolated(core: Any, _get_status: Any, shutdown: Any, loop: Any) -> None:
    """scope=... 只拆该 profile 的连接，另一个 profile 的连接保留。"""
    ensure_loop, stop_loop = loop
    _reset_ledgers(core)
    ensure_loop()
    a = FakeServer("srv")
    b = FakeServer("srv")
    try:
        with core._lock:
            core._servers[("scope-a", "srv")] = a
            core._server_scope_keys[("scope-a", "srv")] = "scope-a"
            core._servers[("scope-b", "srv")] = b
            core._server_scope_keys[("scope-b", "srv")] = "scope-b"
        shutdown(scope="scope-a")
        with core._lock:
            remaining = set(core._servers)
        assert remaining == {("scope-b", "srv")}, remaining
        assert a.shutdown_calls == 1 and b.shutdown_calls == 0, (a.shutdown_calls, b.shutdown_calls)
    finally:
        _reset_ledgers(core)
        stop_loop()


def case_bare_call_is_wildcard(core: Any, _get_status: Any, shutdown: Any, loop: Any) -> None:
    """裸调用（scope=None, names=None）才是进程级通配：两个 profile 都被拆。

    这条用例是 HIGH-2 的反面证据：插件在 multiplex 进程里绝不能产生这个调用形态。
    """
    ensure_loop, stop_loop = loop
    _reset_ledgers(core)
    ensure_loop()
    a = FakeServer("srv")
    b = FakeServer("srv")
    try:
        with core._lock:
            core._servers[("scope-a", "srv")] = a
            core._server_scope_keys[("scope-a", "srv")] = "scope-a"
            core._servers[("scope-b", "srv")] = b
            core._server_scope_keys[("scope-b", "srv")] = "scope-b"
        shutdown()
        with core._lock:
            remaining = set(core._servers)
        assert remaining == set(), remaining
        assert a.shutdown_calls == 1 and b.shutdown_calls == 1
    finally:
        _reset_ledgers(core)
        stop_loop()


def case_scope_key_follows_home_override(_core: Any, _get_status: Any, _shutdown: Any, _loop: Any) -> None:
    """registry.current_scope_key() 随 HERMES_HOME override 变化（降级 scope 的真实语义）。"""
    from agent.secret_scope import serves_routed_profile
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override
    from tools.registry import registry

    base = registry.current_scope_key()
    tmp = Path(tempfile.mkdtemp(prefix="mcp-reload-scope-"))
    try:
        token = set_hermes_home_override(str(tmp))
        try:
            scoped = registry.current_scope_key()
            assert scoped and scoped != base, (base, scoped)
            assert serves_routed_profile() is True
        finally:
            reset_hermes_home_override(token)
        assert registry.current_scope_key() == base
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def case_handler_reads_real_status(core: Any, get_status: Any, _shutdown: Any, _loop: Any) -> None:
    """用真实 ``get_mcp_status`` 输出驱动 handler 的检测：中间态不命中、归零后需持续确认。"""
    import importlib.util

    path = Path(__file__).resolve().parent / "handler.py"
    spec = importlib.util.spec_from_file_location("mcp_reload_handler_contract", str(path))
    assert spec is not None and spec.loader is not None
    module: Any = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module._state = module._State()

    _reset_ledgers(core)
    server = FakeServer("srv", tools=())
    servers: Any = core._servers
    with core._lock:
        servers[("scope-a", "srv")] = server
        core._server_scope_keys[("scope-a", "srv")] = "scope-a"
    configured = {"srv": {"url": "http://127.0.0.1:1/mcp"}}
    module._get_status = lambda: get_status(configured)

    try:
        # 1) session 已发布、工具名未写入：真实 status 是 connected/tools=0，但 handler 不得命中
        assert module._detect_stale(now=100.0) == []

        # 2) 工具注册完成 → 建立基线
        server._registered_tool_names = {"a", "b"}
        assert module._detect_stale(now=101.0) == []
        assert module._state.known_tool_counts.get(("", "srv")) == 2

        # 3) 注册表被清空：单次/短时采样都不动作，持续 30s 后才确认
        server._registered_tool_names = set()
        assert module._detect_stale(now=102.0) == []
        assert module._detect_stale(now=104.0) == []   # 间隔不足 5s
        assert module._detect_stale(now=110.0) == []   # 已两次采样，但零工具仅持续 8s
        hits = module._detect_stale(now=140.0)         # 持续 38s → 确认
        assert [e["name"] for e in hits] == ["srv"], hits
    finally:
        _reset_ledgers(core)


def case_degraded_under_real_multiplex(_core: Any, _get_status: Any, _shutdown: Any, _loop: Any) -> None:
    """真实 multiplex 标志 + 真实 scope 计算下，降级三步必须传 profile key，绝不传 None。"""
    import contextlib
    import importlib.util
    import tempfile

    from agent.secret_scope import set_multiplex_active

    path = Path(__file__).resolve().parent / "handler.py"
    spec = importlib.util.spec_from_file_location("mcp_reload_handler_mux", str(path))
    assert spec is not None and spec.loader is not None
    module: Any = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module._state = module._State()

    tmp = Path(tempfile.mkdtemp(prefix="mcp-reload-mux-"))
    calls: list[tuple[str, dict[str, Any], str]] = []

    def _fake_shutdown(**kwargs: Any) -> None:
        calls.append(("shutdown", kwargs, module._current_scope_key()))

    module._get_shutdown = lambda: _fake_shutdown
    module._get_reprobe = lambda: (lambda: calls.append(("reprobe", {}, "")))
    module._get_discover = lambda: (lambda: calls.append(("discover", {}, "")))
    module._get_suppress_oauth = lambda: contextlib.nullcontext
    module._resolve_profile_home = lambda name: str(tmp)
    event = types.SimpleNamespace(source=types.SimpleNamespace(profile="work"))

    set_multiplex_active(True)
    try:
        module._degraded_three_step(None, event)
        assert [c[0] for c in calls] == ["shutdown", "reprobe", "discover"], calls
        scope_arg = calls[0][1]["scope"]
        assert scope_arg is not None, "multiplex 下绝不允许 scope=None"
        assert scope_arg == calls[0][2], (scope_arg, calls[0][2])

        # home 解析失败 → 拒绝且零调用
        calls.clear()
        module._resolve_profile_home = lambda name: None
        refused = False
        try:
            module._degraded_three_step(None, event)
        except module._ScopeRefused:
            refused = True
        assert refused and calls == [], calls
    finally:
        set_multiplex_active(False)
        shutil.rmtree(tmp, ignore_errors=True)


def case_status_scope_filtered(core: Any, get_status: Any, _shutdown: Any, _loop: Any) -> None:
    """真实 get_mcp_status 按当前 profile 视角过滤同名 server（基线必须按 profile 隔离的前提）。"""
    import shutil
    import tempfile

    from hermes_constants import hermes_home_key, reset_hermes_home_override, set_hermes_home_override

    _reset_ledgers(core)
    home_a = Path(tempfile.mkdtemp(prefix="mcp-scope-a-"))
    home_b = Path(tempfile.mkdtemp(prefix="mcp-scope-b-"))
    key_a, key_b = hermes_home_key(home_a), hermes_home_key(home_b)
    a = FakeServer("srv", tools=("t1", "t2"))
    b = FakeServer("srv", tools=())
    configured = {"srv": {"url": "http://127.0.0.1:1/mcp"}}
    try:
        with core._lock:
            core._servers[(key_a, "srv")] = a
            core._server_scope_keys[(key_a, "srv")] = key_a
            core._servers[(key_b, "srv")] = b
            core._server_scope_keys[(key_b, "srv")] = key_b
        token = set_hermes_home_override(str(home_a))
        try:
            entry = next(e for e in get_status(configured) if e["name"] == "srv")
            assert entry["status"] == "connected" and entry["tools"] == 2, entry
        finally:
            reset_hermes_home_override(token)
        token = set_hermes_home_override(str(home_b))
        try:
            entry = next(e for e in get_status(configured) if e["name"] == "srv")
            # B 的同名 server 是合法零工具：看不到 A 的 2 个工具，也不会继承 A 的基线。
            assert entry["status"] == "connected" and entry["tools"] == 0, entry
        finally:
            reset_hermes_home_override(token)
    finally:
        _reset_ledgers(core)
        shutil.rmtree(home_a, ignore_errors=True)
        shutil.rmtree(home_b, ignore_errors=True)


def case_profile_scope_real_roundtrip(_core: Any, _get_status: Any, _shutdown: Any, _loop: Any) -> None:
    """真实 ``_profile_scope``：进入目标 home 后 registry scope 跟随，退出后恢复 launch 视图。"""
    import importlib.util
    import tempfile

    from agent.secret_scope import serves_routed_profile
    from hermes_constants import (
        get_hermes_home_override, hermes_home_key, reset_hermes_home_override, set_hermes_home_override,
    )
    from tools.registry import registry

    path = Path(__file__).resolve().parent / "handler.py"
    spec = importlib.util.spec_from_file_location("mcp_reload_handler_scope", str(path))
    assert spec is not None and spec.loader is not None
    module: Any = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    launch = Path(tempfile.mkdtemp(prefix="mcp-scope-launch-"))
    work = Path(tempfile.mkdtemp(prefix="mcp-scope-work-"))
    token = set_hermes_home_override(str(launch))
    try:
        base_key = registry.current_scope_key()
        with module._profile_scope(str(work)):
            assert hermes_home_key(get_hermes_home_override()) == hermes_home_key(work)
            assert registry.current_scope_key() == hermes_home_key(work)
            assert serves_routed_profile() is True
        assert hermes_home_key(get_hermes_home_override()) == hermes_home_key(launch)
        assert registry.current_scope_key() == base_key
    finally:
        reset_hermes_home_override(token)
        shutil.rmtree(launch, ignore_errors=True)
        shutil.rmtree(work, ignore_errors=True)


CASES: list[tuple[str, Callable[..., None]]] = [
    ("真实 get_mcp_status：连接中间态 = connected && tools==0", case_status_midconnect_shape),
    ("真实 shutdown_mcp_servers(scope=...)：只拆目标 profile", case_shutdown_scope_isolated),
    ("真实裸 shutdown_mcp_servers()：进程级通配（禁区证据）", case_bare_call_is_wildcard),
    ("真实 registry.current_scope_key 随 home override 变化", case_scope_key_follows_home_override),
    ("handler 消费真实 get_mcp_status：中间态不命中、归零需持续确认", case_handler_reads_real_status),
    ("真实 multiplex 标志下降级三步传 profile key（拒绝通配）", case_degraded_under_real_multiplex),
    ("真实 get_mcp_status 按 profile 过滤同名 server", case_status_scope_filtered),
    ("真实 _profile_scope 进入/退出后 scope 与 override 一致", case_profile_scope_real_roundtrip),
]


def main() -> int:
    try:
        core, get_status, shutdown, loop = _kernel_modules()
    except Exception as exc:  # noqa: BLE001 - 普通 python 环境没有内核模块
        print(f"[SKIP] 无法 import Hermes 内核模块（{type(exc).__name__}: {exc}）")
        print("       请用 Hermes 运行环境的 python 执行本文件。")
        return 2

    snap = _snapshot(core)
    failures = 0
    try:
        for title, fn in CASES:
            try:
                fn(core, get_status, shutdown, loop)
            except AssertionError as exc:
                failures += 1
                print(f"[FAIL] {title}: {exc}")
            except Exception as exc:  # noqa: BLE001
                failures += 1
                print(f"[FAIL] {title}: 意外异常 {type(exc).__name__}: {exc}")
                traceback.print_exc()
            else:
                print(f"[PASS] {title}")
            finally:
                _reset_ledgers(core)
    finally:
        _restore(core, snap)

    passed = len(CASES) - failures
    print(f"\n结论: {passed}/{len(CASES)} 通过" + ("" if failures == 0 else f"，{failures} 条失败"))
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
