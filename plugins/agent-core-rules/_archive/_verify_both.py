"""按运行中内核的真实预算验证插件：旧内核(4000/8000) 与 放宽内核 两种场景。

关键：把目标内核的 workspace 放进 sys.path 最前，让它成为
hermes_cli.plugins_dispatch 的真实来源，复现 gateway 进程的加载形态。
"""
import sys
from pathlib import Path

OLD = r"D:/myagent/.hermes/installs/556e2a8da967da89/environments/a4951b772cfa48ddb18c7b113cdb5ed7/workspace"
NEW = r"D:/Project/guwh/hermes-agent"

which = sys.argv[1] if len(sys.argv) > 1 else "old"
root = OLD if which == "old" else NEW
sys.path.insert(0, root)

import hermes_cli.plugins_dispatch as pd
print(f"=== 内核: {which} ===")
print("  来源:", pd.__file__)
print("  单节上限:", pd.MAX_SYSTEM_PROMPT_SECTION_CHARS)
print("  总量上限:", pd.MAX_SYSTEM_PROMPT_SECTIONS_TOTAL_CHARS)

import importlib.util
spec = importlib.util.spec_from_file_location("acr", r"D:/myagent/workspace/rules/plugin/__init__.py")
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)

print("\n=== 插件读到的内核预算 ===")
print("  _kernel_limits():", m._kernel_limits())

print("\n=== _load_rules 返回 ===")
text = m._load_rules()
print("  长度:", len(text))
print("  含失效通知:", "核心规则注入失败" in text)
print("  含规则全文:", "## 服务器纪律" in text)

print("\n=== 走内核真实注册 + 渲染 ===")
from hermes_cli.plugins_dispatch import PluginDispatchMixin, PluginSystemPromptSection

class Ctx:
    def __init__(self):
        self.sections = {}
        self.hooks = {}
    def register_system_prompt_section(self, sid, content, *, position, max_chars):
        if not 0 < max_chars <= pd.MAX_SYSTEM_PROMPT_SECTION_CHARS:
            raise ValueError(f"max_chars must be between 1 and {pd.MAX_SYSTEM_PROMPT_SECTION_CHARS}")
        self.sections[sid] = PluginSystemPromptSection(
            id=sid, content=content, position=position, max_chars=max_chars, plugin="agent-core-rules")
    def register_hook(self, name, cb):
        self.hooks[name] = cb

ctx = Ctx()
m.register(ctx)
print("  注册成功:", list(ctx.sections))
print("  走了 hook 降级:", "pre_llm_call" in ctx.hooks)

mixin = PluginDispatchMixin()
mixin._system_prompt_sections = dict(ctx.sections)
rendered = mixin.render_system_prompt_sections({})
print("  渲染出 section 数:", len(rendered))

ok = bool(rendered)
if ok:
    out = rendered[0].content
    print("  正文长度:", len(out))
    if "核心规则注入失败" in out:
        print("  >>> 故障已可见（不再静默丢弃）")
        for line in out.splitlines():
            if line.startswith("失败原因"):
                print("  >>>", line[:220])
    elif "## 服务器纪律" in out:
        print("  >>> 规则全文注入成功")
else:
    print("  >>> FAIL: 内核仍丢弃整段，用户什么都看不到")

print()
# 期望：旧内核 -> 故障可见；新内核 -> 规则全文
if which == "old":
    good = ok and "核心规则注入失败" in rendered[0].content
    print("PASS" if good else "FAIL", "(旧内核应报可见故障)")
else:
    good = ok and "## 服务器纪律" in rendered[0].content and "核心规则注入失败" not in rendered[0].content
    print("PASS" if good else "FAIL", "(放宽内核应完整注入)")
sys.exit(0 if good else 1)
