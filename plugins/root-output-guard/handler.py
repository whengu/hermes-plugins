"""root-output-guard：工作区根目录产物守卫（pre_tool_call hook）。

单一职责：agent 的工具调用若会「直接在工作区根目录创建或覆盖文件/目录」，
返回 ``{"action": "approve"}`` 请用户确认；写入任何子目录一律放行。

判定口径（fail-open 优先，宁可漏拦不误拦）：
- 目标必须能解析成确定的绝对路径；未定义的变量、动态变量、未知命令 → 一律放行。
- 文件型目标（重定向、touch、mkdir、tee、下载输出、脚本 open 等）：
  只有「父目录 == 工作区根」才算根目录产物。
- 目录型目标（复制/解包/克隆的落点）：目标 == 工作区根，或目标为根下某个名字
  但该名字既不是既有目录、也不在分区目录清单里，才算根目录产物——因此
  ``cp x work/``、``tar -C project``、``git clone url work/repo`` 全部放行。
- 目标名由命令自身决定（``git clone`` 不给目录、``curl -O``、裸 ``wget``、
  无目标参数的 ``tar``/``unzip``）且当前目录正是工作区根 → 按根目录产物处理。

作用面：``terminal.command``（含 ``workdir``）、``execute_code.code``、
``write_file.path``、``patch.path``（path 缺省时读 V4A 补丁头路径）。

判定模式（``settings.guard_mode``，两种模式共用同一套字面量判定，只差一道入口闸门）：
- ``simple``（默认）：**只判简单字面量写法**。命令里出现管道 ``|``、heredoc ``<<``、
  命令替换 ``$(…)``／反引号、分号 ``;``、子 shell ``( )``、后台 ``&``、未展开变量
  ``$`` 之任一，整条放行（fail-open）并打 DEBUG 日志。这不是沙箱：复杂命令一律
  放行，由 workspace-maintenance 的周巡检兜底。
- ``full``：不加闸门，走下面这套完整解析（管道／heredoc／子 shell／后台作业的
  cwd 传播、内联脚本识别都在内）。
不覆盖（各有专门规则或不做）：子目录内写入、系统临时目录、HERMES_HOME 配置写保护、
事后清理、按文件大小判断。

可测性：工作区根与 cwd 都可由 ``set_workspace_root`` / ``set_cwd`` 覆盖，
判定是纯内存计算（仅目录型落点做一次 ``os.path.isdir``），单元测试直接
import 本模块调用即可，不依赖 Hermes 运行时。
"""

import fnmatch
import importlib
import logging
import os
import re

logger = logging.getLogger(__name__)

# 工作区根默认值（Windows 原生路径，必须 raw 字符串：普通字符串里的 \m \w 是
# 非法转义，会触发启动期 SyntaxWarning）。
DEFAULT_WORKSPACE_ROOT = r"D:\myagent\workspace"
WORKSPACE_ROOT_ENV = "ROOT_OUTPUT_GUARD_WORKSPACE"
DISABLE_ENV = "ROOT_OUTPUT_GUARD_DISABLE"

# 工作区根下的分区目录（用户约定：根只放这些目录）。这些名字出现在根下时
# 一律按「子目录」放行，不依赖磁盘上是否已存在——避免 ``cp x work`` 在 work
# 尚未创建时被误判成根目录文件。
_PARTITION_DIRS = frozenset({
    "project", "work", "调查", "ops", "reference", "logs", "secrets", "rules", ".git",
})

# 根目录白名单：版本控制元文件，写它们不打断流程（settings.allowlist 可扩展）。
_DEFAULT_ALLOWLIST = (".gitignore", ".gitattributes", ".git", ".git/*", ".gitkeep")

# 判定模式：simple = 入口先过「复杂语法」闸门（默认，避免误拦/漏拦两头猜）；
# full = 走完整解析（管道/heredoc/子 shell/后台作业的 cwd 传播）。
GUARD_MODE_SIMPLE = "simple"
GUARD_MODE_FULL = "full"
_GUARD_MODES = (GUARD_MODE_SIMPLE, GUARD_MODE_FULL)

# 运行时可覆盖项（register() 读配置后写入；测试也可直接注入）。
_workspace_root_override: str | None = None
_cwd_override: str | None = None
_enabled: bool = True
_allowlist: tuple[str, ...] = _DEFAULT_ALLOWLIST
_guard_mode: str = GUARD_MODE_SIMPLE

# 工具 → 承载路径/命令文本的参数名。不在此表的工具一律不扫描、直接放行。
_TOOL_ARG = {
    "terminal": "command",
    "execute_code": "code",
    "write_file": "path",
    "patch": "path",
}

# 触发形态（消息里展示给用户看「为什么弹这一下」）。
_KIND_REDIRECT = "输出重定向"
_KIND_ARCHIVE = "归档输出"
_KIND_COPY = "复制/移动落点"
_KIND_MAKE_DIR = "创建目录"
_KIND_TOUCH = "创建文件"
_KIND_TEE = "tee 输出"
_KIND_DOWNLOAD = "下载输出"
_KIND_EXTRACT = "解包落点"
_KIND_CLONE = "克隆落点"
_KIND_SCRIPT = "脚本写文件"
_KIND_WRITE_TOOL = "写文件工具"

_APPROVE_TEMPLATE = (
    "root-output-guard 需您确认：工具「{tool}」的本次调用会直接在工作区根目录产生写入：{target}；"
    "触发形态：{kind}。\n"
    "为什么不该放根目录：工作区根只放分区目录（project/、work/、调查/、ops/、reference/、"
    "logs/、secrets/、rules/），根目录散落的文件会不断堆积、没有项目归属，事后也难判断是谁的产物。\n"
    "建议落点：work/<任务>/（临时草稿、下载、解包）、调查/<主题>/（调查产物）、"
    "project/<项目>/（正式代码与文档）。\n"
    "请确认是否允许本次写入；改写到上述子目录后重试不会触发确认。"
)


# =====================================================================
# ① 运行时可配置项
# =====================================================================

def set_workspace_root(path: str | None) -> None:
    """覆盖工作区根（None 恢复默认/环境变量）。供 register() 与单元测试使用。"""
    global _workspace_root_override
    _workspace_root_override = path


def set_cwd(path: str | None) -> None:
    """覆盖「当前目录」（None 表示回退到会话/进程 cwd）。仅供测试与特殊部署使用。"""
    global _cwd_override
    _cwd_override = path


def set_enabled(enabled: bool) -> None:
    """单独开关本守卫（False = 所有判定直接放行，不影响其他插件/规则）。"""
    global _enabled
    _enabled = bool(enabled)


def set_allowlist(patterns: "list[str] | tuple[str, ...] | None") -> None:
    """设置根目录白名单（glob，相对工作区根；None/空 = 使用内置默认）。"""
    global _allowlist
    if not patterns:
        _allowlist = _DEFAULT_ALLOWLIST
        return
    cleaned = tuple(str(item).strip() for item in patterns if str(item).strip())
    _allowlist = cleaned or _DEFAULT_ALLOWLIST


def normalize_guard_mode(value: object) -> str:
    """把配置值归一为受支持的判定模式；不认识的值一律回退默认 ``simple``。

    宁可退到「少拦」也不退到「误拦」：拼错模式名不该让守卫突然变严格。
    """
    if isinstance(value, str):
        text = value.strip().lower()
        if text in _GUARD_MODES:
            return text
    return GUARD_MODE_SIMPLE


def set_guard_mode(mode: object = None) -> None:
    """设置判定模式（None/未知值 → ``simple``）。供 register() 与单元测试使用。"""
    global _guard_mode
    _guard_mode = normalize_guard_mode(mode)


def guard_mode() -> str:
    """当前判定模式（``simple`` / ``full``）。"""
    return _guard_mode


def configure(enabled: bool | None = None, workspace_root: str | None = None,
              allowlist: "list[str] | tuple[str, ...] | None" = None,
              guard_mode: object = None) -> None:
    """批量应用配置（None = 保持现状）。register() 用它在启动期读 config.yaml。"""
    if enabled is not None:
        set_enabled(enabled)
    if workspace_root is not None:
        set_workspace_root(workspace_root)
    if allowlist is not None:
        set_allowlist(allowlist)
    if guard_mode is not None:
        set_guard_mode(guard_mode)


def is_disabled_by_env() -> bool:
    """环境变量急停开关：ROOT_OUTPUT_GUARD_DISABLE=1/true/yes/on。"""
    raw = _env_lookup(DISABLE_ENV)
    if raw is None:
        return False
    return raw.strip().lower() in ("1", "true", "yes", "on")


def workspace_root() -> str | None:
    """当前工作区根（归一化绝对路径）；取不到/无法解析返回 None（调用方按放行）。"""
    raw = _workspace_root_override
    if not raw:
        raw = _env_lookup(WORKSPACE_ROOT_ENV)
    if not raw:
        raw = DEFAULT_WORKSPACE_ROOT
    return _normalize(raw, None)


# =====================================================================
# ② 路径归一化（纯内存，不做 IO）
# =====================================================================

_ENV_REF = re.compile(
    r"%([A-Za-z_][A-Za-z0-9_]*)%"
    r"|\$env:([A-Za-z_][A-Za-z0-9_]*)"
    r"|\$\{([A-Za-z_][A-Za-z0-9_]*)\}"
    r"|\$([A-Za-z_][A-Za-z0-9_]*)(?![A-Za-z0-9_])"
)
_VERBATIM_PREFIX = re.compile(r"^(?:\\\\\?\\|//\?/|//\./)")
_MULTI_SLASH = re.compile(r"/{2,}")
_DRIVE_ABS = re.compile(r"^[A-Za-z]:/")
_MSYS_FULL = re.compile(r"^/(?:cygdrive/|mnt/)([A-Za-z])/(.*)$")
_MSYS_DRIVE = re.compile(r"^/([A-Za-z])/(.*)$")
_ENV_ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_SINGLE_LETTER_OPTION = re.compile(r"^/[A-Za-z]$")

# 命令文本里的 $PWD/$OLDPWD 指的是「执行该命令的 shell」的当前目录，不是本进程的
# os.environ（gateway/CLI 进程的 PWD 通常是启动目录）。拿进程值来解析会解析出一个
# **错误的值**，比解析不出来更糟；一律按不可静态解析处理（原样保留 → 放行）。
_VOLATILE_ENV = frozenset({"PWD", "OLDPWD"})


def _env_lookup(name: str) -> str | None:
    """环境变量大小写不敏感查找（Windows 语义；POSIX 上手工比对）。"""
    value = os.environ.get(name)
    if value is not None:
        return value
    lowered = name.lower()
    for key, item in os.environ.items():
        if key.lower() == lowered:
            return item
    return None


def _expand_env(text: str) -> str:
    """展开 %VAR% / $VAR / ${VAR} / $env:VAR；未定义变量原样保留（后续判为不可解析）。"""
    def repl(match: "re.Match[str]") -> str:
        for index in (1, 2, 3, 4):
            name = match.group(index)
            if name:
                if name.upper() in _VOLATILE_ENV:
                    return match.group(0)
                value = _env_lookup(name)
                if value is not None:
                    return value
        return match.group(0)

    expanded = _ENV_REF.sub(repl, text)
    return _ENV_REF.sub(repl, expanded)


def _strip_outer_quotes(text: str) -> str:
    if len(text) >= 2 and text[0] == text[-1] and text[0] in ("'", '"'):
        return text[1:-1]
    return text


def _process_cwd() -> str | None:
    try:
        return os.getcwd()
    except OSError:  # cwd 被删/不可访问：交给上层放行
        return None


def _normalize(text: "str | None", base: "str | None" = None) -> str | None:
    """把路径文本归一为绝对路径（正斜杠、无 . / ..、无尾斜杠）；无法确定则返回 None。

    无法确定的情形：空串、仍残留未定义变量引用、没有可用基准目录。
    返回值保持原大小写，比较一律走 ``_same`` / ``_is_under``（大小写不敏感）。
    """
    if not isinstance(text, str) or not text.strip():
        return None
    value = _expand_env(text).strip()
    value = _strip_outer_quotes(value)
    if not value:
        return None
    if _ENV_REF.search(value):
        return None  # 未定义变量：无法静态解析 → 放行
    value = _VERBATIM_PREFIX.sub("", value)
    value = value.replace("\\", "/")
    value = _MULTI_SLASH.sub("/", value)

    if value == "~" or value.startswith("~/"):
        home = os.path.expanduser("~").replace("\\", "/")
        if home and home not in ("~", ""):
            value = home + value[1:]

    msys_full = _MSYS_FULL.match(value)
    if msys_full is not None:
        value = msys_full.group(1) + ":/" + msys_full.group(2)
    else:
        msys_drive = _MSYS_DRIVE.match(value)
        if msys_drive is not None:
            value = msys_drive.group(1) + ":/" + msys_drive.group(2)

    is_posix_absolute = value.startswith("/")
    if not is_posix_absolute and not _DRIVE_ABS.match(value):
        if base is None:
            base = _process_cwd()
        if not isinstance(base, str) or not base.strip():
            return None
        base = _expand_env(base).strip()
        base = _strip_outer_quotes(base).replace("\\", "/")
        if not base:
            return None
        value = base.rstrip("/") + "/" + value

    parts: list[str] = []
    for segment in value.split("/"):
        if segment in ("", "."):
            continue
        if segment == "..":
            if parts:
                parts.pop()
            continue
        parts.append(segment)
    if not parts:
        return None
    joined = "/".join(parts)
    if is_posix_absolute and not _DRIVE_ABS.match(joined):
        return "/" + joined
    return joined


def _same(left: "str | None", right: "str | None") -> bool:
    if left is None or right is None:
        return False
    return left.rstrip("/").lower() == right.rstrip("/").lower()


def _is_under(path: str, root: str) -> bool:
    lowered = path.rstrip("/").lower()
    base = root.rstrip("/").lower()
    return lowered == base or lowered.startswith(base + "/")


def _split_path(path: str) -> "tuple[str, str]":
    """拆成 (父目录, 末段名)；``/x`` → (``/``, ``x``)，``d:/ws`` → (``d:``, ``ws``)。"""
    trimmed = path.rstrip("/")
    index = trimmed.rfind("/")
    if index < 0:
        return "", trimmed
    parent = trimmed[:index]
    return (parent if parent else "/"), trimmed[index + 1:]


def _basename(path: str) -> str:
    return _split_path(path)[1]


_DEVICE_NAMES = frozenset({"nul", "con", "prn", "aux"})
_DEVICE_PATHS = frozenset({"/dev/null", "/dev/stdout", "/dev/stderr", "/dev/tty"})


def _is_device_path(norm: str) -> bool:
    """空设备/控制台目标（2>nul、>/dev/null）：不是产物，放行。"""
    lowered = norm.lower()
    return lowered in _DEVICE_PATHS or _basename(lowered) in _DEVICE_NAMES


def _is_allowlisted(norm: str, root: str) -> bool:
    """根目录白名单命中判定（glob 相对工作区根；不含斜杠的模式按首段名比对）。"""
    if not _is_under(norm, root):
        return False
    relative = norm[len(root.rstrip("/")):].lstrip("/")
    if not relative:
        return False
    lowered = relative.lower()
    for pattern in _allowlist:
        candidate = pattern.strip().lower().replace("\\", "/").strip("/")
        if not candidate:
            continue
        if fnmatch.fnmatchcase(lowered, candidate):
            return True
        if "/" not in candidate and lowered.split("/")[0] == candidate:
            return True
    return False


def _path_is_dir(norm: str) -> bool:
    try:
        return os.path.isdir(norm)
    except OSError:
        return False


# =====================================================================
# ③ 判定结果
# =====================================================================

class Finding:
    """一条「根目录产物」判定：触发形态 + 展示路径 + 解析后绝对路径。"""

    __slots__ = ("kind", "target", "resolved")

    def __init__(self, kind: str, target: str, resolved: str = "") -> None:
        self.kind = kind
        self.target = target
        self.resolved = resolved

    def __repr__(self) -> str:  # pragma: no cover - 仅调试用
        return f"Finding(kind={self.kind!r}, target={self.target!r}, resolved={self.resolved!r})"


def _shown_target(finding: Finding) -> str:
    if not finding.target:
        return "工作区根目录（目标名由命令决定）"
    if finding.resolved and _same(finding.resolved, workspace_root()):
        return f"工作区根目录本身（{finding.resolved}）"
    if finding.resolved and finding.target.strip() != finding.resolved:
        return f"{finding.target}（解析为 {finding.resolved}）"
    return finding.target


def _approve(tool_name: str, finding: Finding) -> "dict[str, str]":
    message = _APPROVE_TEMPLATE.format(
        tool=tool_name, target=_shown_target(finding), kind=finding.kind)
    key = finding.resolved or "<root>"
    logger.warning("root-output-guard: 需确认 %s — %s @ %s", tool_name, finding.kind, key)
    return {
        "action": "approve",
        "message": message,
        "rule_key": f"root_output_guard:{key.lower()}",
    }


# =====================================================================
# ④ 目标判定（文件型 / 目录型 / 未知名）
# =====================================================================

def _file_target(raw: str, cwd: str, root: str, kind: str) -> "Finding | None":
    """文件型目标：父目录 == 工作区根才算根目录产物。"""
    norm = _normalize(raw, cwd)
    if norm is None:
        logger.debug("root-output-guard: 无法解析路径 %r，放行", raw)
        return None
    if _is_device_path(norm):
        return None
    if _is_allowlisted(norm, root):
        logger.debug("root-output-guard: %s 命中根目录白名单，放行", norm)
        return None
    parent, name = _split_path(norm)
    if not name or not _same(parent, root):
        return None
    if name.lower() in _PARTITION_DIRS:
        return None  # 分区目录名：写文件到目录会失败，不算产物
    return Finding(kind=kind, target=raw, resolved=norm)


def _mkdir_target(raw: str, cwd: str, root: str, kind: str) -> "Finding | None":
    """建目录：看根下**第一层**新目录（``mkdir -p a/b/c`` 实际在根下建了 a）。"""
    norm = _normalize(raw, cwd)
    if norm is None:
        logger.debug("root-output-guard: 无法解析目录路径 %r，放行", raw)
        return None
    if _is_allowlisted(norm, root):
        return None
    if not _is_under(norm, root) or _same(norm, root):
        return None
    relative = norm[len(root.rstrip("/")):].lstrip("/")
    first = relative.split("/")[0]
    if not first:
        return None
    if first.lower() in _PARTITION_DIRS:
        return None
    first_path = root.rstrip("/") + "/" + first
    if _path_is_dir(first_path):
        return None
    return Finding(kind=kind, target=raw, resolved=norm)


def _dir_target(raw: str, cwd: str, root: str, kind: str) -> "Finding | None":
    """目录型落点：== 根 或 根下「非既有目录 / 非分区名」的名字才算根目录产物。"""
    norm = _normalize(raw, cwd)
    if norm is None:
        logger.debug("root-output-guard: 无法解析落点 %r，放行", raw)
        return None
    if not _is_under(norm, root):
        return None
    if _is_allowlisted(norm, root):
        return None
    if _same(norm, root):
        return Finding(kind=kind, target=raw, resolved=norm)
    parent, name = _split_path(norm)
    if not _same(parent, root) or not name:
        return None  # 根的子目录内部：放行
    if raw.rstrip().endswith(("/", "\\")):
        return None  # 显式目录落点（cp x work/ 形态）：子目录，放行
    if name.lower() in _PARTITION_DIRS:
        return None
    if _path_is_dir(norm):
        return None
    return Finding(kind=kind, target=raw, resolved=norm)


def _unknown_at_cwd(cwd: str, root: str, kind: str) -> "Finding | None":
    """目标名由命令决定：只有当前目录就是工作区根时才拦。"""
    if not _same(cwd, root):
        return None
    return Finding(kind=kind, target="", resolved="")


# =====================================================================
# ⑤ 命令文本切分
# =====================================================================

def _split_shell(text: str, separators: "tuple[str, ...]") -> "list[str]":
    """按引号外的分隔符切分 shell 文本；引号不配平时不切分（整段交下游）。"""
    quote = ""
    out: list[str] = []
    buf: list[str] = []
    index = 0
    length = len(text)
    while index < length:
        char = text[index]
        if quote == "'":
            buf.append(char)
            if char == "'":
                quote = ""
            index += 1
            continue
        if quote == '"':
            if char == "\\" and index + 1 < length:
                buf.append(char)
                buf.append(text[index + 1])
                index += 2
                continue
            buf.append(char)
            if char == '"':
                quote = ""
            index += 1
            continue
        if char in ("'", '"'):
            quote = char
            buf.append(char)
            index += 1
            continue
        matched = False
        for separator in separators:
            if not text.startswith(separator, index):
                continue
            if separator == "|" and index > 0 and text[index - 1] == ">":
                continue  # >| 是 noclobber 重定向，不是管道
            if separator == "&" and index + 1 < length and text[index + 1] == ">":
                continue  # &> 是合并重定向，不是分隔符
            if separator == "&" and index > 0 and text[index - 1] == ">":
                continue  # >& 是 fd 复制
            out.append("".join(buf))
            buf = []
            index += len(separator)
            matched = True
            break
        if matched:
            continue
        buf.append(char)
        index += 1
    if quote:
        return [text]
    out.append("".join(buf))
    return [item.strip() for item in out if item.strip()]


def _read_token(text: str, start: int) -> "tuple[str, int]":
    """从 start 读取一个 token（支持引号包裹、反斜杠原样保留），返回 (内容, 结束下标)。"""
    length = len(text)
    if start >= length:
        return "", start
    index = start
    if text[index] in ("'", '"'):
        quote = text[index]
        index += 1
        buf: list[str] = []
        while index < length:
            char = text[index]
            if char == quote:
                index += 1
                break
            buf.append(char)
            index += 1
        return "".join(buf), index
    buf = []
    while index < length and text[index] not in " \t\r\n;&|<>()":
        buf.append(text[index])
        index += 1
    return "".join(buf), index


def _redirect_targets(segment: str) -> "list[str]":
    """提取段内所有输出重定向目标（引号内的 > 不算；2>&1 之类 fd 复制跳过）。"""
    targets: list[str] = []
    index = 0
    length = len(segment)
    quote = ""
    while index < length:
        char = segment[index]
        if quote:
            if char == "\\" and quote == '"' and index + 1 < length:
                index += 2
                continue
            if char == quote:
                quote = ""
            index += 1
            continue
        if char in ("'", '"'):
            quote = char
            index += 1
            continue
        if char == "\\" and index + 1 < length:
            index += 2
            continue
        if char != ">":
            index += 1
            continue
        cursor = index + 1
        if cursor < length and segment[cursor] in (">", "|"):
            cursor += 1
        while cursor < length and segment[cursor] in " \t":
            cursor += 1
        if cursor >= length:
            break
        if segment[cursor] == "&":  # >&2 / >&1：fd 复制，不是文件
            index = cursor + 1
            continue
        token, index = _read_token(segment, cursor)
        if token:
            targets.append(token)
    return targets


def _tokens(text: str) -> "list[str]":
    """切分命令词（引号包裹的内容合成一个 token，反斜杠原样保留）。"""
    tokens: list[str] = []
    index = 0
    length = len(text)
    while index < length:
        char = text[index]
        if char in " \t\r\n;|&()<>":
            index += 1
            continue
        if char in ("'", '"'):
            token, index = _read_token(text, index)
            tokens.append(token)
            continue
        buf: list[str] = []
        while index < length:
            char = text[index]
            if char in " \t\r\n;|&()<>":
                break
            if char in ("'", '"'):
                quoted, index = _read_token(text, index)
                buf.append(quoted)
                continue
            if char == "\\" and index + 1 < length:
                buf.append(char)
                buf.append(text[index + 1])
                index += 2
                continue
            buf.append(char)
            index += 1
        tokens.append("".join(buf))
    return tokens


_WRAPPERS = frozenset({"sudo", "env", "time", "nohup", "command", "exec", "nice", "runas"})
_PYTHON_CMDS = frozenset({"python", "python3", "pythonw", "py"})
_NODE_CMDS = frozenset({"node", "nodejs"})
_SHELL_CMDS = frozenset({"bash", "sh", "zsh", "dash", "ksh"})


def _cmd_basename(token: str) -> str:
    value = token.replace("\\", "/").rsplit("/", 1)[-1].lower()
    if value.endswith(".exe"):
        value = value[:-4]
    return value


def _command_index(tokens: "list[str]") -> "int | None":
    """命令词下标（跳过 ``sudo``/``env`` 之类前缀与 ``X=1`` 赋值）。

    取位置参数必须从这里 +1 开始：否则 ``X=1 mkdir work/x`` 会把命令名 ``mkdir``
    当成第一个落点，合法子目录写入被误判成根目录产物。
    """
    index = 0
    while index < len(tokens):
        token = tokens[index]
        lowered = token.lower()
        if lowered in _WRAPPERS or _ENV_ASSIGN.match(token):
            index += 1
            continue
        if token.startswith("-"):
            index += 1
            continue
        return index
    return None


def _command_word(tokens: "list[str]") -> "str | None":
    index = _command_index(tokens)
    if index is None:
        return None
    return _cmd_basename(tokens[index])


def _positionals(tokens: "list[str]", start: int,
                 value_options: "frozenset[str]" = frozenset()) -> "list[str]":
    """从 start 起取位置参数（跳过选项与「选项 + 值」里的值）。"""
    out: list[str] = []
    index = start
    while index < len(tokens):
        token = tokens[index]
        lowered = token.lower()
        if token.startswith("--") and "=" in token:
            index += 1
            continue
        if lowered in value_options:
            index += 2
            continue
        if token.startswith("-") and token != "-":
            index += 1
            continue
        if _SINGLE_LETTER_OPTION.match(token):
            index += 1
            continue
        out.append(token)
        index += 1
    return out


def _value_of(tokens: "list[str]", names: "tuple[str, ...]",
              case_sensitive: bool = True) -> "str | None":
    """取 ``-x value`` / ``-x=value`` / ``--name value`` / ``--name=value`` 的值。

    POSIX 短选项 ``-x`` 与 ``-X`` 语义不同，默认区分大小写；PowerShell 参数与
    长选项不区分大小写，调用方传 ``case_sensitive=False``。
    """
    for index, token in enumerate(tokens):
        for name in names:
            if name.startswith("--"):
                if token.lower() == name.lower():
                    return tokens[index + 1] if index + 1 < len(tokens) else None
                if token.lower().startswith(name.lower() + "="):
                    return token[len(name) + 1:]
            elif case_sensitive:
                if token == name:
                    return tokens[index + 1] if index + 1 < len(tokens) else None
                if token.startswith(name + "="):
                    return token[len(name) + 1:]
            else:
                if token.lower() == name.lower():
                    return tokens[index + 1] if index + 1 < len(tokens) else None
                if token.lower().startswith(name.lower() + "="):
                    return token[len(name) + 1:]
    return None


_HEREDOC_MARK = re.compile(
    r"<<-?\s*(?P<quote>['\"]?)(?P<delim>[A-Za-z_][A-Za-z0-9_]*)(?P=quote)")


def _heredoc_blocks(text: str) -> "tuple[str, list[tuple[str, str, str, str]]]":
    """剥离 heredoc 正文，返回 (去掉正文后的文本, [(前缀, 后缀, 正文, 之前文本)...])。

    引入行上 ``<<MARKER`` 之后的文本（重定向、管道、``&&`` 后续命令）必须保留回
    待判定文本：``cat <<'EOF' > root.md`` 与 ``cat > root.md <<'EOF'`` 是同一种
    写入，丢掉后半段就等于静默放行。``前缀``/``后缀`` 同时供解释器识别使用。

    ``之前文本`` 是引入行 ``<<MARKER`` 之前的原文（前面所有行 + 本行前缀），
    供 ``_judge_terminal`` 按原文顺序推进 ``cd`` 后得到正文的判定基准。

    终止符缺失时原样保留（不猜内容，fail-open）。
    """
    lines = text.split("\n")
    kept: list[str] = []
    blocks: list[tuple[str, str, str, str]] = []
    index = 0
    while index < len(lines):
        line = lines[index]
        match = _HEREDOC_MARK.search(line)
        if match is None:
            kept.append(line)
            index += 1
            continue
        delimiter = match.group("delim")
        cursor = index + 1
        body: list[str] = []
        while cursor < len(lines) and lines[cursor].strip() != delimiter:
            body.append(lines[cursor])
            cursor += 1
        if cursor >= len(lines):
            kept.extend(lines[index:])
            break
        prefix = line[:match.start()]
        suffix = line[match.end():]
        blocks.append((prefix, suffix, "\n".join(body), "\n".join(kept + [prefix])))
        kept.append(prefix + suffix)
        index = cursor + 1
    return "\n".join(kept), blocks


def _mentions_interpreter(text: str) -> bool:
    for token in _tokens(text):
        name = _cmd_basename(token)
        if name in _PYTHON_CMDS or name in _NODE_CMDS:
            return True
    return False


def _runs_as_shell(prefix: str, suffix: str) -> bool:
    """heredoc 引入行是否把正文交给 shell 执行（``bash <<EOF``、``cat <<EOF | bash``）。

    接收正文的是引入行上 ``<<MARKER`` **之前**命令链 / 管道里最后一个命令词：
    ``cd work && bash <<'EOF'`` 的接收者是 ``bash``，只看段首会把 ``cd`` 当成命令词。
    ``<<MARKER`` 之后紧跟管道（``cat <<'EOF' | bash``）时，管道末段的命令也接收正文。
    ``cat > bash-notes.md <<EOF`` 这类文件名不会被误认。
    """
    chain = _split_shell(prefix, ("||", "|", "&&", ";", "\n", "\r", "&"))
    if chain and _command_word(_tokens(chain[-1])) in _SHELL_CMDS:
        return True
    tail = suffix.lstrip()
    if tail.startswith("|") and not tail.startswith("||"):
        stages = _split_shell(tail, ("||", "|"))
        if stages and _command_word(_tokens(stages[-1])) in _SHELL_CMDS:
            return True
    return False


# =====================================================================
# ⑥ 脚本内容（execute_code / 内联 python / node / heredoc 脚本）
# =====================================================================

_PY_OPEN = re.compile(
    r"\bopen\s*\(\s*(?P<q>['\"])(?P<path>[^'\"]*)(?P=q)\s*,\s*"
    r"(?:mode\s*=\s*)?(?P<q2>['\"])(?P<mode>[^'\"]*)(?P=q2)")
_PY_PATH_WRITE = re.compile(
    r"\bPath\s*\(\s*(?P<q>['\"])(?P<path>[^'\"]*)(?P=q)\s*\)\s*\.\s*"
    r"(?:write_text|write_bytes|touch|mkdir)\s*\(")
_PY_MAKEDIRS = re.compile(
    r"\b(?:os\.makedirs|os\.mkdir)\s*\(\s*(?P<q>['\"])(?P<path>[^'\"]*)(?P=q)")
_PY_SHUTIL = re.compile(
    r"\bshutil\.(?:copy|copy2|copyfile|move)\s*\(\s*(?P<q>['\"])(?P<src>[^'\"]*)(?P=q)"
    r"\s*,\s*(?P<q2>['\"])(?P<path>[^'\"]*)(?P=q2)")
_PY_OS_RENAME = re.compile(
    r"\bos\.(?:rename|replace)\s*\(\s*(?P<q>['\"])(?P<src>[^'\"]*)(?P=q)"
    r"\s*,\s*(?P<q2>['\"])(?P<path>[^'\"]*)(?P=q2)")
_TOOL_WRITE_CALL = re.compile(
    r"\b(?:write_file|patch)\s*\(\s*(?:path\s*=\s*)?(?P<q>['\"])(?P<path>[^'\"]*)(?P=q)")
_JS_WRITE = re.compile(
    r"\b(?:fs|fsp|fs\.promises|require\s*\(\s*['\"]fs['\"]\s*\))\s*\.\s*"
    r"(?:writeFileSync|writeFile|appendFileSync|appendFile)\s*\(\s*"
    r"(?P<q>['\"])(?P<path>[^'\"]*)(?P=q)")
_JS_MKDIR = re.compile(
    r"\b(?:fs|fsp|fs\.promises|require\s*\(\s*['\"]fs['\"]\s*\))\s*\.\s*"
    r"(?:mkdirSync|mkdir)\s*\(\s*(?P<q>['\"])(?P<path>[^'\"]*)(?P=q)")
_JS_COPY = re.compile(
    r"\b(?:fs|fsp|fs\.promises|require\s*\(\s*['\"]fs['\"]\s*\))\s*\.\s*"
    r"(?:copyFileSync|copyFile|renameSync|rename)\s*\(\s*"
    r"(?P<q>['\"])(?P<src>[^'\"]*)(?P=q)\s*,\s*(?P<q2>['\"])(?P<path>[^'\"]*)(?P=q2)")
_CHDIR = re.compile(r"(?:\bos\.)?\bchdir\s*\(")


def _strip_code_noise(code: str) -> str:
    """去掉注释与字符串字面量，只留代码骨架（用于找 ``chdir(`` 这类调用）。

    注释或字符串里出现 ``os.chdir(`` 不该让整段判定失效——那是 fail-open 的误触发面。
    扫描不追求完整词法：遇到不配对引号原样保留剩余文本，方向仍是放行。
    """
    out: list[str] = []
    index = 0
    length = len(code)
    quote = ""
    while index < length:
        char = code[index]
        if quote:
            if char == "\\" and index + 1 < length:
                index += 2
                continue
            if code.startswith(quote, index):
                index += len(quote)
                quote = ""
                continue
            index += 1
            continue
        if char == "#":
            while index < length and code[index] != "\n":
                index += 1
            continue
        if char in ("'", '"'):
            triple = char * 3
            if code.startswith(triple, index):
                quote = triple
                index += 3
            else:
                quote = char
                index += 1
            continue
        out.append(char)
        index += 1
    return "".join(out)


def _judge_code(code: str, cwd: str, root: str) -> "Finding | None":
    """脚本写文件判定：只认字面量路径；变量/动态路径一律放行。"""
    if not isinstance(code, str) or not code.strip():
        return None
    if _CHDIR.search(_strip_code_noise(code)):
        # 代码中途 chdir 后路径基准不可静态确定 → 整体放行（fail-open）
        logger.debug("root-output-guard: 脚本含 chdir，基准不可确定，放行")
        return None
    hits: "list[tuple[int, str, str]]" = []
    for match in _PY_OPEN.finditer(code):
        if re.search(r"[wax]", match.group("mode")):
            hits.append((match.start(), match.group("path"), _KIND_SCRIPT))
    for match in _PY_PATH_WRITE.finditer(code):
        hits.append((match.start(), match.group("path"), _KIND_SCRIPT))
    for match in _PY_MAKEDIRS.finditer(code):
        hits.append((match.start(), match.group("path"), _KIND_SCRIPT))
    for match in _PY_SHUTIL.finditer(code):
        hits.append((match.start(), match.group("path"), _KIND_SCRIPT))
    for match in _PY_OS_RENAME.finditer(code):
        hits.append((match.start(), match.group("path"), _KIND_SCRIPT))
    for match in _TOOL_WRITE_CALL.finditer(code):
        hits.append((match.start(), match.group("path"), _KIND_WRITE_TOOL))
    for match in _JS_WRITE.finditer(code):
        hits.append((match.start(), match.group("path"), _KIND_SCRIPT))
    for match in _JS_MKDIR.finditer(code):
        hits.append((match.start(), match.group("path"), _KIND_SCRIPT))
    for match in _JS_COPY.finditer(code):
        hits.append((match.start(), match.group("path"), _KIND_SCRIPT))
    hits.sort(key=lambda item: item[0])
    for _, raw, kind in hits:
        finding = _file_target(raw, cwd, root, kind)
        if finding is not None:
            return finding
    return None


# =====================================================================
# ⑦ 单段命令判定
# =====================================================================

_CD_RE = re.compile(r"^\(*\s*(?:cd|pushd)\s+(?:/d\s+)?(.+?)\)*$", re.IGNORECASE)
_CD_BARE_RE = re.compile(r"^\(*\s*(?:cd|pushd)\s*\)*$", re.IGNORECASE)
_EMBED_SHELL_RE = re.compile(
    r"^(?:pwsh|powershell|powershell\.exe|cmd|cmd\.exe|bash|sh|zsh|dash)"
    r"\s+(?:-[A-Za-z]+\s+)*(?:-[lc]?c|/c|/k|-command)\s+(?P<body>.+)$",
    re.IGNORECASE | re.DOTALL)

_MAX_NEST = 2

_COPY_CMDS = frozenset({"cp", "copy", "mv", "move", "install", "rsync", "xcopy"})
_TEE_CMDS = frozenset({"tee", "tee-object"})
_MKDIR_CMDS = frozenset({"mkdir", "md", "new-item"})
_TOUCH_CMDS = frozenset({"touch"})
_PWSH_WRITE_CMDS = frozenset({"set-content", "add-content", "out-file"})
# touch 的 -d/--date、-r/--reference、-t 各带一个取值：取值不是落点，
# 不跳过就会把 `touch -d 2020-01-01 work/a.txt` 误判成根目录文件 2020-01-01。
_TOUCH_VALUE_OPTIONS = frozenset({"-d", "--date", "-r", "--reference", "-t"})


def _judge_segment(segment: str, cwd: str, root: str, depth: int = 0) -> "Finding | None":
    """判定单个命令段（已按 ; && | 切分）。"""
    text = segment.strip()
    if not text:
        return None

    # 内嵌 shell 载体：bash -c "…" / cmd /c "…" / pwsh -Command "…"
    if depth < _MAX_NEST:
        embedded = _EMBED_SHELL_RE.match(text)
        if embedded is not None:
            body = _strip_outer_quotes(embedded.group("body").strip())
            finding = _judge_terminal(body, cwd, root, depth + 1)
            if finding is not None:
                return finding

    # 输出重定向（引号内的 > 不算）
    for target in _redirect_targets(text):
        finding = _file_target(target, cwd, root, _KIND_REDIRECT)
        if finding is not None:
            return finding

    tokens = _tokens(text)
    if not tokens:
        return None
    index = _command_index(tokens)
    if index is None:
        return None
    command = _cmd_basename(tokens[index])
    start = index + 1  # 位置参数从命令词之后开始（wrapper / X=1 前缀不算落点）

    if command in _TEE_CMDS:
        for target in _positionals(tokens, start):
            finding = _file_target(target, cwd, root, _KIND_TEE)
            if finding is not None:
                return finding
        return None

    if command in _TOUCH_CMDS:
        for target in _positionals(tokens, start, _TOUCH_VALUE_OPTIONS):
            finding = _file_target(target, cwd, root, _KIND_TOUCH)
            if finding is not None:
                return finding
        return None

    if command in _MKDIR_CMDS:
        explicit = _value_of(tokens, ("-path", "-literalpath"), case_sensitive=False)
        if explicit:
            targets = [explicit]
        else:
            targets = _positionals(
                tokens, start,
                frozenset({"-m", "--mode", "-itemtype", "-value", "-target"}))
        for target in targets:
            if not target:
                continue
            finding = _mkdir_target(target, cwd, root, _KIND_MAKE_DIR)
            if finding is not None:
                return finding
        return None

    if command in _COPY_CMDS:
        target_dir = _value_of(tokens, ("-t", "--target-directory", "-destination"))
        if target_dir is not None:
            return _dir_target(target_dir, cwd, root, _KIND_COPY)
        positionals = _positionals(tokens, start)
        if len(positionals) < 2:
            return None
        return _dir_target(positionals[-1], cwd, root, _KIND_COPY)

    if command == "curl":
        return _judge_curl(tokens, cwd, root, start)
    if command == "wget":
        return _judge_wget(tokens, cwd, root, start)
    if command == "git":
        return _judge_git_clone(tokens, cwd, root, start)
    if command == "gh":
        return _judge_gh_clone(tokens, cwd, root, start)
    if command == "tar":
        return _judge_tar(tokens, cwd, root, start)
    if command == "unzip":
        return _judge_unzip(tokens, cwd, root, start)
    if command in ("7z", "7za", "7zr"):
        return _judge_7z(tokens, cwd, root, start)
    if command == "zip":
        positionals = _positionals(tokens, start)
        if positionals:
            return _file_target(positionals[0], cwd, root, _KIND_ARCHIVE)
        return None
    if command in _PWSH_WRITE_CMDS:
        explicit = _value_of(tokens, ("-path", "-filepath", "-literalpath"), case_sensitive=False)
        if explicit:
            targets = [explicit]
        else:
            targets = _positionals(
                tokens, start, frozenset({"-encoding", "-value", "-inputobject"}))
        for target in targets:
            if not target:
                continue
            finding = _file_target(target, cwd, root, _KIND_REDIRECT)
            if finding is not None:
                return finding
        return None
    if command == "expand-archive":
        destination = _value_of(
            tokens, ("-destinationpath", "-destination"), case_sensitive=False)
        if destination is None:
            return _unknown_at_cwd(cwd, root, _KIND_EXTRACT)
        return _dir_target(destination, cwd, root, _KIND_EXTRACT)

    if command in _PYTHON_CMDS and depth < _MAX_NEST:
        code = _inline_python(tokens, start)
        if code:
            return _judge_code(code, cwd, root)
        return None
    if command in _NODE_CMDS and depth < _MAX_NEST:
        code = _value_of(tokens, ("-e", "--eval", "-p", "--print"))
        if code:
            return _judge_code(code, cwd, root)
        return None

    return None


def _inline_python(tokens: "list[str]", start: int = 1) -> "str | None":
    for index in range(start, len(tokens)):
        if tokens[index] == "-c" and index + 1 < len(tokens):
            return tokens[index + 1]
    return None


def _judge_curl(tokens: "list[str]", cwd: str, root: str, start: int = 1) -> "Finding | None":
    output_dir = _value_of(tokens, ("--output-dir",))
    remote_name = False
    for index in range(start, len(tokens)):
        token = tokens[index]
        lowered = token.lower()
        if token == "-o" or lowered in ("--output", "--output-document"):
            value = tokens[index + 1] if index + 1 < len(tokens) else ""
            if not value or value == "-":
                return None
            return _file_target(value, cwd, root, _KIND_DOWNLOAD)
        if lowered.startswith("--output=") or lowered.startswith("--output-document="):
            value = token.split("=", 1)[1]
            if not value or value == "-":
                return None
            return _file_target(value, cwd, root, _KIND_DOWNLOAD)
        if lowered == "--remote-name":
            remote_name = True
            continue
        if token.startswith("-") and not token.startswith("--"):
            body = token[1:]
            pos_lower = body.find("o")
            pos_upper = body.find("O")
            if pos_lower >= 0 and (pos_upper < 0 or pos_lower < pos_upper):
                value = body[pos_lower + 1:].lstrip("=")
                if value:
                    if value == "-":
                        return None
                    return _file_target(value, cwd, root, _KIND_DOWNLOAD)
                if index + 1 >= len(tokens):
                    return None
                value = tokens[index + 1]
                if value == "-":
                    return None
                return _file_target(value, cwd, root, _KIND_DOWNLOAD)
            if pos_upper >= 0:
                if body[pos_upper + 1:].startswith("-"):
                    return None  # -O- ：写 stdout
                remote_name = True
                continue
    if not remote_name:
        return None
    if output_dir is not None:
        return _dir_target(output_dir, cwd, root, _KIND_DOWNLOAD)
    return _unknown_at_cwd(cwd, root, _KIND_DOWNLOAD)


def _judge_wget(tokens: "list[str]", cwd: str, root: str, start: int = 1) -> "Finding | None":
    if any(token.lower() == "--spider" for token in tokens):
        return None  # 只探测，不落盘
    prefix = _value_of(tokens, ("-P", "--directory-prefix"))
    if prefix is not None:
        return _dir_target(prefix, cwd, root, _KIND_DOWNLOAD)
    output = _value_of(tokens, ("-O", "--output-document"))
    if output is not None:
        if output == "-":
            return None
        return _file_target(output, cwd, root, _KIND_DOWNLOAD)
    for token in tokens[start:]:
        if token.startswith("-") and not token.startswith("--") and "O" in token:
            glued = token.split("O", 1)[1].lstrip("=")
            if glued == "-":
                return None
            if glued:
                return _file_target(glued, cwd, root, _KIND_DOWNLOAD)
            return _unknown_at_cwd(cwd, root, _KIND_DOWNLOAD)
    return _unknown_at_cwd(cwd, root, _KIND_DOWNLOAD)


# git 的全局选项（写在子命令之前）：带取值的必须连取值一起跳过，否则
# `git -C <dir> clone …` 会把 <dir> 当成子命令、整条命令短路放行。
_GIT_GLOBAL_VALUE_OPTIONS = frozenset({
    "-C", "-c", "--git-dir", "--work-tree", "--namespace", "--config-env",
    "--exec-path", "--super-prefix",
})


def _git_subcommand(tokens: "list[str]", start: int) -> "tuple[str | None, int]":
    """返回 (子命令名, 子命令之后的起始下标)；跳过子命令前的全局选项及其取值。"""
    index = start
    while index < len(tokens):
        token = tokens[index]
        if token in _GIT_GLOBAL_VALUE_OPTIONS:
            index += 2
            continue
        if token.startswith("-"):
            index += 1
            continue
        return token.lower(), index + 1
    return None, index


def _judge_git_clone(tokens: "list[str]", cwd: str, root: str,
                     start: int = 1) -> "Finding | None":
    subcommand, after = _git_subcommand(tokens, start)
    if subcommand != "clone":
        return None
    for index in range(start, after - 1):
        if tokens[index] != "-C":
            continue
        changed = _normalize(tokens[index + 1], cwd)
        if changed is None:
            return None  # -C 目标不可解析：落点不可确定 → 放行
        cwd = changed
    options_with_value = frozenset({
        "-b", "--branch", "-o", "--origin", "--depth", "--reference", "-c", "--config",
        "--separate-git-dir", "--template", "-j", "--jobs", "--filter", "--shallow-since",
        "--shallow-exclude", "--server-option", "-u", "--upload-pack",
    })
    positionals = _positionals(tokens, after, options_with_value)
    if len(positionals) >= 2:
        return _dir_target(positionals[1], cwd, root, _KIND_CLONE)
    return _unknown_at_cwd(cwd, root, _KIND_CLONE)


def _judge_gh_clone(tokens: "list[str]", cwd: str, root: str,
                    start: int = 1) -> "Finding | None":
    words = [token.lower() for token in tokens]
    if len(words) <= start + 1 or words[start] != "repo" or words[start + 1] != "clone":
        return None
    positionals = _positionals(tokens, start + 2)
    if len(positionals) >= 2:
        return _dir_target(positionals[1], cwd, root, _KIND_CLONE)
    return _unknown_at_cwd(cwd, root, _KIND_CLONE)


_TAR_SHORT_FLAGS = re.compile(r"^-[A-Za-z]+$")
_TAR_BARE_FLAGS = re.compile(r"^[A-Za-z]+$")


def _judge_tar(tokens: "list[str]", cwd: str, root: str, start: int = 1) -> "Finding | None":
    letters: "set[str]" = set()
    long_flags: "set[str]" = set()
    for token in tokens[start:]:
        if token.startswith("--"):
            long_flags.add(token.lower())
        elif _TAR_SHORT_FLAGS.match(token):
            letters.update(token[1:])
        elif _TAR_BARE_FLAGS.match(token) and not letters and not long_flags:
            letters.update(token)  # 老式无 dash 写法：tar czf …
    extract = "x" in letters or bool(long_flags & {"--extract", "--get"})
    create = "c" in letters or bool(long_flags & {"--create", "--append"})
    if extract:
        directory = _value_of(tokens, ("-C", "--directory"))
        if directory is not None:
            return _dir_target(directory, cwd, root, _KIND_EXTRACT)
        if tokens and tokens[-1] in ("-C", "--directory"):
            return None  # -C 没给取值：命令本身会报错，落点不可确定 → 放行
        return _unknown_at_cwd(cwd, root, _KIND_EXTRACT)
    if create:
        archive = _value_of(tokens, ("-f", "--file"))
        if archive is None:
            # 短选项簇里的 f（tar -czf out.tar.gz dir）：值紧随其后
            for position, token in enumerate(tokens[start:], start=start):
                if token.startswith("-") and not token.startswith("--") \
                        and "f" in token[1:] and position + 1 < len(tokens):
                    archive = tokens[position + 1]
                    break
        if archive is not None and archive != "-":
            return _file_target(archive, cwd, root, _KIND_ARCHIVE)
    return None


def _judge_unzip(tokens: "list[str]", cwd: str, root: str,
                 start: int = 1) -> "Finding | None":
    if any(token.lower() in ("-l", "-t", "-v", "-z", "-p") for token in tokens[start:]):
        return None  # 列表/测试/查看模式：不解包
    directory = _value_of(tokens, ("-d",))
    if directory is not None:
        return _dir_target(directory, cwd, root, _KIND_EXTRACT)
    return _unknown_at_cwd(cwd, root, _KIND_EXTRACT)


def _judge_7z(tokens: "list[str]", cwd: str, root: str, start: int = 1) -> "Finding | None":
    words = [token.lower() for token in tokens]
    if len(words) <= start:
        return None
    mode = words[start]
    if mode in ("x", "e"):
        for token in tokens[start + 1:]:
            if token.lower().startswith("-o"):
                value = token[2:]
                if value:
                    return _dir_target(value, cwd, root, _KIND_EXTRACT)
        return _unknown_at_cwd(cwd, root, _KIND_EXTRACT)
    if mode in ("a", "u"):
        positionals = _positionals(tokens, start + 1)
        if positionals:
            return _file_target(positionals[0], cwd, root, _KIND_ARCHIVE)
    return None


# =====================================================================
# ⑧ 整条命令判定
# =====================================================================

def _match_paren(text: str, start: int) -> int:
    """返回与 ``text[start]`` 处 ``(`` 配对的 ``)`` 下标；不配对返回 -1。"""
    depth = 0
    index = start
    quote = ""
    while index < len(text):
        char = text[index]
        if quote:
            if quote == '"' and char == "\\" and index + 1 < len(text):
                index += 2
                continue
            if char == quote:
                quote = ""
            index += 1
            continue
        if char in ("'", '"'):
            quote = char
            index += 1
            continue
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth == 0:
                return index
        index += 1
    return -1


def _cut_redirects(text: str) -> str:
    """截掉段内的重定向子句：``cd work 2>/dev/null`` → ``cd work``。

    ``cd`` 只吃一个操作数，第一个引号外的 ``<``/``>`` 之后都是重定向。操作符前
    紧贴的纯数字且再往前是空白时，那是文件描述符（``2>``），一并截掉；
    ``cd work2>f`` 里的 ``2`` 属于目录名，不能当 fd。
    """
    quote = ""
    for index, char in enumerate(text):
        if quote:
            if char == quote:
                quote = ""
            continue
        if char in ("'", '"'):
            quote = char
            continue
        if char not in "<>":
            continue
        start = index
        while start > 0 and text[start - 1].isdigit():
            start -= 1
        if start > 0 and not text[start - 1].isspace():
            start = index
        if start > 0 and text[start - 1] == "&":
            start -= 1
        return text[:start].rstrip()
    return text.strip()


_CD_OPTION_WORDS = frozenset({"-l", "-p", "-e", "-@", "--", "/d"})
_CD_STACK_JUMP = re.compile(r"^[+-]\d+$")
_POPD_RE = re.compile(r"^\(*\s*popd\s*\)*$", re.IGNORECASE)


def _strip_cd_options(text: str) -> str:
    """去掉 ``cd`` 的选项词（``-L``/``-P``/``--``/``/d``），只留目标。

    只有选项没有目标（``cd --``）返回空串，按「cd 无目标」处理。
    """
    value = text.strip()
    while True:
        parts = value.split(None, 1)
        if parts[0].lower() not in _CD_OPTION_WORDS:
            return value
        if len(parts) == 1:
            return ""
        value = parts[1]


def _looks_absolute(text: str) -> bool:
    value = _strip_outer_quotes(_expand_env(text).strip()).replace("\\", "/")
    return (bool(_DRIVE_ABS.match(value)) or value.startswith("/")
            or value == "~" or value.startswith("~/"))


def _cd_step(segment: str, base: "str | None", recover: bool = True) -> "tuple[bool, str | None]":
    """识别换目录命令，返回 ``(是否换目录, 换后的 cwd)``。

    cwd 为 None 表示换到哪儿静态不可确定：``cd`` 无目标、``cd -``、``popd``、
    目录栈跳转（``pushd +1``）、目标不可解析。调用方据此对该段之后放行
    （fail-open）。``base`` 已是 None 时只有绝对路径能把基准重新钉死，
    且仅在 ``recover`` 为真（无条件执行的位置）时才这么做——``||`` 右侧可能
    根本不执行，拿它恢复会误判成根目录产物。
    """
    text = _cut_redirects(segment.strip())
    if _POPD_RE.match(text) or _CD_BARE_RE.match(text):
        return True, None
    match = _CD_RE.match(text)
    if match is None:
        return False, base
    target = _strip_cd_options(match.group(1))
    if not target or target == "-" or _CD_STACK_JUMP.match(target):
        return True, None
    if base is None:
        if not recover or not _looks_absolute(target):
            return True, None
        return True, _normalize(target, None)
    return True, _normalize(target, base)


def _walk_unit(unit: str, before_sep: str, after_sep: str, current: "str | None",
               chain_cd: bool,
               items: "list[tuple[str, str | None]]") -> "tuple[str | None, bool]":
    """结算一个命令单元（一条管道），把待判定段连同各自 cwd 追加到 ``items``。

    ``|`` 的每一段继承管道入口 cwd——管道段跑在子 shell 里，段内 ``cd`` 不写回
    外层（``after_sep`` / ``before_sep`` 为 ``|`` 即属管道）。``&&`` / ``;`` /
    换行按原文顺序传播 ``cd``；``||`` 左侧出现过 ``cd`` 时基准不确定，后续 cwd
    置 None（fail-open）；``&``（后台作业）同样不写回。
    """
    if before_sep in (";", "\n"):
        chain_cd = False
    elif before_sep == "||" and chain_cd:
        current = None
        chain_cd = False
    stages = [stage.strip() for stage in _split_shell(unit, ("|",)) if stage.strip()]
    if not stages:
        return current, chain_cd
    if before_sep in ("|", "&") or after_sep in ("|", "&"):
        # 管道段 / 后台作业在子进程里跑：cd 只影响自己，不写回外层
        for stage in stages:
            items.append((stage, current))
        return current, chain_cd
    new_cwd = current
    had_cd = False
    recover = before_sep != "||"  # || 右侧可能不执行：不能用它恢复未知基准
    for stage in stages:
        is_cd, stage_cwd = _cd_step(stage, current, recover)
        items.append((stage, current))
        if not is_cd:
            continue
        had_cd = True
        new_cwd = stage_cwd
    if had_cd:
        chain_cd = True
    return new_cwd, chain_cd


def _walk_commands(text: str, cwd: "str | None") -> "tuple[list[tuple[str, str | None]], str | None]":
    """按原文顺序切分命令并推进 ``cd``：返回 ``([(段文本, 该段 cwd)], 末尾 cwd)``。

    「当前 cwd」是显式状态，沿所有分割器传播：管道 ``|``、``&&``、``||``、
    ``;``、换行、后台 ``&``、子 shell ``( … )``（内部单独推进，退出后恢复外层）
    与 heredoc 正文（调用方用末尾 cwd 作正文基准）。段 cwd 为 None 表示基准
    不可静态确定，调用方对该段放行（fail-open）。
    """
    items: "list[tuple[str, str | None]]" = []
    current: "str | None" = cwd
    chain_cd = False       # 当前 && 链里出现过 cd：|| 回退后基准不确定
    pending = ""           # 连接下一个单元的分隔符
    buf: "list[str]" = []
    quote = ""
    index = 0
    length = len(text)

    def settle(separator: str) -> None:
        nonlocal current, chain_cd, pending
        unit = "".join(buf).strip()
        buf.clear()
        current, chain_cd = _walk_unit(unit, pending, separator, current, chain_cd, items)
        pending = separator

    while index < length:
        char = text[index]
        if quote == "'":
            buf.append(char)
            if char == "'":
                quote = ""
            index += 1
            continue
        if quote == '"':
            if char == "\\" and index + 1 < length:
                buf.append(char)
                buf.append(text[index + 1])
                index += 2
                continue
            buf.append(char)
            if char == '"':
                quote = ""
            index += 1
            continue
        if char in ("'", '"'):
            quote = char
            buf.append(char)
            index += 1
            continue
        if char == "(":
            close = _match_paren(text, index)
            if close >= 0:
                unit = "".join(buf).strip()
                buf.clear()
                current, chain_cd = _walk_unit(unit, pending, "", current, chain_cd, items)
                pending = ""
                inner, _ = _walk_commands(text[index + 1:close], current)
                items.extend(inner)
                index = close + 1
                continue
            buf.append(char)  # 括号不配对：按普通字符处理，cd 照常推进
            index += 1
            continue
        if text.startswith("&&", index):
            settle("&&")
            index += 2
            continue
        if text.startswith("||", index):
            settle("||")
            index += 2
            continue
        if char == "|" and not (index > 0 and text[index - 1] == ">"):
            settle("|")
            index += 1
            continue
        if char == ";":
            settle(";")
            index += 1
            continue
        if char in ("\n", "\r"):
            settle("\n")
            index += 1
            continue
        if char == "&":
            if index + 1 < length and text[index + 1] == ">":
                buf.append(char)  # &> 合并重定向
                index += 1
                continue
            if index > 0 and text[index - 1] == ">":
                buf.append(char)  # >& 是 fd 复制
                index += 1
                continue
            settle("&")
            index += 1
            continue
        if char == "\\" and index + 1 < length:
            buf.append(char)
            buf.append(text[index + 1])
            index += 2
            continue
        buf.append(char)
        index += 1
    if quote:
        return items, current  # 引号不配对：剩余文本不判，已切出的段照常
    settle("")
    return items, current


def _cwd_before(text: str, cwd: "str | None") -> "str | None":
    """按原文顺序推进 ``text`` 里的 ``cd``，返回执行完后的 cwd。

    与 ``_judge_terminal`` 主循环共用 ``_walk_commands``，所以``|``/``&&``/``||``/
    ``;``/换行/子 shell 的传播规则与逐段判定完全一致；``cd`` 不可解析返回 None，
    调用方对依赖该基准的正文放行（fail-open）。
    """
    _, final = _walk_commands(text, cwd)
    return final


def _complex_syntax(command: str) -> "str | None":
    """返回命令里第一处「本插件不做静态解析」的 shell 语法；None = 简单字面量写法。

    simple 模式（默认）在 ``_judge_terminal`` 入口用它早退放行。理由：这不是 shell
    解析器，管道／heredoc／子 shell／后台作业里的 cwd 传播无法可靠静态推导，硬猜只会
    一边漏拦一边误拦。``&&`` / ``||`` 链与 ``&>`` / ``>&`` / ``>|`` 不算复杂语法——
    它们不引入新的执行上下文，按字面量路径判定即可。

    返回的字符串是给 DEBUG 日志看的原因，同时充当「命中」的哨兵（非 None 即命中）。
    """
    index = 0
    length = len(command)
    while index < length:
        char = command[index]
        following = command[index + 1] if index + 1 < length else ""
        if char == "&":
            if following in ("&", ">"):
                index += 2  # && 链 / &> 合并重定向：支持
                continue
            return "后台作业 &"
        if char == ">":
            if following in ("&", "|"):
                index += 2  # >& fd 复制 / >| noclobber 覆写：支持
                continue
            index += 1
            continue
        if char == "|":
            if following == "|":
                index += 2  # || 链：支持
                continue
            return "管道 |"
        if char == "$":
            return "命令替换 $(" if following == "(" else "未展开变量 $"
        if char == "`":
            return "反引号命令替换"
        if char in "()":
            return "子 shell 括号"
        if char == ";":
            return "分号 ;"
        if char == "<" and following == "<":
            return "heredoc <<"
        index += 1
    return None


_BACKGROUND_AMP = re.compile(r"(?:^|[^&>])&(?:[^&>]|$)")
_QUOTE_MASK_CHAR = "~"


def _mask_quoted(text: str) -> str:
    """把引号内（含引号本身）的字符替换成占位符，只留引号外的 shell 语法。

    引号里的 ``&`` 是字面量（``echo "a & b"``、URL 里的 ``?a=1&b=2``），不是后台
    操作符；不屏蔽就会被误当成后台作业。未闭合的引号按「到结尾都算引号内」处理：
    shell 里未闭合引号的后续内容不会按命令执行，屏蔽它符合「宁可漏拦」的取舍。
    """
    chars: "list[str]" = []
    quote = ""
    escaped = False
    for char in text:
        if quote:
            chars.append(_QUOTE_MASK_CHAR)
            if escaped:
                escaped = False
            elif char == "\\" and quote == '"':
                escaped = True
            elif char == quote:
                quote = ""
            continue
        if char in "\"'":
            quote = char
            chars.append(_QUOTE_MASK_CHAR)
            continue
        chars.append(char)
    return "".join(chars)


def _has_background_operator(command: str) -> bool:
    """命令（引号外）是否含裸 ``&``：``&&`` / ``&>`` / ``2>&1`` / ``>&2`` 不算。"""
    return _BACKGROUND_AMP.search(_mask_quoted(command)) is not None


def _judge_terminal(command: str, cwd: str, root: str, depth: int = 0) -> "Finding | None":
    """terminal.command 判定：先按原文顺序切分并推进 cd，再逐段判定。

    入口先过后台操作符闸门：命令（引号外）含裸 ``&`` 时整条放行（fail-open），
    **两种模式一致**——后台作业的列表边界无法可靠静态推导，硬猜只会一边漏拦一边
    误拦（R4-H1）。``&&`` / ``&>`` / ``2>&1`` 这类重定向不算后台操作符。

    simple 模式（默认）随后再过复杂语法闸门：含管道/heredoc/命令替换/分号/子 shell/
    未展开变量的命令整条放行（fail-open）。full 模式不加这道闸门，切分与 cd
    传播由 ``_walk_commands`` 统一负责（管道 ``|``、``&&``、``||``、``;``、换行、
    子 shell ``( )`` 与 heredoc 正文共用同一份 cwd 状态）。
    """
    if not isinstance(command, str) or not command.strip():
        return None
    if _has_background_operator(command):
        logger.debug(
            "root-output-guard: 命令含后台操作符 &，整条放行（fail-open，两种模式一致）：%r",
            command[:160])
        return None
    if _guard_mode == GUARD_MODE_SIMPLE:
        reason = _complex_syntax(command)
        if reason is not None:
            logger.debug(
                "root-output-guard: simple 模式命中%s，整条放行（fail-open）：%r",
                reason, command[:160])
            return None
    cleaned, blocks = _heredoc_blocks(command)
    for prefix, suffix, body, before in blocks:
        if depth >= _MAX_NEST:
            continue  # 嵌套过深：正文不再判定（与 _judge_segment 的护栏一致）
        # 正文基准跟随同一条命令里引入行之前的 cd：`cd work && python - <<'PY'`
        # 的正文按 work 判定；cd 不可解析时只放行这一段正文（fail-open）。
        body_cwd = _cwd_before(before, cwd)
        if body_cwd is None:
            logger.debug("root-output-guard: heredoc 之前的 cd 不可解析，正文放行")
            continue
        if _runs_as_shell(prefix, suffix):
            # bash <<'EOF' … EOF / cat <<'EOF' | bash：正文是 shell 命令
            finding = _judge_terminal(body, body_cwd, root, depth + 1)
        elif _mentions_interpreter(prefix):
            # python - <<'PY' / node - <<'JS'：正文是脚本
            finding = _judge_code(body, body_cwd, root)
        else:
            continue  # 纯文本 heredoc（写文档/配置）不按脚本判定
        if finding is not None:
            return finding

    items, _ = _walk_commands(cleaned, cwd)
    for text, segment_cwd in items:
        if segment_cwd is None:
            logger.debug("root-output-guard: cd 后的基准不可确定，放行 %r", text)
            continue
        finding = _judge_segment(text, segment_cwd, root, depth)
        if finding is not None:
            return finding
    return None


_TERMINAL_CWD_SENTINELS = frozenset({"", ".", "./", "auto", "cwd"})
_session_cwd_provider: "object | None" = None
_last_base_mismatch: "str | None" = None


def set_session_cwd_provider(provider: "object | None") -> None:
    """注入宿主提供的会话 cwd 读取函数（公开面 ``PluginContext.session_cwd``）。

    register() 在启动期接上；接不上（或调用失败）就回退 ``_session_cwd`` 里的
    私有读取，再回退 ``$TERMINAL_CWD`` / 进程 cwd。
    """
    global _session_cwd_provider
    _session_cwd_provider = provider


def _context_session_cwd() -> "str | None":
    """调宿主公开面拿会话 cwd；未接入/抛错/为空一律 None。"""
    provider = _session_cwd_provider
    if not callable(provider):
        return None
    try:
        value = provider()
    except Exception:
        return None
    return value if isinstance(value, str) and value.strip() else None


def _session_cwd(task_id: str) -> "str | None":
    """尽力读取会话记录的 cwd；取不到返回 None。

    先走宿主公开面（``ctx.session_cwd``），再回退 Hermes 内部 API（动态导入，
    见 README「已知限制」记录的例外）。动态导入而非 ``from tools.terminal_tool
    import …``：这是运行时可选的宿主集成（单元测试环境没有 Hermes），也让检查
    环境未挂 hermes 源码时不产生 ``could not be resolved`` 假错误。
    """
    value = _context_session_cwd()
    if value is not None:
        return value
    if not task_id:
        return None
    try:
        module = importlib.import_module("tools.terminal_tool")
        getter = getattr(module, "get_session_cwd", None)
        if not callable(getter):
            return None
        value = getter(task_id)
    except Exception:
        return None
    return value if isinstance(value, str) and value.strip() else None


def _terminal_cwd_env() -> "str | None":
    """``$TERMINAL_CWD``：只接受绝对路径（``~`` 开头交给 ``_normalize`` 展开），忽略哨兵值。"""
    raw = _env_lookup("TERMINAL_CWD")
    if raw is None:
        return None
    text = _strip_outer_quotes(raw.strip())
    if not text or text.lower() in _TERMINAL_CWD_SENTINELS:
        return None
    if not (text.startswith("~") or text.startswith("/")
            or _DRIVE_ABS.match(text.replace("\\", "/"))):
        return None
    return _normalize(text, None)


def _warn_base_mismatch(base: "str | None") -> None:
    """基准与工作区根既不相同也无父子关系时告警一次（按 base 限流）。

    这是「守卫静默失效」的可见化：基准取错时相对路径全都落不到根下，所有判定
    都会放行，而启动日志还显示「已武装」。
    """
    global _last_base_mismatch
    root = workspace_root()
    if base is None or root is None:
        return
    if _is_under(base, root) or _is_under(root, base):
        return
    if _last_base_mismatch == base:
        return
    _last_base_mismatch = base
    logger.warning(
        "root-output-guard: 判定基准 %s 不在工作区根 %s 之下（也不包含它），"
        "相对路径的根目录产物判定可能全部放行", base, root)


def _base_cwd(workdir: "str | None", task_id: str) -> "str | None":
    """相对路径的基准目录：显式 workdir > 覆盖值 > 会话 cwd > $TERMINAL_CWD > 进程 cwd。

    回退顺序对齐内核 ``tools/file_tools_paths.py::_authoritative_workspace_root``：
    只认进程 cwd 会在 gateway（进程 cwd 通常不是工作区）里静默退化成 no-op。

    相对 ``workdir`` 按会话 cwd（没有则 ``$TERMINAL_CWD`` / 进程 cwd）解析，与 shell 语义一致。
    """
    session_base = _normalize(
        _session_cwd(task_id) or _terminal_cwd_env() or _process_cwd(), None)
    if isinstance(workdir, str) and workdir.strip():
        base = _normalize(workdir, session_base)
    elif _cwd_override:
        base = _normalize(_cwd_override, None)
    else:
        base = session_base
    _warn_base_mismatch(base)
    return base


# =====================================================================
# ⑨ 工具入口
# =====================================================================

# 与内核 tools/file_tools.py 的两条头部正则保持一致：patch_parser 接受
# `***Update File:`（*** 后无空格），移动头的真实写法是 `*** Move File: src -> dst`
# （不存在 `*** Move to File:`），移动的落点是 `->` 右侧的目标路径。
_V4A_SINGLE_HEADER = re.compile(
    r"^\*\*\*\s*(?:Update|Add|Delete)\s+File:\s*(?P<path>.+)$", re.MULTILINE)
_V4A_MOVE_HEADER = re.compile(
    r"^\*\*\*\s*Move\s+File:\s*(?P<src>.+?)\s*->\s*(?P<dst>.+)$", re.MULTILINE)


def _v4a_paths(text: str) -> "list[str]":
    """V4A 头里会落到「新路径」的目标：单头路径 + 移动头的目标侧路径。"""
    paths = [match.group("path").strip() for match in _V4A_SINGLE_HEADER.finditer(text)]
    paths.extend(match.group("dst").strip() for match in _V4A_MOVE_HEADER.finditer(text))
    return [path for path in paths if path]


def check_tool_call(tool_name: str, args: "dict | None", task_id: str = "") -> "dict | None":
    """判定一次工具调用；返回 approve 指令或 None（放行）。"""
    if not _enabled:
        logger.debug("root-output-guard: 已在配置中关闭，放行 %s", tool_name)
        return None
    if is_disabled_by_env():
        logger.debug("root-output-guard: 环境变量急停生效，放行 %s", tool_name)
        return None
    arg_name = _TOOL_ARG.get(tool_name)
    if arg_name is None:
        return None
    if not isinstance(args, dict):
        args = {}
    root = workspace_root()
    if root is None:
        logger.debug("root-output-guard: 工作区根不可用，放行 %s", tool_name)
        return None

    text = args.get(arg_name)
    finding: "Finding | None" = None

    if tool_name == "terminal":
        if not isinstance(text, str) or not text.strip():
            return None
        cwd = _base_cwd(args.get("workdir"), task_id)
        if cwd is None:
            return None
        finding = _judge_terminal(text, cwd, root)
    elif tool_name == "execute_code":
        if not isinstance(text, str) or not text.strip():
            return None
        cwd = _base_cwd(None, task_id)
        if cwd is None:
            return None
        finding = _judge_code(text, cwd, root)
    else:
        base = _base_cwd(None, task_id)
        if base is None:
            return None
        if isinstance(text, str) and text.strip():
            finding = _file_target(text, base, root, _KIND_WRITE_TOOL)
        if finding is None and tool_name == "patch":
            patch_text = args.get("patch")
            if isinstance(patch_text, str) and patch_text.strip():
                for header in _v4a_paths(patch_text):
                    finding = _file_target(header, base, root, _KIND_WRITE_TOOL)
                    if finding is not None:
                        break

    if finding is None:
        logger.debug("root-output-guard: %s 未命中根目录产物，放行", tool_name)
        return None
    return _approve(tool_name, finding)


def on_pre_tool_call(tool_name: str, args: "dict | None", task_id: str = "",
                     **kwargs: "object") -> "dict | None":
    """pre_tool_call hook 回调：任何异常都按放行处理（fail-open）。"""
    try:
        return check_tool_call(tool_name, args, task_id)
    except Exception:
        logger.exception("root-output-guard: 判定异常，按放行处理（fail-open）")
        return None
