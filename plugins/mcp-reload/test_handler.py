"""mcp-reload handler 单元测试。

运行：python D:/myagent/workspace/project/hermes-plugins/plugins/mcp-reload/test_handler.py
只读测试（mock 所有外部依赖，无磁盘写入），全部断言通过输出 ALL PASS，退出码 0。

测试覆盖：
- on_session_start 触发强制重载（shutdown + discover + refresh）
- post_auxiliary_call (aux_task=compression) 触发强制重载
- post_auxiliary_call (aux_task != compression) 不触发重载
- 去抖：同一 session 重复触发只执行一次重载
- agent 无法解析时：refresh 跳过，shutdown + discover 仍执行
- refresh 参数验证：quiet_mode=True
"""

import importlib.util
import sys
import time
from unittest.mock import MagicMock, patch

HANDLER_PATH = r"D:\myagent\workspace\project\hermes-plugins\plugins\mcp-reload\handler.py"
spec = importlib.util.spec_from_file_location("mcp_reload_handler", HANDLER_PATH)
assert spec is not None and spec.loader is not None
handler = importlib.util.module_from_spec(spec)
spec.loader.exec_module(handler)

_failures = []
_case_count = 0


def _rec(name: str, ok: bool, detail: str = "") -> None:
    global _case_count
    _case_count += 1
    status = "OK " if ok else "FAIL"
    print(f"[{status}] {name}" + (f" :: {detail}" if detail else ""))
    if not ok:
        _failures.append((name, detail))


# ---------------------------------------------------------------------------
# 测试准备：同步执行 + mock 外部依赖
# ---------------------------------------------------------------------------
setattr(handler, "_async_execution", False)

mock_shutdown = MagicMock()
mock_discover = MagicMock()
mock_refresh = MagicMock()
setattr(handler, "_shutdown_mcp_servers", mock_shutdown)
setattr(handler, "_discover_mcp_tools", mock_discover)
setattr(handler, "_refresh_agent_mcp_tools", mock_refresh)

mock_agent = MagicMock()
mock_agent.session_id = "test-session"


# ---------------------------------------------------------------------------
# TC-01~04: on_session_start 触发强制重载
# ---------------------------------------------------------------------------
def test_session_start_triggers_reload():
    with patch.object(handler, "_resolve_agent", return_value=mock_agent):
        handler.on_session_start(
            session_id="test-session", model="test-model", platform="cli"
        )

        _rec("TC-01 on_session_start 触发 shutdown", mock_shutdown.call_count == 1)
        _rec("TC-02 on_session_start 触发 discover", mock_discover.call_count == 1)
        _rec("TC-03 on_session_start 触发 refresh", mock_refresh.call_count == 1)
        _rec(
            "TC-04 refresh 传入 agent 对象",
            mock_refresh.call_args[0][0] is mock_agent,
        )
        _rec(
            "TC-05 refresh quiet_mode=True",
            mock_refresh.call_args[1].get("quiet_mode") is True,
        )

    mock_shutdown.reset_mock()
    mock_discover.reset_mock()
    mock_refresh.reset_mock()


# ---------------------------------------------------------------------------
# TC-06~08: post_auxiliary_call (compression) 触发强制重载
# ---------------------------------------------------------------------------
def test_compression_triggers_reload():
    with patch.object(handler, "_resolve_agent", return_value=mock_agent):
        handler.on_post_auxiliary_call(aux_task="compression", session_id="test-session")

        _rec("TC-06 compression 触发 shutdown", mock_shutdown.call_count == 1)
        _rec("TC-07 compression 触发 discover", mock_discover.call_count == 1)
        _rec("TC-08 compression 触发 refresh", mock_refresh.call_count == 1)

    mock_shutdown.reset_mock()
    mock_discover.reset_mock()
    mock_refresh.reset_mock()


# ---------------------------------------------------------------------------
# TC-09~11: post_auxiliary_call (非 compression) 不触发重载
# ---------------------------------------------------------------------------
def test_non_compression_skips_reload():
    for task in ("title_generation", "moa_aggregator", "vision", "approval", ""):
        handler.on_post_auxiliary_call(aux_task=task, session_id="test-session")

    _rec("TC-09 非 compression 不触发 shutdown", mock_shutdown.call_count == 0)
    _rec("TC-10 非 compression 不触发 discover", mock_discover.call_count == 0)
    _rec("TC-11 非 compression 不触发 refresh", mock_refresh.call_count == 0)


# ---------------------------------------------------------------------------
# TC-12: 去抖 — 同一 session 重复触发只执行一次
# ---------------------------------------------------------------------------
def test_dedup_same_session():
    setattr(handler, "_async_execution", True)  # 恢复异步模式测试去抖
    mock_shutdown.reset_mock()
    mock_discover.reset_mock()
    mock_refresh.reset_mock()

    # 模拟真实延迟：shutdown/discover 是重量级操作（15-60s），
    # 第一次重载未完成时第二次调用应被去抖跳过
    def _slow_shutdown():
        time.sleep(0.2)
        mock_shutdown()

    with patch.object(handler, "_shutdown_mcp_servers", _slow_shutdown), \
         patch.object(handler, "_resolve_agent", return_value=mock_agent):
        # 第一次触发：添加到 in_progress 集合，启动线程
        handler._trigger_reload("dedup-session")
        # 第二次触发（重试场景）：in_progress 中已有，应跳过
        handler._trigger_reload("dedup-session")

        # 等待线程完成
        completed = handler._wait_for_reload_complete(timeout=5.0)
        time.sleep(0.05)

        _rec("TC-12 去抖：重复触发只执行一次",
             completed and mock_shutdown.call_count == 1,
             f"completed={completed}, count={mock_shutdown.call_count}")

    setattr(handler, "_async_execution", False)
    mock_shutdown.reset_mock()
    mock_discover.reset_mock()
    mock_refresh.reset_mock()


# ---------------------------------------------------------------------------
# TC-13~15: agent 无法解析时 — refresh 跳过，shutdown + discover 仍执行
# ---------------------------------------------------------------------------
def test_agent_not_found_skips_refresh_only():
    with patch.object(handler, "_resolve_agent", return_value=None):
        handler.on_session_start(session_id="no-agent-session")

        _rec("TC-13 agent 缺失：shutdown 仍执行", mock_shutdown.call_count == 1)
        _rec("TC-14 agent 缺失：discover 仍执行", mock_discover.call_count == 1)
        _rec("TC-15 agent 缺失：refresh 跳过", mock_refresh.call_count == 0)

    mock_shutdown.reset_mock()
    mock_discover.reset_mock()
    mock_refresh.reset_mock()


# ---------------------------------------------------------------------------
# TC-16: 不同 session 不去抖（各自独立重载）
# ---------------------------------------------------------------------------
def test_different_sessions_not_deduped():
    with patch.object(handler, "_resolve_agent", return_value=mock_agent):
        handler._trigger_reload("session-a")
        handler._trigger_reload("session-b")
        handler._wait_for_reload_complete(timeout=5.0)

        _rec("TC-16 不同 session 各自重载", mock_shutdown.call_count == 2)

    mock_shutdown.reset_mock()
    mock_discover.reset_mock()
    mock_refresh.reset_mock()


# ---------------------------------------------------------------------------
# TC-17: _do_reload 调用顺序验证（shutdown → discover → refresh）
# ---------------------------------------------------------------------------
def test_reload_call_order():
    call_order = []

    def _mock_shutdown():
        call_order.append("shutdown")

    def _mock_discover():
        call_order.append("discover")

    def _mock_refresh(agent, **kwargs):
        call_order.append("refresh")

    with patch.object(handler, "_shutdown_mcp_servers", _mock_shutdown), \
         patch.object(handler, "_discover_mcp_tools", _mock_discover), \
         patch.object(handler, "_refresh_agent_mcp_tools", _mock_refresh), \
         patch.object(handler, "_resolve_agent", return_value=mock_agent):
        handler._do_reload("order-test")

        _rec(
            "TC-17 调用顺序 shutdown → discover → refresh",
            call_order == ["shutdown", "discover", "refresh"],
            f"actual={call_order}",
        )


# ---------------------------------------------------------------------------
# 运行全部测试
# ---------------------------------------------------------------------------
test_session_start_triggers_reload()
test_compression_triggers_reload()
test_non_compression_skips_reload()
test_dedup_same_session()
test_agent_not_found_skips_refresh_only()
test_different_sessions_not_deduped()
test_reload_call_order()

print()
print(f"Total: {_case_count} cases, {len(_failures)} failure(s)")
if _failures:
    for name, detail in _failures:
        print(f"  FAIL: {name}: {detail}")
    sys.exit(1)
else:
    print("ALL PASS")
