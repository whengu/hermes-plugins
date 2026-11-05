# -*- coding: utf-8 -*-
"""验证重构后的核心场景：路径误拦已修复，gateway 操作弹审批卡。"""
import importlib.util
import sys

spec = importlib.util.spec_from_file_location(
    "handler",
    r"D:\myagent\workspace\project\hermes-plugins\plugins\write-guard\handler.py")
# spec/loader 可能为 None（路径错、文件不可读）：不判空就直接用，静态检查会报
# Optional 成员访问，而且真出问题时抛的是看不懂的 AttributeError。
assert spec is not None and spec.loader is not None, "无法加载 handler.py"
handler = importlib.util.module_from_spec(spec)
sys.modules["handler"] = handler
spec.loader.exec_module(handler)


def call(tool, args):
    return handler.on_pre_tool_call(tool, dict(args))


CASES = [
    # (说明, 工具, 输入, 期望 action, 期望 rule_key 含)
    ("用户原始场景 cp 裸文件名+绝对路径", "terminal",
     {'command': 'cp SKILL.md "D:/myagent/.hermes/skills/deployment/'
                 'gateway-restart/SKILL.md"'},
     "approve", "gateway_cmd"),
    ("绝对路径双参数", "terminal",
     {'command': 'cp "D:/myagent/.hermes/skills/deployment/gateway-restart/'
                 'SKILL.md" "D:/x.bak"'},
     "approve", "gateway_cmd"),
    ("xcopy 运维", "terminal",
     {'command': 'xcopy /Y "D:\\a\\.hermes\\gateway-restart\\S" "D:\\b"'},
     "approve", "gateway_cmd"),
    ("sudo 包装器", "terminal",
     {'command': 'sudo cp D:/a/.hermes/gateway-restart/S.md x.bak'},
     "approve", "gateway_cmd"),
    ("7z 冷门命令", "terminal",
     {'command': '7z a out.7z D:/a/.hermes/gateway-restart/S.md'},
     "approve", "gateway_cmd"),
    ("execute 嵌套", "execute_code",
     {'code': 'terminal(\'cp "D:/a/.hermes/gateway-restart/S.md" "x"\')'},
     "approve", "gateway_cmd"),
    # 必须弹审批卡
    ("TC-D-01 裸 restart", "terminal",
     {'command': 'hermes gateway restart'}, "approve", "gateway_cmd"),
    ("TC-D-05 绝对 exe", "terminal",
     {'command': 'D:/proj/venv/Scripts/hermes.exe gateway start'},
     "approve", "gateway_cmd"),
    ("bash -c 绕过", "terminal",
     {'command': "bash -c '/usr/bin/hermes gateway restart'"},
     "approve", "gateway_cmd"),
    ("复合分号", "terminal",
     {'command': 'cp "D:/a/.hermes/gateway-restart/S.md" x; '
                 'hermes gateway restart'},
     "approve", "gateway_cmd"),
    ("eval 直写", "terminal",
     {'command': 'eval "hermes gateway restart"'}, "approve", "gateway_cmd"),
    # 不应拦（D 正则不命中 → None；守卫 A 可能拦但与 D 无关）
    ("status 只读", "terminal", {'command': 'hermes gateway status'}, None, None),
    ("--help", "terminal", {'command': 'hermes gateway --help'}, None, None),
    ("无 gateway 字样（A 拦）", "terminal", {'command': 'ls /tmp'}, "block", None),
]

print("=" * 88)
print("重构后核心场景验证")
print("=" * 88)
print("%-30s %-10s %-10s %-20s %s" % ("case", "期望", "实际", "rule_key", "判定"))
print("-" * 88)
bad = 0
for name, tool, args, exp_act, exp_key in CASES:
    res = call(tool, args)
    if res is None:
        got_act, got_key = None, None
    else:
        got_act = res.get("action", "?")
        got_key = res.get("rule_key", "-")
    ok = got_act == exp_act
    if ok and exp_key:
        # got_key 在 res 为 None 时是 None（见上面 L72-73 分支），而期望 rule_key 的用例
        # 一旦同时命中"返回 None"，`exp_key in None` 会直接抛 TypeError，把整个测试脚本
        # 炸掉——真实缺陷就被"脚本崩了"掩盖成环境问题。判空后它记 FAIL，用例继续跑完。
        ok = got_key is not None and exp_key in got_key
    if not ok:
        bad += 1
    print("%-30s %-10s %-10s %-20s %s"
          % (name, exp_act, got_act or "None", got_key or "-",
             "OK" if ok else "*** FAIL ***"))
print("-" * 88)
print("不符 =", bad, "/", len(CASES))
print()
if bad == 0:
    print("结论：路径误拦已修复（弹审批卡而非静默拦截），")
    print("      gateway 操作全部弹审批卡让用户决定。")
else:
    print(f"结论：{bad} 条用例不符，必须排查！")
# README 口径：退出码即结论——有用例不符必须非 0，不许打印 FAIL 还以 0 放行。
sys.exit(0 if bad == 0 else 1)
