"""实测：放宽内核上限后，subagent 在任意 cwd 下是否都能拿到规则。

用 monkey-patch 模拟放宽后的内核，验证插件方案的 cwd 无关性。
"""
import sys
from pathlib import Path

from _env import active_import_check, active_workspace

sys.path.insert(0, str(active_workspace()))

import hermes_cli.plugins_dispatch as pd  # noqa: E402
active_import_check()

# 模拟放宽后的内核（即改完源码后的形态）
pd.MAX_SYSTEM_PROMPT_SECTION_CHARS = 1_000_000
pd.MAX_SYSTEM_PROMPT_SECTIONS_TOTAL_CHARS = 4_000_000

rules = Path(r"D:/myagent/workspace/rules/.hermes.md").read_text(encoding="utf-8").strip()
print(f"模拟内核上限: {pd.MAX_SYSTEM_PROMPT_SECTION_CHARS} / {pd.MAX_SYSTEM_PROMPT_SECTIONS_TOTAL_CHARS}")
print(f"规则文件: {len(rules)} 字符\n")

# 用源码树的新版插件（能按内核实际值声明 max_chars）
import importlib.util
spec = importlib.util.spec_from_file_location(
    "acr_new", Path(__file__).parent / "__init__.py")
new_plugin = importlib.util.module_from_spec(spec)
spec.loader.exec_module(new_plugin)

print("新版插件读到的内核预算:", new_plugin._kernel_limits())

# 手动用新插件注册到 manager
from hermes_cli.plugins import _ensure_plugins_discovered
mgr = _ensure_plugins_discovered()
# 清掉旧注册，用新版重新注册
mgr._system_prompt_sections.clear()
mgr._hooks.clear()


class FakeCtx:
    def register_system_prompt_section(self, sid, content, *, position, max_chars):
        from hermes_cli.plugins_dispatch import PluginSystemPromptSection
        if not 0 < max_chars <= pd.MAX_SYSTEM_PROMPT_SECTION_CHARS:
            raise ValueError(f"max_chars must be between 1 and {pd.MAX_SYSTEM_PROMPT_SECTION_CHARS}")
        mgr._system_prompt_sections[sid] = PluginSystemPromptSection(
            id=sid, content=content, position=position, max_chars=max_chars, plugin="agent-core-rules")

    def register_hook(self, name, cb):
        mgr._hooks.setdefault(name, []).append(cb)


new_plugin.register(FakeCtx())
print("注册结果:", list(mgr._system_prompt_sections))

print("\n=== 任意 cwd × 任意 platform 渲染 ===")
all_ok = True
for cwd in [r"D:\Project\guwh", r"C:\Users\guwh", r"D:\myagent\workspace",
            r"D:\myagent\workspace\rules", r"E:\some\other\place"]:
    for plat in ["subagent", "cli", "tui"]:
        info = {"session_id": "test", "model": "m", "provider": "p",
                "platform": plat, "cwd": cwd, "profile_name": "default",
                "profile_resolved": True}
        rendered = mgr.render_system_prompt_sections(info)
        body = next((r.content for r in rendered if r.id == "agent-core-rules"), "")
        ok = rules in body
        all_ok &= ok
        print(f"  cwd={cwd:30} plat={plat:9} 含规则={ok} 长度={len(body)}")

print()
print("PASS: 所有 cwd × 所有 platform 都有规则" if all_ok else "FAIL")
sys.exit(0 if all_ok else 1)
