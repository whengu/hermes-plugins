"""边界验证：单节上限放宽到 1_000_000，但总量仍是原始 8000。

这正是"只改了一个常量"的错误修法会踩的坑：单节能过，总量 8201 > 8000 仍丢弃。
插件必须把这条拦成可见故障。
"""
import sys
from pathlib import Path

from _env import active_import_check, active_workspace

sys.path.insert(0, str(active_workspace()))

import hermes_cli.plugins_dispatch as pd  # noqa: E402
active_import_check()

# 模拟：单节放宽，总量保持原始值
pd.MAX_SYSTEM_PROMPT_SECTION_CHARS = 1_000_000
pd.MAX_SYSTEM_PROMPT_SECTIONS_TOTAL_CHARS = 8_000

print("=== 模拟内核：单节 1_000_000 / 总量 8_000 ===")

import importlib.util
spec = importlib.util.spec_from_file_location(
    "acr", Path(__file__).parent / "__init__.py")
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)

print("  _kernel_limits():", m._kernel_limits())

SESSION_DEFAULT = {"profile_name": "default", "profile_resolved": True}
text = m._load_rules(SESSION_DEFAULT)
print("\n=== _load_rules ===")
print("  长度:", len(text))
print("  含失效通知:", "核心规则注入失败" in text)
print("  含规则全文:", "## 服务器纪律" in text)
for line in text.splitlines():
    if line.startswith("失败原因"):
        print("  失败原因:", line[:250])

print("\n=== 内核真实渲染（按 8000 总量判定）===")
from hermes_cli.plugins_dispatch import PluginDispatchMixin, PluginSystemPromptSection
sec = PluginSystemPromptSection(
    id=m.SECTION_ID, content=m._load_rules, position="after_memory",
    max_chars=1_000_000, plugin="agent-core-rules")
mixin = PluginDispatchMixin()
mixin._system_prompt_sections = {sec.id: sec}
rendered = mixin.render_system_prompt_sections(SESSION_DEFAULT)
print("  渲染出:", len(rendered), "个")
if rendered:
    print("  含故障通知:", "核心规则注入失败" in rendered[0].content)

good = bool(rendered) and "核心规则注入失败" in rendered[0].content
print("\n" + ("PASS: 总量超限被拦成可见故障" if good else "FAIL: 仍静默丢弃"))
sys.exit(0 if good else 1)
