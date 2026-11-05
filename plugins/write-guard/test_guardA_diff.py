# -*- coding: utf-8 -*-
"""守卫 A 差分验证：修复前后判定必须逐条一致。

加载备份版与修复版两个 handler，对同一批命令分别求判定，逐条比对。
"""
import importlib.machinery
import importlib.util
import os
import sys

DEV = r"D:\myagent\workspace\project\hermes-plugins\plugins\write-guard"


def load(path, name):
    # .bak 文件无 .py 后缀，需显式指定 SourceFileLoader
    loader = importlib.machinery.SourceFileLoader(name, path)
    spec = importlib.util.spec_from_loader(name, loader)
    # spec 可能为 None（路径错、文件不可读）：不判空就直接用，静态检查会报 Optional
    # 成员访问，而且真出问题时抛的是看不懂的 AttributeError。
    assert spec is not None, f"无法加载 {path}"
    m = importlib.util.module_from_spec(spec)
    sys.modules[name] = m
    loader.exec_module(m)
    return m


# 差分基线是那次守卫 A 修复的"修复前"备份，属于历史工件，不在版本库里。
# 备份缺失时本脚本没有任何可比对象——但绝不能把"没得比"当成"逐条一致"：
# 打印显式 SKIP 横幅说明原因后以 0 退出。
# 退出码语义（README 口径：退出码即结论）：0 = 逐条一致，或基线缺失而 SKIP；
# 1 = 差分不一致（守卫行为漂移）。本脚本的运行不进自动门禁（selfcheck.py
# 只做 ty/pyright 静态检查，不执行测试脚本），"不准静默当通过"由输出的
# 显式 SKIP 横幅与结论行满足。
OLD_BAK = DEV + r"\handler.py.bak.20260929-151534"
if not os.path.isfile(OLD_BAK):
    print("=" * 76)
    print("SKIP —— 守卫 A 差分验证未执行（不是通过）")
    print(f"缺失的基线备份: {OLD_BAK}")
    print("本脚本需加载该'修复前'历史备份与当前 handler.py 逐条比对；备份不存在，"
          "无任何断言被执行。")
    print("注：目录里现存的 handler.py.bak 未被冒用为基线——它与本脚本所指的"
          "修复前状态是否对应未经验证，冒用会悄悄改变差分基线的含义。")
    print("如需恢复本验证：找回对应历史备份后重跑本脚本。")
    print("=" * 76)
    sys.exit(0)

OLD = load(OLD_BAK, "h_old")
NEW = load(DEV + r"\handler.py", "h_new")

GUARD_A_OLD = OLD.GUARDS[5]
GUARD_A_NEW = NEW.GUARDS[5]

COMMANDS = [
    # 受保护路径的写操作（应 block）
    "cp x /d/myagent/.hermes/config.yaml",
    "cp x D:/myagent/.hermes/config.yaml",
    "echo y > D:/myagent/.hermes/config.yaml",
    "mv a D:/myagent/.hermes/skills/deployment/SKILL.md",
    "rm D:/myagent/.hermes/config.yaml",
    "rm -rf D:/myagent/.hermes/profiles/developer",
    "sed -i s/a/b/ D:/myagent/.hermes/config.yaml",
    "curl -o D:/myagent/.hermes/config.yaml http://x",
    "curl --output=D:/myagent/.hermes/config.yaml http://x",
    "tee D:/myagent/.hermes/config.yaml",
    "dd if=a of=D:/myagent/.hermes/config.yaml",
    "xcopy a D:/myagent/.hermes/skills\\",
    "cp -t D:/myagent/.hermes/profiles x",
    'cp "--target-directory"=D:/myagent/.hermes/profiles x',
    "install -m 644 a D:/myagent/.hermes/config.yaml",
    # 读操作（应放行）
    "cat D:/myagent/.hermes/config.yaml",
    "grep -r x D:/myagent/.hermes/",
    "ls D:/myagent/.hermes/skills",
    "cp D:/myagent/.hermes/config.yaml /tmp/x",
    "head -n 5 D:/myagent/.hermes/config.yaml",
    # wrapper 前缀
    "sudo cp x D:/myagent/.hermes/config.yaml",
    "env FOO=1 cp x D:/myagent/.hermes/config.yaml",
    "nohup cp x D:/myagent/.hermes/config.yaml",
    "LANG=C cp x D:/myagent/.hermes/config.yaml",
    "time cp x D:/myagent/.hermes/config.yaml",
    # 嵌套载体
    'bash -c "cp x D:/myagent/.hermes/config.yaml"',
    'powershell -Command "cp x D:/myagent/.hermes/config.yaml"',
    "cmd /c copy x D:\\myagent\\.hermes\\config.yaml",
    # 路径形态（本次守卫 D 修复的目标形态）
    'cp SKILL.md "D:/myagent/.hermes/skills/deployment/gateway-restart/SKILL.md"',
    'cp "D:/a/.hermes/gateway-restart/S.md" "D:/a/x.bak"',
    "cat /opt/.hermes/gateway-restart/SKILL.md",
    # 其他
    "echo hello",
    "hermes gateway restart",
    "python -m py_compile x.py",
    "",
]


def res(fn, cmd):
    try:
        r = fn("terminal", {"command": cmd}, "probe")
    except Exception as exc:                      # noqa: BLE001
        return "EXC:%s" % exc
    if r is None:
        return "none"
    if isinstance(r, dict):
        return "%s/%s" % (r.get("action"), r.get("rule_key", "-"))
    return str(r)


print("=" * 76)
print("守卫 A 差分验证：修复前 vs 修复后")
print("=" * 76)
print("%-52s %-14s %-14s %s" % ("命令(截断)", "修复前", "修复后", "一致"))
print("-" * 76)
diff = 0
for cmd in COMMANDS:
    a = res(GUARD_A_OLD, cmd)
    b = res(GUARD_A_NEW, cmd)
    same = a == b
    if not same:
        diff += 1
    print("%-52s %-14s %-14s %s" % (repr(cmd)[:50], a, b,
                                    "OK" if same else "*** DIFF ***"))
print("-" * 76)
print("用例数 =", len(COMMANDS), " 不一致 =", diff)
print()
print("结论：记忆化为纯性能优化，判定逐条一致。" if diff == 0
      else "结论：存在行为变化，必须排查！")
# README 口径：退出码即结论——差分不一致必须非 0，不许打印 FAIL 还以 0 放行。
sys.exit(0 if diff == 0 else 1)
