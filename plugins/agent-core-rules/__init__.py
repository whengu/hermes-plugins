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
  （内核优先用 agent 自己的 home 推导，比插件读环境变量可靠），再查 RULES_BY_PROFILE：
    - 命中          → 注入该 profile 自己的规则文件；
    - 未命中        → 返回空串。内核对空串是干净跳过（不打 warning），语义即"该 profile
                      明确不参与"，不是故障；
    - profile 判不出 → 注入失效通知。绝不猜一个默认值注入：把 A profile 的规则灌进
                      B profile，比这一轮没有规则更糟。
  因此本插件部署到任何 profile 都是安全的，注入与否由运行时判定，不依赖部署时的人工
  纪律（映射表写在代码里，各部署副本逐字节相同）。

附带的目录卫生检查：
  workspace 根目录一旦出现 .hermes.md / HERMES.md / AGENTS.md / CLAUDE.md / .cursorrules，
  cwd 自动发现机制就会抢先加载它们，与本插件注入重复、甚至互相覆盖。
  插件检测到就向提示词注入告警，要求 agent 必须告知用户处理，不准沉默。

失败处理（四条路，绝不允许沉默）：
  1. 规则文件读不到、为空、含保留标记、超单节上限、超容器总量 → 注入失效通知，
     要求 agent 立即停手报告用户。不提供任何替代规则：残缺规则比没有规则更危险。
  2. section 注册失败 → 改注册一个极小的失效通知 section（进 system prompt、
     每会话一次、无每轮成本）；再不行才退到 pre_llm_call 每轮推送。
  3. 所有通道都失败 → 记录 ERROR。此时 register() 仍不抛异常：抛异常会让内核
     dispose 掉本插件已注册的兜底通道（plugins_loader 的失败路径会清空该插件的
     全部 registration），等于把最后的告警手段一起销毁。
  4. 内核渲染阶段有两条独立的静默丢弃判定，都只写日志、不告诉用户：
       a) ``len(text) > section.max_chars``（比的是 section 自己的声明值）
       b) 容器总字符 > ``MAX_SYSTEM_PROMPT_SECTIONS_TOTAL_CHARS``
     _load_rules 返回前按运行中内核的实际值自查这两条，把静默丢弃转成可见故障。

预算必须向运行中的内核查询（``_kernel_limits``），不能用自己的常量：本机源码
放宽过（单节 1_000_000、总量 4_000_000，原始值 4_000 / 8_000），但运行时加载的
可能是安装快照里的旧代码。实测规则文件 8048 字符 + 容器开销 153 = 8201，超过
原始总量上限 8000 达 201 字符——只放宽单节上限并不够。
"""

from __future__ import annotations

import importlib
import logging
from collections.abc import Mapping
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


# cwd 自动发现机制会读的文件名。这些文件只允许由本插件统一注入，
# 不允许散落在 workspace 根，否则会与插件注入重复。
CONFLICT_NAMES = (".hermes.md", "HERMES.md", "AGENTS.md", "CLAUDE.md", ".cursorrules")
GUARD_DIR = Path(r"D:\myagent\workspace")

# section 的字符预算：规则文件必须完整注入，这里只作 sanity 上限，不参与截断。
# 注册时内核会校验 0 < max_chars <= MAX_SYSTEM_PROMPT_SECTION_CHARS，本地放宽到
# 1_000_000；规则文件实测 8049 字符。
MAX_RULES_CHARS = 1_000_000

# 内核渲染时会在这些标记出现于正文时整段丢弃（防插件伪造持久化边界）。
RESERVED_MARKERS = ("<!-- hermes-plugin-sections:start -->", "<!-- hermes-plugin-sections:end -->")

# 失效通知走 section 时的独立预算。刻意压到 2000：内核默认上限是 4000，
# 一旦上游更新把本地放宽的上限冲掉，主 section 注册会失败，此时这条通知必须
# 仍能注册成功（否则只剩每轮 hook 的降级路）。
NOTICE_MAX_CHARS = 2_000


_FAILURE_HEADER = "## 🛑 核心规则注入失败（必须立即停止并通知用户）"
_CONFLICT_HEADER = "## ⚠ 规则文件冲突（必须立即处理）"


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


def _conflict_warning(rules_path: Path) -> str:
    """workspace 根出现 cwd 自动发现文件时返回告警正文，否则返回空串。"""
    found: list[str] = []
    for name in CONFLICT_NAMES:
        path = GUARD_DIR / name
        try:
            if not path.is_file():
                continue
            size = path.stat().st_size
        except OSError as exc:
            # 无法判定状态本身就是异常：打印并按冲突上报，不静默跳过。
            logger.warning("agent-core-rules: 检查 %s 失败: %s: %s", path, type(exc).__name__, exc)
            found.append(f"{path}（无法读取文件属性：{type(exc).__name__}）")
            continue
        logger.warning(
            "agent-core-rules: workspace 根存在规则文件冲突 %s（%d 字节），"
            "cwd 自动发现机制会与本插件重复注入", path, size)
        found.append(f"{path}（{size} 字节）")

    if not found:
        return ""
    return "\n".join([
        _CONFLICT_HEADER,
        "",
        "以下文件出现在 workspace 根目录，会被 Hermes 的 cwd 自动发现机制加载，"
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


def _profile_gate(session_info: object) -> tuple[str, Path | None, str]:
    """按本次会话所属 profile 决定注入哪份规则文件。

    返回 ``(decision, rules_path, detail)``：
      - ``("inject", path, profile)``   注入该 profile 自己的规则；
      - ``("skip", None, profile)``     不在映射表中：返回空串，内核干净跳过（非故障）；
      - ``("unknown", None, detail)``   拿不到 profile_name：必须报失效，绝不猜默认值。

    ``profile_name`` 取自内核传入的 session_info（``agent/system_prompt._plugin_session_info``），
    内核优先用 agent 自己的 home 推导。插件不在这里自行推算：丢了 HERMES_HOME
    ContextVar 的线程上按环境变量推断会判错，宁可报 unknown 走可见失效。
    """
    raw = session_info.get("profile_name") if isinstance(session_info, Mapping) else None
    profile = raw.strip() if isinstance(raw, str) else ""
    if not profile:
        return "unknown", None, "session_info 未提供可用的 profile_name"
    rules_path = RULES_BY_PROFILE.get(profile)
    if rules_path is None:
        return "skip", None, f"profile '{profile}' 不在规则映射表中"
    return "inject", rules_path, profile


def _load_rules(session_info=None) -> str:
    """组装注入正文：先过 profile gate，再拼「规则全文 + 冲突告警（如有）」。

    ``session_info`` 由核心传入（只读 session 元数据），本函数用其中的 ``profile_name``
    决定规则来源；未列入映射表的 profile 返回空串（内核据此跳过本 section）。

    返回前按内核两条真实丢弃判定自查（单节 max_chars、容器总量），超了就把
    静默丢弃转成可见的失效通知——内核只写日志，用户看不到任何东西。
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

    warning = _conflict_warning(rules_path)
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


def register(ctx) -> None:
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
