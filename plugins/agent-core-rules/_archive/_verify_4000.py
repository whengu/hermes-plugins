"""模拟真实运行时：内核从 install 快照加载（上限 4000），验证插件不再静默失效。

关键：把 install 快照的 workspace 放到 sys.path 最前，让它成为
hermes_cli.plugins_dispatch 的真实来源——这正是 gateway 进程的加载形态。
"""
import sys
from pathlib import Path

SNAP = r"D:/myagent/.hermes/installs/556e2a8da967da89/environments/a4951b772cfa48ddb18c7b113cdb5ed7/workspace"
sys.path.insert(0, SNAP)

import hermes_cli.plugins_dispatch as pd
print("plugins_dispatch 来源:", pd.__file__)
print("内核实际上限:", pd.MAX_SYSTEM_PROMPT_SECTION_CHARS)

import importlib.util
spec = importlib.util.spec_from_file_location("acr", r"D:/myagent/workspace/rules/plugin/__init__.py")
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)

print("\n=== 插件读到的内核上限 ===")
print("  _kernel_cap():", m._kernel_cap())

print("\n=== 插件返回的正文 ===")
text = m._load_rules()
print("  长度:", len(text))
print("  含失效通知:", "核心规则注入失败" in text)
print("  含规则全文:", "## 服务器纪律" in text)

print("\n=== 走内核真实渲染（会按 4000 判定）===")
from hermes_cli.plugins_dispatch import PluginDispatchMixin, PluginSystemPromptSection

sec = PluginSystemPromptSection(
    id=m.SECTION_ID, content=m._load_rules, position="after_memory",
    max_chars=m.MAX_RULES_CHARS, plugin="agent-core-rules",
)
mixin = PluginDispatchMixin()
mixin._system_prompt_sections = {sec.id: sec}
rendered = mixin.render_system_prompt_sections({})
print("  渲染出 section 数:", len(rendered))

ok = bool(rendered)
if ok:
    out = rendered[0].content
    print("  长度:", len(out))
    print("  含失效通知:", "核心规则注入失败" in out)
    print("  故障类型行:", [l for l in out.splitlines() if l.startswith("失败原因")])
    print("\n--- 注入正文 ---")
    print(out)
else:
    print("  FAIL: 内核仍丢弃了整段，用户什么都看不到")

print()
if ok and "核心规则注入失败" in rendered[0].content:
    print("PASS: 4000 上限下故障可见，不再静默丢弃")
else:
    print("FAIL")
    sys.exit(1)
