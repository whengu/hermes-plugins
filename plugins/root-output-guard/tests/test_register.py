"""register() 接线测试：hook 注册、配置读取、开关语义（不启动 Hermes）。"""

import importlib.util
import sys
import unittest
from pathlib import Path
from typing import Any

PLUGIN_DIR = Path(__file__).resolve().parents[1]
PLUGIN_INIT = PLUGIN_DIR / "__init__.py"
ROOT = r"D:\ws"


class FakeContext:
    """最小 PluginContext 替身：只实现 register() 用到的接口。"""

    def __init__(self, settings: "dict | None" = None, session_cwd: "str | None" = None) -> None:
        self.settings = settings or {}
        self.hooks: "dict[str, list]" = {}
        self.unload_hooks: list = []
        self._session_cwd = session_cwd
        self.session_cwd_calls = 0

    def get_config(self, key: str, default: object = None) -> object:
        return self.settings.get(key, default)

    def register_hook(self, name: str, callback: object) -> None:
        self.hooks.setdefault(name, []).append(callback)

    def on_unload(self, callback: object) -> None:
        self.unload_hooks.append(callback)

    def session_cwd(self) -> str:
        self.session_cwd_calls += 1
        if self._session_cwd is None:
            raise RuntimeError("no session cwd in this context")
        return self._session_cwd


def load_plugin() -> Any:
    spec = importlib.util.spec_from_file_location("root_output_guard_plugin_under_test", PLUGIN_INIT)
    if spec is None or spec.loader is None:  # pragma: no cover
        raise RuntimeError(f"无法加载 {PLUGIN_INIT}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class TestRegister(unittest.TestCase):
    def tearDown(self) -> None:
        sys.modules.pop("root_output_guard_plugin_under_test", None)

    @staticmethod
    def handler_api(callback: object) -> "dict":
        """handler 模块的全局表（register 用文件路径加载，不注册进 sys.modules）。"""
        return getattr(callback, "__globals__")

    def test_registers_pre_tool_call(self) -> None:
        plugin = load_plugin()
        ctx = FakeContext({"workspace_root": ROOT})
        plugin.register(ctx)
        self.assertIn("pre_tool_call", ctx.hooks)
        self.assertEqual(len(ctx.hooks["pre_tool_call"]), 1)

        callback = ctx.hooks["pre_tool_call"][0]
        api = self.handler_api(callback)
        api["set_cwd"](ROOT)
        result = callback("terminal", {"command": "echo hi > a.txt"})
        self.assertIsNotNone(result)
        self.assertEqual(result["action"], "approve")
        self.assertIsNone(callback("terminal", {"command": "echo hi > work/a.txt"}))

    def test_disabled_does_not_register(self) -> None:
        plugin = load_plugin()
        ctx = FakeContext({"enabled": False})
        plugin.register(ctx)
        self.assertEqual(ctx.hooks, {})

    def test_disabled_string_also_works(self) -> None:
        plugin = load_plugin()
        ctx = FakeContext({"enabled": "false"})
        plugin.register(ctx)
        self.assertEqual(ctx.hooks, {})

    def test_allowlist_setting_applied(self) -> None:
        plugin = load_plugin()
        ctx = FakeContext({"workspace_root": ROOT, "allowlist": ["README.md"]})
        plugin.register(ctx)
        callback = ctx.hooks["pre_tool_call"][0]
        api = self.handler_api(callback)
        api["set_cwd"](ROOT)
        self.assertIsNone(api["check_tool_call"]("write_file", {"path": "README.md"}))
        self.assertIsNotNone(api["check_tool_call"]("write_file", {"path": "other.md"}))

    def test_invalid_settings_fall_back(self) -> None:
        plugin = load_plugin()
        ctx = FakeContext({"workspace_root": 123, "allowlist": "not-a-list"})
        plugin.register(ctx)  # 不应抛异常
        self.assertIn("pre_tool_call", ctx.hooks)

    def test_session_cwd_provider_wired(self) -> None:
        """L2：优先用宿主公开面 ``ctx.session_cwd`` 作为判定基准。"""
        plugin = load_plugin()
        ctx = FakeContext({"workspace_root": ROOT}, session_cwd=ROOT)
        plugin.register(ctx)
        callback = ctx.hooks["pre_tool_call"][0]
        api = self.handler_api(callback)
        # 没有 set_cwd 覆盖，基准只能来自 ctx.session_cwd
        self.assertIsNotNone(callback("terminal", {"command": "echo hi > a.txt"}))
        self.assertIsNone(callback("terminal", {"command": "echo hi > work/a.txt"}))
        self.assertGreater(ctx.session_cwd_calls, 0)

    def test_session_cwd_failure_falls_back(self) -> None:
        """ctx.session_cwd 抛错时必须回退（不能把 hook 打挂）。"""
        plugin = load_plugin()
        ctx = FakeContext({"workspace_root": ROOT})
        plugin.register(ctx)
        callback = ctx.hooks["pre_tool_call"][0]
        api = self.handler_api(callback)
        api["set_cwd"](ROOT)
        self.assertIsNotNone(callback("terminal", {"command": "echo hi > a.txt"}))


    def test_guard_mode_setting_applied(self) -> None:
        """``settings.guard_mode=full`` 时按完整解析判定（管道照常参与 cd 传播）。"""
        plugin = load_plugin()
        ctx = FakeContext({"workspace_root": ROOT, "guard_mode": "full"})
        plugin.register(ctx)
        callback = ctx.hooks["pre_tool_call"][0]
        api = self.handler_api(callback)
        api["set_cwd"](ROOT)
        self.assertEqual(api["guard_mode"](), "full")
        self.assertIsNotNone(
            callback("terminal", {"command": "cd work && echo hi | tee ../root_mode.md"}))

    def test_guard_mode_defaults_to_simple(self) -> None:
        """不配 ``guard_mode`` 时默认 simple：复杂语法整条放行，字面量照常判定。"""
        plugin = load_plugin()
        ctx = FakeContext({"workspace_root": ROOT})
        plugin.register(ctx)
        callback = ctx.hooks["pre_tool_call"][0]
        api = self.handler_api(callback)
        api["set_cwd"](ROOT)
        self.assertEqual(api["guard_mode"](), "simple")
        self.assertIsNone(callback("terminal", {"command": "echo hi | tee a.txt"}))
        self.assertIsNotNone(callback("terminal", {"command": "echo hi > a.txt"}))

    def test_guard_mode_invalid_falls_back_to_simple(self) -> None:
        plugin = load_plugin()
        ctx = FakeContext({"workspace_root": ROOT, "guard_mode": 123})
        plugin.register(ctx)
        callback = ctx.hooks["pre_tool_call"][0]
        self.assertEqual(self.handler_api(callback)["guard_mode"](), "simple")


if __name__ == "__main__":
    unittest.main(verbosity=2)
