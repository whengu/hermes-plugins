"""time-tick handler 单元测试（标准库 unittest，不依赖 pytest；假时钟，不依赖真实 sleep）。

运行：``python test_handler.py``（脚本方式即可，``unittest.main`` 打印结果并以退出码表成败；
Hermes venv python 与系统 python 均可，无第三方依赖）。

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
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, cast
from unittest.mock import patch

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


class TimeTickHandlerTestCase(unittest.TestCase):
    """每个用例前后清空进程内状态，避免用例间互相污染（等价于原 autouse fixture）。"""

    def setUp(self) -> None:
        handler.reset_state()

    def tearDown(self) -> None:
        handler.reset_state()

    def _install_clock(self) -> FakeClock:
        clock = FakeClock()
        patcher = patch.object(handler, "time", clock)
        patcher.start()
        self.addCleanup(patcher.stop)
        return clock

    # ------------------------------------------- A1 首轮必注入（含 /retry、/undo 后重新上报）

    def test_a1_first_turn_always_injects_including_after_retry_or_undo(self) -> None:
        """宿主按「本轮开始前历史为空」上报 is_first_turn；/retry、/undo 会在同一
        session_id 下截空历史并让宿主重新上报首轮，此时即使冷却未过也必须注入。
        """
        clock = self._install_clock()
        first = handler.on_pre_llm_call(session_id="s1", is_first_turn=True)
        self.assertIsInstance(first, dict)
        self.assertEqual(set(first), {"context"})
        self.assertIsInstance(first["context"], str)
        self.assertTrue(first["context"])
        # 同一时刻的非首轮（历史非空、处于冷却期）→ 不注入
        self.assertIsNone(handler.on_pre_llm_call(session_id="s1", is_first_turn=False))
        # /retry 或 /undo 截空历史后重新上报首轮：距上次仅 60s，仍必须注入
        clock.advance(60)
        retried_first_turn = handler.on_pre_llm_call(session_id="s1", is_first_turn=True)
        self.assertTrue(isinstance(retried_first_turn, dict) and retried_first_turn["context"])
        # 回到普通间隔判定：以新首轮为起点重新计时，冷却内不注入、满 15 分钟注入
        clock.advance(INTERVAL_SECONDS - 60)
        self.assertIsNone(handler.on_pre_llm_call(session_id="s1", is_first_turn=False))
        clock.advance(60)
        self.assertIsNotNone(handler.on_pre_llm_call(session_id="s1", is_first_turn=False))

    # ---------------------------------------------------------------- A2 冷却内零注入

    def test_a2_zero_injection_inside_cooldown(self) -> None:
        clock = self._install_clock()
        self.assertIsNotNone(handler.on_pre_llm_call(session_id="s2", is_first_turn=True))
        clock.advance(INTERVAL_SECONDS - 60)  # 距上次 14 分钟
        for _ in range(10):
            self.assertIsNone(handler.on_pre_llm_call(session_id="s2", is_first_turn=False))
            clock.advance(1)  # 累计 14 分 10 秒，仍在冷却内

    # ---------------------------------------------------------------- 常量契约

    def test_interval_constant_is_15_minutes(self) -> None:
        self.assertEqual(INTERVAL_SECONDS, 15 * 60)

    # ---------------------------------------------------------------- A3 到期注入

    def test_a3_injects_when_interval_reached(self) -> None:
        clock = self._install_clock()
        self.assertIsNotNone(handler.on_pre_llm_call(session_id="s3", is_first_turn=True))
        clock.advance(INTERVAL_SECONDS - 1)
        self.assertIsNone(handler.on_pre_llm_call(session_id="s3", is_first_turn=False))
        clock.advance(1)  # 恰好满 15 分钟
        result = handler.on_pre_llm_call(session_id="s3", is_first_turn=False)
        self.assertTrue(isinstance(result, dict) and result["context"])

    # ---------------------------------------------------------------- A4 会话隔离

    def test_a4_sessions_are_isolated(self) -> None:
        clock = self._install_clock()
        self.assertIsNotNone(handler.on_pre_llm_call(session_id="A", is_first_turn=True))
        self.assertIsNone(handler.on_pre_llm_call(session_id="A", is_first_turn=False))
        # A 刚注入过，B 没有记录 → B 首次调用仍注入
        self.assertIsNotNone(handler.on_pre_llm_call(session_id="B", is_first_turn=False))
        clock.advance(60)
        self.assertIsNone(handler.on_pre_llm_call(session_id="B", is_first_turn=False))
        clock.advance(INTERVAL_SECONDS)
        self.assertIsNotNone(handler.on_pre_llm_call(session_id="A", is_first_turn=False))

    # ---------------------------------------------------------------- A5 内容确定性

    def test_a5_render_is_byte_identical_within_the_same_minute(self) -> None:
        frozen = datetime(2026, 11, 30, 15, 20, 59, 999999, tzinfo=timezone(timedelta(hours=8)))
        lines = {handler.render_line(frozen) for _ in range(100)}
        self.assertEqual(len(lines), 1)

    # ---------------------------------------------------------------- A6 格式合规

    def test_a6_line_matches_acceptance_regex_and_is_byte_exact(self) -> None:
        dt = datetime(2026, 12, 1, 15, 20, tzinfo=timezone(timedelta(hours=8)))
        line = handler.render_line(dt)
        self.assertTrue(LINE_RE.match(line), line)
        self.assertTrue(line.isascii(), line)
        self.assertEqual(line, "[system: time-tick] 2026-12-01 15:20 Tue UTC+08:00")

    def test_a6_negative_utc_offset_is_formatted(self) -> None:
        dt = datetime(2026, 1, 2, 3, 4, tzinfo=timezone(timedelta(hours=-5)))
        line = handler.render_line(dt)
        self.assertIn("UTC-05:00", line)
        self.assertTrue(LINE_RE.match(line), line)
        self.assertTrue(line.isascii(), line)

    # ---------------------------------------------------------------- A7 无 hermes_time 降级

    def test_a7_falls_back_without_hermes_time(self) -> None:
        # 屏蔽 hermes_time 后重新执行 handler.py：验证导入失败分支真的走到降级，而不是半加载。
        name = "time_tick_handler_no_hermes_time"
        with patch.dict(sys.modules):
            sys.modules.pop("hermes_time", None)
            with patch.object(sys, "meta_path", [_HermesTimeBlocker(), *sys.meta_path]):
                spec = importlib.util.spec_from_file_location(name, HANDLER_PATH)
                assert spec is not None and spec.loader is not None
                fresh: Any = importlib.util.module_from_spec(spec)
                sys.modules[name] = fresh
                try:
                    spec.loader.exec_module(fresh)
                    self.assertIsNone(fresh._hermes_now)
                    result = fresh.on_pre_llm_call(session_id="a7", is_first_turn=True)
                    self.assertIsInstance(result, dict)
                    line = result["context"]
                    self.assertTrue(LINE_RE.match(line), line)
                    self.assertTrue(line.isascii(), line)
                    # 降级用的是系统本地时区，时间应与真实"现在"接近
                    stamp = line.split("] ", 1)[1][:16]
                    parsed = datetime.strptime(stamp, "%Y-%m-%d %H:%M")
                    self.assertLess(abs(datetime.now() - parsed), timedelta(minutes=5))
                finally:
                    sys.modules.pop(name, None)

    # ---------------------------------------------------------------- 状态与异常安全

    def test_reset_state_clears_cooldown(self) -> None:
        self._install_clock()
        self.assertIsNotNone(handler.on_pre_llm_call(session_id="r", is_first_turn=True))
        self.assertIsNone(handler.on_pre_llm_call(session_id="r", is_first_turn=False))
        handler.reset_state()
        self.assertIsNotNone(handler.on_pre_llm_call(session_id="r", is_first_turn=False))

    def test_empty_and_none_session_share_the_fixed_key(self) -> None:
        self._install_clock()
        self.assertIsNotNone(handler.on_pre_llm_call(session_id=None, is_first_turn=True))
        self.assertIsNone(handler.on_pre_llm_call(session_id="", is_first_turn=False))

    def test_malformed_arguments_never_raise(self) -> None:
        clock = self._install_clock()
        self.assertIsNotNone(handler.on_pre_llm_call())  # 无任何参数
        clock.advance(INTERVAL_SECONDS)
        # is_first_turn 给字符串、session_id 给 None：不抛异常，且能正常返回
        weird = handler.on_pre_llm_call(
            session_id=cast(Any, None), is_first_turn=cast(Any, "yes")
        )
        self.assertTrue(isinstance(weird, dict) and weird["context"])

    def test_fail_open_when_time_source_raises(self) -> None:
        self._install_clock()

        def _boom() -> datetime:
            raise RuntimeError("boom")

        with patch.object(handler, "_now", _boom):
            self.assertIsNone(handler.on_pre_llm_call(session_id="x", is_first_turn=True))

    # ---------------------------------------------------------------- 注册契约

    def test_register_registers_only_pre_llm_call(self) -> None:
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
            self.assertEqual([name for name, _ in ctx.hooks], ["pre_llm_call"])
            self.assertEqual(ctx.hooks[0][1].__name__, "on_pre_llm_call")
        finally:
            sys.modules.pop("time_tick_plugin_under_test", None)
            sys.modules.pop("time_tick_plugin_under_test.handler", None)


if __name__ == "__main__":
    unittest.main(verbosity=2)
