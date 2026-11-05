"""验证完整 system prompt（真实构建路径）中确实包含规则全文。

用真实 AIAgent 构建 prompt，不 mock。这是端到端验证的最后一环。
"""
from __future__ import annotations

import sys
from pathlib import Path

from _env import active_workspace

sys.path.insert(0, str(active_workspace()))

RULES = Path(r"D:/myagent/workspace/rules/.hermes.md")
rules_text = RULES.read_text(encoding="utf-8").strip()

from run_agent import AIAgent  # noqa: E402
from agent.system_prompt import build_system_prompt  # noqa: E402

print("=== 构建真实 AIAgent ===")
agent = AIAgent(
    platform="cli",
    model="group/deepseek-flash",
    skip_context_files=True,
    skip_memory=True,
)
print(f"  agent 已创建: {type(agent).__name__}")

print("\n=== 构建完整 system prompt ===")
prompt = build_system_prompt(agent)
print(f"  总长度: {len(prompt)} 字符 / {len(prompt.encode('utf-8'))} 字节")

print("\n=== 检查规则是否在完整 prompt 中 ===")
checks = {
    "规则全文完整包含": rules_text in prompt,
    "section 标题存在": "## Plugin Context: agent-core-rules" in prompt,
    "容器边界存在": "<!-- hermes-plugin-sections:start -->" in prompt,
    "无失效通知": "核心规则注入失败" not in prompt,
    "无冲突告警": "规则文件冲突" not in prompt,
}
for k, v in checks.items():
    print(f"  {'PASS' if v else 'FAIL'}  {k}")

print("\n=== 独特条文抽样 ===")
probes = [
    "## 服务器纪律",
    "## 禁止写入易过期内容（铁律）",
    "没有经过用户明确允许 , 禁止修改此文件, 本文件只收铁律要点，保持言简意赅",
    "桌面位置：D:\\Users\\guwh\\Desktop",
    "禁止使用 winget 安装任何软件",
    "禁止执行`docker run`",
]
all_ok = True
for p in probes:
    hit = p in prompt
    all_ok &= hit
    print(f"  {'PASS' if hit else 'FAIL'}  {p[:45]}")

print("\n=== 规则在 prompt 中的位置 ===")
idx = prompt.find("## 服务器纪律")
if idx >= 0:
    total = len(prompt)
    print(f"  偏移 {idx} / {total}  ({idx/total*100:.1f}% 处)")
    print(f"  前 200 字符上下文:\n    {prompt[max(0,idx-200):idx]!r}")

print()
if not all(checks.values()) or not all_ok:
    print("FAILED")
    sys.exit(1)
print("END-TO-END VERIFIED")
