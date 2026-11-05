#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# ════════════════════════════════════════════════════════════════════════════
# hermes-plugins 统一自检入口。
#
#   python selfcheck.py            # 全部插件的交付文件
#   python selfcheck.py write-guard
#
# 为什么要有这个脚本（不要退回"直接 pyright plugins/xxx"）：
#  1. 插件代码 import 的 `agent.*` / `tools.*` / `hermes_cli.*` 只在 Hermes 进程内
#     可见，`firecrawl` / `windows_toasts` 装在 Hermes 的 venv 里。检查环境不指向
#     它们，就会刷出一屏 `could not be resolved` 假错误——假错误会把真错误埋掉，
#     于是"检查通过"失去意义。
#  2. 激活环境必须**运行时解析**：install 目录名是内容哈希，Hermes 升级会变。
#     把它写进提交到仓库的 pyrightconfig.json / ty.toml，升级后检查器就指向废弃
#     环境并给出假绿灯（本仓库 _env.py 已为同一个坑写过硬编码禁令）。
#  3. 交付文件与一次性验证脚本分开统计：后者（`_*.py`、`_archive/`）基线远高于
#     交付文件，混在一起看等于自欺。
#
# 生成的配置落在 .selfcheck/（已 gitignore），每次运行重写。
# ════════════════════════════════════════════════════════════════════════════
from __future__ import annotations

import glob
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent
PLUGINS = REPO / "plugins"
SCRATCH = REPO / ".selfcheck"
# 交付文件 = 会被复制到部署目录的东西；其余是开发期脚本，不计入交付基线。
SHIPPED_NAMES = ("__init__.py", "handler.py", "provider.py")
# 下划线开头但**长期维护**的开发期文件（不是 `_*.py` 一次性脚本），也要进检查范围：
# _integration_test.py 曾有一条"内核 import 静态不可解析"的诊断，根因就是检查环境
# 没指向 hermes 源码；纳入这里就能用同一份临时配置验证它消失，而不必往仓库提交
# 任何含本机路径的 pyrightconfig.json / ty.toml。
MAINTAINED_UNDERSCORE = ("_integration_test.py", "_env.py")


class EnvError(RuntimeError):
    """激活环境无法唯一确定时抛出——宁可不出结果，也不给假绿灯。"""


def resolve_active_environment() -> tuple[Path, Path]:
    """返回 (hermes 源码 workspace, venv 目录)，由 $HERMES_HOME/installs/*/facts.json 决定。

    多份 facts.json 时**必须失败**：Hermes 自己按 install_key 定位归属，状态文件
    本身无法指认所有者，用 mtime 之类的启发式挑一份就可能指向别的 checkout 的环境。
    可用 HERMES_PLUGINS_WORKSPACE / HERMES_PLUGINS_VENV 显式覆盖。
    """
    override_ws = os.environ.get("HERMES_PLUGINS_WORKSPACE")
    override_venv = os.environ.get("HERMES_PLUGINS_VENV")
    if bool(override_ws) != bool(override_venv):
        # 只给一半会把"手工指定的一半"与"facts.json 里的另一半"配对，多 install 时
        # 就是跨 install 混装（工作区来自 A、依赖来自 B），检查会给出无意义的绿灯。
        raise EnvError("HERMES_PLUGINS_WORKSPACE 与 HERMES_PLUGINS_VENV 必须同时提供或同时不提供；"
                       "只给一半会与工作区/依赖来自不同 install 混配")
    if override_ws and override_venv:
        workspace, venv = Path(override_ws), Path(override_venv)
    else:
        home = Path(os.environ.get("HERMES_HOME") or (Path.home() / ".hermes"))
        facts = sorted(glob.glob(str(home / "installs" / "*" / "facts.json")))
        if not facts:
            raise EnvError(f"未找到 facts.json（查找位置: {home}/installs/*/facts.json）")
        if len(facts) > 1:
            raise EnvError(
                "发现多份 facts.json，无法唯一判定激活环境（Hermes 按 install_key 定位，"
                "state alone cannot name the owner）。请用 HERMES_PLUGINS_WORKSPACE 与 "
                "HERMES_PLUGINS_VENV 显式指定：\n  " + "\n  ".join(facts))
        data = json.loads(Path(facts[0]).read_text(encoding="utf-8"))
        env = data["packages"]["venv"]["environment"]
        venv = Path(env)
        workspace = venv.parent / "workspace"
    if not (workspace / "hermes_cli" / "plugins_dispatch.py").is_file():
        raise EnvError(f"workspace 下没有 hermes_cli/plugins_dispatch.py: {workspace}")
    if not venv.is_dir():
        raise EnvError(f"venv 目录不存在: {venv}")
    return workspace, venv


def shipped_files(only: list[str]) -> list[Path]:
    """列出待检查的交付文件（含 test_*.py —— 测试也是交付物，必须同样干净）。"""
    out: list[Path] = []
    for plugin in sorted(p for p in PLUGINS.iterdir() if p.is_dir()):
        if only and plugin.name not in only:
            continue
        for path in sorted(plugin.glob("*.py")):
            if "_archive" in path.parts:
                continue
            # 名单判定必须**先于**下划线排除：`__init__.py` 本身以下划线开头，
            # 早先版本先按“下划线开头=一次性脚本”过滤，把 7 个 __init__.py 全部
            # 静默漏检（write-guard/__init__.py 的 3 条 ModuleSpec|None 因此藏了很久）。
            if path.name in SHIPPED_NAMES or path.name in MAINTAINED_UNDERSCORE:
                out.append(path)
            elif path.name.startswith("test_"):
                out.append(path)
    # 门禁自身必须**总是**受检（含按插件名限定时）：它一旦被改坏，全仓"绿"就失去
    # 意义（本轮它自己就漏过 7 个 __init__.py）。早先带 `if not only` 条件，等于
    # 限定模式下门禁裸奔。
    gate = REPO / "selfcheck.py"
    if gate.is_file():
        out.append(gate)
    # 结构性自检：收集逻辑再退化时**立刻炸**，而不是安静地少查几个文件。
    # 校验范围跟随本次实际询问的插件（限定模式也必须校验，否则退化只在默认模式下
    # 报警，日常按插件跑时照样瞎）。
    scope = [d for d in PLUGINS.iterdir() if d.is_dir() and (not only or d.name in only)]
    missing = [str(p) for d in scope
               for p in (d / "__init__.py",) if p.is_file() and p not in out]
    if missing:
        raise RuntimeError(f"自检收集逻辑退化，以下交付文件未被纳入：{missing}")
    return out


def write_configs(workspace: Path, venv: Path, extra_dirs: list[Path]) -> tuple[Path, Path]:
    """把解析出的环境写成两份临时配置（都在 .selfcheck/ 下，不进版本库）。

    extra_dirs 必须包含每个检查目标所在目录：这些测试脚手架在运行时自己把所在目录
    塞进 sys.path 再做同级导入（`import _env`），静态检查若不知道那个目录，就会报
    “Cannot resolve imported module `_env`” ——这是检查环境的盲区，不是代码缺陷。

    每个进程用自己独立的子目录：子智能体并行跑 selfcheck 时，固定文件名会互相覆盖
    配置——实测发生过：查 agent-core-rules 时读到的是另一个进程刚写入的 write-guard
    配置，extraPaths 里没有目标目录，于是报出“`_env` 无法解析”这种**由检查器互相
    踩脚造成的假缺陷**。假错误会把真错误埋掉，必须物理隔离。
    """
    run_dir = SCRATCH / f"run-{os.getpid()}"
    run_dir.mkdir(parents=True, exist_ok=True)
    # 顺手清理 24 小时前的 run 目录（每次跑留 2 个小文件，不清会无限堆积）。
    # best-effort：删不掉（被别的进程占用等）不影响本次检查。
    cutoff = time.time() - 86400
    for stale in SCRATCH.glob("run-*"):
        try:
            if stale.is_dir() and stale.stat().st_mtime < cutoff:
                shutil.rmtree(stale, ignore_errors=True)
        except OSError:
            pass
    search_dirs = [workspace, *extra_dirs]
    ty_toml = run_dir / "ty.toml"
    ty_list = ", ".join(f'"{p.as_posix()}"' for p in search_dirs)
    ty_toml.write_text(
        "# 由 selfcheck.py 生成，勿手改、勿提交（含本机 install 哈希路径）。\n"
        "[environment]\n"
        f"extra-paths = [{ty_list}]\n"
        f'python = "{venv.as_posix()}"\n',
        encoding="utf-8")
    # 故意**不写** [analysis] allowed-unresolved-imports：p1 那个真缺陷正是靠
    # "模块解析得到、成员解析不到"暴露的；放行清单会把"上游模块被删"这类未来漂移
    # 一并静音，等于把这台仪器最值钱的能力关掉。真有解析不到的模块就让它报出来，
    # 逐条定性后再决定怎么处理（改代码 / 装包另批），不预先放行。
    pyright_json = run_dir / "pyrightconfig.json"
    pyright_json.write_text(json.dumps({
        "extraPaths": [p.as_posix() for p in search_dirs],
        "venvPath": venv.parent.as_posix(),
        "venv": venv.name,
        "reportMissingImports": "warning",
        "reportMissingModuleSource": "none",
    }, indent=2) + "\n", encoding="utf-8")
    return ty_toml, pyright_json


def run(cmd: list[str], cwd: Path | None = None) -> tuple[int, str]:
    proc = subprocess.run(cmd, cwd=str(cwd) if cwd else None, capture_output=True,
                          text=True, encoding="utf-8", errors="replace")
    return proc.returncode, (proc.stdout or "") + (proc.stderr or "")


def main(argv: list[str]) -> int:
    if shutil.which("ty") is None or shutil.which("pyright") is None:
        print("缺少检查器：需要 ty 与 pyright 都在 PATH 上", file=sys.stderr)
        return 2
    try:
        workspace, venv = resolve_active_environment()
    except EnvError as exc:
        print(f"环境判定失败：{exc}", file=sys.stderr)
        return 2
    targets = shipped_files(argv)
    if not targets:
        print("没有匹配到交付文件", file=sys.stderr)
        return 2
    # 搜索路径必须给**两层**，各治一类假缺陷：
    # ① 目标所在目录——测试脚手架运行时会把自身目录塞进 sys.path 做同级导入
    #    （`import _env`），不给就报“`_env` 无法解析”。
    # ② 它的父目录——包内相对导入（`from .provider import X`）要求把目标目录当成
    #    **一个包**来解析，包名取自目录名，因此搜索根必须是目录的上一层。只给①会
    #    造出假缺陷：实测只给插件目录时 `searchapi/__init__.py` 报 `.provider` 无法
    #    解析，补上 plugins/ 这条就消失了。这条曾被误记成“检查器缺陷”，白挂了几天。
    target_dirs = {p.parent for p in targets}
    # 只扩到仓库内：曾把 selfcheck.py 的父目录（仓库根）再往上扩一层，结果把仓库的
    # 上一层目录也变成搜索根，ty 从那里推导模块名时会撞上 `hermes-plugins` 这个非法
    # 包名，连带把本来能解析的 searchapi 也拖回报错——搜索根给高一层比给低一层更糟。
    parents = {d.parent for d in target_dirs if str(d.parent).startswith(str(REPO))}
    # 仓库根**自身**不能当搜索根：实测同一目标在 `workspace + plugins/ + 插件目录`
    # 下干净，只要再把仓库根加进去就报 `.provider` 解析不到（只给仓库根也报）。门禁
    # 把 selfcheck.py 自己纳入受检，它的目录恰好是仓库根，故这里显式剔除。
    search_roots = sorted((target_dirs | parents) - {REPO})
    ty_toml, pyright_cfg = write_configs(workspace, venv, search_roots)

    print(f"检查环境: workspace={workspace}\n          venv={venv}")
    print(f"交付文件: {len(targets)} 个\n")

    # ty 从 cwd 向上找 ty.toml —— 因此以 .selfcheck 为 cwd 运行，检查目标传绝对路径。
    ty_rc, ty_out = run(["ty", "check", *(str(p) for p in targets)], cwd=ty_toml.parent)
    py_rc, py_out = run(["pyright", "--project", str(pyright_cfg), *(str(p) for p in targets)])

    ty_lines = [ln for ln in ty_out.splitlines() if ln.startswith(("error", "warning"))]
    py_lines = [ln for ln in py_out.splitlines() if " - error:" in ln or " - warning:" in ln]
    print("=== ty ===")
    print("\n".join(ty_lines) if ty_lines else "  无诊断")
    print(f"  ty 退出码={ty_rc}")
    print("=== pyright ===")
    print("\n".join(py_lines) if py_lines else "  无诊断")
    print(f"  pyright 退出码={py_rc}")

    if not ty_toml.is_file() or not pyright_cfg.is_file():  # 配置没落地就别宣称通过
        print("临时配置写入异常，本次结果不可信", file=sys.stderr)
        return 2
    # 检查器**自己崩了**不等于代码干净：只看诊断行会在这种时候输出“全部干净”的
    # 假绿灯。实测本机版本退出码语义：ty 干净=0 / 有诊断=1 / 配置或文件错=2；
    # pyright 干净或仅 warning=0 / 有 error=1 / 配置读不到=3。故用 not in (0,1) 判
    # 不可信，比写死某个值稳。
    fatal = [f"ty 退出码={ty_rc}（只接受 0=无诊断 / 1=有诊断）" for _ in [0] if ty_rc not in (0, 1)]
    fatal += [f"pyright 退出码={py_rc}（只接受 0=无诊断 / 1=有诊断）" for _ in [0] if py_rc not in (0, 1)]
    # 交叉校验：退出码说“有诊断”、我却一行都没解析出来，说明输出格式变了（检查器
    # 升级常见）。这时候**不能**顺着判成“全部干净”——那是最坏的一种假绿灯。
    fatal += [f"ty 退出码=1 但未解析到任何诊断行（输出格式可能已变化）"
              for _ in [0] if ty_rc == 1 and not ty_lines]
    fatal += [f"pyright 退出码=1 但未解析到任何诊断行（输出格式可能已变化）"
              for _ in [0] if py_rc == 1 and not py_lines]
    if fatal:
        print("检查器未能正常完成，本次结果不可信：" + "；".join(fatal), file=sys.stderr)
        print("--- ty 原始输出尾部 ---\n" + ty_out[-800:], file=sys.stderr)
        print("--- pyright 原始输出尾部 ---\n" + py_out[-800:], file=sys.stderr)
        return 2
    failed = bool(ty_lines or py_lines)
    print(f"\n结论: {'未通过' if failed else '交付文件全部干净'}"
          f"（ty 诊断 {len(ty_lines)} 条 / pyright 诊断 {len(py_lines)} 条）")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main([a for a in sys.argv[1:] if not a.startswith("-")]))
