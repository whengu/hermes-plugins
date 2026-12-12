"""agent-core-rules — 把 rules/.hermes.md 完整注入 system prompt，与工作目录无关。

唯一规则源：D:\\myagent\\workspace\\rules\\.hermes.md
  规则文件已从 workspace 根移到这里，cwd 自动发现机制因此找不到它；
  本插件是唯一的注入路径，主 Agent 和子 Agent 拿到同一份内容，不分叉、不重复。

  子 Agent 构造时 skip_soul=True、skip_context_files=True，只靠父 Agent 传的
  workspace_path 加载 .hermes.md；一旦工作目录不是规则所在目录就完全失守。
  本插件消除这个路径依赖。

注入点：system prompt（不是 user message），每会话渲染一次并冻结，无每轮重复成本。
内容不做任何压缩或截断。

按 profile 决定是否注入（profile gate）：
  规则是 per-profile 的——default 与 worker profile 的规则不同，不可复用。插件不再
  假定"任何 profile 都注入同一份规则"，而是读内核在 session_info 里给的 profile_name
  （内核优先用 agent 自己的 home 推导，比插件读环境变量可靠），再查 RULES_BY_PROFILE
  （查表大小写不敏感：Windows 上 profiles/Default 与 profiles/default 是同一份 profile）：
    - 命中          → 注入该 profile 自己的规则文件；
    - 未命中        → 返回空串。内核对空串是干净跳过（不打 warning），语义即"该 profile
                      明确不参与"，不是故障；
    - profile 不可信 → 注入失效通知。绝不猜一个默认值注入：把 A profile 的规则灌进
                      B profile，比这一轮没有规则更糟。
  因此本插件部署到任何 profile 都是安全的，注入与否由运行时判定，不依赖部署时的人工
  纪律（映射表写在代码里，各部署副本逐字节相同）。

  **真 fail-closed：不能只信 profile_name 那个字符串。** 内核 agent/system_prompt.py 的
  _active_profile_name 在判不出身份时会**回落 "default"**，而 default 恰好是唯一被映射
  的 profile——只信字符串，worker 会话就会静默拿到 default 规则。插件因此在本进程内
  包装 agent.system_prompt._plugin_session_info：先调用原函数拿到内核自己的 session_info，
  再用内核同一套依据（_agent_home + get_default_hermes_root + profiles 目录结构）独立
  推导一次；只有"home 存在、推导成功、且与内核报告的值一致"才写 profile_resolved=True，
  其余一律 False。section 回调只认 True：
    - True  → 按上面的映射表注入 / skip；
    - False → 不读任何规则文件，注入显式失效通知（要求 agent 立即告知用户）。
  包装只新增 profile_resolved 一个键，原有键值原样保留；内核唯一的消费方
  （_frozen_plugin_prompt_sections → render_system_prompt_sections）只读不写。

  **退化路径（绝不静默）**：内核符号缺失/改名、插件跑在 plugin host 子进程里导致包装
  影响不到主进程时，接管失败；插件记 WARNING 并退化到"只信 profile_name"的旧行为。
  这条退化路径无法防守内核回落 default，是已知残余边界：日志里必须看得见退化原因，
  成功接管时记 INFO。不要把它说成"已守住"。

附带的目录卫生检查：
  内核的 cwd 自动发现机制会读这些文件（名单镜像 agent/prompt_builder.py 的
  _CONTEXT_FILE_CANDIDATES）：.hermes.md/HERMES.md（cwd 起向上走到 git root）、
  AGENTS.override.md/AGENTS.md/agents.md（git root→cwd 逐层）、CLAUDE.md/claude.md、
  .cursorrules 与 .cursor/rules/*.mdc（仅 cwd）。它们一旦落在本次会话 cwd 的可发现
  范围内，就会与本插件注入重复、甚至互相覆盖（AGENTS.override.md 的优先级还在
  AGENTS.md 之上）。插件检测到就向提示词注入告警，要求 agent 必须告知用户处理，不准
  沉默；其中"被发现的正是本插件要注入的那份规则文件"单列一条——那是唯一会造成
  规则双份的组合。

失败处理（四条路，绝不允许沉默）：
  1. 规则文件读不到、为空、非 UTF-8、含保留标记、超单节上限、超容器总量 → 注入失效通知，
     要求 agent 立即停手报告用户。不提供任何替代规则：残缺规则比没有规则更危险。
  2. section 注册失败 → 改注册一个极小的失效通知 section（进 system prompt、
     每会话一次、无每轮成本）；再不行才退到 pre_llm_call 每轮推送。
  3. 所有通道都失败 → 记录 ERROR。此时 register() 仍不抛异常：抛异常会让内核
     dispose 掉本插件已注册的兜底通道（plugins_loader 的失败路径会清空该插件的
     全部 registration），等于把最后的告警手段一起销毁。
  4. 内核渲染阶段有三条独立的静默丢弃判定，都只写日志、不告诉用户：
       a) ``len(text) > section.max_chars``（比的是 section 自己的声明值）
       b) 容器总字符 > ``MAX_SYSTEM_PROMPT_SECTIONS_TOTAL_CHARS``
       c) 回调抛任何异常 → 整段跳过（``plugins_dispatch._render_prompt_section_text``）
     a/b 由 _load_rules 返回前按运行中内核的实际值自查；c 由 _load_rules 外层兜底
     （try/except Exception → 失效通知）堵死——本插件的全部价值是不沉默，不能靠逐条
     枚举异常类型，漏一个就是一条静默失效路径。

预算必须向运行中的内核查询（``_kernel_limits``），不能用自己的常量：本机源码
放宽过（单节 1_000_000、总量 4_000_000，原始值 4_000 / 8_000），但运行时加载的
可能是安装快照里的旧代码。规则文件会持续增长，**字符数现值请现查**
（``python -c "from pathlib import Path;print(len(Path(r'D:/myagent/workspace/rules/.hermes.md').read_text(encoding='utf-8')))"``）：
只要"规则正文 + 容器开销"超过当时内核的总量上限，就会整段被丢——只放宽单节上限并不够，
所以两条判定都必须做。
"""

from __future__ import annotations

import importlib
import logging
import os
from collections.abc import Mapping
from functools import wraps
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

SECTION_ID = "agent-core-rules"

# profile → 规则文件。刻意写在代码里而不是 plugin.yaml：plugin.yaml 随部署复制到每个
# profile，把差异写那儿等于每份副本各自维护、迟早互相漂移；写代码里则所有部署副本
# 逐字节相同，行为差异完全由运行时检测到的 profile 决定。
# 只有列在这里的 profile 会被注入；未列出的 profile 返回空串（内核干净跳过），
# 这是"该 profile 明确不参与"，不是故障。新增 profile 需要显式加一行。
RULES_BY_PROFILE: dict[str, Path] = {
    "default": Path(r"D:\myagent\workspace\rules\.hermes.md"),
}
# 模块级常量：等同 default profile 的规则文件，保留给既有校验脚本引用。
RULES_PATH = RULES_BY_PROFILE["default"]

# 内核容器边界标记与包裹函数：总量判定算的是包裹后的长度，自查时必须用同一套符号。
#
# 一律用 importlib 动态导入，不写 import 语句，两个理由：
#   1. 本插件运行在 Hermes 进程内，`hermes_cli` 只在那个进程里可见；写成 import 语句
#      会让独立静态检查恒报"无法解析"，两条噪音会把真错误盖掉；
#   2. 延迟到调用期取用，读到的才是**运行中内核**的真实值（本机源码放宽过上限，
#      运行时加载的可能是安装快照里的旧代码——见 _kernel_limits 的说明）。
# 导入失败一律降级：标记留空、包裹函数原样返回、预算自查跳过。
_KERNEL_MODULE: Any = None
_KERNEL_RESOLVED = False


def _kernel_module() -> Any:
    """动态导入内核 `hermes_cli.plugins_dispatch`；失败返回 None 并告警一次。"""
    global _KERNEL_MODULE, _KERNEL_RESOLVED
    if not _KERNEL_RESOLVED:
        _KERNEL_RESOLVED = True
        try:
            _KERNEL_MODULE = importlib.import_module("hermes_cli.plugins_dispatch")
        except Exception as exc:  # pragma: no cover - 内核结构变动时降级
            logger.warning(
                "agent-core-rules: 无法导入 hermes_cli.plugins_dispatch，"
                "总量自查将跳过: %s: %s", type(exc).__name__, exc)
            _KERNEL_MODULE = None
    return _KERNEL_MODULE


def _kernel_marker(name: str) -> str:
    """取内核的容器边界标记字符串；取不到返回空串（与旧降级路径同语义）。"""
    module = _kernel_module()
    value = getattr(module, name, None) if module is not None else None
    return value if isinstance(value, str) else ""


def format_system_prompt_section(section_id: str, content: str) -> str:
    """用内核自己的包裹函数估算容器开销；拿不到时原样返回（与旧桩同语义）。"""
    module = _kernel_module()
    fn = getattr(module, "format_system_prompt_section", None) if module is not None else None
    if not callable(fn):
        return content
    return str(fn(section_id, content))


# ── cwd 自动发现文件（目录卫生检查） ────────────────────────────────────────────
# 名单镜像内核 agent/prompt_builder.py 的 _CONTEXT_FILE_CANDIDATES 四个 finder，
# 每项都注明内核对它的发现语义——上游加名字/改语义时必须同步，漏一个名字，守卫就对
# 该文件失明，而内核照旧加载它（重复注入、甚至压过插件注入的那一份）。
HERMES_MD_NAMES = (".hermes.md", "HERMES.md")                       # _hermes_md_candidates：cwd→git root 取最近一个
AGENTS_MD_NAMES = ("AGENTS.override.md", "AGENTS.md", "agents.md")  # _agents_md_candidates：git root→cwd 逐层
CLAUDE_MD_NAMES = ("CLAUDE.md", "claude.md")                        # _claude_md_candidates：仅 cwd
CURSOR_RULES_SUBDIR = Path(".cursor") / "rules"                     # _cursorrules_candidates：仅 cwd，*.mdc 全量
CURSORRULES_NAME = ".cursorrules"

# 没有可用 cwd 时的检查目录（旧行为：看 workspace 根）。
GUARD_DIR = Path(r"D:\myagent\workspace")

# section 的字符预算：规则文件必须完整注入，这里只作 sanity 上限，不参与截断。
# 注册时内核会校验 0 < max_chars <= MAX_SYSTEM_PROMPT_SECTION_CHARS，本地放宽到
# 1_000_000。规则文件会持续增长，字符数现值请现查（同模块 docstring 里的一行命令），
# 不要在这里写死某个快照值——快照一过期就会误导预算判断。
MAX_RULES_CHARS = 1_000_000

# 内核渲染时会在这些标记出现于正文时整段丢弃（防插件伪造持久化边界）。
RESERVED_MARKERS = ("<!-- hermes-plugin-sections:start -->", "<!-- hermes-plugin-sections:end -->")

# 失效通知走 section 时的独立预算。刻意压到 2000：内核默认上限是 4000，
# 一旦上游更新把本地放宽的上限冲掉，主 section 注册会失败，此时这条通知必须
# 仍能注册成功（否则只剩每轮 hook 的降级路）。
NOTICE_MAX_CHARS = 2_000


_FAILURE_HEADER = "## 🛑 核心规则注入失败（必须立即停止并通知用户）"
_CONFLICT_HEADER = "## ⚠ 规则文件冲突（必须立即处理）"
_DOUBLE_NOTE = "，与插件注入的是同一份文件 → 规则会被注入两遍"


def _source_header(rules_path: Path) -> str:
    """规则正文前的一行来源说明：告诉 agent 这些条文出自哪个文件。

    只写一行，不重复规则内容，避免与正文混淆。agent 需要核对或改规则时，
    凭这一行就能定位文件；也让它明白这是项目规则、不是系统内置提示词。

    路径必须由调用方把**本次实际读取的那一个**传进来：写死常量会在多 profile
    下谎报来源，agent 与用户都会照着错路径去核对规则。
    """
    return (
        f"> 以下规则来自项目规则文件：`{rules_path}`"
        "（由 agent-core-rules 插件注入，内容与文件逐字一致，未压缩、未截断）"
    )



def _failure_notice(kind: str, reason: str, rules_path: Path | None = None) -> str:
    """注入失败时的正文：只报告故障，不给任何替代规则。

    ``kind`` 区分故障来源，让用户能判断该修什么：
      - "规则文件不可用"：文件缺失/为空/无权限
      - "插件注册失败"：核心拒绝了 section 注册，规则完全没进 prompt
      - "profile 无法识别"：拿不到本次会话属于哪个 profile，拒绝猜测该注入哪份规则
    ``rules_path`` 为本次真正要读的文件；为 None 表示连该读哪份都无法确定，
    此时如实写明"未确定"，不准印一个默认路径误导用户。
    """
    shown = f"`{rules_path}`" if rules_path is not None else "未确定（profile 无法识别，未读取任何文件）"
    return "\n".join([
        _FAILURE_HEADER,
        "",
        f"故障类型：{kind}",
        f"规则文件：{shown}",
        f"失败原因：{reason}",
        "",
        "**当前没有任何项目规则生效。**",
        "",
        "**你必须立即（本轮回复的第一句话）告知用户规则注入失败，说明故障类型、原因和上面的路径，"
        "然后停手等用户处理。不准继续常规工作，不准假装规则正常，"
        "不准自行创建、恢复或猜测规则内容。**",
    ])


def _exists(path: Path) -> bool:
    try:
        return path.exists()
    except OSError:
        return False


def _is_file(path: Path) -> bool:
    try:
        return path.is_file()
    except OSError:
        return False


def _find_git_root(start: Path) -> Path | None:
    """最近的含 ``.git`` 的目录（含 start 自身），没有则 None。镜像内核 _find_git_root。"""
    current = start.resolve()
    return next((p for p in (current, *current.parents) if _exists(p / ".git")), None)


def _hermes_md_search_dirs(base: Path) -> list[Path]:
    """内核 _find_hermes_md 的搜索链：cwd 起向上，止于 git root（含）；无 git root 只看 cwd。

    内核注释写明"无 git root 时只看 cwd"：向上走会捡到 /tmp、$HOME 里的野文件。
    """
    current = base.resolve()
    root = _find_git_root(current)
    if root is None:
        return [current]
    chain = [current, *current.parents]
    return chain[: chain.index(root) + 1] if root in chain else [current]


def _agents_md_search_dirs(base: Path) -> list[Path]:
    """内核 _agents_md_directory_chain：git root→cwd 逐层（深者优先）；无 git root 只看 cwd。"""
    current = base.resolve()
    root = _find_git_root(current)
    if root is None or root == current or not current.is_relative_to(root):
        return [current]
    parts = current.relative_to(root).parts
    return [root] + [root.joinpath(*parts[: i + 1]) for i in range(len(parts))]


def _existing_named(directory: Path, names: tuple[str, ...]) -> list[Path]:
    """该目录下存在的候选文件名。取存在的全部而非只取第一个：

    内核是"第一个**非空**的生效"，空文件会被跳过继续找下一个。守卫拿不到内容时按
    超集上报——漏报会让冲突悄悄生效，多报只是多提一句用户看得见的文件名。
    """
    return [directory / name for name in names if _is_file(directory / name)]


def _discover_conflicts(base: Path) -> list[Path]:
    """按内核发现语义列出会被自动加载的文件（同一文件只列一次，Windows 大小写等价）。"""
    candidates: list[Path] = []
    for directory in _hermes_md_search_dirs(base):
        hits = _existing_named(directory, HERMES_MD_NAMES)
        if hits:
            candidates.append(hits[0])  # 内核只取最近的这一个，找到即止
            break
    for directory in _agents_md_search_dirs(base):
        candidates.extend(_existing_named(directory, AGENTS_MD_NAMES))
    candidates.extend(_existing_named(base, CLAUDE_MD_NAMES))
    if _is_file(base / CURSORRULES_NAME):
        candidates.append(base / CURSORRULES_NAME)
    rules_dir = base / CURSOR_RULES_SUBDIR
    try:
        if rules_dir.is_dir():
            candidates.extend(sorted(rules_dir.glob("*.mdc")))
    except OSError as exc:
        logger.warning("agent-core-rules: 无法枚举 %s: %s: %s", rules_dir, type(exc).__name__, exc)
    # Windows 文件系统大小写不敏感：AGENTS.md 与 agents.md 是同一个文件，按 normcase 去重。
    seen: set[str] = set()
    unique: list[Path] = []
    for path in candidates:
        key = os.path.normcase(str(path))
        if key not in seen:
            seen.add(key)
            unique.append(path)
    return unique


def _session_cwd(session_info: object) -> Path | None:
    """取 ``session_info["cwd"]``（内核给的本次会话工作目录）；缺失/非绝对路径返回 None。

    内核的自动发现逻辑以 cwd 为基准（.hermes.md 从 cwd 向上到 git root，AGENTS.md 走
    git root→cwd，CLAUDE.md/.cursorrules 只看 cwd），守卫必须看同一个目录，否则
    "另一个 cwd 下的残留文件"永远查不到。
    """
    raw = session_info.get("cwd") if isinstance(session_info, Mapping) else None
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        path = Path(raw.strip())
    except (OSError, ValueError):
        return None
    return path if path.is_absolute() else None


def _conflict_warning(rules_path: Path, cwd: Path | None = None) -> str:
    """cwd 可发现范围内出现会被内核自动加载的文件时返回告警正文，否则返回空串。

    检查基准是本次会话的 cwd（内核以 cwd 为基准），缺 cwd 时回落 GUARD_DIR。
    另单列一条：被发现的文件正是本插件要注入的那份规则文件——那是唯一会造成
    "规则双份"的组合（cwd 落在规则目录时必然发生）。

    本函数只做守卫，**失败不得影响规则注入**：目录枚举出问题就记 warning 返回空串，
    绝不能把异常抛给 _load_rules 的外层兜底（那会把"规则完整"变成"规则全无"）。
    """
    base = cwd if isinstance(cwd, Path) else GUARD_DIR
    try:
        if not base.is_dir():
            base = GUARD_DIR
    except OSError:
        base = GUARD_DIR
    try:
        conflicts = _discover_conflicts(base)
    except Exception as exc:  # noqa: BLE001 - 守卫失败降级，规则注入继续
        logger.warning(
            "agent-core-rules: 目录卫生检查失败（不影响规则注入）: %s: %s",
            type(exc).__name__, exc)
        return ""

    rules_key = os.path.normcase(str(rules_path))
    found: list[str] = []
    for path in conflicts:
        try:
            size = path.stat().st_size
        except OSError as exc:
            # 无法判定状态本身就是异常：打印并按冲突上报，不静默跳过。
            logger.warning("agent-core-rules: 检查 %s 失败: %s: %s", path, type(exc).__name__, exc)
            found.append(f"{path}（无法读取文件属性：{type(exc).__name__}）")
            continue
        same = os.path.normcase(str(path)) == rules_key
        logger.warning(
            "agent-core-rules: cwd 自动发现文件 %s（%d 字节）会与本插件重复注入%s",
            path, size, _DOUBLE_NOTE if same else "")
        found.append(f"{path}（{size} 字节{_DOUBLE_NOTE if same else ''}）")

    if not found:
        return ""
    return "\n".join([
        _CONFLICT_HEADER,
        "",
        f"以下文件在本次会话工作目录 `{base}` 的可发现范围内，会被 Hermes 的 cwd 自动发现机制加载，"
        "与插件注入的规则重复或互相覆盖：",
        "",
        *(f"- {item}" for item in found),
        "",
        f"规则文件的唯一合法位置是 `{rules_path}`。",
        "",
        "**你必须立即告知用户这件事，并要求用户决定如何处理这些文件"
        "（删除，或先合并进规则文件再删除）。"
        "在用户明确指示前，不得自行删除、移动或改写它们。**",
    ])


def _kernel_limits() -> tuple[int, int] | None:
    """读取运行中内核真正生效的两个预算；读不到返回 None。

    返回 ``(单节上限, 总量上限)``。

    必须查内核而不是用自己的常量：本机源码放宽过，但运行时加载的可能是安装快照
    里的旧代码（实测单节 4000、总量 8000）。注册能过、渲染阶段却被内核整段丢弃，
    规则一条都进不了 prompt，用户还什么都看不到。

    注意内核有两条独立的丢弃判定，缺一不可：
      - ``_render_prompt_section_text``：``len(text) > section.max_chars``
        （比的是 section 自己的声明，不是全局单节上限）
      - ``render_system_prompt_sections``：容器总字符 > 总量上限
    """
    try:
        module = _kernel_module()
        if module is None:
            return None
        return int(module.MAX_SYSTEM_PROMPT_SECTION_CHARS), int(module.MAX_SYSTEM_PROMPT_SECTIONS_TOTAL_CHARS)
    except Exception as exc:
        logger.warning(
            "agent-core-rules: 无法读取内核 section 预算，跳过预算自查: %s: %s",
            type(exc).__name__, exc)
        return None


def _rules_for_profile(profile: str) -> tuple[str, Path] | None:
    """在映射表里查 profile，返回 ``(映射表里登记的原始键, 规则文件)``；不命中返回 None。

    查表大小写不敏感：Windows 文件系统不分大小写，``profiles\\Default`` 与
    ``profiles\\default`` 是同一份 profile，而 dict 查表是大小写敏感的——不归一就会
    静默走 skip（"这个 profile 不参与"），用户以为规则在注入，实际一条没有。

    每次都按调用期遍历活表，不预建 casefold 索引：映射表是模块级可变对象（测试与
    运维会临时注入条目），预建索引会读到过期内容。
    """
    folded = profile.casefold()
    for name, path in RULES_BY_PROFILE.items():
        if name.casefold() == folded:
            return name, path
    return None


# ── profile 身份校验（真 fail-closed） ──────────────────────────────────────────
# 内核 _active_profile_name 在判不出身份时回落 "default"，而 default 恰好是唯一被映射的
# profile：只信 session_info["profile_name"]，worker 会话就会静默拿到 default 规则。
# 插件因此在本进程内包装 agent.system_prompt._plugin_session_info，用内核同一套依据
# 再推导一次，只有能证明"真 default"或"profiles/<name>"时才认。
#
# 消费面核查（内核 v0.23.0）：_plugin_session_info 的唯一生产调用点是
# agent/system_prompt._frozen_plugin_prompt_sections；它把 dict 交给
# hermes_cli.plugins_dispatch.render_system_prompt_sections，后者复制成 MappingProxyType
# 再逐个 section 回调，全部只读。本包装只新增 profile_resolved 一个键，原有键值原样保留
# （单元测试锁定）。
#
# 残余边界：_agent_home 是内核对"agent 自己的 home"的最佳依据。若未来内核在 gateway
# 多路复用场景把共享的 launch state.db 当成 profile home（ContextVar 丢失时），本插件会
# 与内核被同一个错误依据骗过——插件侧没有额外可信信号，不能靠猜补。这里保证的是：
# 内核给不出 home、或 home 无法推出 profile 时，绝不放行。
_WRAPPER_MARKER = "_agent_core_rules_profile_wrapper"
_PATCH_HOST_ENV = "HERMES_PLUGIN_HOST_PROCESS"
_PROFILE_PATCH_ATTEMPTED = False
_PROFILE_PATCH_ACTIVE = False
_PROFILE_PATCH_DETAIL = "未尝试接管（插件尚未 register）"


def _default_hermes_root() -> Path:
    """运行中内核的默认 home 根目录。

    必须调用期导入并现场求值：HERMES_HOME 会被 profile 绑定改变，缓存一份路径会在
    切换 profile 后指错根目录。
    """
    from hermes_constants import get_default_hermes_root
    return Path(get_default_hermes_root())


def _profile_from_agent_home(home: object, default_root: Path | None = None) -> str | None:
    """从 agent 自己的 home 推导 profile 名；推不出（不可信）返回 None。

    内核 ``_profile_name_for_home`` 把三种情况都折叠成 ``"default"``：
      1. home 就是默认根目录（真 default）；
      2. home 不在 ``<root>/profiles`` 下（无法判定）；
      3. resolve / relative_to 抛异常（无法判定）。
    只有第 1 种是可信的 default；后两种必须返回 None，否则"内核回落 default"就会被
    当成真 default 放行——这正是本插件要堵的洞。

    ``default_root`` 仅供测试注入；生产路径必须让 ``get_default_hermes_root()`` 现场
    解析（HERMES_HOME 会被 profile 绑定改变，不能缓存）。
    """
    if not isinstance(home, Path):
        return None
    try:
        root = (default_root if default_root is not None else _default_hermes_root()).resolve()
        current = home.resolve()
        profiles = (root / "profiles").resolve()
    except Exception as exc:  # noqa: BLE001 - 无法解析就是不可信，必须 fail-closed
        logger.warning(
            "agent-core-rules: 无法解析 profile home（%r）: %s: %s；按不可信处理",
            home, type(exc).__name__, exc)
        return None
    try:
        rel = current.relative_to(profiles)
    except ValueError:
        rel = None
    if rel is not None and rel.parts:
        return rel.parts[0]
    if current == root:
        return "default"
    return None


def _make_profile_session_info_wrapper(
    original: Any,
    agent_home: Any,
    profile_for_home: Any,
    default_root: Path | None = None,
) -> Any:
    """构造 ``_plugin_session_info`` 包装：只加 ``profile_resolved``，绝不改原字段。

    - 原函数抛异常/返回非 Mapping：返回最小 dict（profile_resolved=False），不把异常
      抛给内核（内核会整段丢弃全部 plugin section，连失效通知一起消失）；
    - ``_agent_home(agent)`` 为 None：内核只能回落到 ambient（启动 profile），无法验证，
      判 False；
    - home 既不是默认根目录也不在 profiles 下：内核会回落 "default"，判 False；
    - 独立推导与内核报告值/_profile_name_for_home 不一致：判 False。
    """
    @wraps(original)
    def _wrapper(agent: Any) -> dict[str, Any]:
        try:
            info = original(agent)
            if not isinstance(info, Mapping):
                raise TypeError(f"原函数返回 {type(info).__name__}，不是 Mapping")
            payload = dict(info)
        except Exception as exc:  # noqa: BLE001 - 包装自己绝不能抛给内核
            logger.error(
                "agent-core-rules: 内核 _plugin_session_info 调用失败: %s: %s；"
                "按 profile 不可信处理，本会话不注入任何规则", type(exc).__name__, exc)
            return {"profile_name": "", "cwd": "", "profile_resolved": False}

        raw = payload.get("profile_name")
        reported = raw.strip() if isinstance(raw, str) else ""
        resolved = False
        home: object = None
        try:
            home = agent_home(agent)
            if home is None:
                logger.warning(
                    "agent-core-rules: _agent_home(agent) 为 None：内核只能回落到 ambient "
                    "profile（启动 profile），无法验证当前会话身份；profile_resolved=False")
            else:
                derived = _profile_from_agent_home(home, default_root)
                kernel_derived = profile_for_home(home)
                if derived is None:
                    logger.warning(
                        "agent-core-rules: agent home 既不是默认根目录也不在 profiles 下"
                        "（%r）；内核会回落 'default'，插件拒绝把它当成真 default", home)
                elif not reported or derived.casefold() != reported.casefold():
                    logger.warning(
                        "agent-core-rules: 内核报告 profile_name=%r，独立推导为 %r，二者不一致；"
                        "profile_resolved=False", reported, derived)
                elif not isinstance(kernel_derived, str) or kernel_derived.casefold() != derived.casefold():
                    logger.warning(
                        "agent-core-rules: _profile_name_for_home 返回 %r，独立推导为 %r，"
                        "二者不一致；profile_resolved=False", kernel_derived, derived)
                else:
                    resolved = True
        except Exception as exc:  # noqa: BLE001 - 判定失败就是不可信
            logger.warning(
                "agent-core-rules: 校验 profile 身份时异常: %s: %s；profile_resolved=False",
                type(exc).__name__, exc)
            resolved = False

        if resolved:
            logger.info(
                "agent-core-rules: profile 身份已验证（profile_name=%r, home=%r）",
                reported, home)
        payload["profile_resolved"] = resolved
        return payload

    setattr(_wrapper, _WRAPPER_MARKER, True)
    setattr(_wrapper, "_agent_core_rules_original", original)
    return _wrapper


def _install_profile_resolution_patch() -> tuple[bool, str]:
    """尝试接管内核 ``_plugin_session_info``；返回 ``(是否成功, 说明)``。

    失败一律 WARNING 并保持旧行为（只信 profile_name），绝不静默：退化模式防守不了
    "内核回落 default"，必须让日志能看出插件没有真正 fail-closed。
    """
    global _PROFILE_PATCH_ATTEMPTED, _PROFILE_PATCH_ACTIVE, _PROFILE_PATCH_DETAIL
    if _PROFILE_PATCH_ATTEMPTED:
        return _PROFILE_PATCH_ACTIVE, _PROFILE_PATCH_DETAIL
    _PROFILE_PATCH_ATTEMPTED = True

    if os.environ.get(_PATCH_HOST_ENV) == "1":
        _PROFILE_PATCH_DETAIL = (
            f"插件运行在 plugin host 子进程（{_PATCH_HOST_ENV}=1），"
            "包装主进程的 _plugin_session_info 不会生效")
        logger.warning(
            "agent-core-rules: %s；退化到只信 profile_name 的旧行为，"
            "无法识别内核回落 default", _PROFILE_PATCH_DETAIL)
        return False, _PROFILE_PATCH_DETAIL

    try:
        module = importlib.import_module("agent.system_prompt")
    except Exception as exc:  # noqa: BLE001 - 内核结构变动时降级并告警
        _PROFILE_PATCH_DETAIL = (
            f"无法导入 agent.system_prompt（{type(exc).__name__}: {exc}）")
        logger.warning(
            "agent-core-rules: %s；退化到只信 profile_name 的旧行为，"
            "无法识别内核回落 default", _PROFILE_PATCH_DETAIL)
        return False, _PROFILE_PATCH_DETAIL

    original = getattr(module, "_plugin_session_info", None)
    agent_home = getattr(module, "_agent_home", None)
    profile_for_home = getattr(module, "_profile_name_for_home", None)
    missing = [name for name, value in (
        ("_plugin_session_info", original),
        ("_agent_home", agent_home),
        ("_profile_name_for_home", profile_for_home),
    ) if not callable(value)]
    if missing:
        _PROFILE_PATCH_DETAIL = f"内核 agent.system_prompt 缺少符号: {', '.join(missing)}"
        logger.warning(
            "agent-core-rules: %s；退化到只信 profile_name 的旧行为，"
            "无法识别内核回落 default", _PROFILE_PATCH_DETAIL)
        return False, _PROFILE_PATCH_DETAIL

    if getattr(original, _WRAPPER_MARKER, False):
        _PROFILE_PATCH_ACTIVE = True
        _PROFILE_PATCH_DETAIL = "已接管（重复 register，复用现有包装）"
        logger.info("agent-core-rules: %s", _PROFILE_PATCH_DETAIL)
        return True, _PROFILE_PATCH_DETAIL

    wrapper = _make_profile_session_info_wrapper(original, agent_home, profile_for_home)
    try:
        setattr(module, "_plugin_session_info", wrapper)
    except Exception as exc:  # noqa: BLE001 - 模块可能被冻结/代理，降级告警
        _PROFILE_PATCH_DETAIL = f"无法写回 agent.system_prompt: {type(exc).__name__}: {exc}"
        logger.warning(
            "agent-core-rules: %s；退化到只信 profile_name 的旧行为，"
            "无法识别内核回落 default", _PROFILE_PATCH_DETAIL)
        return False, _PROFILE_PATCH_DETAIL

    # 再读一次确认补丁真的落在渲染器读取的那个模块对象上（防止 setattr 被代理吞掉）。
    if getattr(module, "_plugin_session_info", None) is not wrapper:
        _PROFILE_PATCH_DETAIL = "写回后读取到的 _plugin_session_info 不是包装函数"
        logger.warning(
            "agent-core-rules: %s；退化到只信 profile_name 的旧行为", _PROFILE_PATCH_DETAIL)
        return False, _PROFILE_PATCH_DETAIL

    _PROFILE_PATCH_ACTIVE = True
    _PROFILE_PATCH_DETAIL = "已接管 agent.system_prompt._plugin_session_info"
    logger.info("agent-core-rules: %s（profile 判定改为 fail-closed）", _PROFILE_PATCH_DETAIL)
    return True, _PROFILE_PATCH_DETAIL


def _profile_gate(session_info: object) -> tuple[str, Path | None, str]:
    """按本次会话所属 profile 决定注入哪份规则文件。

    返回 ``(decision, rules_path, detail)``：
      - ``("inject", path, profile)``   注入该 profile 自己的规则；detail 是映射表里的规范键；
      - ``("skip", None, profile)``     不在映射表中：返回空串，内核干净跳过（非故障）；
      - ``("unknown", None, detail)``   profile 不可信/缺失：必须报失效，绝不猜默认值。

    只认 ``profile_resolved is True`` 的 session_info（由本插件包装内核
    ``_plugin_session_info`` 写入）。``False`` 表示"内核可能回落了 default，无法验证"，
    必须走失效通知；缺这个键且包装已安装，同样按不可信处理。只有接管失败（内核符号
    缺失/plugin host 隔离）时，才退化到旧行为：直接信 ``profile_name``，并由
    ``_install_profile_resolution_patch`` 记 WARNING。
    """
    if isinstance(session_info, Mapping):
        resolved = session_info.get("profile_resolved")
        raw = session_info.get("profile_name")
    else:
        resolved = None
        raw = None
    profile = raw.strip() if isinstance(raw, str) else ""

    if resolved is False:
        return "unknown", None, (
            "内核报告的 "
            + (f"profile_name='{profile}'" if profile else "profile_name 为空")
            + " 无法被独立验证（profile_resolved=False）：_agent_home 缺失，"
            "或该 home 既不是默认根目录也不在 profiles 下，或与内核推导结果不一致。"
            "内核判不出身份时会回落 'default'，回落值不能当成真 default")
    if resolved is not True and _PROFILE_PATCH_ACTIVE:
        return "unknown", None, (
            "session_info 缺少 profile_resolved 标记：本会话的 profile 身份未经插件校验。"
            "包装已安装却拿不到标记，说明内核的 session_info 构造路径与预期不符")

    if not profile:
        return "unknown", None, "session_info 未提供可用的 profile_name"
    hit = _rules_for_profile(profile)
    if hit is None:
        return "skip", None, f"profile '{profile}' 不在规则映射表中"
    return "inject", hit[1], hit[0]


def _build_rules_text(session_info=None) -> str:
    """组装注入正文：先过 profile gate，再拼「规则全文 + 冲突告警（如有）」。

    ``session_info`` 由核心传入（只读 session 元数据），本函数用其中的 ``profile_name``
    决定规则来源、``profile_resolved`` 决定该值是否可信（False/缺失时绝不读规则文件）、
    ``cwd`` 决定目录卫生检查基准；未列入映射表的 profile 返回空串（内核据此跳过本 section）。

    返回前按内核两条预算判定自查（单节 max_chars、容器总量），超了就把静默丢弃转成
    可见的失效通知——内核只写日志，用户看不到任何东西。第三条"回调抛异常即丢段"由
    外层 ``_load_rules`` 的 try/except 兜底。
    """
    decision, rules_path, detail = _profile_gate(session_info)
    if decision == "skip":
        logger.info("agent-core-rules: 本 profile 不参与规则注入（%s）", detail)
        return ""
    if decision == "unknown" or rules_path is None:
        logger.error(
            "agent-core-rules: 无法识别当前 profile（%s）；注入失效通知，拒绝猜测规则来源", detail)
        return _failure_notice(
            "profile 无法识别",
            f"{detail}。规则映射表当前为 {sorted(RULES_BY_PROFILE)}，"
            "把 A profile 的规则灌进 B profile 比这一轮没有规则更糟，因此不猜。")

    try:
        # 只去 BOM，不做 strip：strip 会吃掉文件首尾的空白（实测末尾换行），
        # 注入内容就与文件不再逐字一致。
        text = rules_path.read_text(encoding="utf-8").lstrip("\ufeff")
    except UnicodeError as exc:
        # 编码问题必须单列：read_text 遇到非 UTF-8 字节抛 UnicodeDecodeError，它继承
        # UnicodeError→ValueError，**与 OSError 无继承关系**——旧版只 catch OSError，
        # 异常一路穿到内核 plugins_dispatch._render_prompt_section_text，被当成
        # "插件回调出错"整段跳过：规则一条不进、连失效通知也一起消失，用户零感知。
        # Windows 上极易触发：PowerShell 的 `>` 重定向与记事本"Unicode"另存都写 UTF-16。
        logger.error(
            "agent-core-rules: 规则文件不是 UTF-8 编码 %s: %s: %s；已注入失效通知，无规则生效",
            rules_path, type(exc).__name__, exc)
        return _failure_notice(
            "规则文件不可用",
            f"{type(exc).__name__}: {exc}。文件不是 UTF-8 编码，"
            "请用 UTF-8 重新保存（PowerShell 的 `>` 重定向与记事本“Unicode”会写成 UTF-16）",
            rules_path)
    except OSError as exc:
        logger.error(
            "agent-core-rules: 规则文件读取失败 %s: %s: %s；已注入失效通知，无规则生效",
            rules_path, type(exc).__name__, exc)
        # 规则失效时不再叠加冲突告警：此时唯一该传达的是"规则没了"。
        return _failure_notice("规则文件不可用", f"{type(exc).__name__}: {exc}", rules_path)

    if not text.strip():
        logger.error("agent-core-rules: 规则文件为空 %s；已注入失效通知，无规则生效", rules_path)
        return _failure_notice("规则文件不可用", "文件存在但内容为空", rules_path)

    limits = _kernel_limits()
    per_section, total_budget = limits if limits else (MAX_RULES_CHARS, 0)

    # 判定一：section 自己的 max_chars（内核比的是这个，不是全局单节上限）。
    declared = min(MAX_RULES_CHARS, per_section) if limits else MAX_RULES_CHARS
    if len(text) > declared:
        logger.error(
            "agent-core-rules: 规则文件 %d 字符超过本 section 可声明的上限 %d；已注入失效通知",
            len(text), declared)
        return _failure_notice(
            "规则文件不可用",
            f"规则文件 {len(text)} 字符，超过运行中内核允许的 section 上限 {declared} 字符。"
            "内核会整段丢弃且不告知用户，因此这里直接报告故障。", rules_path)

    # 内核会丢弃含保留标记的 section（防伪造持久化边界）：同样提前拦下。
    hit = next((m for m in RESERVED_MARKERS if m in text), None)
    if hit is not None:
        logger.error(
            "agent-core-rules: 规则文件含内核保留标记 %s；已注入失效通知", hit)
        # 通知正文不能复述标记原文：那会让通知本身也含标记、被内核一并丢弃，
        # 用户就彻底看不到故障了。这里只描述位置。
        return _failure_notice(
            "规则文件不可用",
            f"规则文件第 {text[:text.index(hit)].count(chr(10)) + 1} 行含内核保留的"
            " `hermes-plugin-sections` 边界注释，内核会丢弃整个 section；"
            "请删除该行后重试", rules_path)

    warning = _conflict_warning(rules_path, _session_cwd(session_info))
    combined = f"{_source_header(rules_path)}\n\n{text}"
    if warning:
        combined = f"{combined}\n\n{warning}"

    # 判定二：容器总量。内核算的是 format_system_prompt_section 之后的长度，
    # 比正文本身大；用偏小的数字判定会误判"放得下"，然后被内核静默丢弃。
    if limits:
        need = (len(format_system_prompt_section(SECTION_ID, combined))
                + len(_kernel_marker("PLUGIN_SECTIONS_START"))
                + len(_kernel_marker("PLUGIN_SECTIONS_END")) + 2)
        if need > total_budget:
            logger.error(
                "agent-core-rules: 规则正文 %d 字符、容器总需 %d，超过内核总量上限 %d；已注入失效通知",
                len(combined), need, total_budget)
            return _failure_notice(
                "规则文件不可用",
                f"规则正文 {len(combined)} 字符，加上内核容器开销后共需 {need} 字符，"
                f"超过运行中内核的总量上限 {total_budget} 字符（超出 {need - total_budget}）。"
                "内核会整段丢弃且不告知用户，因此这里直接报告故障。", rules_path)

    if len(combined) > declared:
        logger.error(
            "agent-core-rules: 规则+告警共 %d 字符超过 section 上限 %d；已注入失效通知",
            len(combined), declared)
        return _failure_notice(
            "规则文件不可用",
            f"规则文件加冲突告警共 {len(combined)} 字符，超过运行中内核允许的 section 上限 {declared}",
            rules_path)
    return combined


def _load_rules(session_info=None) -> str:
    """section 的内容回调：``_build_rules_text`` 外面再套一层"绝不沉默"的兜底。

    内核 ``plugins_dispatch._render_prompt_section_text`` 对回调抛出的任何异常都只是
    ``logger.warning`` + 整段跳过：规则不进 prompt，用户零感知，连失效通知也一起消失。
    而"读规则文件"这条路上能抛的异常远不止 OSError/UnicodeError（自定义 Path 子类、
    编码声明、内存错误、上游改动……）。本插件的全部价值就是不沉默，因此不能靠逐条
    枚举异常类型——凡是 `_build_rules_text` 没料到的异常，一律转成可见失效通知。

    兜底自身也不许抛：``_failure_notice`` 只做字符串拼接，不碰文件系统。
    """
    try:
        return _build_rules_text(session_info)
    except Exception as exc:  # noqa: BLE001 - 兜底必须接住一切，否则内核静默丢段
        logger.error(
            "agent-core-rules: 组装规则正文时出现未预期异常: %s: %s；已注入失效通知，无规则生效",
            type(exc).__name__, exc)
        return _failure_notice(
            "规则文件不可用",
            f"未预期异常 {type(exc).__name__}: {exc}",
            _profile_path_hint(session_info))


def _profile_path_hint(session_info: object) -> Path | None:
    """兜底路径用：尽力给出本次本该读取的规则文件；拿不到就返回 None（通知写"未确定"）。

    只做纯内存查表，不碰文件系统：兜底函数自己抛异常就彻底没有告警通道了。
    """
    try:
        decision, rules_path, _detail = _profile_gate(session_info)
    except Exception:  # noqa: BLE001 - 兜底里的兜底
        return None
    return rules_path if decision == "inject" else None


def _raise_kernel_section_caps() -> None:
    """把内核的 section 预算放宽到能装下整份规则文件。

    上游的 4k 单节 / 8k 总量是按「小片段插件」定的；完整规则文件必然超限，而超限是
    **整段静默丢弃**（dispatch 里 ``continue`` + WARNING），用户的规则一条都进不了
    prompt。这里改运行时常量而不是改源码：升级只重建源码树与 install workspace，
    不会冲掉本插件。

    必须同时改两个模块，缺一即失效：
      - ``hermes_cli.plugins_dispatch``：渲染期总量判定直接用模块全局；
      - ``hermes_cli.plugins``：注册期校验与冻结快照恢复经 facade 取值，而 facade
        是 by-value 重导出，只改 dispatch 不会自动传过去。
    改完自检：任一读取点仍看到旧值就记 ERROR，不静默降级。
    """
    caps = (
        ("MAX_SYSTEM_PROMPT_SECTION_CHARS", 1_000_000),
        ("MAX_SYSTEM_PROMPT_SECTIONS_TOTAL_CHARS", 4_000_000),
    )
    modules: list[tuple[str, Any]] = []
    for module_name in ("hermes_cli.plugins_dispatch", "hermes_cli.plugins"):
        try:
            modules.append((module_name, importlib.import_module(module_name)))
        except Exception as exc:  # noqa: BLE001 - 降级必须留下可查的痕迹
            logger.error(
                "agent-core-rules: 无法导入 %s，section 预算无法放宽: %s: %s",
                module_name, type(exc).__name__, exc)
    for _, module in modules:
        for attr, value in caps:
            if hasattr(module, attr):
                setattr(module, attr, value)
    stale = [
        f"{module_name}.{attr}={getattr(module, attr, '?')}"
        for module_name, module in modules
        for attr, expected in caps
        if getattr(module, attr, None) != expected
    ]
    if stale:
        logger.error(
            "agent-core-rules: section 预算放宽未完全生效 → %s；规则仍可能被整段丢弃",
            ", ".join(stale))


def register(ctx) -> None:
    # 先把内核预算抬到能容纳完整规则文件，再算本 section 的声明值（下面按运行中上限
    # 夹紧），否则注册/渲染会按上游 4k/8k 把规则整段丢掉。
    _raise_kernel_section_caps()
    # 先接管内核的 session_info 构造：这是 profile 判定可信度的唯一来源。失败不阻断
    # section 注册（退化到旧行为并 WARNING），否则连规则/告警都没了。
    try:
        _install_profile_resolution_patch()
    except Exception as exc:  # noqa: BLE001 - 接管失败也必须保住 section 注册
        logger.error(
            "agent-core-rules: 接管 _plugin_session_info 时出现未预期异常: %s: %s；"
            "退化到只信 profile_name 的旧行为", type(exc).__name__, exc)
    # max_chars 必须显式给出：内核默认值远小于完整规则文件，超限会在渲染阶段
    # 被整段丢弃。取值按运行中内核允许的上限，避免旧内核里注册直接失败。
    limits = _kernel_limits()
    declared = max(1, min(MAX_RULES_CHARS, limits[0])) if limits else MAX_RULES_CHARS
    try:
        ctx.register_system_prompt_section(
            SECTION_ID, _load_rules, position="after_memory", max_chars=declared,
        )
        return
    except Exception as exc:
        logger.error(
            "agent-core-rules: 注册 system prompt section 失败: %s: %s；改走降级通道向用户报错",
            type(exc).__name__, exc)
        _register_fallback_notice(ctx, f"{type(exc).__name__}: {exc}")
        # 不 raise：抛异常会让内核 dispose 掉刚注册的降级通道（plugins_loader 的
        # 失败路径会清空该插件的全部 registration），告警随之消失。
        # 故障已通过 system prompt / hook 送达用户，加载流程保持成功即可。


def _register_fallback_notice(ctx, reason: str) -> None:
    """section 注册失败后的降级链，目标是"用户一定看得见"。

    顺序：
      1. 注册一个独立的微型 section（进 system prompt，每会话一次，无每轮成本）；
      2. 不行再退到 pre_llm_call（每轮注入 user message，有 token 成本，但必达）；
      3. 全失败则只记 ERROR——register() 不抛异常，否则内核的失败清理会把这
         两条降级通道一并 dispose。

    子 Agent 同样走 pre_llm_call（其 _persist_disabled 保持默认 False）。
    """
    notice = _failure_notice("插件注册失败", reason)

    def _fixed(_session_info=None) -> str:
        return notice

    # 降级通知 section 同样受内核单节上限约束：声明值必须 <= 内核允许值，
    # 否则在旧内核里这次注册也会被拒，通道彻底失效。
    limits = _kernel_limits()
    notice_declared = min(NOTICE_MAX_CHARS, limits[0]) if limits else NOTICE_MAX_CHARS
    if len(notice) > notice_declared:
        logger.error(
            "agent-core-rules: 失效通知正文 %d 字符超过可声明上限 %d，通知 section 无法注册",
            len(notice), notice_declared)

    try:
        ctx.register_system_prompt_section(
            f"{SECTION_ID}-notice", _fixed, position="after_memory",
            max_chars=max(1, notice_declared),
        )
        logger.warning("agent-core-rules: 已注册降级通知 section（规则本体未生效）")
        return
    except Exception as sec_exc:
        logger.error(
            "agent-core-rules: 降级通知 section 注册失败: %s: %s；改走 pre_llm_call",
            type(sec_exc).__name__, sec_exc)

    try:
        ctx.register_hook("pre_llm_call", lambda **_: {"context": notice})
        logger.warning("agent-core-rules: 已注册 pre_llm_call 兜底告警通道")
    except Exception as hook_exc:
        logger.error(
            "agent-core-rules: 兜底告警通道也注册失败: %s: %s；规则与告警均未生效，"
            "用户不会收到任何提示", type(hook_exc).__name__, hook_exc)
