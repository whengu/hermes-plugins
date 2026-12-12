"""write-guard · 写面守卫：A（Hermes 配置写保护）/ B（记忆写保护）。"""
from __future__ import annotations

import logging

from .guards_cmd import (
    _args_digest_text,
    _rule_digest,
)
from .judging import (
    _judge_execute_code,
    _judge_terminal,
)
from .paths import (
    _RULES_HERMES_MD_NORM,
    _approve_result,
    _config_block_result,
    _is_protected_config,
    _normalize_path,
    _v4a_patch_paths,
)
from .patterns import (
    LOGGER_NAME,
    _TOOL_ARG_MAP,
    _V4A_BODY_ARG,
)

logger = logging.getLogger(LOGGER_NAME)

# A 项最低强制工具覆盖集（FR-02 / DR-08）：其他工具一律不扫描、直接放行
# 不变量（S-4，测试断言锁定）：本集合必须 ⊆ _TOOL_ARG_MAP 键集——否则 A 守卫
# 新增工具在 C 面走兜底扫描、在 A 面零覆盖，两守卫覆盖面静默分叉。
# 作用面边界（M-8，plugin.yaml 同步声明）：cronjob_manage（写 ~/.hermes/cron/
# jobs.json）、skill_manage（写 ~/.hermes/skills/**）等"按工具名即写"的工具不在
# 本集合，A 面对其零覆盖——这是声明的作用面，不是遗漏；纳入需先有用户决策
# （新增审批面会改变每次调用的交互成本）。
_CONFIG_SCAN_TOOLS = ("write_file", "patch", "terminal", "execute_code")

# B 项写工具清单（FR-07 / DR-13，精确集合匹配，与参数无关）：
#   - hindsight_retain ：hindsight 插件写工具（源码路径 plugins/memory/hindsight/
#     __init__.py，RETAIN_SCHEMA 注册，写 hindsight 记忆库）
#   - memory           ：内置 memory 写工具注册名（源码路径 tools/memory_tool.py，
#     registry.register(name="memory")，写内置记忆库 MEMORY.md / USER.md）
#   - context_notes    ：内置 memory 写工具的 OAuth 线上别名（源码路径
#     agent/anthropic_adapter.py::_OAUTH_TOOL_NAME_ALIASES，{"memory": "context_notes"}，
#     需求文档点名形态，模型可见工具名之一）
# 查询工具（hindsight_recall / hindsight_reflect 及 memory 相关查询）不在清单内，
# 判定为「工具名 ∈ 写清单 → 命中；否则 → 放行」，查询自然放行（FR-08）。
_MEMORY_WRITE_TOOLS = frozenset({
    "hindsight_retain",
    "memory",
    "context_notes",
})
# B 项审批消息模板（FR-09 / 第 6 节）
_MEMORY_APPROVE_TEMPLATE = (
    "write-guard 记忆写保护：工具「{tool_name}」将写入记忆库。"
    "未经您的批准不得写入记忆，请确认后继续。"
)
def _judge_path_param(path, tool_name, task_id=""):
    """write_file/patch 路径参数判定（DR-26）：path 非字符串 / 空串 / 仅空白
    → 直接返回 None（放行），不进入归一化。

    LOW-3（接受边界声明）：Hermes 实际以 task workspace root 为相对路径基准、
    进程 cwd 兜底（已对照源码 tools/file_tools_paths.py 核实，见 _normalize_path
    注释）；本守卫以进程 cwd（os.getcwd()）为判定基准，与 Hermes 兜底基准一致。
    task 会话 cwd 与进程 cwd 不一致、且以相对路径写受保护目录时存在理论漏拦——
    该落差为显式声明的接受边界：task cwd 默认即进程 cwd、相对路径写受保护目录
    场景罕见，按 Q-03 低误拦优先原则放行；不在插件内复制 Hermes 内部路径解析
    逻辑（避免与 Hermes 实现漂移及潜在 IO，保持 NFR-05 纯内存）。

    用户决策（2026-09-21）：文件编辑工具直接编辑受保护配置文件 → block（直接
    截断，不进审批门），提示必须按 skill 流程操作；规则源 rules/.hermes.md
    精确匹配例外走 approve（_RULES_HERMES_MD_NORM）——须能经用户审批放行授权
    修订，不得硬拦死。terminal/execute_code 的配置写保护仍走既有分流（规则源
    在 _config_write_disposition / _judge_execute_code 内同口径转 approve）。"""
    if not isinstance(path, str) or not path.strip():
        return None
    norm = _normalize_path(path)
    if norm is not None and _is_protected_config(norm):
        if norm == _RULES_HERMES_MD_NORM:
            logger.warning("write-guard: 拦截 %s（task=%s）— 写入规则源 %s（转人工审批）",
                           tool_name, task_id, norm)
            return _approve_result(tool_name, path, norm)
        # L-4：A 面命中必须有 WARNING（block 直接截断、痕迹最重，旧实现全程无日志，
        # logging.level 为 WARNING 时验收看不到这次拦截）。
        logger.warning("write-guard: 拦截 %s（task=%s）— 直接编辑受保护配置 %s",
                       tool_name, task_id, norm)
        return _config_block_result(tool_name, path, norm)
    return None
# =====================================================================
# ④ 守卫实现区（CON-02：三拦截项各自独立函数，禁止混写）
# =====================================================================

def _guard_hermes_config(tool_name: str, args: dict, task_id: str = "") -> dict | None:
    """守卫 A：Hermes 配置写保护（FR-01~06）。只识别 _CONFIG_SCAN_TOOLS 四工具
    （DR-08），其他工具不扫描直接放行。
    M-3：terminal 显式 workdir 参数作为相对路径判定基准（对齐平台 per-command
    cwd 语义），缺省回退进程 cwd。
    H-1：patch 的 V4A 形态无 path 参数，按正文 header 路径判定（见下方分支）。"""
    if tool_name not in _CONFIG_SCAN_TOOLS:
        return None
    # S-3：参数名取自 _TOOL_ARG_MAP 单一来源（DR-08 覆盖集 + 映射键由 TC-X-10
    # 不变量锁定 ⊆ 关系），新增工具只改两处常量、判定分支按 kind 路由。
    arg_name = _TOOL_ARG_MAP[tool_name][0]
    text = args.get(arg_name)
    if tool_name in ("write_file", "patch"):
        if tool_name == "patch":
            # H-1：V4A 形态（mode="patch" + 正文）**没有 path 参数**，受保护路径写在
            # `*** Update/Add/Delete File:`、`*** Move File: src -> dst` 头里。不补这一
            # 面，A 对 patch 的 block 承诺在该输入形态上完全失效，且失效点正好是 F-A3
            # 反缴械要保护的对象（守卫可自己把自己改掉/删掉）。正文只取 header 路径，
            # 不解析内容；内核已单独拒绝 header 中的 `..`（tools/file_tools.py）。
            # 只在"内核会读正文"的形态上扫（mode=="patch"，或 path 缺失/空白——
            # 后者内核会直接报 path required，本守卫先给可解释拦截，不构成误拦）：
            # mode="replace" 且带 path 时内核忽略正文，扫正文只会制造假阳性。
            if (str(args.get("mode") or "").strip().lower() == "patch"
                    or not (isinstance(text, str) and text.strip())):
                for header_path in _v4a_patch_paths(args.get(_V4A_BODY_ARG)):
                    hit = _judge_path_param(header_path, tool_name, task_id)
                    if hit is not None:
                        return hit
        return _judge_path_param(text, tool_name, task_id)
    if tool_name == "terminal":
        # M-3：显式 workdir 优先为判定基准（与平台 _resolve_command_cwd 一致）。
        # F-2（round4 MED）：平台把 workdir 原样传 shell，相对形态由 shell 相对
        # **会话 cwd** 解析（`workdir="../.hermes"` 实际落盘 home）——判定时先按
        # 进程 cwd 绝对化，与 shell 会话 cwd=进程 cwd 的常态一致（会话 cd 漂移
        # 是 M-3 已登记的接受边界，此处不再叠加）。
        wd = args.get("workdir")
        base = None
        if isinstance(wd, str) and wd.strip():
            base = _normalize_path(wd)
        return _judge_terminal(text, tool_name, base_cwd=base)
    if tool_name == "execute_code":
        return _judge_execute_code(text, tool_name)
    return None   # S-5 显式兜底：已声明进扫描集但无判定分支的工具按未命中放行


def _guard_memory_write(tool_name: str, args: dict, task_id: str = "") -> dict | None:
    """守卫 B：记忆写保护（FR-07~09）。按工具名精确匹配（DR-13），不分析 args、
    不审查记忆内容（OOS-05）；查询工具不在清单自然放行（FR-08）。"""
    if tool_name in _MEMORY_WRITE_TOOLS:
        logger.warning(
            "write-guard: 拦截 %s（task=%s）— 记忆写需人工审批", tool_name, task_id)
        return {
            "action": "approve",
            "message": _MEMORY_APPROVE_TEMPLATE.format(tool_name=tool_name),
            "rule_key": f"write_guard:memory:{tool_name}:{_rule_digest(_args_digest_text(args))}",
        }
    return None
