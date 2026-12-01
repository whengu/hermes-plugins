"""time-tick handler 单元测试（pytest，假时钟，不依赖真实 sleep）。

覆盖需求文档「验收判据」A1–A7：
- A1 首轮必注入（含 /retry、/undo 截空历史后宿主重新上报的首轮）
- A2 冷却内零注入
- A3 到期注入
- A4 会话隔离
- A5 内容确定性
- A6 格式合规
- A7 无 hermes_time 可降级

另覆盖设计文档第 8 节第 5 组「异常安全」，以及 reset_state 与固定兜底键。
"""

from __future__ import annotations

import importlib
import importlib.util
import re
import sys
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, cast

import pytest

PLUGIN_DIR = Path(__file__).resolve().parents[1]
HANDLER_PATH = PLUGIN_DIR / "handler.py"

_spec = importlib.util.spec_from_file_location("time_tick_handler", HANDLER_PATH)
if _spec is None or _spec.loader is None:  # pragma: no cover - 环境异常
    raise RuntimeError(f"无法加载 handler.py：{HANDLER_PATH}")
handler: Any = importlib.util.module_from_spec(_spec)
sys.modules["time_tick_handler"] = handler
_spec.loader.exec_module(handler)

INTERVAL_SECONDS: int = handler.INTERVAL_SECONDS

#: 需求文档 A6 给定的判定正则（原样照抄，不软化）。
LINE_RE = re.compile(
    r"^\[system: time-tick\] \d{4}-\d{2}-\d{2} \d{2}:\d{2} "
    r"(Mon|Tue|Wed|Thu|Fri|Sat|Sun) UTC[+-]\d{2}:\d{2}$"
)


class FakeClock:
    """可推进的假 monotonic 时钟，替换 handler 命名空间里的 ``time`` 模块。"""

    def __init__(self, start: float = 1000.0) -> None:
        self.value = start

    def monotonic(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += seconds


class _HermesTimeBlocker:
    """sys.meta_path finder：让 ``import hermes_time`` 抛 ImportError（模拟宿主无此模块）。"""

    def find_spec(self, fullname: str, path: object = None, target: object = None) -> None:
        if fullname == "hermes_time":
            raise ImportError("hermes_time blocked by test")
        return None


@pytest.fixture(autouse=True)
def _isolate_state() -> Iterator[None]:
    """每个用例前后清空进程内状态，避免用例间互相污染。"""
    handler.reset_state()
    yield
    handler.reset_state()


def _install_clock(monkeypatch: pytest.MonkeyPatch) -> FakeClock:
    clock = FakeClock()
    monkeypatch.setattr(handler, "time", clock)
    return clock


# ------------------------------------------- A1 首轮必注入（含 /retry、/undo 后重新上报）


def test_a1_first_turn_always_injects_including_after_retry_or_undo(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """宿主按「本轮开始前历史为空」上报 is_first_turn；/retry、/undo 会在同一
    session_id 下截空历史并让宿主重新上报首轮，此时即使冷却未过也必须注入。
    """
    clock = _install_clock(monkeypatch)
    first = handler.on_pre_llm_call(session_id="s1", is_first_turn=True)
    assert isinstance(first, dict)
    assert set(first) == {"context"}
    assert isinstance(first["context"], str) and first["context"]
    # 同一时刻的非首轮（历史非空、处于冷却期）→ 不注入
    assert handler.on_pre_llm_call(session_id="s1", is_first_turn=False) is None
    # /retry 或 /undo 截空历史后重新上报首轮：距上次仅 60s，仍必须注入
    clock.advance(60)
    retried_first_turn = handler.on_pre_llm_call(session_id="s1", is_first_turn=True)
    assert isinstance(retried_first_turn, dict) and retried_first_turn["context"]
    # 回到普通间隔判定：以新首轮为起点重新计时，冷却内不注入、满 15 分钟注入
    clock.advance(INTERVAL_SECONDS - 60)
    assert handler.on_pre_llm_call(session_id="s1", is_first_turn=False) is None
    clock.advance(60)
    assert handler.on_pre_llm_call(session_id="s1", is_first_turn=False) is not None


# ---------------------------------------------------------------- A2 冷却内零注入


def test_a2_zero_injection_inside_cooldown(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = _install_clock(monkeypatch)
    assert handler.on_pre_llm_call(session_id="s2", is_first_turn=True) is not None
    clock.advance(INTERVAL_SECONDS - 60)  # 距上次 14 分钟
    for _ in range(10):
        assert handler.on_pre_llm_call(session_id="s2", is_first_turn=False) is None
        clock.advance(1)  # 累计 14 分 10 秒，仍在冷却内


# ---------------------------------------------------------------- 常量契约


def test_interval_constant_is_15_minutes() -> None:
    assert INTERVAL_SECONDS == 15 * 60


# ---------------------------------------------------------------- A3 到期注入


def test_a3_injects_when_interval_reached(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = _install_clock(monkeypatch)
    assert handler.on_pre_llm_call(session_id="s3", is_first_turn=True) is not None
    clock.advance(INTERVAL_SECONDS - 1)
    assert handler.on_pre_llm_call(session_id="s3", is_first_turn=False) is None
    clock.advance(1)  # 恰好满 15 分钟
    result = handler.on_pre_llm_call(session_id="s3", is_first_turn=False)
    assert isinstance(result, dict) and result["context"]


# ---------------------------------------------------------------- A4 会话隔离


def test_a4_sessions_are_isolated(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = _install_clock(monkeypatch)
    assert handler.on_pre_llm_call(session_id="A", is_first_turn=True) is not None
    assert handler.on_pre_llm_call(session_id="A", is_first_turn=False) is None
    # A 刚注入过，B 没有记录 → B 首次调用仍注入
    assert handler.on_pre_llm_call(session_id="B", is_first_turn=False) is not None
    clock.advance(60)
    assert handler.on_pre_llm_call(session_id="B", is_first_turn=False) is None
    clock.advance(INTERVAL_SECONDS)
    assert handler.on_pre_llm_call(session_id="A", is_first_turn=False) is not None


# ---------------------------------------------------------------- A5 内容确定性


def test_a5_render_is_byte_identical_within_the_same_minute() -> None:
    frozen = datetime(2026, 11, 30, 15, 20, 59, 999999, tzinfo=timezone(timedelta(hours=8)))
    lines = {handler.render_line(frozen) for _ in range(100)}
    assert len(lines) == 1


# ---------------------------------------------------------------- A6 格式合规


def test_a6_line_matches_acceptance_regex_and_is_byte_exact() -> None:
    dt = datetime(2026, 12, 1, 15, 20, tzinfo=timezone(timedelta(hours=8)))
    line = handler.render_line(dt)
    assert LINE_RE.match(line), line
    assert line.isascii(), line
    assert line == "[system: time-tick] 2026-12-01 15:20 Tue UTC+08:00"


def test_a6_negative_utc_offset_is_formatted() -> None:
    dt = datetime(2026, 1, 2, 3, 4, tzinfo=timezone(timedelta(hours=-5)))
    line = handler.render_line(dt)
    assert "UTC-05:00" in line
    assert LINE_RE.match(line), line
    assert line.isascii(), line


# ---------------------------------------------------------------- A7 无 hermes_time 降级


def test_a7_falls_back_without_hermes_time(monkeypatch: pytest.MonkeyPatch) -> None:
    # 屏蔽 hermes_time 后重新执行 handler.py：验证导入失败分支真的走到降级，而不是半加载。
    monkeypatch.delitem(sys.modules, "hermes_time", raising=False)
    monkeypatch.setattr(sys, "meta_path", [_HermesTimeBlocker(), *sys.meta_path])
    name = "time_tick_handler_no_hermes_time"
    spec = importlib.util.spec_from_file_location(name, HANDLER_PATH)
    assert spec is not None and spec.loader is not None
    fresh: Any = importlib.util.module_from_spec(spec)
    sys.modules[name] = fresh
    try:
        spec.loader.exec_module(fresh)
        assert fresh._hermes_now is None
        result = fresh.on_pre_llm_call(session_id="a7", is_first_turn=True)
        assert isinstance(result, dict)
        line = result["context"]
        assert LINE_RE.match(line), line
        assert line.isascii(), line
        # 降级用的是系统本地时区，时间应与真实"现在"接近
        stamp = line.split("] ", 1)[1][:16]
        parsed = datetime.strptime(stamp, "%Y-%m-%d %H:%M")
        assert abs(datetime.now() - parsed) < timedelta(minutes=5)
    finally:
        sys.modules.pop(name, None)


# ---------------------------------------------------------------- 状态与异常安全


def test_reset_state_clears_cooldown(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_clock(monkeypatch)
    assert handler.on_pre_llm_call(session_id="r", is_first_turn=True) is not None
    assert handler.on_pre_llm_call(session_id="r", is_first_turn=False) is None
    handler.reset_state()
    assert handler.on_pre_llm_call(session_id="r", is_first_turn=False) is not None


def test_empty_and_none_session_share_the_fixed_key(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_clock(monkeypatch)
    assert handler.on_pre_llm_call(session_id=None, is_first_turn=True) is not None
    assert handler.on_pre_llm_call(session_id="", is_first_turn=False) is None


def test_malformed_arguments_never_raise(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = _install_clock(monkeypatch)
    assert handler.on_pre_llm_call() is not None  # 无任何参数
    clock.advance(INTERVAL_SECONDS)
    # is_first_turn 给字符串、session_id 给 None：不抛异常，且能正常返回
    weird = handler.on_pre_llm_call(
        session_id=cast(Any, None), is_first_turn=cast(Any, "yes")
    )
    assert isinstance(weird, dict) and weird["context"]


def test_fail_open_when_time_source_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_clock(monkeypatch)

    def _boom() -> datetime:
        raise RuntimeError("boom")

    monkeypatch.setattr(handler, "_now", _boom)
    assert handler.on_pre_llm_call(session_id="x", is_first_turn=True) is None


# ---------------------------------------------------------------- 注册契约


def test_register_registers_only_pre_llm_call() -> None:
    spec = importlib.util.spec_from_file_location(
        "time_tick_plugin_under_test",
        PLUGIN_DIR / "__init__.py",
        submodule_search_locations=[str(PLUGIN_DIR)],
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["time_tick_plugin_under_test"] = module
    try:
        spec.loader.exec_module(module)

        class _Ctx:
            def __init__(self) -> None:
                self.hooks: list[tuple[str, Any]] = []

            def register_hook(self, name: str, fn: Any) -> None:
                self.hooks.append((name, fn))

        ctx = _Ctx()
        module.register(ctx)
        assert [name for name, _ in ctx.hooks] == ["pre_llm_call"]
        assert ctx.hooks[0][1].__name__ == "on_pre_llm_call"
    finally:
        sys.modules.pop("time_tick_plugin_under_test", None)
        sys.modules.pop("time_tick_plugin_under_test.handler", None)
