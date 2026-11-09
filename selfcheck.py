#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# ════════════════════════════════════════════════════════════════════════════
# hermes-plugins 统一自检入口。
#
#   python selfcheck.py                    # 全部插件的交付文件（静态检查）
#   python selfcheck.py write-guard        # 只看某个插件
#   python selfcheck.py --tests            # 静态检查 + 跑交付测试（统一口径）
#   python selfcheck.py --list-files       # 只打印纳入检查的文件，核对收集是否漏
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
# 交付文件怎么定（收集口径——改这里之前先想清楚会不会漏检）：
#  插件根目录的 `__init__.py` / `handler.py` / `provider.py`、长期维护的
#  `_integration_test.py` / `_env.py`、根目录 `test_*.py`，**再加上它们递归 import
#  到的插件内本地模块**。最后一句不是锦上添花：write-guard 重构后把判定逻辑拆进了
#  `write_guard_impl/`，只扫根目录 `*.py` 会让整包实现裸奔——门禁是绿的，真正干活
#  的代码一行没查。发现方式是按 AST 走 import 图（相对导入、绝对导入、函数内延迟
#  导入都算），不硬编码任何插件名/包名：以后哪个插件照这个布局拆分，自动纳入。
#  `_archive/`、`dev-tools/`、`__pycache__/` 是不部署的开发产物，永不纳入。
#
# 诊断口径（看到报错先分类，不要直接改代码迁就检查器）：
#  · 真缺陷          → 必须修；退出码 1。
#  · 已知盲区        → 只认 known_blind_spot() 里写死、且能被证据校验的那一条
#                      （ty #839：目录名含连字符 → ty 不认它是包）。诊断照常打印、
#                      照常计数，只是不计入失败；任何一条不满足匹配条件的诊断都算
#                      真缺陷，禁止用"文件名里带某插件"之类的粗条件放行。
#  · 检查器自身异常  → 退出码 2（不出结论），绝不当成"干净"。
#  诊断输出必须带文件与位置（`--> path:line:col`）：只打印首行会把"哪个文件"丢掉，
#  等于把定位成本转嫁给下一个人。
#
# 测试门禁口径（`--tests`；与 README「测试门禁口径」是同一份约定）：
#  退出码即结论，禁止"看起来绿"：
#    0 = 真的跑过且没有失败（允许**已计入统计**的单用例 SKIP：输出里必须有 SKIP 行）
#    1 = 有失败
#    2 = 环境不适用（一个用例都没跑）——不能算绿，selfcheck 记 SKIP 并计入统计
#    其它 = 口径违规（含"打印了 SKIP 却 exit 0"的假绿灯），按失败处理
#  不适用必须显式 SKIP 并计入统计；禁止把"环境不适用"当 FAIL（假红），也禁止
#  try/except 吞掉断言后 exit 0（假绿）。
#
# 生成的配置落在 .selfcheck/（已 gitignore），每次运行重写。
# ════════════════════════════════════════════════════════════════════════════
from __future__ import annotations

import argparse
import ast
import glob
import json
import os
import re
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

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
# 不部署的开发产物：哪怕被交付文件 import 到也不进检查范围（历史脚本基线远高于
# 交付文件，混进来会把真实状态埋掉）。
EXCLUDED_DIR_PARTS = ("_archive", "dev-tools", "__pycache__")
# 单个测试文件的墙钟上限：测试里出现过线程 join(15s) 之类，给足余量；超时按失败算
# （超时既不是"通过"也不是"不适用"，必须让人看见）。
TEST_TIMEOUT_S = 600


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


def _plugin_dirs() -> list[Path]:
    return sorted(p for p in PLUGINS.iterdir() if p.is_dir())


def _is_excluded(path: Path) -> bool:
    """排除判定只看**仓库内**路径：仓库自己若检出在名为 dev-tools 的目录下，
    用绝对路径的全部 parts 会把它误判成开发产物目录。"""
    try:
        parts = path.resolve().relative_to(REPO).parts
    except (OSError, ValueError):
        parts = path.parts
    return any(part in EXCLUDED_DIR_PARTS for part in parts)


def _root_deliverables(plugin: Path) -> list[Path]:
    """插件根目录下的交付文件（子目录里的实现模块由 import 图补充）。"""
    out: list[Path] = []
    for path in sorted(plugin.glob("*.py")):
        # 名单判定必须**先于**下划线排除：`__init__.py` 本身以下划线开头，早先版本先按
        # "下划线开头=一次性脚本"过滤，把 7 个 __init__.py 全部静默漏检
        # （write-guard/__init__.py 的 3 条 ModuleSpec|None 因此藏了很久）。
        if path.name in SHIPPED_NAMES or path.name in MAINTAINED_UNDERSCORE:
            out.append(path)
        elif path.name.startswith("test_"):
            out.append(path)
    return [p for p in out if not _is_excluded(p)]


def _module_candidates(base: Path, parts: Sequence[str]) -> Path | None:
    """把 import 名字（[pkg, mod, ...]）映射到 base 目录下的模块文件。"""
    if not parts:
        return None
    target = base.joinpath(*parts)
    for candidate in (target.with_suffix(".py"), target / "__init__.py"):
        if candidate.is_file():
            return candidate
    return None


def _relative_base(module: Path, plugin: Path, level: int) -> Path | None:
    """相对导入的搜索基目录；越过插件根时返回 None（交给环境解析，不算本地模块）。"""
    if level == 0:
        return plugin
    base = module.parent
    for _ in range(level - 1):
        if base == plugin:
            return None
        base = base.parent
    return base


def _imported_local_files(module: Path, plugin: Path) -> set[Path]:
    """解析一个模块的 import，返回落在本插件目录内的模块文件（含函数内延迟导入）。"""
    try:
        tree = ast.parse(module.read_text(encoding="utf-8", errors="replace"), filename=str(module))
    except SyntaxError as exc:
        # 交付文件语法都读不了，静态检查本身就没意义——直接失败，不静默跳过。
        raise RuntimeError(f"无法解析 {module}（{exc.__class__.__name__}: {exc}）") from exc
    found: set[Path] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                parts = alias.name.split(".")
                # 从最长前缀往短试：`write_guard_impl.paths` 命中文件后不再退化成包。
                for end in range(len(parts), 0, -1):
                    hit = _module_candidates(plugin, parts[:end])
                    if hit is not None:
                        found.add(hit)
                        break
        elif isinstance(node, ast.ImportFrom):
            base = _relative_base(module, plugin, node.level or 0)
            if base is None:
                continue
            prefix = node.module.split(".") if node.module else []
            if prefix:
                hit = _module_candidates(base, prefix)
                if hit is not None:
                    found.add(hit)
            for alias in node.names:
                # `from . import paths` / `from write_guard_impl import paths`：名字本身
                # 可能就是模块，而不是包/模块里的属性。
                if alias.name != "*":
                    hit = _module_candidates(base, [*prefix, alias.name])
                    if hit is not None:
                        found.add(hit)
    return found


def _with_package_inits(paths: set[Path], plugin: Path) -> None:
    """补齐被纳模块所属包的 `__init__.py`（它们是包的一部分，同样要检查）。"""
    for path in list(paths):
        directory = path.parent
        while directory != plugin and plugin in directory.parents:
            init = directory / "__init__.py"
            if init.is_file():
                paths.add(init)
            directory = directory.parent


def _collect_local_modules(seeds: Sequence[Path], plugin: Path) -> set[Path]:
    """从种子文件出发走 import 图，收集插件目录内的本地模块（传递闭包）。"""
    collected: set[Path] = set()
    pending = list(seeds)
    while pending:
        current = pending.pop()
        for dependency in _imported_local_files(current, plugin):
            if _is_excluded(dependency) or dependency in collected:
                continue
            collected.add(dependency)
            pending.append(dependency)
    _with_package_inits(collected, plugin)
    return collected


def _self_test_import_scanner() -> None:
    """用最小样本验证 import 图扫描器本身没坏。

    为什么需要：`_assert_no_holes` 的闭合校验复用 `_imported_local_files`。若这个扫描器
    整体退化成"总是返回空集"，收集结果与校验结果会同时为空——闭合性空洞成立，门禁安静
    地少查几个文件。这里在自己的样本上（包 + 兄弟模块 + 相对导入 + 绝对包导入 + 函数内
    延迟导入 + `from . import x`）要求扫描器全部找出来；找不全就是扫描器坏了，直接失败。
    """
    root = SCRATCH / "scanner-selftest"
    shutil.rmtree(root, ignore_errors=True)
    package = root / "pkg"
    (package / "deep").mkdir(parents=True, exist_ok=True)
    (package / "__init__.py").write_text("from .sibling import VALUE\n", encoding="utf-8")
    (package / "sibling.py").write_text("VALUE = 1\n", encoding="utf-8")
    (package / "deep" / "__init__.py").write_text("", encoding="utf-8")
    (package / "deep" / "mod.py").write_text(
        "def load():\n"
        "    from pkg.sibling import VALUE\n"
        "    from . import helper\n"
        "    return VALUE\n",
        encoding="utf-8")
    (package / "deep" / "helper.py").write_text("HELPER = 2\n", encoding="utf-8")
    entry = root / "entry.py"
    entry.write_text("import pkg.deep.mod\n", encoding="utf-8")
    found = _collect_local_modules([entry], root) | _imported_local_files(entry, root)
    expected = {
        package / "__init__.py",
        package / "sibling.py",
        package / "deep" / "__init__.py",
        package / "deep" / "mod.py",
        package / "deep" / "helper.py",
    }
    missing = sorted(p.relative_to(root).as_posix() for p in expected - found)
    if missing:
        raise RuntimeError(f"import 图扫描器自检失败（_imported_local_files 已退化）：漏掉 {missing}")


def _plugin_of(path: Path) -> Path | None:
    """文件所属插件目录（不在插件目录下时返回 None）。"""
    try:
        relative = path.relative_to(PLUGINS)
    except ValueError:
        return None
    if len(relative.parts) < 2:
        return None
    return PLUGINS / relative.parts[0]


def _assert_no_holes(targets: set[Path], plugins: Sequence[Path]) -> None:
    """结构性自检：收集结果必须对 import 关系**闭合**，否则立刻炸。

    两条不变量（都不硬编码插件名/包名）：
    ① 每个在检插件根目录的 `__init__.py` 在集合里（早先漏检 7 个就是它）；
    ② 集合里任一文件 import 到的插件内本地模块（连同其包的 `__init__.py`）也在集合里。
       这条正是"收集逻辑退化"的探测器：把 import 图遍历改坏（比如退回只扫根目录
       `*.py`），`write_guard_impl/*` 会在这里被点名，而不是安静地少查 8 个文件。
    校验范围跟随本次实际询问的插件：限定模式下也要校验，否则退化只在默认模式报警。
    """
    missing: list[str] = []
    for plugin in plugins:
        init = plugin / "__init__.py"
        if init.is_file() and init not in targets:
            missing.append(str(init.relative_to(REPO)))
    for path in sorted(targets):
        plugin = _plugin_of(path)
        if plugin is None:
            continue
        for dependency in _imported_local_files(path, plugin):
            if _is_excluded(dependency):
                continue
            wanted = {dependency}
            _with_package_inits(wanted, plugin)
            for item in sorted(wanted):
                if item not in targets:
                    missing.append(str(item.relative_to(REPO)))
    if missing:
        raise RuntimeError(f"自检收集逻辑退化，以下交付文件未被纳入：{sorted(set(missing))}")


def shipped_files(only: Sequence[str]) -> list[Path]:
    """列出待检查的交付文件（含 test_*.py —— 测试也是交付物，必须同样干净）。"""
    selected = set(only)
    targets: set[Path] = set()
    _self_test_import_scanner()
    scoped = [p for p in _plugin_dirs() if not selected or p.name in selected]
    if selected and not scoped:
        # 插件名打错时不能静默退化成"只查 selfcheck.py"——那是最容易被当成"绿"的空跑。
        raise RuntimeError(f"没有匹配到插件目录：{sorted(selected)}")
    for plugin in scoped:
        seeds = _root_deliverables(plugin)
        targets.update(seeds)
        targets.update(_collect_local_modules(seeds, plugin))
    # 门禁自身必须**总是**受检（含按插件名限定时）：它一旦被改坏，全仓"绿"就失去
    # 意义（本轮它自己就漏过 7 个 __init__.py）。早先带 `if not only` 条件，等于
    # 限定模式下门禁裸奔。
    gate = REPO / "selfcheck.py"
    if gate.is_file():
        targets.add(gate)
    _assert_no_holes(targets, scoped)
    return sorted(targets)


def coverage_notes(only: Sequence[str]) -> list[str]:
    """子目录里存在、但**不在**最小同步集内的测试文件——显式披露，不静默漏检。"""
    selected = set(only)
    notes: list[str] = []
    for plugin in _plugin_dirs():
        if selected and plugin.name not in selected:
            continue
        for path in sorted(plugin.rglob("test_*.py")):
            if path.parent == plugin or _is_excluded(path):
                continue
            notes.append(str(path.relative_to(REPO)))
    return notes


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


def run(cmd: list[str], cwd: Path | None = None, timeout: int = 600) -> tuple[int, str]:
    """跑检查器。必须带超时：检查器卡住时门禁不能永久阻塞（超时按退出码 2 处理）。"""
    try:
        proc = subprocess.run(cmd, cwd=str(cwd) if cwd else None, capture_output=True,
                              text=True, encoding="utf-8", errors="replace", timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        return 2, f"检查器超时（>{timeout}s）：{' '.join(cmd[:2])}（{exc.__class__.__name__}）"
    return proc.returncode, (proc.stdout or "") + (proc.stderr or "")


# ---------------------------------------------------------------------------
# 诊断解析与定性
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Diagnostic:
    """一条检查器诊断：**必须**带文件与位置，输出时不能只剩首行。"""

    tool: str
    severity: str
    code: str
    message: str
    path: str
    line: int
    col: int
    extras: tuple[tuple[str, int, int], ...] = ()

    @property
    def has_location(self) -> bool:
        return bool(self.path)

    def location(self) -> str:
        if not self.path:
            return "（无位置）"
        return f"{display_path(self.path)}:{self.line}:{self.col}"

    def render(self) -> str:
        head = self.severity + (f"[{self.code}]" if self.code else "")
        lines = [f"{head} {self.location()}", f"    {self.message}"]
        for extra_path, extra_line, extra_col in self.extras:
            lines.append(f"    ↳ {display_path(extra_path)}:{extra_line}:{extra_col}")
        return "\n".join(lines)


def display_path(raw: str) -> str:
    """仓库内路径显示成相对路径（可读性 + 跨机器可比性都靠它）。"""
    try:
        return Path(raw).resolve().relative_to(REPO).as_posix()
    except (OSError, ValueError):
        return raw


_TY_HEAD = re.compile(r"^(?P<severity>error|warning)(?:\[(?P<code>[^\]]+)\])?:\s*(?P<message>.*)$")
_TY_LOCATION = re.compile(r"^\s*-->\s*(?P<path>.+?):(?P<line>\d+):(?P<col>\d+)\s*$")
_PYRIGHT_LINE = re.compile(
    r"^(?P<path>.+?):(?P<line>\d+):(?P<col>\d+) - "
    r"(?P<severity>error|warning|information): (?P<message>.*)$")


def _ty_blocks(output: str) -> list[list[str]]:
    """按 `error[...]:` / `warning[...]:` 首行切块（块内其余行是位置与代码片段）。"""
    blocks: list[list[str]] = []
    for raw in output.splitlines():
        if _TY_HEAD.match(raw):
            blocks.append([raw])
        elif blocks:
            blocks[-1].append(raw)
    return blocks


def parse_ty(output: str) -> list[Diagnostic]:
    diagnostics: list[Diagnostic] = []
    for block in _ty_blocks(output):
        head = _TY_HEAD.match(block[0])
        if head is None:  # _ty_blocks 保证不会发生；显式处理而不是 assert（-O 会剥掉）
            raise RuntimeError(f"ty 输出解析异常：{block[0]!r}")
        locations = [m for m in (_TY_LOCATION.match(line) for line in block[1:]) if m is not None]
        primary = locations[0] if locations else None
        diagnostics.append(Diagnostic(
            tool="ty",
            severity=head["severity"],
            code=head["code"] or "",
            message=head["message"],
            path=primary["path"] if primary else "",
            line=int(primary["line"]) if primary else 0,
            col=int(primary["col"]) if primary else 0,
            extras=tuple((m["path"], int(m["line"]), int(m["col"])) for m in locations[1:]),
        ))
    return diagnostics


def parse_pyright(output: str) -> list[Diagnostic]:
    # 只收 error/warning：`information` 是提示级（如多余的配置项），不是诊断结论，
    # 收进来会让"每条都打位置"的输出塞满噪音。
    diagnostics: list[Diagnostic] = []
    for raw in output.splitlines():
        match = _PYRIGHT_LINE.match(raw)
        if match is None or match["severity"] == "information":
            continue
        diagnostics.append(Diagnostic(
            tool="pyright",
            severity=match["severity"],
            code="",
            message=match["message"],
            path=match["path"],
            line=int(match["line"]),
            col=int(match["col"]),
        ))
    return diagnostics


_BLIND_SPOT_RELATIVE_IMPORT = re.compile(
    r"^Cannot resolve imported module `(?P<module>\.{1,2}[A-Za-z_]\w*(?:\.\w+)*)`$")


def _plugin_package_parts(raw_path: str) -> tuple[str, ...] | None:
    """诊断文件的包目录（相对 plugins/）——用来判断"目录名是不是合法包名"。"""
    try:
        relative = Path(raw_path).resolve().relative_to(PLUGINS.resolve())
    except (OSError, ValueError):
        return None
    return relative.parts[:-1]


def _resolve_relative_target(module_path: Path, dotted: str) -> str | None:
    """相对导入指向的文件（存在才算数）——盲区背后必须真有可解析的模块。"""
    level = len(dotted) - len(dotted.lstrip("."))
    name = dotted[level:]
    base = module_path.parent
    for _ in range(max(level - 1, 0)):
        base = base.parent
    if name:
        stem = base.joinpath(*name.split("."))
        candidates = [stem.with_suffix(".py"), stem / "__init__.py"]
    else:
        candidates = [base / "__init__.py"]
    for candidate in candidates:
        if candidate.is_file():
            try:
                return candidate.relative_to(REPO).as_posix()
            except ValueError:
                return str(candidate)
    return None


def known_blind_spot(diag: Diagnostic) -> str | None:
    """已知盲区判定：命中返回可读理由，返回 None 即真诊断、必须处理。

    只有一条：astral-sh/ty #839 —— 目录名含连字符（`firecrawl-selfhosted`）时 ty
    不认这个目录是包，`from .provider import X` 于是报 unresolved-import。
    四个条件缺一不可，任一不满足都按真缺陷处理（宁可红灯，也不放过真问题）：
      ① 只有 ty 的 unresolved-import；
      ② 只有**相对**导入（绝对导入解析不到与目录名无关）；
      ③ 文件所在包目录里确实有非法标识符段（合法包名解析不到 = 包被改名/删了）；
      ④ 被导入的模块文件真的在旁边（否则属"删了模块忘删 import"的真缺陷）。
    """
    if (diag.tool != "ty" or diag.code != "unresolved-import"
            or diag.severity != "error" or not diag.has_location):
        return None
    match = _BLIND_SPOT_RELATIVE_IMPORT.match(diag.message)
    if match is None:
        return None
    package_parts = _plugin_package_parts(diag.path)
    if not package_parts:
        return None
    invalid = [part for part in package_parts if not part.isidentifier()]
    if not invalid:
        return None
    target = _resolve_relative_target(Path(diag.path), match["module"])
    if target is None:
        return None
    return (f"ty #839：目录名 {invalid[0]!r} 不是合法标识符，ty 无法把它当包名解析"
            f"相对导入；目标 {target} 存在，运行期按 sys.path 可正常导入")


# ---------------------------------------------------------------------------
# 测试门禁
# ---------------------------------------------------------------------------

_PASS_MARKER = re.compile(r"^\s*(?:\[PASS\]|PASS\b|ok\b)", re.MULTILINE)
_SKIP_MARKER = re.compile(r"^\s*(?:\[SKIP\]|SKIP\b)", re.MULTILINE)
# 注意 re.MULTILINE：测试输出是多行，`^` 必须匹配每一行的行首。少了它 .search() 只看
# 整段输出的开头——首行是横幅/标题时，「打印 [SKIP] 后 exit 0」会被当成 PASS（假绿灯），
# 而「[SKIP] 在首行、后面有用例通过」又会被误判 VIOLATION（假红）。
_FAILURE_HINT = re.compile(r"^\s*(?:\[FAIL\]|FAIL\b|ERROR\b|Traceback)")


@dataclass(frozen=True)
class TestOutcome:
    path: Path
    status: str          # PASS / FAIL / SKIP / VIOLATION
    seconds: float
    detail: str = ""


def _tail(output: str, lines: int = 3) -> str:
    """失败明细优先取失败行（只取末尾几行常取到 PASS 行和总结行，等于没给信息）。"""
    meaningful = [line.strip() for line in output.splitlines() if line.strip()]
    failures = [line for line in meaningful if _FAILURE_HINT.match(line)]
    return " / ".join((failures or meaningful)[-lines:])


def _python_exe(venv: Path) -> Path:
    """venv 里的解释器（测试约定用 Hermes 运行环境的 python，内核契约测试才跑得动）。"""
    for candidate in (venv / "Scripts" / "python.exe", venv / "bin" / "python"):
        if candidate.is_file():
            return candidate
    raise EnvError(f"venv 下找不到 python 解释器: {venv}")


def run_tests(targets: Sequence[Path], python_exe: Path) -> list[TestOutcome]:
    outcomes: list[TestOutcome] = []
    for path in targets:
        if not path.name.startswith("test_"):
            continue
        started = time.monotonic()
        try:
            proc = subprocess.run(
                [str(python_exe), str(path)], cwd=str(path.parent), capture_output=True,
                text=True, encoding="utf-8", errors="replace", timeout=TEST_TIMEOUT_S)
            returncode = proc.returncode
            output = (proc.stdout or "") + (proc.stderr or "")
        except subprocess.TimeoutExpired:
            outcomes.append(TestOutcome(path, "FAIL", time.monotonic() - started,
                                        f"超时（>{TEST_TIMEOUT_S}s）"))
            continue
        elapsed = time.monotonic() - started
        if returncode == 0:
            # 假绿灯：整份文件一个用例都没跑却 exit 0（典型写法是"环境不适用 → return 0"）。
            # 不适用必须用非 0 退出码显式声明，否则统计里它就是"通过"。
            if _SKIP_MARKER.search(output) and not _PASS_MARKER.search(output):
                outcomes.append(TestOutcome(
                    path, "VIOLATION", elapsed,
                    "打印了 SKIP 却 exit 0（环境不适用必须非 0，否则就是假绿灯）"))
            else:
                outcomes.append(TestOutcome(path, "PASS", elapsed))
        elif returncode == 2:
            outcomes.append(TestOutcome(path, "SKIP", elapsed, _tail(output)))
        elif returncode == 1:
            outcomes.append(TestOutcome(path, "FAIL", elapsed, _tail(output)))
        else:
            outcomes.append(TestOutcome(path, "FAIL", elapsed,
                                        f"异常退出码 {returncode}；{_tail(output)}"))
    return outcomes


def _group_by_plugin(targets: Sequence[Path]) -> dict[str, list[Path]]:
    grouped: dict[str, list[Path]] = {}
    for path in targets:
        try:
            relative = path.relative_to(PLUGINS)
        except ValueError:
            grouped.setdefault("（仓库根）", []).append(path)
            continue
        grouped.setdefault(relative.parts[0], []).append(path)
    return grouped


def main(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(
        description="hermes-plugins 统一自检门禁",
        epilog="测试口径：0=通过 / 1=失败 / 2=环境不适用（必须显式、必须计入统计）")
    parser.add_argument("plugins", nargs="*", help="只检查这些插件（默认全部）")
    parser.add_argument("--tests", action="store_true", help="额外运行交付测试并按统一口径判定")
    parser.add_argument("--list-files", action="store_true", help="只列出纳入检查的文件后退出")
    args = parser.parse_args(list(argv))

    try:
        targets = shipped_files(args.plugins)
    except RuntimeError as exc:
        print(f"交付文件收集失败：{exc}", file=sys.stderr)
        return 2
    if not targets:
        print("没有匹配到交付文件", file=sys.stderr)
        return 2

    if args.tests:
        # 子目录里的测试（如 plugins/<name>/tests/）不属于最小同步集、不部署，但它们是
        # 交付物正确性的证据：漏跑等于门禁只覆盖一半（实测 root-output-guard 的 80 个
        # 用例因此长期不在门禁内）。这里显式并入，按与根目录测试相同的口径判定；
        # coverage_notes 已排除 dev-tools / _archive / __pycache__。
        extra = [REPO / rel for rel in coverage_notes(args.plugins)]
        if extra:
            targets = sorted(set(targets) | set(extra))

    if args.list_files:
        for path in targets:
            print(path.relative_to(REPO).as_posix())
        print(f"\n合计 {len(targets)} 个")
        return 0

    if shutil.which("ty") is None or shutil.which("pyright") is None:
        print("缺少检查器：需要 ty 与 pyright 都在 PATH 上", file=sys.stderr)
        return 2
    try:
        workspace, venv = resolve_active_environment()
    except EnvError as exc:
        print(f"环境判定失败：{exc}", file=sys.stderr)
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

    print(f"检查环境: workspace={workspace}")
    print(f"          venv={venv}")
    print(f"交付文件: {len(targets)} 个")
    for plugin, files in _group_by_plugin(targets).items():
        plugin_dir = PLUGINS / plugin
        outside_root = [p for p in files if plugin_dir.is_dir() and p.parent != plugin_dir]
        suffix = f"（其中非根目录模块 {len(outside_root)}）" if outside_root else ""
        print(f"  {plugin:<24} {len(files):>2} 个{suffix}")
    for note in coverage_notes(args.plugins):
        print(f"  注意: {note} 在子目录，不在最小同步集内（跑法见该插件 README，不静默漏检）")
    print()

    # ty 从 cwd 向上找 ty.toml —— 因此以 .selfcheck 为 cwd 运行，检查目标传绝对路径。
    ty_rc, ty_out = run(["ty", "check", *(str(p) for p in targets)], cwd=ty_toml.parent)
    py_rc, py_out = run(["pyright", "--project", str(pyright_cfg), *(str(p) for p in targets)])

    ty_diagnostics = parse_ty(ty_out)
    py_diagnostics = parse_pyright(py_out)
    blind: list[tuple[Diagnostic, str]] = []
    real: list[Diagnostic] = []
    for diag in [*ty_diagnostics, *py_diagnostics]:
        reason = known_blind_spot(diag)
        if reason is None:
            real.append(diag)
        else:
            blind.append((diag, reason))

    print("=== ty ===")
    print("\n".join(d.render() for d in ty_diagnostics) if ty_diagnostics else "  无诊断")
    print(f"  ty 退出码={ty_rc}，诊断 {len(ty_diagnostics)} 条")
    print("=== pyright ===")
    print("\n".join(d.render() for d in py_diagnostics) if py_diagnostics else "  无诊断")
    print(f"  pyright 退出码={py_rc}，诊断 {len(py_diagnostics)} 条")
    if blind:
        print("\n=== 已知盲区（诊断保留、计数单列，不计入失败）===")
        for index, (diag, reason) in enumerate(blind, start=1):
            print(f"{index}. {diag.location()}")
            print(f"   {diag.message}")
            print(f"   定性: {reason}")

    if not ty_toml.is_file() or not pyright_cfg.is_file():  # 配置没落地就别宣称通过
        print("临时配置写入异常，本次结果不可信", file=sys.stderr)
        return 2
    # 检查器**自己崩了**不等于代码干净：只看诊断行会在这种时候输出"全部干净"的
    # 假绿灯。实测本机版本退出码语义：ty 干净=0 / 有诊断=1 / 配置或文件错=2；
    # pyright 干净或仅 warning=0 / 有 error=1 / 配置读不到=3。故用 not in (0,1) 判
    # 不可信，比写死某个值稳。
    fatal: list[str] = []
    if ty_rc not in (0, 1):
        fatal.append(f"ty 退出码={ty_rc}（只接受 0=无诊断 / 1=有诊断）")
    if py_rc not in (0, 1):
        fatal.append(f"pyright 退出码={py_rc}（只接受 0=无诊断 / 1=有诊断）")
    # 交叉校验：退出码说"有诊断"、我却一行都没解析出来，说明输出格式变了（检查器
    # 升级常见）。这时候**不能**顺着判成"全部干净"——那是最坏的一种假绿灯。
    if ty_rc == 1 and not ty_diagnostics:
        fatal.append("ty 退出码=1 但未解析到任何诊断行（输出格式可能已变化）")
    if py_rc == 1 and not py_diagnostics:
        fatal.append("pyright 退出码=1 但未解析到任何诊断行（输出格式可能已变化）")
    if ty_rc == 0 and any(d.severity == "error" for d in ty_diagnostics):
        fatal.append("ty 退出码=0 却解析到 error 级诊断（退出码与输出不一致）")
    if py_rc == 0 and any(d.severity == "error" for d in py_diagnostics):
        fatal.append("pyright 退出码=0 却解析到 error 级诊断（退出码与输出不一致）")
    # 位置是硬要求：诊断全都没有 `-->` 行，说明解析没跟上输出格式，结果不可信。
    if (ty_diagnostics or py_diagnostics) and not any(
            d.has_location for d in [*ty_diagnostics, *py_diagnostics]):
        fatal.append("所有诊断都缺少文件位置（`--> path:line:col` 解析失败，输出格式可能已变化）")
    if fatal:
        print("\n检查器未能正常完成，本次结果不可信：" + "；".join(fatal), file=sys.stderr)
        print("--- ty 原始输出尾部 ---\n" + ty_out[-1200:], file=sys.stderr)
        print("--- pyright 原始输出尾部 ---\n" + py_out[-1200:], file=sys.stderr)
        return 2

    static_rc = 1 if real else 0
    if real:
        verdict = "未通过"
    elif blind:
        verdict = "通过（仅剩已标记的已知盲区）"
    else:
        verdict = "交付文件全部干净"
    print(f"\n静态检查结论: {verdict}"
          f"（真诊断 {len(real)} 条 / 已知盲区 {len(blind)} 条）")
    if real:
        print("  真诊断必须处理；已知盲区不会替它兜底。", file=sys.stderr)

    tests_rc = 0
    if args.tests:
        try:
            python_exe = _python_exe(venv)
        except EnvError as exc:
            print(f"测试环境判定失败：{exc}", file=sys.stderr)
            # 静态检查已经判失败时，1 比 2 更准确（有确凿的代码问题，不是"下不了结论"）。
            return 1 if static_rc == 1 else 2
        print("\n=== 测试（--tests）===")
        outcomes = run_tests(targets, python_exe)
        for outcome in outcomes:
            relative = outcome.path.relative_to(REPO).as_posix()
            detail = f"  {outcome.detail}" if outcome.detail else ""
            print(f"{outcome.status:<9} {relative:<58} {outcome.seconds:6.1f}s{detail}")
        counts = {status: 0 for status in ("PASS", "FAIL", "SKIP", "VIOLATION")}
        for outcome in outcomes:
            counts[outcome.status] += 1
        print(f"文件统计: PASS {counts['PASS']} / SKIP {counts['SKIP']} / "
              f"FAIL {counts['FAIL']} / 口径违规 {counts['VIOLATION']}")
        if counts["FAIL"] or counts["VIOLATION"]:
            tests_rc = 1
        elif counts["PASS"] == 0:
            # 一个文件都没真跑（全 SKIP 或无测试文件）：不能算绿。
            tests_rc = 2
            print("没有任何测试真正执行（全 SKIP 或无测试文件），本次测试门禁不给绿灯",
                  file=sys.stderr)
    else:
        print("\n测试未包含在静态检查内：python selfcheck.py --tests"
              "（口径：0=通过 / 1=失败 / 2=不适用，SKIP 必须显式且计入统计）")

    # 退出码优先级：1（有失败）> 2（下不了结论）> 0。不能用 max()——max 会把"测试环境
    # 不适用"盖过静态检查的真失败，让人以为是环境问题而不是代码问题。
    if static_rc == 1 or tests_rc == 1:
        return 1
    if static_rc == 2 or tests_rc == 2:
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
