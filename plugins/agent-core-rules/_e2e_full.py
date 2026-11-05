import sys
from pathlib import Path

from _env import active_workspace

sys.path.insert(0, str(active_workspace()))

RULES = Path(r"D:/myagent/workspace/rules/.hermes.md")
rules = RULES.read_text(encoding="utf-8").strip()

from run_agent import AIAgent
from agent.system_prompt import build_system_prompt

print("=== 构建真实 AIAgent（与 CLI 相同参数）===")
agent = AIAgent(platform="cli", model="group/deepseek-flash",
                skip_context_files=True, skip_memory=True)
print("  ok:", type(agent).__name__)

print("\n=== 构建完整 system prompt ===")
prompt = build_system_prompt(agent)
print(f"  长度: {len(prompt)} 字符 / {len(prompt.encode('utf-8'))} 字节")

print("\n=== 规则是否在完整 prompt 中 ===")
checks = {
    "规则全文": rules in prompt,
    "section 标题": "## Plugin Context: agent-core-rules" in prompt,
    "容器边界": "<!-- hermes-plugin-sections:start -->" in prompt,
    "服务器纪律": "## 服务器纪律" in prompt,
    "变更与授权纪律": "## 变更与授权纪律" in prompt,
    "易过期铁律": "## 禁止写入易过期内容（铁律）" in prompt,
    "结尾铁律句": "本文件只收铁律要点，保持言简意赅" in prompt,
    "无失效通知": "核心规则注入失败" not in prompt,
    "无冲突告警": "规则文件冲突" not in prompt,
}
for k, v in checks.items():
    print(f"  {'PASS' if v else 'FAIL'}  {k}")

idx = prompt.find("## 服务器纪律")
print(f"\n=== 位置 ===\n  偏移 {idx} / {len(prompt)}" if idx >= 0 else "\n=== 位置 ===\n  未找到")

out = Path(r"D:/myagent/workspace/_full_prompt.txt")
out.write_text(prompt, encoding="utf-8")
print(f"\n=== 已写入 {out} ({out.stat().st_size} 字节) ===")

if not all(checks.values()):
    print("\nFAILED")
    sys.exit(1)
print("\nE2E VERIFIED: 规则全文在完整 system prompt 中")
