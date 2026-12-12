"""write-guard · 路径归一与受保护判定：环境变量展开、盘符 / MSYS / verbatim / ~ 归一、
HERMES_HOME 内配置文件与反缴械判定、A 项结果构造与审批分流。
"""
from __future__ import annotations

import logging
import os
import re

from .patterns import (
    LOGGER_NAME,
    _ABS_PATH_RE,
    _DOT_SEGMENT_RE,
    _DRIVE_SEG_RE,
    _ENV_EXPAND_ROUNDS,
    _ENV_REF_RE,
    _MSYS_DRIVE_RE,
    _MSYS_FULL_RE,
    _MULTI_SLASH_RE,
    _SLASH_DRIVE_RE,
    _V4A_MOVE_HEADER_RE,
    _V4A_SINGLE_HEADER_RE,
    _VERBATIM_PREFIX_RE,
    _WIN_ABS_RE,
)

logger = logging.getLogger(LOGGER_NAME)

# A 项：HERMES_HOME 回退默认值（需求文档 1.5 节当前值示例；判定基准永远先取
# 运行时环境变量，DR-05——环境变量未设置或为空字符串时回退本默认值）
_DEFAULT_HERMES_HOME = r"D:\myagent\.hermes"

# 归一化统一分隔符常量（DR-21）：归一化将路径分隔符统一为正斜杠，因此所有
# 前缀拼接 / 前缀比对 / 文件名提取一律使用本常量。禁用 os.sep：Windows 下
# os.sep 为反斜杠，与全正斜杠的归一化目标拼出混合分隔符前缀会导致 A 项
# 前缀判定静默全失效（fail-open 方向）。
_SEP = "/"
# A 项审批消息模板（FR-06 / 第 6 节）：汉字表述；{path} 为展示路径
# （字面命中=用户原文 DR-16；变体命中=原文（对应文件：<绝对路径>）DR-24）
_CONFIG_APPROVE_TEMPLATE = (
    "write-guard 配置写保护：工具「{tool_name}」将写入受保护的 Hermes 配置文件："
    "{path}。修改 Hermes 配置须经您批准，请确认后继续。"
)

# R17（用户裁决 A「可解释」+ 6cd8874 决策档案登记缺陷）：cp 宽拦族（HOME 内**非清单
# 落位**，如 skills/、x.dat、目录本身）的审批文案——旧句「受保护的 Hermes 配置文件」
# 在此场景失实（目标并非配置文件，实际生效=cp+mv 两跳防御的入口宽拦）。纯文案分支，
# 判定行为零变化。
_WIDEBLOCK_APPROVE_TEMPLATE = (
    "write-guard 落位审批：工具「{tool_name}」将向 Hermes 目录（.hermes）内 {path} "
    "落位文件。该通道防 cp+mv 两跳改写配置（读、改名、源位不受限），经您批准后继续。"
)
# A 项文件编辑工具 block 消息模板（用户决策 2026-09-21）：write_file/patch 直接
# 编辑受保护配置文件 → 不进审批、直接截断。必须走 skill 流程修改配置。
_SKILL_CONFIG_MODIFY = "safe-config-modify"   # R-5：skill 名单一来源（消息与测试共用）
_CONFIG_BLOCK_MESSAGE = (
    "write-guard 配置写保护：工具「{tool_name}」禁止直接编辑 Hermes 配置文件"
    "（{path}）。必须按照 skill 流程操作（" + _SKILL_CONFIG_MODIFY + "），不允许直接编辑配置文件。"
)
def _v4a_patch_paths(body) -> list[str]:
    """V4A 正文里的全部 header 路径（Move 两端都算），非字符串/无正文 → 空列表。
    仅做字符串提取，不做路径归一（调用方走既有 _normalize_path 判定链）。"""
    if not isinstance(body, str) or not body:
        return []
    paths = [m.group(2).strip() for m in _V4A_SINGLE_HEADER_RE.finditer(body)]
    for m in _V4A_MOVE_HEADER_RE.finditer(body):
        paths.extend((m.group(2).strip(), m.group(3).strip()))
    return [p for p in paths if p]
# =====================================================================
# ③ 判定基础区（A 项新增，纯内存计算，NFR-05）
# =====================================================================

def _env_lookup(name: str):
    """环境变量大小写不敏感查找（DR-23）：Windows 平台 os.environ 原生大小写不敏感；
    POSIX 平台实现「键小写化比对」辅助查找，保证 $HERMES_home 等变体同样展开。
    未定义返回 None。"""
    val = os.environ.get(name)
    if val is not None:
        return val
    lower = name.lower()
    for key, value in os.environ.items():
        if key.lower() == lower:
            return value
    return None


def _expand_env(text: str) -> str:
    """环境变量展开（DR-23）：%VAR% / $VAR / ${VAR} / $env:VAR 统一走
    「完整词边界 + 大小写不敏感查找」内核；未定义变量保留原样。
    不依赖 os.path.expandvars（其对 %VAR% 与 $VAR 的大小写语义不一致）。
    LOW-6（防御纵深）：有限次递归——连续 2 轮替换，使变量值内部嵌套的引用
    （如 HERMES_HOME 值本身含 %USERPROFILE% 形态）同样展开，避免保护基准
    漂移；每轮为单次扫描、自引用形态在第二轮后保持原样，必然终止。"""
    def repl(m):
        for i in range(1, 5):
            name = m.group(i)
            if name:
                val = _env_lookup(name)
                return val if val is not None else m.group(0)
        return m.group(0)
    s = _ENV_REF_RE.sub(repl, text)
    for _ in range(_ENV_EXPAND_ROUNDS - 1):   # LOW-6：多轮展开值内嵌套引用
        s = _ENV_REF_RE.sub(repl, s)
    return s


# 路径文本解义（DR-22）：仅把成对双反斜杠（terminal 引号内的转义写法）解义为
# 单反斜杠；单反斜杠 + 任意字符一律按字面路径保留。
# 依据：归一化的输入是「用户写的路径文本」，不是「待求值的 Python 字符串字面量」
# ——安全判定不得依赖字符串转义语义（历史缺陷记录见 CHANGELOG）。
_DOUBLE_BACKSLASH = "\\\\"


def _unescape_string_literal(text: str) -> str:
    """仅将成对双反斜杠序列解义为单个反斜杠（terminal 命令引号内转义写法）；
    其余全部保留原样，路径判定按字面处理（DR-22）。"""
    return text.replace(_DOUBLE_BACKSLASH, "\\")


def _strip_outer_quotes(text: str) -> str:
    """整体被单/双引号包裹时去除两端引号（归一化步骤 2）。"""
    if len(text) >= 2 and text[0] == text[-1] and text[0] in ("'", '"'):
        return text[1:-1]
    return text


def _normalize_path(text: str, base: str | None = None) -> str | None:
    """路径归一化（DR-07 / DR-22 / DR-27），任一步无法处理返回 None（Q-03 放行）。
    步骤（顺序即正确性的一部分，不可重排）：
      1 环境变量展开 → 2 去外层引号 → 3 verbatim 前缀剥离（\\?\\ 等）
      → 4 双反斜杠解义 → 5 分隔符统一（反斜杠→正斜杠）→ 6 连续分隔符压缩
      → 7 ~ 展开 → 8 MSYS/cygwin 盘符转换 → 9 相对段归一（. / ..）
      → 10 绝对化（base 缺省 os.getcwd()）→ 11 大小写归一
    相对路径基准（DR-27）：已对照 Hermes 源码 tools/file_tools_paths.py
    （_resolve_path_for_task / _resolve_base_dir）核实——write_file / patch 以
    task workspace root 为基准、无 workspace root 时回退进程 cwd；terminal /
    execute_code 以进程 cwd 为基准。本函数统一取进程 cwd：落差为显式声明的
    接受边界（论证见 _judge_path_param）。
    """
    if not isinstance(text, str) or not text.strip():
        return None
    s = _expand_env(text)
    s = s.strip()
    s = _strip_outer_quotes(s)
    if not s:
        return None
    # verbatim 前缀（\\?\\、\\.\\、//?/）不参与解义与压缩：必须先剥离，
    # 否则步骤 4 把 \\\\ 解义、步骤 6 把 //?/ 压成 /?/，前缀正则失配（DR-22 顺序约束）。
    s = _VERBATIM_PREFIX_RE.sub("", s)
    s = _unescape_string_literal(s)
    s = s.replace("\\", "/")
    s = _MULTI_SLASH_RE.sub("/", s)
    # ~ / ~/ 展开，与 Hermes 写端 get_subprocess_home()（file_tools_paths.
    # _expand_tilde）语义对齐——两侧基准不一致会造成同一路径的判定落差。
    if s == "~" or s.startswith("~/"):
        home_expand = os.path.expanduser("~").replace("\\", "/")
        if home_expand and home_expand != "~":
            s = home_expand.rstrip("/") + s[1:] if s != "~" else home_expand
    # MSYS/cygwin 形态转盘符：/d/x、/cygdrive/d/x、/mnt/d/x → d:/x。
    # 双条件是必要的：/cygdrive/ 与 /mnt/ 之后盘符在第 2/3 段（由 _MSYS_FULL_RE
    # 捕获），而单段形态 /d/ 必须确认「斜杠+单字母+斜杠」才转——否则 /tmp、/usr
    # 等 POSIX 根路径会被误判成盘符。
    msys = _MSYS_FULL_RE.match(s)
    if msys and (s.startswith("/cygdrive/") or s.startswith("/mnt/") or _MSYS_DRIVE_RE.match(s)):
        s = msys.group(1).lower() + ":/" + msys.group(2)
    if base is None:
        base = os.getcwd()
    if isinstance(base, str):
        base = base.replace("\\", "/")
    assert isinstance(base, str)
    # 绝对路径判定须同时识别盘符形态（D:/... 不以 / 开头，DR-21 归一化后盘符
    # 绝对路径以 d: 开头）与根路径形态；其余按相对路径基于 base 拼接
    if not s.startswith("/") and not _ABS_PATH_RE.match(s):
        s = base.rstrip("/") + "/" + s
    parts: list[str] = []
    for seg in s.split("/"):
        if seg in ("", "."):
            continue
        if seg == "..":
            # H-3：`..` 弹出必须有"根地板"——盘符段（d:）是根，再多的 `..` 也停在
            # 根（Windows：`D:/../x` == `D:\x`）；POSIX 根在 parts 为空时天然不可弹。
            # 旧实现一律 pop：`D:/../myagent/...` 把盘符弹掉得 `/myagent/...`，
            # 真实落盘却仍在 D: 下 → 保护面判定漏判（同一路径两个视图不同）。
            if len(parts) > 1 or (parts and not _DRIVE_SEG_RE.match(parts[0])):
                parts.pop()
            continue
        parts.append(seg)
    result = "/" + "/".join(parts)
    # Windows 盘符形态 /d:/... → d:/...（去掉前导正斜杠）
    if _SLASH_DRIVE_RE.match(result):
        result = result[1:]
    return result.lower()
def _hermes_home() -> str:
    """HERMES_HOME 运行时实时读取（DR-05）：未设置或空字符串回退默认值；不缓存。"""
    raw = os.environ.get("HERMES_HOME") or _DEFAULT_HERMES_HOME
    norm = _normalize_path(raw)
    if norm is not None:
        return norm
    fallback = _normalize_path(_DEFAULT_HERMES_HOME)
    if fallback is None:
        fallback = _DEFAULT_HERMES_HOME.replace("\\", "/").lower()
    return fallback
# R16（round16）.hermes 段锚定归一：tilde/$HOME/%USERPROFILE%/符号链接别名 norm 后
# 落「用户主目录根/.hermes/<rel>」（段边界，前缀名 .hermes-agent 不算）→ 重写为真实
# HERMES_HOME 等价 norm 进既有判定管线（其余路径零扰动）。F-7-2 纪律：只造「保护面
# 匹配视图」，分发用 norm 不改写——仅接判定入口（_is_protected_config/_is_guard_dir_
# target/mv 别名支）不接 token 化/norm 链。
_HERMES_SEG_RE = re.compile(r"(?:^|[/\\])\.hermes(?:[/\\]|$)")


def _protect_view_norm(norm):
    """段锚定重写（判定视图专用，见上方注释）：非「主目录根/.hermes」别名形原样返回。"""
    if not isinstance(norm, str):
        return norm
    m = _HERMES_SEG_RE.search(norm)
    if not m or norm[:m.start()].rstrip("/") != _normalize_path(os.path.expanduser("~")):
        return norm
    rel = norm[m.end():].lstrip("/")
    return _hermes_home() + (_SEP + rel if rel else "")
# 受保护配置文件判定口径（用户决策 2026-09-21「范围要扩大」）：
# HERMES_HOME 内 + （扩展名 yaml/yml/json，或文件名含 config，或 .env 系列）
# → 受保护。skills/*.md、logs/、cache/ 等非配置文件不保护（保护范围与可用性
# 取前者）；**例外**：plugins/ 下 .py/.yaml/.yml 受保护（F-A3 反缴械，见下方
# _PLUGIN_CODE_EXTS——L-3 修正：原注释仍写"plugins/*.py 不保护"与代码矛盾）。
_CONFIG_EXTS = (".yaml", ".yml", ".json")
_CONFIG_NAMES = (".env",)
# L-1：文件名含 "config" 子串分支的**排除表**——文档/纯文本/数据类扩展名不是配置文件。
# 不排除时 `configuration.md`、`my-configuration-guide.md`、`unconfig.md` 会被
# write_file 硬拦（block，连审批都不弹），合法文档写入只能绕道终端命令。
# 刻意只排除"文档/文本/数据"扩展名：代码与脚本扩展名（.py/.ps1/.sh/.bat/.cmd）
# **保持拦截**——`~/.hermes/config.py` 这类是真实配置载体，排除它们等于降低拦截面；
# 未知扩展名同样按"含 config 即配置"保守拦截（fail-closed 方向）。
_NON_CONFIG_SUBSTR_EXTS = (
    ".md", ".mdx", ".rst", ".txt", ".log", ".csv", ".html",
)
# 反缴械（安全走查 F-A3）：plugins/ 下代码与清单同样受保护——守卫自身源码若可
# 被 write_file 覆盖，全部保护形同虚设。改插件走 workspace 开发 + deploy.py
# 部署（部署命令文本不含受保护路径字面量，通道不受影响）。
_PLUGIN_CODE_EXTS = (".py", ".yaml", ".yml")
# 规则源文件精确保护（用户需求：agent-core-rules 的唯一规则源不得随意改写）：
# 互证关系——agent-core-rules/__init__.py 的 RULES_BY_PROFILE["default"] 写死同一
# 路径（D:\myagent\workspace\rules\.hermes.md）；该映射变更时本常量须同步变更，
# 禁止只改一处。本常量为 _normalize_path 归一化后形态（小写、正斜杠），与
# _is_protected_config 入参 norm 口径一致；仅精确相等命中，禁止子串/后缀/目录
# 宽匹配（不扩大到整个 rules/ 目录）。此文件在 HERMES_HOME 之外且为 .md，
# 不走下方 home 前缀与 _NON_CONFIG_SUBSTR_EXTS 口径，故须独立精确分支。
_RULES_HERMES_MD_NORM = "d:/myagent/workspace/rules/.hermes.md"


def _is_protected_config(norm_target: str) -> bool:
    """受保护判定（DR-06 / DR-21）：前缀匹配（HERMES_HOME 内）
    + 目标为配置文件（扩展名 yaml/yml/json 或文件名含 config 或 .env 系列）。
    前缀拼接 / 前缀比对 / 文件名提取统一使用正斜杠常量 _SEP，禁用 os.sep。"""
    norm_target = _protect_view_norm(norm_target)   # R16：段锚定归一入既有面判定
    if norm_target == _RULES_HERMES_MD_NORM:
        return True                              # 规则源精确分支（见常量注释）
    home = _hermes_home()
    if norm_target == home:                      # 指向目录本身：非内容写入
        return False
    if not norm_target.startswith(home + _SEP):
        return False
    if norm_target.startswith((home + _SEP + "plugins") + _SEP) \
            and norm_target.rsplit(_SEP, 1)[-1].endswith(_PLUGIN_CODE_EXTS):
        return True                              # 插件代码/清单（F-A3 反缴械）
    # D1（round5 sa-0）：write-guard 镜像副本（<root>/profiles/<p>/plugins/
    # write-guard/*.{py,yaml,yml}）与主部署同等反缴械权重（profile 会话实际
    # 加载者），同受保护；其它插件文件不扩面。
    if (norm_target.startswith(home + _SEP)
            and _GUARD_DIR_SEG_RE.search(norm_target)
            and norm_target.rsplit(_SEP, 1)[-1].endswith(_PLUGIN_CODE_EXTS)):
        return True
    filename = norm_target.rsplit(_SEP, 1)[-1]
    lower = filename.lower()
    if lower.endswith(_CONFIG_EXTS):
        return True
    if "config" in lower and not lower.endswith(_NON_CONFIG_SUBSTR_EXTS):
        return True                             # L-1：文档/源码扩展名不算配置文件
    if lower.startswith(_CONFIG_NAMES):          # .env / .env.local 等
        return True
    return False
def _is_variant_hit(raw: str) -> bool:
    """等价类变体判定（DR-24）：环境变量引用 / 相对路径 / 转义字面量 / . .. 段
    → 消息双段展示；大小写与分隔符变体属字面形态，只展示原文（DR-16）。"""
    s = raw.strip()
    if not s:
        return False
    s = _strip_outer_quotes(s)
    if "\\\\" in s:                       # 转义字面量（两个连续反斜杠字符）
        return True
    if _ENV_REF_RE.search(s):             # 环境变量引用
        return True
    if not _WIN_ABS_RE.match(s) and not s.startswith(("/", "\\\\")):
        return True                       # 相对路径
    if _DOT_SEGMENT_RE.search(s):
        return True                       # . / .. 段
    return False


def _shown_path(raw_path: str, norm_target: str) -> str:
    """消息路径展示（变体命中时双段展示：原始写法 + 解析后绝对路径）。
    _approve_result / _config_block_result 共用（质量审查 S-2 去重）。"""
    if _is_variant_hit(raw_path):
        return f"{raw_path}（对应文件：{norm_target}）"
    return raw_path


def _approve_result(tool_name: str, raw_path: str, norm_target: str,
                    template: str = _CONFIG_APPROVE_TEMPLATE) -> dict:
    """A 项 approve 返回结构（DR-12 / DR-16 / DR-24）。
    R17：template 形参供宽拦族分流（默认旧模板=既有调用面零变化）。"""
    return {
        "action": "approve",
        "message": template.format(tool_name=tool_name, path=_shown_path(raw_path, norm_target)),
        "rule_key": f"write_guard:config:{norm_target}",
    }


def _config_block_result(tool_name: str, raw_path: str, norm_target: str) -> dict:
    """A 项 block 返回结构（用户决策 2026-09-21）：直接截断不进审批门，
    消息含目标文件路径 + skill 流程指引。"""
    return {
        "action": "block",
        "message": _CONFIG_BLOCK_MESSAGE.format(tool_name=tool_name, path=_shown_path(raw_path, norm_target)),
    }
_GUARD_DIR_SEG_RE = re.compile(
    r"(?:^|/)" + "plugins" + "/" + "write-guard" + r"(/|$)")


def _is_guard_dir_target(norm) -> bool:
    """F-1（round4，HIGH）：norm 指向守卫插件自身目录（…/plugins/write-guard）。
    Windows 语义下 cp 目标是目录时可不带尾分隔符（`cp evil D:\\...\\write-guard`
    与带斜杠同义，实测轮3 仅拦带斜杠形态=反缴械链仍开）。凡复制目标指向守卫
    目录（含无分隔符形态）一律按写目标处置——覆写 handler.py/plugin.yaml 即
    缴械全部保护，此处宁拦勿漏（该目录作为复制末位目标无合法写场景）。"""
    if norm is None:
        return False
    norm = _protect_view_norm(norm)   # R16：段锚定归一（T4 tilde×守卫目录形，判定视图）
    # D1（round5 sa-0）：OBS-1 镜像后 profile 会话加载
    # <root>/profiles/<p>/plugins/write-guard/ 副本——守卫目录识别限定在 Hermes home
    # 树内（含 profiles/*/plugins 镜像；段边界匹配，write-guard-old 等同前缀目录不
    # 误伤）。home 之外的同一相对路径（另一份 install、备份目录）不在此列——L-3：
    # 旧注释说"任何 root 下的 … 均为反缴械目标"，与代码的前缀条件矛盾。
    # Q-6-2（round7）：round5 泛化后主守卫目录独立分支恒不可达（候选集实证
    # b2 且非 b1=空集：主目录本身在 home 树内被首条件覆盖）——删支，
    # write-guard/plugins 字面量收敛 _GUARD_DIR_SEG_RE 单一来源（Q-6-4 尾项）。
    return norm.startswith(_hermes_home() + _SEP) and _GUARD_DIR_SEG_RE.search(norm) is not None
