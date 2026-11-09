"""逐字节验证：注入正文中的规则部分与规则文件是否完全一致。

不靠"看起来一样"，用精确切片 + 哈希比对。
"""
import hashlib
import sys
from pathlib import Path

from _env import active_workspace

sys.path.insert(0, str(active_workspace()))

import importlib.util  # noqa: E402

spec = importlib.util.spec_from_file_location(
    "acr", Path(__file__).parent / "__init__.py")
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)

RULES = Path(r"D:/myagent/workspace/rules/.hermes.md")
raw = RULES.read_text(encoding="utf-8")
file_text = raw.lstrip("\ufeff")   # 与插件一致的读取方式（不 strip）

injected = m._load_rules({"profile_name": "default", "profile_resolved": True})

print("=== 1. 注入正文结构 ===")
print(f"  注入总长: {len(injected)} 字符")
print(f"  规则文件（去BOM，不strip）: {len(file_text)} 字符")
print(f"  差值（头部+告警）: {len(injected) - len(file_text)} 字符")

print("\n=== 2. 头部来源说明 ===")
header = m._source_header(m.RULES_PATH)
print(f"  {header}")
print(f"  头部长度: {len(header)}")

print("\n=== 3. 精确切片比对 ===")
# 注入格式: header + "\n\n" + text (+ "\n\n" + warning)
prefix = header + "\n\n"
assert injected.startswith(prefix), "注入正文未以头部开头"
body = injected[len(prefix):]
# 若有冲突告警，去掉尾部
warn = m._conflict_warning(m.RULES_PATH)
if warn:
    assert body.endswith("\n\n" + warn), "告警不在预期位置"
    body = body[: -(len(warn) + 2)]

print(f"  切出的规则部分: {len(body)} 字符")
print(f"  与文件 strip 后完全相等: {body == file_text}")
print(f"  文件哈希: {hashlib.sha256(file_text.encode()).hexdigest()[:16]}")
print(f"  注入哈希: {hashlib.sha256(body.encode()).hexdigest()[:16]}")

print("\n=== 4. 逐字符扫描（找第一处差异）===")
if body == file_text:
    print("  无差异：逐字符完全一致")
else:
    for i, (a, b) in enumerate(zip(body, file_text)):
        if a != b:
            print(f"  首个差异 @ {i}:")
            print(f"    注入: {body[max(0,i-30):i+30]!r}")
            print(f"    文件: {file_text[max(0,i-30):i+30]!r}")
            break
    if len(body) != len(file_text):
        print(f"  长度不同: 注入 {len(body)} vs 文件 {len(file_text)}")

print("\n=== 5. 关键章节抽样 ===")
for probe in ["## 服务器纪律", "## 变更与授权纪律", "## 禁止写入易过期内容（铁律）",
              "禁止使用 winget 安装任何软件", "本文件只收铁律要点，保持言简意赅"]:
    print(f"  {'PASS' if probe in body else 'FAIL'}  {probe[:30]}")

print("\n=== 6. 行数比对 ===")
print(f"  文件行数: {len(file_text.splitlines())}")
print(f"  注入行数: {len(body.splitlines())}")
print(f"  一致: {len(file_text.splitlines()) == len(body.splitlines())}")

print()
ok = body == file_text
print("VERIFIED: 注入内容与文件逐字一致（仅前置一行来源说明）" if ok else "FAILED: 内容不一致")
sys.exit(0 if ok else 1)
