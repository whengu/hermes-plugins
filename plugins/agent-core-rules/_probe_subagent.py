"""实测：subagent 在任意 cwd 下，plugin section 是否注入规则。

关键：必须用 gateway 实际加载的代码（install workspace），不是源码树。
"""
import sys
from pathlib import Path

from _env import active_import_check, active_workspace

sys.path.insert(0, str(active_workspace()))

import hermes_cli.plugins_dispatch as pd  # noqa: E402
active_import_check()
print("内核上限:", pd.MAX_SYSTEM_PROMPT_SECTION_CHARS, "/", pd.MAX_SYSTEM_PROMPT_SECTIONS_TOTAL_CHARS)

rules = Path(r"D:/myagent/workspace/rules/.hermes.md").read_text(encoding="utf-8").strip()
print(f"规则文件: {len(rules)} 字符\n")

# 直接走内核渲染路径，模拟 subagent 的 session_info
from hermes_cli.plugins import _ensure_plugins_discovered

mgr = _ensure_plugins_discovered()
print("已注册 section:", list(getattr(mgr, "_system_prompt_sections", {})))
for k, v in getattr(mgr, "_plugins", {}).items():
    if "core-rules" in str(k):
        print(f"插件 {k}: enabled={v.enabled} error={v.error}")

print("\n=== 不同 cwd/platform 下渲染 ===")
all_ok = True
for cwd in [r"D:\Project\guwh", r"C:\Users\guwh", r"D:\myagent\workspace", r"D:\myagent\workspace\rules"]:
    for plat in ["subagent", "cli"]:
        info = {"session_id": "test", "model": "m", "provider": "p",
                "platform": plat, "cwd": cwd, "profile_name": "default",
                "profile_resolved": True}
        rendered = mgr.render_system_prompt_sections(info)
        body = next((r.content for r in rendered if r.id == "agent-core-rules"), "")
        ok = rules in body
        all_ok &= ok
        print(f"  cwd={cwd:34} platform={plat:9} sections={len(rendered)} 含规则={ok}")

print()
print("PASS: 所有 cwd × platform 都注入完整规则" if all_ok else "FAIL: 有组合未拿到规则")
sys.exit(0 if all_ok else 1)
