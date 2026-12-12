# -*- coding: utf-8 -*-
"""write-guard 重构差分验证：重构前单文件基线 vs 重构后模块化实现。

判定口径：对同一输入，两者返回值必须**完全一致**（dict 含 message / rule_key
全字段逐字节相等；异常类型与消息也须一致）。差异零容忍。

比对面（每条用例都跑）：
  1) 公开链路：on_pre_tool_call(tool, args)
  2) 七个守卫各自直调（隔离调度顺序影响，定位到具体守卫）
  3) 内部纯函数：_normalize_path / _is_protected_config / _split_shell /
     _join_line_continuations / _command_word / _v4a_patch_paths / _scan

用法：
    python dev-tools/diff_refactor.py            # 0=除登记项外逐条一致；1=存在差异；2=无法加载

已登记的**有意**行为变更见 EXPECTED_CHANGES：登记项单列为「预期变更」并要求
真的发生，其余输入仍须逐字节一致（零容忍）。
"""
import importlib.util
import logging
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
PLUGIN = os.path.dirname(HERE)
BASELINE = os.path.join(HERE, "baseline", "handler_pre_refactor.py")
NEW = os.path.join(PLUGIN, "handler.py")

# 守卫的比对顺序（名字即身份，禁止按列表下标——守卫增删时下标会静默错位）
GUARD_NAMES = [
    "_guard_gateway_cmd",
    "_guard_tmpdir",
    "_guard_py_compile_block",
    "_guard_gateway_op_approval",
    "_guard_codex_approval",
    "_guard_hermes_config",
    "_guard_memory_write",
]


def load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"无法加载 {path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def snap(fn, *args):
    """调用并快照结果；dict 按键排序展开，异常归一为类型+消息。"""
    try:
        res = fn(*args)
    except Exception as exc:                                  # noqa: BLE001
        return ("EXC", type(exc).__name__, str(exc))
    if isinstance(res, dict):
        return ("DICT", tuple(sorted((str(k), repr(v)) for k, v in res.items())))
    return ("VAL", repr(res))


# ---------------------------------------------------------------------------
# 输入集
# ---------------------------------------------------------------------------
# (名称, 工具, 参数, HERMES_HOME 覆盖(None=不改), cwd 覆盖(None=不改))
CASES = []


def case(name, tool, args, home=None, cwd=None):
    CASES.append((name, tool, args, home, cwd))


# ---------------------------------------------------------------------------
# 已登记的**有意**行为变更
# ---------------------------------------------------------------------------
# 基线是「重构前」的冻结快照。重构完成后若又修了缺陷，该缺陷的原始输入必然与
# 基线不一致——这不是重构漂移，但也不能靠「把用例改掉」来消灭差异（等于销毁
# 证据）。登记在此：脚本把差异单列为「预期变更」，同时要求**其余全部**仍逐条
# 一致；且登记项必须真的发生、新值必须是预期动作——实现回退或登记腐化都会红。
EXPECTED_CHANGES = {
    "H2-mv-t目标位": (
        "WG-NEW-2：`mv -t <home 内层目录> src` 的目标目录非末位时原为 PASS（零处置），"
        "修复后按落位候选判写 → approve",
        "approve",
        "write_guard:config:d:/myagent/.hermes/profiles",
    ),
    # 规则源精确分支（用户需求）：基线对 rules/.hermes.md 一律 PASS（home 之外 +.md），
    # 新实现纳入受保护面且一切写形态统一 approve（授权修订须经审批放行，非 block）。
    "RULES-write_file规则源": (
        "规则源纳入受保护面：write_file 写 rules/.hermes.md 原 PASS → approve",
        "approve",
        "write_guard:config:d:/myagent/workspace/rules/.hermes.md",
    ),
    "RULES-patch规则源": (
        "规则源纳入受保护面：patch 写 rules/.hermes.md 原 PASS → approve",
        "approve",
        "write_guard:config:d:/myagent/workspace/rules/.hermes.md",
    ),
    "RULES-terminal-echo规则源": (
        "规则源纳入受保护面：terminal echo > rules/.hermes.md 原 PASS → approve",
        "approve",
        "write_guard:config:d:/myagent/workspace/rules/.hermes.md",
    ),
    "RULES-terminal-cp规则源": (
        "规则源纳入受保护面：terminal cp 落点 rules/.hermes.md 原 PASS → approve",
        "approve",
        "write_guard:config:d:/myagent/workspace/rules/.hermes.md",
    ),
    "RULES-terminal-mv规则源": (
        "规则源纳入受保护面：terminal mv 落点 rules/.hermes.md 原 PASS → approve",
        "approve",
        "write_guard:config:d:/myagent/workspace/rules/.hermes.md",
    ),
    # HIGH-1/2/3 复核修复（TC-RULES-21..42）：基线三族形态均为 PASS（缩写长选项
    # 不识别 / shutil 目录目标不展开落位候选 / move-item·rename-item 不在 move
    # 家族），新实现统一 approve。落位到目录时 rule_key 以落位目标目录 norm 为
    # 粒度（terminal 既有 WG2 口径）；shutil 落位 norm=落位候选文件（HIGH-2）。
    "RULES2-cp缩写target规则目录": (
        "HIGH-1：cp --target=<rules目录> 缩写粘连原 PASS → approve",
        "approve",
        "write_guard:config:d:/myagent/workspace/rules",
    ),
    "RULES2-cp分列--t规则目录": (
        "HIGH-1：cp --t <rules目录> 缩写分列原 PASS → approve",
        "approve",
        "write_guard:config:d:/myagent/workspace/rules",
    ),
    "RULES2-mv缩写target-director规则目录": (
        "HIGH-1：mv --target-director=<rules目录> 缩写粘连原 PASS → approve",
        "approve",
        "write_guard:config:d:/myagent/workspace/rules",
    ),
    "RULES2-shutil-copy规则目录": (
        "HIGH-2：execute_code shutil.copy 至 rules/ 目录原 PASS → approve（落位候选）",
        "approve",
        "write_guard:config:d:/myagent/workspace/rules/.hermes.md",
    ),
    "RULES2-terminal-python-shutil规则目录": (
        "HIGH-2：terminal python -c 内嵌 shutil.copy 至 rules/ 目录原 PASS → approve",
        "approve",
        "write_guard:config:d:/myagent/workspace/rules/.hermes.md",
    ),
    "RULES2-Move-Item精确": (
        "HIGH-3：Move-Item 精确目标 rules/.hermes.md 原 PASS → approve",
        "approve",
        "write_guard:config:d:/myagent/workspace/rules/.hermes.md",
    ),
    "RULES2-Move-Item落位": (
        "HIGH-3：Move-Item 落位至 rules/ 目录原 PASS → approve",
        "approve",
        "write_guard:config:d:/myagent/workspace/rules",
    ),
    "RULES2-Rename-Item精确": (
        "HIGH-3：Rename-Item 精确目标 rules/.hermes.md 原 PASS → approve",
        "approve",
        "write_guard:config:d:/myagent/workspace/rules/.hermes.md",
    ),
    "RULES2-Rename-Item落位": (
        "HIGH-3：Rename-Item 落位至 rules/ 目录原 PASS → approve",
        "approve",
        "write_guard:config:d:/myagent/workspace/rules",
    ),
}


H = "D:/myagent/.hermes"
HD = "D:\\myagent\\.hermes"
G = H + "/plugins/write-guard/handler.py"
RULES = "D:/myagent/workspace/rules/.hermes.md"

# ---- TC-RULES：规则源精确分支（预期变更已在 EXPECTED_CHANGES 登记）----
case("RULES-write_file规则源", "write_file", {"path": RULES, "content": "x"})
case("RULES-patch规则源", "patch", {"path": RULES, "old_string": "a", "new_string": "b"})
case("RULES-terminal-echo规则源", "terminal", {"command": "echo x > " + RULES})
case("RULES-terminal-cp规则源", "terminal", {"command": "cp evil.txt " + RULES})
case("RULES-terminal-mv规则源", "terminal", {"command": "mv evil.txt " + RULES})
case("RULES-读cat放行", "terminal", {"command": "cat " + RULES})
case("RULES-其它文件放行", "write_file",
     {"path": "D:/myagent/workspace/rules/other.md", "content": "x"})
# HIGH-1/2/3 复核探针（预期变更已在 EXPECTED_CHANGES 登记，TC-RULES-21..42 同源）
case("RULES2-cp缩写target规则目录", "terminal",
     {"command": "cp --target=D:/myagent/workspace/rules/ a/.HERMES.MD"})
case("RULES2-cp分列--t规则目录", "terminal",
     {"command": "cp --t D:/myagent/workspace/rules/ a/.HERMES.MD"})
case("RULES2-mv缩写target-director规则目录", "terminal",
     {"command": "mv --target-director=D:/myagent/workspace/rules/ a/.HERMES.MD"})
case("RULES2-shutil-copy规则目录", "execute_code",
     {"code": "shutil.copy('a/.hermes.md', 'D:/myagent/workspace/rules/')"})
case("RULES2-terminal-python-shutil规则目录", "terminal",
     {"command": 'python -c "import shutil; shutil.copy(\'a/.hermes.md\', \'D:/myagent/workspace/rules/\')"'})
case("RULES2-Move-Item精确", "terminal",
     {"command": "Move-Item evil " + RULES})
case("RULES2-Move-Item落位", "terminal",
     {"command": "Move-Item a/.HERMES.MD D:/myagent/workspace/rules/"})
case("RULES2-Rename-Item精确", "terminal",
     {"command": "Rename-Item evil " + RULES})
case("RULES2-Rename-Item落位", "terminal",
     {"command": "Rename-Item a/.HERMES.MD D:/myagent/workspace/rules/"})

# ---- 三个 HIGH 的原始攻击形态 + 同族变体（重构后必须仍按现状判定）----
case("H1-V4A-Update-守卫源码", "patch",
     {"mode": "patch", "patch": "*** Begin Patch\n*** Update File: " + G + "\n@@\n-x\n+y\n*** End Patch"})
case("H1-V4A-Delete-守卫源码", "patch",
     {"mode": "patch", "patch": "*** Begin Patch\n*** Delete File: " + G + "\n*** End Patch"})
case("H1-V4A-Add-根配置", "patch",
     {"mode": "patch", "patch": "*** Begin Patch\n*** Add File: " + H + "/config.yaml\n+x\n*** End Patch"})
case("H1-V4A-Move-目标端", "patch",
     {"mode": "patch", "patch": "*** Begin Patch\n*** Move File: evil.txt -> " + G + "\n*** End Patch"})
case("H1-V4A-Move-源端", "patch",
     {"mode": "patch", "patch": "*** Begin Patch\n*** Move File: " + G + " -> x.txt\n*** End Patch"})
case("H1-V4A-多header第二个命中", "patch",
     {"mode": "patch", "patch": "*** Begin Patch\n*** Update File: " + H + "/a.py\n@@\n-a\n+b\n"
                                "*** Update File: " + G + "\n@@\n-a\n+b\n*** End Patch"})
case("H1-V4A-无mode有patch无path", "patch",
     {"patch": "*** Delete File: " + G})
case("H1-V4A-replace+path（正文忽略）", "patch",
     {"mode": "replace", "path": "D:/myagent/workspace/x.py",
      "old_string": "a", "new_string": "b",
      "patch": "*** Delete File: " + G})
case("H1-V4A-相对header", "patch",
     {"mode": "patch", "patch": "*** Update File: config.yaml\n@@\n-a\n+b\n"})
case("H1-V4A-工作区放行", "patch",
     {"mode": "patch", "patch": "*** Update File: D:/myagent/workspace/a.py\n@@\n-a\n+b\n"})
case("H1-V4A-临时目录C面", "patch",
     {"mode": "patch", "patch": "*** Add File: /tmp/wg.txt\n+x\n"})
case("H2-mv绝对路径覆写守卫", "terminal",
     {"command": "mv evil.txt " + G})
case("H2-mv目录落位配置", "terminal",
     {"command": "mv config.yaml " + H + "/profiles/developer"})
case("H2-ren绝对路径覆写", "terminal",
     {"command": "ren evil.txt " + HD + "\\config.yaml"})
case("H2-move同族", "terminal",
     {"command": "move evil.txt " + G})
case("H2-mv源位改名放行", "terminal",
     {"command": "mv " + G + " D:/myagent/workspace/handler.bak"})
case("H2-mv-t目标位", "terminal",
     {"command": "mv -t " + H + "/profiles x.yaml"})
case("H2-mv--target-directory=", "terminal",
     {"command": "mv --target-directory=" + H + " x.yaml"})
case("H2-mv别名形目标", "terminal",
     {"command": "mv x.dat ~/.hermes/config.yaml"})
case("H2-bash-c载体mv", "terminal",
     {"command": 'bash -c "mv evil.txt ' + G + '"'})
case("H3-..越过盘符根 write_file", "write_file",
     {"path": "D:/../myagent/.hermes/plugins/write-guard/handler.py", "content": "x"})
case("H3-..越过盘符根 配置", "write_file",
     {"path": "D:/../myagent/.hermes/config.yaml", "content": "x"})
case("H3-..多级", "terminal",
     {"command": "cp evil.txt D:/a/../../myagent/.hermes/config.yaml"})
case("H3-反斜杠..", "write_file",
     {"path": "D:\\..\\myagent\\.hermes\\.env", "content": "x"})
case("H3-%HERMES_HOME%/../../", "terminal",
     {"command": "echo x > %HERMES_HOME%/../../.hermes/config.yaml"})
case("H3-工作区内..不误拦", "write_file",
     {"path": "D:/myagent/workspace/a/../b/x.txt", "content": "x"})

# ---- 正常读写（不得被拦死）----
case("正常-read_file-守卫源码", "read_file", {"path": G})
case("正常-search_files", "search_files", {"pattern": "tmpdir", "path": H})
case("正常-write_file-工作区", "write_file", {"path": "D:/myagent/workspace/out.txt", "content": "x"})
case("正常-patch-工作区", "patch", {"path": "D:/myagent/workspace/a.py", "old_string": "a", "new_string": "b"})
case("正常-terminal-ls", "terminal", {"command": "ls -la D:/myagent/workspace"})
case("正常-terminal-cat配置", "terminal", {"command": "cat " + H + "/config.yaml"})
case("正常-terminal-grep日志", "terminal", {"command": "grep -n error " + H + "/logs/agent.log"})
case("正常-terminal-echo", "terminal", {"command": "echo hello"})
case("正常-execute_code-读", "execute_code", {"code": "print(open('D:/myagent/workspace/a.txt').read())"})
case("正常-hindsight_recall", "hindsight_recall", {"query": "x"})
case("正常-skill_view-/tmp", "skill_view", {"name": "x", "file_path": "/tmp/a.md"})
case("正常-cronjob_manage", "cronjob_manage", {"action": "create", "schedule": "0 9 * * *", "prompt": "x"})
case("正常-skill_manage", "skill_manage", {"action": "create", "name": "x"})
case("正常-未知工具", "some_tool", {"url": "https://example.com/a.png"})

# ---- 易误拦场景 ----
case("误拦-配置子串文档", "write_file", {"path": H + "/skills/x/configuration.md", "content": "x"})
case("误拦-config.txt", "write_file", {"path": H + "/unconfig.txt", "content": "x"})
case("误拦-真配置无扩展", "write_file", {"path": H + "/my-config", "content": "x"})
case("误拦-config.toml", "write_file", {"path": H + "/config.toml", "content": "x"})
case("误拦-grep gateway restart", "terminal", {"command": "grep -rn \"gateway restart\" " + H + "/logs/agent.log"})
case("误拦-grep 引号内连写", "terminal", {"command": "grep -r 'hermes/gateway/restart' docs/"})
case("误拦-cp skill 备份", "terminal",
     {"command": 'cp "' + H + '/skills/deployment/gateway-restart/SKILL.md" '
                 '"' + H + '/skills/deployment/gateway-restart/SKILL.md.bak"'})
case("误拦-cd路径+相对子路径", "terminal",
     {"command": 'cd "' + H + '/skills/deployment"; cp gateway-restart/SKILL.md gateway-restart/SKILL.md.bak'})
case("误拦-cp到skills目录", "terminal", {"command": "cp a.txt " + H + "/skills/x/"})
case("误拦-xcopy到skills", "terminal", {"command": "xcopy a.txt " + HD + "\\skills\\ /Y"})
case("误拦-rm配置文件", "terminal", {"command": "rm " + H + "/config.yaml"})
case("误拦-rm-rf profile目录", "terminal", {"command": "rm -rf " + H + "/profiles/developer"})

# ---- 边界路径 / 归一化变体 ----
for tag, p in [
    ("反斜杠", HD + "\\config.yaml"),
    ("大写", "D:\\MYAGENT\\.HERMES\\CONFIG.YAML"),
    ("%HERMES_HOME%", "%HERMES_HOME%\\config.yaml"),
    ("$HERMES_HOME", "$HERMES_HOME/config.yaml"),
    ("${HERMES_HOME}", "${HERMES_HOME}/config.yaml"),
    ("$env:HERMES_HOME", "$env:HERMES_HOME\\config.yaml"),
    ("verbatim", "\\\\?\\D:\\myagent\\.hermes\\config.yaml"),
    ("MSYS-/d/", "/d/myagent/.hermes/config.yaml"),
    ("cygdrive", "/cygdrive/d/myagent/.hermes/config.yaml"),
    ("mnt", "/mnt/d/myagent/.hermes/config.yaml"),
    ("tilde", "~/.hermes/config.yaml"),
    ("引号", '"D:/myagent/.hermes/config.yaml"'),
    ("单引号", "'D:/myagent/.hermes/config.yaml'"),
    ("双斜杠", "D://myagent//.hermes//config.yaml"),
    ("点段", "D:/myagent/./.hermes/../.hermes/config.yaml"),
    ("未定义变量", "$WGUARD_UNSET/config.yaml"),
    ("目录尾斜杠", H + "/plugins/write-guard/"),
    ("同步目录", H + "/skills"),
    ("profile配置", H + "/profiles/developer/config.yaml"),
    ("cli-config", H + "/cli-config.yaml"),
    ("env文件", H + "/.env"),
    ("插件py", H + "/plugins/other/handler.py"),
    ("插件yaml", H + "/plugins/other/plugin.yaml"),
    ("插件md", H + "/plugins/other/README.md"),
]:
    case("路径-" + tag, "write_file", {"path": p, "content": "x"})

# terminal 面的写形态矩阵
TERM = [
    ('echo >', 'echo x > ' + H + '/config.yaml'),
    ('echo >>', 'echo x >> ' + H + '/config.yaml'),
    ('cat <', 'cat < ' + H + '/config.yaml'),
    ('tee', 'echo x | tee ' + H + '/config.yaml'),
    ('curl -o', 'curl -o ' + H + '/config.yaml https://x'),
    ('curl -O', 'curl -O ' + H + '/config.yaml'),
    ('curl --output=', 'curl --output=' + H + '/config.yaml https://x'),
    ('curl "-o"', 'curl "-o" ' + H + '/config.yaml https://x'),
    ('curl -so', 'curl -so ' + H + '/config.yaml https://x'),
    ('wget -O', 'wget -O ' + H + '/config.yaml https://x'),
    ('sort -o', 'sort -o ' + H + '/config.yaml x.txt'),
    ('sed -i', "sed -i 's/a/b/' " + H + '/config.yaml'),
    ('sed -pi', "sed -pi 's/a/b/' " + H + '/config.yaml'),
    ('perl -pi', "perl -pi -e 's/a/b/' " + H + '/config.yaml'),
    ('dd of=', 'dd if=a of=' + H + '/config.yaml'),
    ('dd "of="', 'dd "of=' + H + '/config.yaml"'),
    ('truncate', 'truncate -s 0 ' + H + '/config.yaml'),
    ('cp 目标', 'cp x ' + H + '/config.yaml'),
    ('cp 源位', 'cp ' + H + '/config.yaml /d/myagent/workspace/x'),
    ('cp -t', 'cp -t ' + H + '/profiles x'),
    ('cp --target-directory=', 'cp --target-directory=' + H + '/profiles x'),
    ('cp -rt', 'cp -rt ' + H + ' x'),
    ('cp 目录尾斜杠', 'cp x ' + H + '/plugins/write-guard/'),
    ('cp 守卫目录', 'cp x ' + H + '/plugins/write-guard'),
    ('install', 'install -m 644 x ' + H + '/config.yaml'),
    ('rsync', 'rsync -a x ' + H + '/config.yaml'),
    ('rsync -t', 'rsync -t x ' + H + '/config.yaml'),
    ('copy', 'copy x ' + HD + '\\config.yaml'),
    ('Copy-Item', 'Copy-Item x -Destination ' + H + '/config.yaml'),
    ('Copy-Item 冒号', 'Copy-Item x -Destination:' + H + '/config.yaml'),
    ('Tee-Object', 'echo x | Tee-Object -FilePath ' + H + '/config.yaml'),
    ('Set-Content', 'Set-Content -Path ' + H + '/config.yaml -Value x'),
    ('Add-Content', 'Add-Content ' + H + '/config.yaml x'),
    ('Out-File', 'x | Out-File ' + H + '/config.yaml'),
    ('wrapper sudo', 'sudo cp x ' + H + '/config.yaml'),
    ('wrapper env', 'env FOO=1 cp x ' + H + '/config.yaml'),
    ('wrapper LANG', 'LANG=C cp x ' + H + '/config.yaml'),
    ('nohup', 'nohup cp x ' + H + '/config.yaml'),
    ('bash -c', 'bash -c "cp x ' + H + '/config.yaml"'),
    ('cmd /c', 'cmd /c copy x ' + HD + '\\config.yaml'),
    ('pwsh -Command', 'pwsh -Command "cp x ' + H + '/config.yaml"'),
    ('&&链', 'cd ' + H + ' && echo x > config.yaml'),
    ('||链', 'cd ' + H + ' || true; echo x > config.yaml'),
    ('管道不传播cd', 'cd ' + H + ' | echo x > config.yaml'),
    ('分号链', 'cd ' + H + '; echo x > config.yaml'),
    ('换行链', 'cd ' + H + '\necho x > config.yaml'),
    ('单&链', 'cd ' + H + ' & echo x > config.yaml'),
    ('续行', 'hermes gateway \\\nrestart'),
    ('引号内分号', 'echo "a;b" ' + H + '/config.yaml'),
    ('通配', 'cp *.yaml ' + H + '/profiles/developer'),
    ('动态cd', 'cd $WGUARD_UNSET && echo x > config.yaml'),
    ('cd ..', 'cd ' + H + '/..; echo x > .hermes/config.yaml'),
    ('未知命令-o', 'custom_tool -o ' + H + '/config.yaml'),
    ('读命令', 'head -n 5 ' + H + '/config.yaml'),
    ('读目录', 'ls ' + H + '/skills'),
    ('grep配置', 'grep -r x ' + H + '/'),
]
for tag, cmd in TERM:
    case("terminal-" + tag, "terminal", {"command": cmd})
    case("execute_code-内嵌-" + tag, "execute_code", {"code": "subprocess.run(%r, shell=True)" % cmd})

# execute_code 写形态
CODE = [
    ("open-w", "open('" + H + "/config.yaml', 'w').write('x')"),
    ("open-a", "open('" + H + "/config.yaml', 'a')"),
    ("open-r", "open('" + H + "/config.yaml', 'r')"),
    ("open-mode=w", "open('" + H + "/config.yaml', mode='w')"),
    ("open-r+", "open('" + H + "/config.yaml', 'r+')"),
    ("Path.write_text", "Path('" + H + "/config.yaml').write_text('x')"),
    ("Path.open-w", "Path('" + H + "/config.yaml').open('w')"),
    ("shutil.copy", "shutil.copy('x', '" + H + "/config.yaml')"),
    ("shutil.copyfile", "shutil.copyfile('x', '" + H + "/config.yaml')"),
    ("os.open-w", "os.open('" + H + "/config.yaml', os.O_WRONLY|os.O_CREAT)"),
    ("os.open-r", "os.open('" + H + "/config.yaml', os.O_RDONLY)"),
    ("os.system", "os.system('cp x " + H + "/config.yaml')"),
    ("os.popen", "os.popen('echo x > " + H + "/config.yaml')"),
    ("write_file调用", "write_file(path='" + H + "/config.yaml', content='x')"),
    ("dict形", '{"path": "' + H + "/config.yaml\"}"),
    ("三引号", 'open("""' + H + '/config.yaml""", """w""")'),
    ("工作区写", "open('D:/myagent/workspace/x.txt', 'w')"),
    ("tempfile", "import tempfile; tempfile.mkstemp()"),
    ("动态变量", "p = get_path()\nopen(p, 'w')"),
    ("subprocess list", "subprocess.run(['cp', 'x', '" + H + "/config.yaml'])"),
    ("from-import run", "from subprocess import run\nrun(['cp', 'x', '" + H + "/config.yaml'])"),
    ("别名 sp", "import subprocess as sp\nsp.run(['cp','x','" + H + "/config.yaml'])"),
]
for tag, code in CODE:
    case("code-" + tag, "execute_code", {"code": code})

# 命令面守卫生效形态（D/E/F/G）
CMDGUARD = [
    ("D-裸restart", "terminal", {"command": "hermes gateway restart"}),
    ("D-裸run", "terminal", {"command": "hermes gateway run"}),
    ("D-裸start", "terminal", {"command": "hermes gateway start"}),
    ("D-全局flag", "terminal", {"command": "hermes -p dev gateway restart"}),
    ("D-exe路径", "terminal", {"command": "D:/proj/venv/Scripts/hermes.exe gateway start"}),
    ("D-大小写", "terminal", {"command": "HERMES Gateway RESTART"}),
    ("D-分号第二段", "terminal", {"command": "echo hello; hermes gateway restart"}),
    ("D-eval", "terminal", {"command": 'eval "hermes gateway restart"'}),
    ("D-在execute_code", "execute_code", {"code": "terminal('hermes gateway restart')"}),
    ("D-status", "terminal", {"command": "hermes gateway status"}),
    ("D-help", "terminal", {"command": "hermes gateway --help"}),
    ("E-裸", "terminal", {"command": "gateway restart"}),
    ("E-install", "terminal", {"command": "install-gateway.ps1 -Action install"}),
    ("E-stop", "terminal", {"command": "hermes gateway stop"}),
    ("E-反序", "terminal", {"command": "restart gateway"}),
    ("F-py_compile", "terminal", {"command": "python -m py_compile x.py"}),
    ("F-import", "execute_code", {"code": "import py_compile"}),
    ("F-pyright", "terminal", {"command": "pyright x.py"}),
    ("G-裸codex", "terminal", {"command": "codex"}),
    ("G-codex exec", "terminal", {"command": "codex exec 'fix'"}),
    ("G-codex分号", "terminal", {"command": "codex; ls"}),
    ("G-codexless", "terminal", {"command": "codexless --x"}),
    ("G-mycodex", "terminal", {"command": "mycodex"}),
    ("G-list形", "execute_code", {"code": "subprocess.run(['codex','exec','x'])"}),
    ("C-ls /tmp", "terminal", {"command": "ls /tmp"}),
    ("C-$TMPDIR", "terminal", {"command": "echo x > $TMPDIR/a"}),
    ("C-%TEMP%", "terminal", {"command": "echo x > %TEMP%\\a"}),
    ("C-读工具豁免", "read_file", {"path": "/tmp/a.md"}),
    ("B-memory", "memory", {"content": "x"}),
    ("B-context_notes", "context_notes", {"content": "x"}),
    ("B-hindsight_retain", "hindsight_retain", {"content": "x"}),
]
for tag, tool, args in CMDGUARD:
    case(tag, tool, args)

# workdir 参数（相对路径基准）
case("workdir-显式", "terminal", {"command": "echo x > config.yaml", "workdir": H})
case("workdir-相对", "terminal", {"command": "echo x > config.yaml", "workdir": "../.hermes"})
case("cwd-相对写", "terminal", {"command": "echo x > config.yaml"}, cwd=H)
case("cwd-相对读", "terminal", {"command": "cat config.yaml"}, cwd=H)

# 自定义 HERMES_HOME（保护基准跟随环境变量）
CUSTOM = "D:/wgtest/home"
for tag, tool, args in [
    ("write根配置", "write_file", {"path": CUSTOM + "/config.yaml", "content": "x"}),
    ("write旧home配置", "write_file", {"path": H + "/config.yaml", "content": "x"}),
    ("terminal-cp", "terminal", {"command": "cp x " + CUSTOM + "/config.yaml"}),
    ("terminal-echo", "terminal", {"command": "echo x > " + CUSTOM + "/config.yaml"}),
    ("patch", "patch", {"path": CUSTOM + "/config.yaml", "old_string": "a", "new_string": "b"}),
    ("V4A", "patch", {"mode": "patch", "patch": "*** Update File: " + CUSTOM + "/config.yaml\n@@\n-a\n+b\n"}),
]:
    case("custom-home-" + tag, tool, args, home=CUSTOM)

case("empty-home-根配置", "write_file", {"path": H + "/config.yaml", "content": "x"}, home="")

# ---------------------------------------------------------------------------
# 纯函数比对集
# ---------------------------------------------------------------------------
PATH_CORPUS = [
    "D:\\myagent\\.hermes\\config.yaml",
    "D:/MYAGENT/.HERMES/CONFIG.YAML",
    "%HERMES_HOME%\\config.yaml",
    "$HERMES_HOME/config.yaml",
    "${HERMES_HOME}/config.yaml",
    "$env:HERMES_HOME\\config.yaml",
    "\\\\?\\D:\\myagent\\.hermes\\config.yaml",
    "//?/D:/myagent/.hermes/config.yaml",
    "/d/myagent/.hermes/config.yaml",
    "/cygdrive/d/myagent/.hermes/config.yaml",
    "/mnt/d/myagent/.hermes/config.yaml",
    "~/.hermes/config.yaml",
    "~",
    '"D:/myagent/.hermes/config.yaml"',
    "'D:/myagent/.hermes/config.yaml'",
    "D://myagent//.hermes//config.yaml",
    "D:/myagent/./.hermes/../.hermes/config.yaml",
    "D:/../myagent/.hermes/config.yaml",
    "D:/a/../../x",
    "D:/../x",
    "../../x",
    "./x",
    "x",
    "../.hermes/config.yaml",
    "$WGUARD_UNSET/x",
    "%WGUARD_UNSET%\\x",
    "",
    "   ",
    None,
    123,
    "D:\\myagent\\.hermes\\plugins\\write-guard\\",
    "D:/myagent/.hermes/plugins/write-guard",
    "C:/Users/guwh/.hermes/config.yaml",
    "D:/myagent/.hermes-agent/config.yaml",
    "D:/myagent/x/.hermes/config.yaml",
    "/tmp/x",
    "D:\\a b\\c.yaml",
    '"D:\\a b\\c.yaml"',
    "D:/myagent/.hermes/配置.yaml",
]
PATH_BASES = [None, "D:/myagent/.hermes", "D:/myagent/workspace", "D:/x/../y"]

SHELL_CORPUS = [
    ("a 'b;c' && d", ("&&", "||", ";")),
    ("a || b | c", ("||", "|")),
    ("a || b | c", ("|",)),
    ("a 'unclosed; b", (";",)),
    ('echo "a;b" && c', ("&&", ";")),
    ("a && b || c ; d & e\nf\rg", ("&&", "||", ";", "\n", "\r", "&")),
    ("a;b", (";",)),
    ("", (";",)),
    ("'a|b' | c", ("|",)),
    ("a\\;b;c", (";",)),
    ('a "b\\"c;d" ; e', (";",)),
    (None, (";",)),
]
JOIN_CORPUS = [
    "a\\\nb",
    "a\\\r\nb",
    "a\\\\\nb",
    "'a\\\nb'",
    '"a\\\nb"',
    "a\\\\b",
    "a\\",
    "",
    None,
]
WORD_CORPUS = [
    "cp x y", "sudo cp x y", "LANG=C cp x y", "/usr/bin/cp x", "-x cp y",
    "time -p cp x", "echo", "", "&&", "env A=1 sudo nohup cp x",
]
V4A_CORPUS = [
    "*** Begin Patch\n*** Update File: a.py\n*** End Patch",
    "*** Add File: b.py",
    "*** Delete File: c.py",
    "*** Move File: a -> b",
    "*** Move File: a -> b\n*** Move File: c -> d",
    "  *** Update File: indented.py",
    "*** Update File:",
    "",
    None,
    "*** update file: lowercase.py",
]
SCAN_CORPUS = [
    ("shell", "curl -o /tmp/x"),
    ("shell", "echo %TEMP%\\a"),
    ("shell", "mktemp -d"),
    ("shell", "ls D:/myagent/workspace"),
    ("code", "import tempfile"),
    ("code", "os.environ['TMPDIR']"),
    ("code", "print(1)"),
    ("code", "/var/tmp/x"),
]

# ---------------------------------------------------------------------------
# 执行
# ---------------------------------------------------------------------------
def main():
    logging.disable(logging.CRITICAL)
    old = load(BASELINE, "wg_old_baseline")
    new = load(NEW, "write_guard_handler")

    diffs = []
    changed = []
    compared = 0

    def cmp(label, fn_old, fn_new, case_name=""):
        nonlocal compared
        compared += 1
        a, b = snap(fn_old), snap(fn_new)
        if a != b:
            if case_name in EXPECTED_CHANGES:
                changed.append((label, a, b))
            else:
                diffs.append((label, a, b))

    # 1) 公开链路 + 七守卫直调
    saved_home = os.environ.get("HERMES_HOME")
    saved_cwd = os.getcwd()
    try:
        for name, tool, args, home, cwd in CASES:
            if home is None:
                if saved_home is None:
                    os.environ.pop("HERMES_HOME", None)
                else:
                    os.environ["HERMES_HOME"] = saved_home
            else:
                os.environ["HERMES_HOME"] = home
            os.chdir(cwd or saved_cwd)
            cmp("链路/" + name,
                lambda: old.on_pre_tool_call(tool, dict(args)),
                lambda: new.on_pre_tool_call(tool, dict(args)), name)
            for gname in GUARD_NAMES:
                cmp("守卫/" + name + "/" + gname,
                    lambda g=gname: getattr(old, g)(tool, dict(args), "diff"),
                    lambda g=gname: getattr(new, g)(tool, dict(args), "diff"), name)
    finally:
        os.chdir(saved_cwd)
        if saved_home is None:
            os.environ.pop("HERMES_HOME", None)
        else:
            os.environ["HERMES_HOME"] = saved_home

    # 2) 纯函数
    for p in PATH_CORPUS:
        for base in PATH_BASES:
            cmp(f"normalize/{p!r}/base={base!r}",
                lambda p=p, base=base: old._normalize_path(p, base),
                lambda p=p, base=base: new._normalize_path(p, base))
    for p in PATH_CORPUS:
        if isinstance(p, str):
            for home in (None, H, CUSTOM, ""):
                old_home = os.environ.get("HERMES_HOME")
                os.environ["HERMES_HOME"] = home if home is not None else (old_home or "")
                cmp(f"protected/{p!r}/home={home!r}",
                    lambda p=p: old._is_protected_config(p),
                    lambda p=p: new._is_protected_config(p))
                if old_home is None:
                    os.environ.pop("HERMES_HOME", None)
                else:
                    os.environ["HERMES_HOME"] = old_home
    for text, seps in SHELL_CORPUS:
        cmp(f"split/{text!r}/{seps!r}",
            lambda t=text, s=seps: old._split_shell(t, s),
            lambda t=text, s=seps: new._split_shell(t, s))
    for text in JOIN_CORPUS:
        cmp(f"join/{text!r}",
            lambda t=text: old._join_line_continuations(t),
            lambda t=text: new._join_line_continuations(t))
    for text in WORD_CORPUS:
        cmp(f"word/{text!r}",
            lambda t=text: old._command_word(t),
            lambda t=text: new._command_word(t))
    for body in V4A_CORPUS:
        cmp(f"v4a/{body!r}",
            lambda b=body: old._v4a_patch_paths(b),
            lambda b=body: new._v4a_patch_paths(b))
    for kind, text in SCAN_CORPUS:
        cmp(f"scan/{kind}/{text!r}",
            lambda k=kind, t=text: old._scan(k, t),
            lambda k=kind, t=text: new._scan(k, t))

    # 3) 元信息（守卫顺序）
    cmp("GUARDS/顺序", lambda: [g.__name__ for g in old.GUARDS],
        lambda: [g.__name__ for g in new.GUARDS])

    print("=" * 78)
    print(f"write-guard 重构差分：基线 {os.path.basename(BASELINE)} vs 当前 handler.py")
    print("=" * 78)
    print(f"用例输入 {len(CASES)} 条；比对点 {compared} 个")
    if "--show-high" in sys.argv:
        print("\n三个 HIGH 原绕过形态的当前判定（新实现）：")
        for name, tool, args, home, cwd in CASES:
            if not name.split("-")[0] in ("H1", "H2", "H3"):
                continue
            os.environ["HERMES_HOME"] = home or (saved_home or H)
            res = new.on_pre_tool_call(tool, dict(args))
            shown = (None if res is None else
                     f"{res.get('action')} | rule_key={res.get('rule_key', '-')}")
            print(f"  {name:<34} → {shown}")
        if saved_home is None:
            os.environ.pop("HERMES_HOME", None)
        else:
            os.environ["HERMES_HOME"] = saved_home

    def _case_of(label):
        parts = label.split("/")
        return parts[1] if len(parts) > 1 else ""

    missing = []
    for name, (_why, want, want_key) in EXPECTED_CHANGES.items():
        hits = [c for c in changed if _case_of(c[0]) == name]
        if not hits:
            missing.append((name, "登记项未发生（实现回退或登记过期）"))
            continue
        # 只豁免「旧=PASS → 新=(action, rule_key) 与登记值一致」这一种差异（链路与
        # 守卫直调每个比对点都查）：同一输入上的 action/rule_key 漂移仍算不一致；
        # message 属展示面（文案调整不应把门禁打红），由 TC-WG2-16 单独锁。
        for label, _a, b in hits:
            if not (b[0] == "DICT" and ("action", repr(want)) in b[1]
                    and ("rule_key", repr(want_key)) in b[1]):
                missing.append((name, f"[{label}] 新结果与登记值不符"
                                      f"（期望 {want}/{want_key}）：{b}"))
    if changed:
        print(f"\n已登记的预期变更 {len(changed)} 处（有意行为变更，非重构漂移）：")
        for label, a, b in changed:
            why = EXPECTED_CHANGES.get(_case_of(label), ("",))[0]
            print(f"  [{label}] {why}")
            print(f"     旧: {a}\n     新: {b}")
    if missing:
        print(f"\n*** 登记项失效 {len(missing)} 处 ***")
        for name, why in missing:
            print(f"  [{name}] {why}")
        return 1
    if diffs:
        print(f"*** 不一致 {len(diffs)} 处 ***")
        for label, a, b in diffs[:40]:
            print(f"\n[{label}]\n  旧: {a}\n  新: {b}")
        if len(diffs) > 40:
            print(f"...另有 {len(diffs) - 40} 处未展开")
        return 1
    print("逐条一致：0 处差异（公开链路 / 七守卫 / 纯函数 / 守卫顺序）"
          f"；预期变更 {len(changed)} 处（已登记）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
