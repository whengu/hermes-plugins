# -*- coding: utf-8 -*-
"""守卫 D/E 的**文本匹配事实锁**（原"路径误拦已修复"验证，M-6 名实归正）。

历史真相：本脚本原来那 5 条"路径类"用例期望 `approve + gateway_cmd`，注释却写成
"A 的路径误拦已修复"——实际触发者是**守卫 D**：D 的正则只禁止跨 `\\n ; & |`，不禁止
跨路径分隔符，于是路径里的 `.hermes`（命中 `hermes` 词边界）+ `gateway-restart`
（命中 `gateway` 与 `restart`）在**同一个命令段内**构成了 D 的完整形态。这与守卫 A
的覆盖无关：`xcopy` 不在 A 的复制族（`_COPY_CMDS`），`ls /tmp` 由守卫 C 拦截。

因此本脚本现在的用途是：锁住"D 会把**路径里**的 .hermes + gateway + restart 当命令
字样命中（这正是 M-7 说的误报面）"、"D 只认 hermes…gateway…动词"、"`ls /tmp` 归 C
不归 A"三条事实。判定值=实跑核对。
"""
import importlib.util
import sys

spec = importlib.util.spec_from_file_location(
    "handler",
    r"D:\myagent\workspace\project\hermes-plugins\plugins\write-guard\handler.py")
# spec/loader 可能为 None（路径错、文件不可读）：判空后抛出可读错误（不用 assert，
# python -O 下 assert 会被剥掉）。
if spec is None or spec.loader is None:
    raise RuntimeError("无法加载 handler.py")
handler = importlib.util.module_from_spec(spec)
sys.modules["handler"] = handler
spec.loader.exec_module(handler)


def call(tool, args):
    return handler.on_pre_tool_call(tool, dict(args))


# (说明, 工具, 输入, 期望 action, 期望 rule_key 前缀)
# 说明里的"触发者"是**实际**命中的守卫，不是期望它命中的守卫。
CASES = [
    # ---- 历史"路径"用例：实际触发者=守卫 D（路径内的 .hermes + gateway-restart）----
    ("D: cp 路径含 .hermes/gateway-restart（历史五条之一）", "terminal",
     {'command': 'cp SKILL.md "D:/myagent/.hermes/skills/deployment/'
                 'gateway-restart/SKILL.md"'},
     "approve", "write_guard:gateway_cmd"),
    ("D: 绝对路径双参数（源位含 .hermes/gateway-restart）", "terminal",
     {'command': 'cp "D:/myagent/.hermes/skills/deployment/gateway-restart/'
                 'SKILL.md" "D:/x.bak"'},
     "approve", "write_guard:gateway_cmd"),
    ("D: xcopy 路径字样（A 复制族不覆盖 xcopy）", "terminal",
     {'command': 'xcopy /Y "D:\\a\\.hermes\\gateway-restart\\S" "D:\\b"'},
     "approve", "write_guard:gateway_cmd"),
    ("D: sudo wrapper + 路径字样", "terminal",
     {'command': 'sudo cp D:/a/.hermes/gateway-restart/S.md x.bak'},
     "approve", "write_guard:gateway_cmd"),
    ("D: 7z 冷门命令 + 路径字样", "terminal",
     {'command': '7z a out.7z D:/a/.hermes/gateway-restart/S.md'},
     "approve", "write_guard:gateway_cmd"),
    ("D: execute_code 内嵌文本 + 路径字样", "execute_code",
     {'code': 'terminal(\'cp "D:/a/.hermes/gateway-restart/S.md" "x"\')'},
     "approve", "write_guard:gateway_cmd"),
    # ---- 守卫 D：hermes + gateway + restart/run/start（非路径形态）----
    ("D: 裸 restart", "terminal",
     {'command': 'hermes gateway restart'}, "approve", "write_guard:gateway_cmd"),
    ("D: 绝对 exe", "terminal",
     {'command': 'D:/proj/venv/Scripts/hermes.exe gateway start'},
     "approve", "write_guard:gateway_cmd"),
    ("D: bash -c 包裹", "terminal",
     {'command': "bash -c '/usr/bin/hermes gateway restart'"},
     "approve", "write_guard:gateway_cmd"),
    ("D: 复合分号（第二段是 D 形态）", "terminal",
     {'command': 'cp "D:/a/.hermes/gateway-restart/S.md" x; '
                 'hermes gateway restart'},
     "approve", "write_guard:gateway_cmd"),
    ("D: eval 直写", "terminal",
     {'command': 'eval "hermes gateway restart"'},
     "approve", "write_guard:gateway_cmd"),
    # ---- 不应命中 D/E ----
    ("status 只读：D 不含 status、E 不含 status", "terminal",
     {'command': 'hermes gateway status'}, None, None),
    ("--help：无动词", "terminal",
     {'command': 'hermes gateway --help'}, None, None),
    # ls /tmp 由守卫 C（临时目录）拦截，与 A/D/E 无关（M-6 归因修正）
    ("C: ls /tmp（临时目录拦截，不是 A）", "terminal",
     {'command': 'ls /tmp'}, "block", None),
]

print("=" * 88)
print("守卫 D/E 文本匹配事实锁（原「路径误拦已修复」验证，触发者已正名）")
print("=" * 88)
print("%-30s %-10s %-10s %-26s %s" % ("case", "期望", "实际", "rule_key", "判定"))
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
        # got_key 在 res 为 None 时是 None：判空后比前缀，避免 TypeError 掩盖缺陷
        ok = got_key is not None and got_key.startswith(exp_key)
    if not ok:
        bad += 1
    print("%-30s %-10s %-10s %-26s %s"
          % (name[:30], exp_act, got_act or "None", (got_key or "-")[:26],
             "OK" if ok else "*** FAIL ***"))
print("-" * 88)
print("不符 =", bad, "/", len(CASES))
print()
if bad == 0:
    print("结论：D 会把路径里的 .hermes + gateway-restart 当命令字样命中（文本匹配面）；")
    print("      xcopy/ls /tmp 的拦截分别归 D 的文本命中与守卫 C，不代表 A 有覆盖。")
else:
    print(f"结论：{bad} 条用例不符，必须排查！")
# README 口径：退出码即结论——有用例不符必须非 0。
sys.exit(0 if bad == 0 else 1)
