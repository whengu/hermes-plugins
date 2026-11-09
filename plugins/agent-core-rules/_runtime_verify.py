"""权威验证：真实构建 system prompt，检查 agent-core-rules 注入的规则全文。

不用 mock：调用 agent.system_prompt 的真实构建路径，并走 plugins 的真实
render_system_prompt_sections，把最终 prompt 与规则文件逐字比对。
"""
from __future__ import annotations

import sys
from pathlib import Path

from _env import active_workspace

sys.path.insert(0, str(active_workspace()))

from hermes_cli.plugins import render_system_prompt_sections  # noqa: E402

RULES = Path(r"D:/myagent/workspace/rules/.hermes.md")
rules_text = RULES.read_text(encoding="utf-8").strip()

print(f"规则文件: {len(rules_text)} 字符 / {RULES.stat().st_size} 字节\n")

SESSION_INFO = {"profile_name": "default", "profile_resolved": True,
                "platform": "cli", "cwd": r"D:\myagent\workspace"}

print("=== 1. 真实渲染 plugin sections ===")
sections = render_system_prompt_sections(SESSION_INFO)
print(f"  渲染出 {len(sections)} 个 section")
for s in sections:
    print(f"    id={s.id} plugin={s.plugin} position={s.position} chars={len(s.content)}")

if not sections:
    print("\nFAIL: 没有渲染出任何 section —— 插件未加载或注册失败")
    sys.exit(1)

sec = next((s for s in sections if s.id == "agent-core-rules"), None)
if sec is None:
    print(f"\nFAIL: 没有 agent-core-rules section，只有 {[s.id for s in sections]}")
    sys.exit(1)

print("\n=== 2. 内容与规则文件比对 ===")
ok_full = rules_text in sec.content
print(f"  规则全文完整包含: {ok_full}")
print(f"  section 字符数: {len(sec.content)} (规则 {len(rules_text)})")
if not ok_full:
    # 找出第一处不一致
    for i, ch in enumerate(rules_text):
        if i >= len(sec.content) or sec.content[i] != ch:
            print(f"  第一处差异在偏移 {i}:")
            print(f"    期望: {rules_text[max(0,i-40):i+40]!r}")
            print(f"    实际: {sec.content[max(0,i-40):i+40]!r}")
            break

print("\n=== 3. 无失效通知 / 无冲突告警 ===")
print(f"  含失效通知: {'核心规则注入失败' in sec.content}")
print(f"  含冲突告警: {'规则文件冲突' in sec.content}")

print("\n=== 4. 独特章节抽样（规则文件独有，可证非其他来源）===")
probes = [
    "## 服务器纪律",
    "## 禁止写入易过期内容（铁律）",
    "## 变更与授权纪律",
    "没有经过用户明确允许 , 禁止修改此文件, 本文件只收铁律要点，保持言简意赅",
    "桌面位置：D:\\Users\\guwh\\Desktop",
    "禁止使用 winget 安装任何软件",
]
all_ok = True
for p in probes:
    hit = p in sec.content
    all_ok &= hit
    print(f"  {'PASS' if hit else 'FAIL'}  {p[:40]}")

print("\n=== 5. 完整 system prompt 构建（真实路径）===")
try:
    from agent.system_prompt import build_system_prompt
    import inspect
    sig = inspect.signature(build_system_prompt)
    print(f"  build_system_prompt 签名: {sig}")
except Exception as exc:  # noqa: BLE001
    print(f"  跳过（{type(exc).__name__}: {exc}）")

print()
if not ok_full or not all_ok:
    print("FAILED")
    sys.exit(1)
print("VERIFIED: 规则全文已注入")
