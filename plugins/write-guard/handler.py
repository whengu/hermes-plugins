"""write-guard: Hermes 工具调用前置守卫（pre_tool_call hook）。

七项独立守卫，按固定顺序 [D, C, F, E, G, A, B] 轮询，命中即返回
（详见 ⑤ 调度器区）：
  D  Gateway 生命周期审批     hermes gateway restart|run|start → approve（人工审批）
  C  临时目录拦截              命令/代码/路径引用系统临时目录 → block
  F  py_compile 使用禁令       command/code 出现 py_compile → block（直接阻止）
  E  Gateway 操作审批          command/code 同时出现 gateway 与 start/restart/run/
                                install/stop（任意组合、任意顺序、任意间隔）→ approve
  G  codex 执行审批            command/code 出现 codex → approve（弹审批）
  A  配置写保护                HERMES_HOME 内配置文件写入 → block / approve
     write_file / patch 直接编辑 → block（必须走 safe-config-modify skill）
     patch 的 V4A 形态按正文 *** Update/Add/Delete/Move File: 头路径判定（同 block）
     terminal / execute_code    cp 类 / mv 目标 → approve（弹审批）；其他写形态 → block
  B  记忆写保护                记忆写入工具 → approve（弹审批）

实现按职责拆在 write_guard_impl/ 包内（路径归一 / 写矩阵 / shell 词法 / 判定链 /
命令面守卫 / 写面守卫），本文件只保留调度器与对外兼容导出；判定逻辑与拆分前逐行
等价（差分验证见 dev-tools/diff_refactor.py）。
修订史与缺陷考古见 dev-tools/reviews/CHANGELOG.md（本文件注释只写设计理由，
不写「曾经错在哪」——独立工程质量审查 S-1）。
"""

import logging
import sys
from pathlib import Path

# 实现包按插件目录导入：插件可能被多 profile 各部署一份，模块名固定为
# write_guard_impl 时必须每次从**本文件所在目录**重新导入，否则后加载的
# profile 会复用先加载副本的模块对象（部署漂移将被静默掩盖）。
_PKG = "write_guard_impl"
_DIR = str(Path(__file__).resolve().parent)
# 必须把**本副本**的目录置于搜索路径首位：只判断「在不在 sys.path」不够——
# 另一 profile 的副本已把它的目录插在前面时，本副本会从对方目录导入实现包
# （多 profile 同进程 / 插件重载场景，实测可复现）。导入完成后立即撤除本条目。
while _DIR in sys.path:
    sys.path.remove(_DIR)
sys.path.insert(0, _DIR)
for _name in [n for n in list(sys.modules) if n == _PKG or n.startswith(_PKG + ".")]:
    del sys.modules[_name]

# 日志器名字是既有验收口径的一部分（运维按 write-guard 的 logger 名抓日志），
# 子模块统一从 patterns 取同一个名字，禁止各自用 __name__。
from write_guard_impl.patterns import LOGGER_NAME  # noqa: E402

logger = logging.getLogger(LOGGER_NAME)

from write_guard_impl.guards_cmd import (          # noqa: E402
    _CODEX_APPROVE_MESSAGE,
    _CODEX_SNIPPET_LIMIT,
    _CODEX_SNIPPET_SUFFIX,
    _DENIED_MESSAGE,
    _GATEWAY_BANNED_MESSAGE,
    _GATEWAY_OP_APPROVE_MESSAGE,
    _PY_COMPILE_BLOCK_MESSAGE,
    _READ_TOOLS,
    _args_digest_text,
    _guard_codex_approval,
    _guard_gateway_cmd,
    _guard_gateway_op_approval,
    _guard_py_compile_block,
    _guard_tmpdir,
    _rule_digest,
    _scan,
)
from write_guard_impl.guards_write import (        # noqa: E402
    _CONFIG_SCAN_TOOLS,
    _MEMORY_APPROVE_TEMPLATE,
    _MEMORY_WRITE_TOOLS,
    _guard_hermes_config,
    _guard_memory_write,
    _judge_path_param,
)
from write_guard_impl.judging import (             # noqa: E402
    _config_write_disposition,
    _judge_execute_code,
    _judge_terminal,
    _judge_terminal_segment,
)
from write_guard_impl.paths import (               # noqa: E402
    _CONFIG_APPROVE_TEMPLATE,
    _CONFIG_BLOCK_MESSAGE,
    _DEFAULT_HERMES_HOME,
    _RULES_HERMES_MD_NORM,
    _SEP,
    _SKILL_CONFIG_MODIFY,
    _WIDEBLOCK_APPROVE_TEMPLATE,
    _approve_result,
    _config_block_result,
    _expand_env,
    _hermes_home,
    _is_guard_dir_target,
    _is_protected_config,
    _is_variant_hit,
    _normalize_path,
    _protect_view_norm,
    _shown_path,
    _v4a_patch_paths,
)
from write_guard_impl.patterns import (            # noqa: E402
    _COPY_CMDS,
    _MOVE_CMDS,
    _TOOL_ARG_MAP,
)
from write_guard_impl.shellsyntax import (         # noqa: E402
    _command_word,
    _join_line_continuations,
    _pair_unquote,
    _split_shell,
    _strip_wrapper_prefix,
)
from write_guard_impl.write_matrix import (        # noqa: E402
    _is_dir_target_binding,
    _move_landing_candidate,
    _terminal_position_is_write,
)

# 导入完成即撤除搜索路径条目：避免把插件目录（含通用名 handler.py）永久置于
# sys.path 首位，遮蔽其他插件/依赖的同名模块。实现包已进 sys.modules，
# 后续相对导入走包自身 __path__，不依赖本条目。
# 注：若实现包导入失败，本条目会残留到进程结束——此时插件已被内核禁用（加载
# 失败是显式的），不为失败路径把整段静态 import 包进 try/finally。
if _DIR in sys.path:
    sys.path.remove(_DIR)

# 对外兼容面（测试与既有排障脚本按 handler.<name> 取用；实现见 write_guard_impl）。
# 未列入 __all__ 的模块级名字（正则、缓存、内部 helper）属实现细节，不保证兼容。
__all__ = [
    "GUARDS",
    "on_pre_tool_call",
    "_CODEX_APPROVE_MESSAGE",
    "_CODEX_SNIPPET_LIMIT",
    "_CODEX_SNIPPET_SUFFIX",
    "_CONFIG_APPROVE_TEMPLATE",
    "_CONFIG_BLOCK_MESSAGE",
    "_CONFIG_SCAN_TOOLS",
    "_COPY_CMDS",
    "_DEFAULT_HERMES_HOME",
    "_DENIED_MESSAGE",
    "_GATEWAY_BANNED_MESSAGE",
    "_GATEWAY_OP_APPROVE_MESSAGE",
    "_MEMORY_APPROVE_TEMPLATE",
    "_MEMORY_WRITE_TOOLS",
    "_MOVE_CMDS",
    "_PY_COMPILE_BLOCK_MESSAGE",
    "_READ_TOOLS",
    "_RULES_HERMES_MD_NORM",
    "_SEP",
    "_SKILL_CONFIG_MODIFY",
    "_TOOL_ARG_MAP",
    "_WIDEBLOCK_APPROVE_TEMPLATE",
    "_args_digest_text",
    "_approve_result",
    "_command_word",
    "_config_block_result",
    "_config_write_disposition",
    "_expand_env",
    "_guard_codex_approval",
    "_guard_gateway_cmd",
    "_guard_gateway_op_approval",
    "_guard_hermes_config",
    "_guard_memory_write",
    "_guard_py_compile_block",
    "_guard_tmpdir",
    "_hermes_home",
    "_is_dir_target_binding",
    "_is_guard_dir_target",
    "_is_protected_config",
    "_is_variant_hit",
    "_join_line_continuations",
    "_judge_execute_code",
    "_judge_path_param",
    "_judge_terminal",
    "_judge_terminal_segment",
    "_move_landing_candidate",
    "_normalize_path",
    "_pair_unquote",
    "_protect_view_norm",
    "_rule_digest",
    "_scan",
    "_shown_path",
    "_split_shell",
    "_strip_wrapper_prefix",
    "_terminal_position_is_write",
    "_v4a_patch_paths",
]

# =====================================================================
# ⑤ 调度器与入口区（FR-12 / FR-13 / FR-14 / DR-02 / DR-15）
# =====================================================================

# 固定轮询顺序 [D, C, F, E, G, A, B]（Q-01 用户决策 + 2026-09-21 用户禁令新增 D +
# 2026-09-27 用户决策新增 E/F/G；fix-019 将 F 提至 E 前）：D gateway 命令禁令最前，
# C 临时目录拦截次之，F/E/G 三项命令面处置再次，A 配置写保护、B 记忆写保护最后。
# C 结构性排在 A/B 之前，保证 A/B 任何异常或改动都无法旁路 C。F 先于 E 保证
# py_compile 禁令（block）不被 E 的 approve 弹卡抢先（fail-closed 优先：同时命中
# F 与 E 时直接阻止、不弹审批）。

GUARDS = [
    _guard_gateway_cmd,     # D：Gateway 生命周期命令审批（2026-09-21 用户决策）
    _guard_tmpdir,          # C：临时目录拦截
    _guard_py_compile_block,     # F：py_compile 使用禁令（2026-09-27 用户最终口径）
    _guard_gateway_op_approval,  # E：Gateway 操作审批（2026-09-27 用户最终口径）
    _guard_codex_approval,  # G：codex 执行审批（2026-09-27 用户决策）
    _guard_hermes_config,   # A：配置写保护
    _guard_memory_write,    # B：记忆写保护
]


def on_pre_tool_call(tool_name, args, task_id="", **kwargs):
    """唯一入口：按固定顺序 [D, C, F, E, G, A, B] 轮询各守卫，命中即返，全部未命中放行。
    项级 try/except 异常隔离（FR-14）：任一守卫抛异常 → 记日志后按未命中处理、
    继续轮询后续守卫，插件不整体失效（不得依赖平台 hook 异常兜底，平台行为
    为整个 hook 返回放行）。"""
    if not isinstance(args, dict):
        # F-7（round4）：args 非 dict（None/str/调用方畸形）时三守卫都会抛
        # AttributeError 并被项级隔离逐个吞掉 → 整链放行（fail-open 残面）。
        # 入口收敛：按空参数走完整守卫链（各守卫对缺参自有保守路径）。
        args = {}
    try:
        for guard in GUARDS:
            try:
                result = guard(tool_name, args, task_id)
            except Exception:
                # FR-14：项级异常隔离——记日志后按未命中处理，继续轮询后续守卫
                logger.exception(
                    "write-guard: 守卫 %s 抛出异常，按未命中处理，继续轮询（task=%s）",
                    guard.__name__, task_id,
                )
                continue
            if result is not None:
                logger.info(
                    "write-guard: 守卫 %s 命中（task=%s），返回 action=%s",
                    guard.__name__, task_id, result.get("action"),
                )
                return result
        return None
    except Exception:
        # DR-15：调度器外层防御性兜底（正常不应发生，见 5.3 语义说明）
        logger.exception("write-guard: 调度器整体异常，按放行处理（防御性兜底）")
        return None
