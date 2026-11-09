# -*- coding: utf-8 -*-
"""打印 SPEC-2 相关形态的当前判定（供规格文档引用实际值）。"""
import importlib.util
import sys

PATH = r"D:\myagent\workspace\project\hermes-plugins\plugins\write-guard\handler.py"
spec = importlib.util.spec_from_file_location("write_guard_handler", PATH)
assert spec is not None and spec.loader is not None
mod = importlib.util.module_from_spec(spec)
sys.modules["write_guard_handler"] = mod
spec.loader.exec_module(mod)

H = "D:/myagent/.hermes"
CASES = [
    ("FR-02 原误拦命令", "terminal",
     {"command": 'cp "' + H + '/skills/deployment/gateway-restart/SKILL.md" '
                 '"' + H + '/skills/deployment/gateway-restart/SKILL.md.bak"'}),
    ("FR-03 cd + 相对子路径", "terminal",
     {"command": 'cd "' + H + '/skills/deployment"; cp gateway-restart/SKILL.md '
                 'gateway-restart/SKILL.md.bak'}),
    ("CLI 直写 restart", "terminal", {"command": "hermes gateway restart"}),
    ("CLI 直写 run", "terminal", {"command": "hermes gateway run"}),
    ("CLI 直写 start", "terminal", {"command": "hermes gateway start"}),
    ("全局 flag", "terminal", {"command": "hermes -p dev gateway restart"}),
    ("完整路径 exe", "terminal", {"command": "D:/proj/venv/Scripts/hermes.exe gateway start"}),
    ("大小写混写", "terminal", {"command": "HERMES Gateway RESTART"}),
    ("grep 提及", "terminal", {"command": "grep -r 'hermes gateway restart' docs/"}),
    ("grep 连写提及", "terminal", {"command": "grep -r 'hermes/gateway/restart' docs/"}),
    ("分号第二段", "terminal", {"command": "echo hello; hermes gateway restart"}),
    ("execute_code 内嵌", "execute_code", {"code": "terminal('hermes gateway restart')"}),
    ("execute_code 路径形态", "execute_code",
     {"code": "terminal('cp \"" + H + "/skills/deployment/gateway-restart/SKILL.md\" x')"}),
    ("status", "terminal", {"command": "hermes gateway status"}),
    ("stop", "terminal", {"command": "hermes gateway stop"}),
    ("--help", "terminal", {"command": "hermes gateway --help"}),
    ("双路径分散", "terminal",
     {"command": 'cp "' + H + '/a/x.md" "D:/b/gateway-restart/y.md"'}),
    ("read_file 不扫", "read_file", {"path": H + "/skills/gateway-restart/SKILL.md"}),
]

for name, tool, args in CASES:
    res = mod.on_pre_tool_call(tool, dict(args))
    if res is None:
        print(f"{name:<26} -> None")
        continue
    print(f"{name:<26} -> {res.get('action')} | rule_key={res.get('rule_key', '-')}")
    print(f"{'':<28} message={res.get('message', '')[:90]}")
