"""write-guard · 命令面守卫：C（临时目录）/ D（Gateway 生命周期）/ E（Gateway 操作）/
F（代码编译检查禁令）/ G（codex）。
"""
from __future__ import annotations

import hashlib
import logging
import re

from .paths import (
    _v4a_patch_paths,
)
from .patterns import (
    LOGGER_NAME,
    _TOOL_ARG_MAP,
    _V4A_BODY_ARG,
)
from .shellsyntax import (
    _join_line_continuations,
)

logger = logging.getLogger(LOGGER_NAME)

# 通用模式组：路径字样 + 环境变量引用（IGNORECASE，Windows 路径大小写不敏感）
_BLOCK_PATTERNS = [
    # unix / MSYS 风格：/tmp、/tmp/xxx、/var/tmp、/usr/tmp
    # (?![\w-]) 防误伤连字符目录名（如 workspace/tmp-reports）
    r"/tmp(?![\w-])",
    # windows 反斜杠风格：\tmp、C:\tmp
    r"\\tmp(?![\w-])",
    # temp 作为路径组件：$LOCALAPPDATA/Temp、C:\Users\x\AppData\Local\Temp、…\Temp 结尾
    r"[\\/]temp(?:[\\/]|$)",
    # 环境变量引用：$TMPDIR ${TMPDIR}
    r"\$\{?tmpdir\}?(?![\w])",
    # $TMP ${TMP}
    r"\$\{?tmp\}?(?![\w])",
    # $TEMP ${TEMP}
    r"\$\{?temp\}?(?![\w])",
    # cmd 风格：%TEMP% %TMP%
    r"%temp%",
    r"%tmp%",
    # powershell 风格：$env:TEMP $env:TMP
    r"env:(?:temp|tmp)\b",
]

# 仅 shell 命令追加：裸 mktemp 默认写 /tmp
_SHELL_ONLY_PATTERNS = [
    r"\bmktemp\b",
]

# 仅代码追加：Python 标准库临时目录 API（默认写系统 Temp）
_CODE_ONLY_PATTERNS = [
    r"\btempfile\b",
    r"\bgettempdir\b",
    r"\bTemporaryDirectory\b",
    r"\bNamedTemporaryFile\b",
    # Python 读取临时目录环境变量：os.environ["TMP"] / os.environ.get('TEMP') / os.getenv("TMPDIR")
    r"(?:os\.environ(?:\.get)?\s*[\[(]|os\.getenv\s*\()\s*['\"](?:TMPDIR|TMP|TEMP)['\"]",
]

_COMPILED = {
    "shell": [
        re.compile(p, re.IGNORECASE) for p in _BLOCK_PATTERNS + _SHELL_ONLY_PATTERNS
    ],
    "code": [
        re.compile(p, re.IGNORECASE) for p in _BLOCK_PATTERNS + _CODE_ONLY_PATTERNS
    ],
}
# 读取方向工具集合（REQ-C1-01）：无条件放行、不扫描任何参数。
# 理由：读取类调用出现临时目录字样只表示「读哪里」，无写盘风险；搜索/读取
# 临时目录是合法操作，扫描其参数只会造成误拦。清单刻意收敛到最核心的 5 项，
# 其余工具（含 process_manage、web_extract、skill_view 等带副作用或语义不明
# 者）一律走参数检查，宁可保守也不放过写能力被低估的工具。
# 维护：Hermes 新增读取工具时需人工确认其纯读后加入本集合（收敛依据与
# 源码核实记录见 CHANGELOG）。
_READ_TOOLS = frozenset({
    # 文件读取与搜索（纯读，最高频）
    "read_file",
    "search_files",
    # 网络搜索（纯读）
    "web_search",
    # 记忆查询（纯读；hindsight_retain 写工具不在此清单，仍走 B 守卫审批）
    "hindsight_recall",
    "hindsight_reflect",
})

_DENIED_MESSAGE = (
    "write-guard 拦截：内容中出现系统临时目录引用（命中：{hit}）。"
    "用户规则：一切临时文件/下载只准写 D:\\myagent\\workspace\\"
    "（Hermes 配置目录 D:\\myagent\\.hermes 下的修改须走 safe-config-modify "
    "skill 流程），禁止写系统临时目录。请改用工作区路径后重试。"
)
def _scan(kind: str, text: str):
    """返回命中的模式原文，未命中返回 None。"""
    for pat in _COMPILED[kind]:
        m = pat.search(text)
        if m:
            return m.group(0)
    return None


def _guard_tmpdir(tool_name: str, args: dict, task_id: str = "") -> dict | None:
    """守卫 C：临时目录拦截（v1.0 原始能力，行为向后兼容）。

    REQ-C1-01（2026-09-21）：读取方向工具（_READ_TOOLS 集合）**无条件放行**
    ——不扫描、不检查其任何参数。读取类工具的临时目录字样只表示读取/检索目标，
    无写入风险；搜索/读取临时目录是合法操作。
    写方向工具（_TOOL_ARG_MAP）与未知工具的兜底扫描行为保持不变。
    """
    if tool_name in _READ_TOOLS:
        logger.debug("write-guard: %s 为读取方向工具，临时目录字样放行", tool_name)
        return None
    mapped = _TOOL_ARG_MAP.get(tool_name)
    if mapped is not None:
        arg_name, kind = mapped
        texts = [args.get(arg_name)]
        if tool_name == "patch":
            # H-1：V4A 形态（mode="patch" + 正文 header）没有 path 参数——正文里的
            # `*** Add File:` / `*** Update File:` 头同样是写目标（可在临时目录建文件），
            # 与 path 参数共用同一扫描面。只取 header 路径，不解析正文内容。
            texts.extend(_v4a_patch_paths(args.get(_V4A_BODY_ARG)))
        if tool_name == "terminal":
            # C-cwd→round3 N-2 修正：平台 terminal 真实参数名是 workdir
            # （terminal_tool 签名实证：command/workdir/…，schema 无 cwd）。
            # 旧修复扫 args["cwd"] 打在不存在键上=零效果的假绿。两键并收。
            texts.append(args.get("workdir"))
            # cwd 是平台 schema 不存在的死键（F-6 round4）：保留扫描=防御纵深
            # 超集——幻觉参数 cwd=/tmp 会被拦（fail-closed 方向，代价可接受）。
            texts.append(args.get("cwd"))
        hit = None
        for t in texts:
            if isinstance(t, str) and t:
                hit = _scan(kind, t)
                if hit is not None:
                    break
    else:
        # 兜底：扫描该工具 args 中所有字符串值（如 chrome 截图 filePath）。
        # R-2 规则声明：兜底刻意选更宽的 code 组（含 tempfile/gettempdir 等
        # Python API 词）——未知工具的参数语义不可知，取宽集是"宁可多拦"；
        # 已知工具一律走 _TOOL_ARG_MAP 的精确 kind，不受此影响。
        kind = "code"
        hit = None
        for value in args.values():
            if isinstance(value, str):
                hit = _scan(kind, value)
                if hit is not None:
                    break

    if hit is None:
        logger.debug("write-guard: %s 未命中临时目录模式，放行", tool_name)
        return None

    message = _DENIED_MESSAGE.format(hit=hit)
    logger.warning(
        "write-guard: 拦截 %s（task=%s）— 命中模式 %r", tool_name, task_id, hit
    )
    return {"action": "block", "message": message}
# =====================================================================
# ⑤ 调度器与入口区（FR-12 / FR-13 / FR-14 / DR-02 / DR-15）
# =====================================================================

def _rule_digest(text: str) -> str:
    """审批 rule_key 的内容指纹（M-5）：内核把 rule_key 变成 `plugin_rule:<key>` 写进
    active profile 的 command_allowlist（`[a]lways` → 永久），`_run_approval_gate`
    第一步就按该 key 短路。rule_key 只含工具名时，"always" 一次即永久关掉该工具上这
    一整层审批（且用户看不到作用域被放大）。把触发内容摘要并进 key：
    同一内容 → 同一 key（同键去重仍生效），不同内容 → 不同 key（每条都要问）。
    内核在 rule_key 为空时正是这么做的。12 位十六进制足够区分，卡面展示也不冗长。"""
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:12]


def _args_digest_text(args: dict) -> str:
    """B 守卫 rule_key 指纹输入：参数字典的稳定序列化（按键排序），不看内容语义。"""
    return repr(sorted((str(k), str(v)) for k, v in args.items()))
# D 守卫扫描面（S-3：命令执行类工具的「命令文本参数」集中声明；与
# _TOOL_ARG_MAP 的 command/code 一致，单独成表避免 kind 语义耦合）
_GATEWAY_SCAN_ARGS = {"terminal": "command", "execute_code": "code"}

# 守卫 D 禁令匹配（用户决策 2026-09-21）：hermes 与 gateway 之间允许全局
# flag（hermes -p dev gateway restart），不允许跨命令分隔符（;&|换行）误连；
# 动词仅限 restart/run/start（status/stop 不在禁令内）。
_GATEWAY_BANNED_RE = re.compile(
    r"\bhermes\b[^\n;&|]*?\bgateway\b[^\n;&|]*?\b(restart|run|start)\b",
    re.IGNORECASE,
)
# 守卫 D 审批文案（M-1 名实归正 + M-7 如实描述）：D 的实际处置是 approve（2026-09-29
# 重构把 block 换成"交还用户判断"），文案必须体现这一点并给出 skill 指引；同时如实
# 说明触发条件是"命令文本里出现该字样"（纯检索/日志提及也命中），并给 agent 侧出口
# ——旧文案用 E 的模板且称"将执行"，对一条 grep 来说是假陈述。
_GATEWAY_BANNED_MESSAGE = (
    "write-guard Gateway 生命周期审批：工具「{tool_name}」的命令文本中出现 "
    "hermes gateway restart/run/start 字样（按命令文本匹配，检索/日志里的字样提及"
    "同样命中，不代表本次一定会执行）。重启 Gateway 须按 gateway-restart skill 的"
    "流程执行。若你只是在检索或阅读这些字样，请改用 read_file / search_files 继续。"
    "本次调用已转人工审批，请确认是否允许。"
)
# E/F/G 守卫扫描面（2026-09-27 用户决策）：terminal command / execute_code code
# 两个命令执行面参数；与 D 的扫描面一致，独立成表保持守卫常量互不耦合。
_OPERATION_APPROVAL_SCAN_ARGS = {"terminal": "command", "execute_code": "code"}

# 守卫 E 匹配（2026-09-27 用户最终口径）：命令文本同时出现 gateway 字样与
# start/restart/run/install/stop 中任意一个字样——任意组合、任意顺序、任意间隔、
# 中间夹任何内容均命中（含 gateway-restart.ps1、Restart-Gateway 等连字符形态）。
# 两类字样按词边界匹配（与 D 禁令同族语义，"starting" 等词内嵌形态不误伤）。
# D 的 hermes 直写禁令在前（同为 approve，文案不同），本守卫兜住其余形态的
# Gateway 操作审批面。
_GATEWAY_OP_VERBS = "start|restart|run|install|stop"
_GATEWAY_OP_APPROVE_RE = re.compile(
    r"\bgateway\b.*\b(?:" + _GATEWAY_OP_VERBS + r")\b"
    r"|\b(?:" + _GATEWAY_OP_VERBS + r")\b.*\bgateway\b",
    re.IGNORECASE | re.DOTALL,
)
_GATEWAY_OP_APPROVE_MESSAGE = (
    "write-guard Gateway 操作审批：工具「{tool_name}」的命令文本中出现 gateway 与 "
    "start/restart/run/install/stop 字样（任意组合、任意顺序、任意间隔均命中；"
    "检索/日志里的字样提及同样命中，不代表本次一定会执行）。"
    "若你只是在检索或阅读这些字样，请改用 read_file / search_files 继续。"
    "未经您的批准不得执行，请确认后继续。"
)
# 守卫 F 匹配（2026-09-27 用户最终口径）：命令文本出现 py_compile
# （python -m py_compile、import py_compile 等形态）。py_compile 是用户明确禁止的
# 工具，Python 代码检查一律使用 pyright；命中直接 block（不弹审批、不进审批门）。
_PY_COMPILE_BLOCK_RE = re.compile(r"\bpy_compile\b", re.IGNORECASE)
_PY_COMPILE_BLOCK_MESSAGE = (
    "write-guard 工具禁令：工具「{tool_name}」的命令文本包含 py_compile（该守卫按词边界"
    "匹配命令文本，命中即 block）。py_compile 只做语法编译、查不出类型错误与未定义名，"
    "检查效果不足，已被用户禁用。Python 代码检查请改用具备类型检查能力的静态检查器"
    "（pyright 或 ty check 任一即可，二者等价，判据是检查能力而非用哪个；可直接跑 "
    "python-code-check skill 的 scripts/pycheck.py，一条命令跑完并给退出码）。"
    "若你并非要执行 py_compile、只是命令里出现该字样（例如检索或查看本守卫自身源码），"
    "本守卫只作用于 terminal.command 与 execute_code.code 两个参数，文件类工具不在作用面内，"
    "请改用 read_file / search_files 继续完成任务，不必整体停手等指示。本次调用已直接阻止。"
)
# 守卫 G 匹配（2026-09-27）：命令文本出现 codex（codex exec 等执行 codex CLI
# 的形态）→ approve 弹审批，未经用户批准不得执行。匹配条件与判定不变。
# 可解释性（2026-09-28 需求「codex 拦截可解释性」，用户明确）：审批卡是给
# 用户看的——用户只需要看到命令内容，不需要看到规则/守卫话术。卡面只显示：
# 工具面 + 触发命令原文 + 请求确认。规则说明（守卫 G、规则出处）属于给 agent
# 的信息，不放在审批卡 message 里（gateway 拒绝路径平台模板不拼接插件
# description，为已知平台限制，登记接受边界）。
_CODEX_APPROVE_RE = re.compile(r"\bcodex(?![A-Za-z0-9_])", re.IGNORECASE)
# 触发内容展示上限（需求：前 200 字符 + "…[截断]"，审批卡不被超长命令淹没）
_CODEX_SNIPPET_LIMIT = 200
_CODEX_SNIPPET_SUFFIX = "…[截断]"
_CODEX_APPROVE_MESSAGE = (
    "write-guard：命令中出现 codex，需经您审批。"
    "工具面 {arg_label}，命令原文：{snippet}。请确认是否允许执行。"
)
def _codex_snippet(text: str) -> str:
    """守卫 G 触发内容展示（2026-09-28 可解释性）：原样返回前
    _CODEX_SNIPPET_LIMIT 字符，超长部分以 _CODEX_SNIPPET_SUFFIX 标记截断。"""
    if len(text) <= _CODEX_SNIPPET_LIMIT:
        return text
    return text[:_CODEX_SNIPPET_LIMIT] + _CODEX_SNIPPET_SUFFIX
def _guard_gateway_cmd(tool_name: str, args: dict, task_id: str = "") -> dict | None:
    """守卫 D：Gateway 生命周期命令审批（2026-09-29 用户决策重构）。

    原设计（2026-09-21）：命中 → block（静默拦截）。
    现行设计（2026-09-29）：命中 → approve（弹审批卡，让用户决定）——模块头、
    plugin.yaml 与本函数返回的 action 必须一致（M-1 名实归正）。

    重构理由：三轮独立对抗测试（v3/v5/v6）证明，任何「自动区分路径字面量
    vs CLI 直写」的判据都会被绕过——词内引号、反斜杠转义、IFS 展开、
    base64 编码、ANSI-C 转义、命令替换、变量间接、alias 两步……每修一批
    就有新形态。与其不断打补丁，不如把判断权交还给用户：用户自己最清楚
    这条命令是不是真的在操作 gateway。

    这样 D 就不需要任何复杂的词法分析（命令词白名单、解释器集合、wrapper 跳过、
    路径形态判定），彻底消除了绕过面。

    扫描范围：terminal command / execute_code code 两个参数（命令执行面）。
    命中后弹审批卡（D 专属文案，含 gateway-restart skill 指引），用户批准/拒绝。
    rule_key 带触发内容指纹（M-5）：一次 "always" 只对同一条命令生效。"""
    arg_name = _GATEWAY_SCAN_ARGS.get(tool_name)   # S-3：参数名集中声明
    if arg_name is None:
        return None
    text = args.get(arg_name)
    if not isinstance(text, str) or not text:
        return None
    # 反斜杠续行归一（`hermes gateway \<nl>restart` 实际是一条命令）
    text = _join_line_continuations(text)   # F-7-1 同源：CRLF 续行一并封
    m = _GATEWAY_BANNED_RE.search(text)
    if m:
        logger.warning(
            "write-guard: 命中 %s（task=%s）— Gateway 生命周期操作需人工审批",
            tool_name, task_id,
        )
        return {
            "action": "approve",
            "message": _GATEWAY_BANNED_MESSAGE.format(tool_name=tool_name),
            "rule_key": f"write_guard:gateway_cmd:{tool_name}:{_rule_digest(text)}",
        }
    return None
def _guard_gateway_op_approval(
        tool_name: str, args: dict, task_id: str = "") -> dict | None:
    """守卫 E：Gateway 操作审批（2026-09-27 用户最终口径）。
    terminal.command / execute_code.code 同时出现 gateway 与 start/restart/run/
    install/stop 字样（任意组合、任意顺序、任意间隔）→ approve。D 的 hermes
    直写禁令仍在前（同为 approve，文案不同），本守卫兜住其余形态的 Gateway 操作
    审批面。"""
    arg_name = _OPERATION_APPROVAL_SCAN_ARGS.get(tool_name)
    if arg_name is None:
        return None
    text = args.get(arg_name)
    if not isinstance(text, str) or not text:
        return None
    text = _join_line_continuations(text)
    if _GATEWAY_OP_APPROVE_RE.search(text):
        logger.warning(
            "write-guard: 命中 %s（task=%s）— Gateway 操作需人工审批",
            tool_name, task_id,
        )
        return {
            "action": "approve",
            "message": _GATEWAY_OP_APPROVE_MESSAGE.format(tool_name=tool_name),
            "rule_key": f"write_guard:gateway_op:{tool_name}:{_rule_digest(text)}",
        }
    return None
def _guard_py_compile_block(
        tool_name: str, args: dict, task_id: str = "") -> dict | None:
    """守卫 F：py_compile 使用禁令（2026-09-27 用户最终口径）。
    terminal.command / execute_code.code 出现 py_compile → block（直接阻止，
    不弹审批）；Python 代码检查一律使用 pyright。"""
    arg_name = _OPERATION_APPROVAL_SCAN_ARGS.get(tool_name)
    if arg_name is None:
        return None
    text = args.get(arg_name)
    if not isinstance(text, str) or not text:
        return None
    if _PY_COMPILE_BLOCK_RE.search(text):
        logger.warning(
            "write-guard: 拦截 %s（task=%s）— py_compile 已被禁用",
            tool_name, task_id,
        )
        return {
            "action": "block",
            "message": _PY_COMPILE_BLOCK_MESSAGE.format(tool_name=tool_name),
        }
    return None
def _guard_codex_approval(
        tool_name: str, args: dict, task_id: str = "") -> dict | None:
    """守卫 G：codex 执行审批（2026-09-27 用户决策）。
    terminal.command / execute_code.code 出现 codex（codex exec 等执行 codex CLI
    的形态）→ approve，未经用户批准不得执行。
    2026-09-28 可解释性：message 同时是审批卡文案与 agent 返回，必须交代
    命中守卫 G、规则出处与触发内容原文（工具面 + 超长截断），判定逻辑不变。"""
    arg_name = _OPERATION_APPROVAL_SCAN_ARGS.get(tool_name)
    if arg_name is None:
        return None
    text = args.get(arg_name)
    if not isinstance(text, str) or not text:
        return None
    if _CODEX_APPROVE_RE.search(text):
        logger.warning(
            "write-guard: 命中 %s（task=%s）— codex 执行需人工审批",
            tool_name, task_id,
        )
        return {
            "action": "approve",
            "message": _CODEX_APPROVE_MESSAGE.format(
                tool_name=tool_name,
                arg_label=f"{tool_name}.{arg_name}",   # 工具面：terminal.command 等
                snippet=_codex_snippet(text),          # 触发内容原文（超长截断）
            ),
            "rule_key": f"write_guard:codex:{tool_name}:{_rule_digest(text)}",
        }
    return None
