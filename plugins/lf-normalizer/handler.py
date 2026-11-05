#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# ════════════════════════════════════════════════════════════════════════════
# 【改动须知 · 必读】本文件的可编辑源在这里：
#     <工程根>/plugins/lf-normalizer/handler.py
#   （hermes-plugins git 仓库，用 git diff 审查、git 回滚）
#
# 绝对不要在部署目录改这个文件：
#     D:\myagent\.hermes\plugins\lf-normalizer\handler.py        ← 部署目标，只读
#     D:\myagent\.hermes\profiles\<p>\plugins\lf-normalizer\...  ← 部署目标，只读
#   部署目录的副本由部署流程从上面的源复制生成。在部署目录手改 = 下次部署被
#   静默覆盖，且线上与源不一致没人看得出来（本项目已因此丢过一次修复）。
#
# 正确流程：改源 → ty check + pyright 0 error → python test_handler.py 全绿
#           → 复制到各 profile → 逐文件 md5 校验 → 重启进程生效（不热加载）
# 详见本目录 design/design.md 与工程根 README.md。
# ════════════════════════════════════════════════════════════════════════════
"""lf-normalizer · post_tool_call 观察者：把 skill_manage 落盘的文本文件归一为 LF。

背景：`skill_manage` 经 `atomic_write_text()` 写盘，其文本分支未传 `newline`，
Python 按 `os.linesep` 翻译换行 —— Windows 上落 CRLF，与本工程 `.gitattributes`
的 `* text=auto eol=lf` 标准背离，且 `.sh` 被转 CRLF 后在 bash 下直接不可用。

本插件只做一件事：`skill_manage` 调用返回后，把它**刚解析到的那一个 skill 目录**内
白名单文本文件里的 CRLF/CR 归一为 LF。观察者语义，返回值恒 None，任何异常都不外抛。
"""

from __future__ import annotations

import importlib
import logging
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

TARGET_TOOL = "skill_manage"

#: 只归一这些后缀的文本文件；`.sh` 尤其重要（CRLF 会让 bash 报 `$'\r': command not found`）
TEXT_SUFFIXES = frozenset({".md", ".py", ".sh", ".json", ".yaml", ".yml", ".txt"})

#: 目录遍历跳过这些名字（缓存/锁/版本库，均不属于 skill 内容）
SKIP_DIR_NAMES = frozenset(
    {".git", ".locks", ".pytest_cache", "__pycache__", ".venv", "node_modules", ".mypy_cache", ".ruff_cache"}
)

#: 单文件字节上限（skill_manage 自身限制 1 MiB，这里留余量；超限跳过而非冒险）
MAX_FILE_BYTES = 4 * 1024 * 1024

#: 单次调用最多处理的 skill 数 / 文件数，给同步路径上的工作量一个硬上界
MAX_SKILLS_PER_CALL = 32
MAX_FILES_PER_SKILL = 200


def _skill_names_from_args(args: Any) -> list[str]:
    """从 skill_manage 入参里取被操作的 skill 名（保序去重）。

    两种形态都要兼容：
    - 正常形态：``{"operations": [{"name": ..., "action": ...}, ...]}``
    - 单操作形态：``{"name": ..., "action": ...}``（顶层直接给字段）
    """
    if not isinstance(args, dict):
        return []

    raw_ops: list[Any]
    operations = args.get("operations")
    if isinstance(operations, list):
        raw_ops = operations
    elif isinstance(args.get("name"), str):
        raw_ops = [args]
    else:
        return []

    names: list[str] = []
    seen: set[str] = set()
    for op in raw_ops:
        if not isinstance(op, dict):
            continue
        name = op.get("name")
        if not isinstance(name, str) or not name.strip():
            continue
        name = name.strip()
        if name not in seen:
            seen.add(name)
            names.append(name)
        if len(names) >= MAX_SKILLS_PER_CALL:
            break
    return names


def _resolve_skill_dir(name: str) -> Path | None:
    """复用 skill_manage 自己的解析（`_find_skill`），保证与工具真实落点一致。

    `_find_skill` 遍历 `get_all_skills_dirs()`，**含 `skills.external_dirs`**，所以
    外部 skill 目录、多 profile、`skills.create_dir` 都能跟随，不会出现"工具能写到、
    插件归一不到"的死角。解析不到（含 delete 之后目录已消失）返回 None。
    """
    try:
        # 动态导入：本插件运行在 Hermes 进程内，`tools` 包对静态检查器不可见；
        # 同时延迟到调用期，避免插件加载期依赖工具模块。
        module = importlib.import_module("tools.skill_manager_tool")
        find_skill = getattr(module, "_find_skill")
    except Exception as exc:  # ImportError / 属性缺失
        logger.warning("lf-normalizer: 无法获取 _find_skill，跳过归一：%s", exc)
        return None

    try:
        found = find_skill(name)
    except Exception as exc:
        logger.warning("lf-normalizer: 解析 skill '%s' 失败，跳过：%s", name, exc)
        return None

    if not isinstance(found, dict):
        return None
    path = found.get("path")
    if path is None:
        return None
    try:
        resolved = Path(path)
    except TypeError:
        return None
    return resolved if resolved.is_dir() else None


def _iter_candidate_files(skill_dir: Path) -> list[Path]:
    """skill 目录内的白名单文本文件（不跟随符号链接，跳过缓存目录，硬上限）。"""
    out: list[Path] = []
    stack: list[Path] = [skill_dir]
    while stack:
        current = stack.pop()
        try:
            entries = sorted(current.iterdir())
        except OSError:
            continue
        for entry in entries:
            try:
                if entry.is_symlink():
                    continue
                if entry.is_dir():
                    if entry.name in SKIP_DIR_NAMES or entry.name.startswith("."):
                        continue
                    stack.append(entry)
                elif entry.is_file() and entry.suffix.lower() in TEXT_SUFFIXES:
                    out.append(entry)
                    if len(out) >= MAX_FILES_PER_SKILL:
                        return out
            except OSError:
                continue
    return out


def normalize_file(path: Path) -> str:
    """把单个文件归一为 LF，返回状态：normalized / clean / empty / too_large / skipped_binary / rolled_back / error。

    硬性顺序（顺序错了会毁文件，勿改）：先**一次读满**并断言非空，再判断是否需要改写，
    最后用**二进制**句柄写回并重新读校验。文本模式写回会再次触发 `os.linesep` 翻译，
    等于白干；先开写句柄再读会把文件截断成 0 字节。
    """
    try:
        before = path.read_bytes()
    except OSError as exc:
        logger.warning("lf-normalizer: 读取失败，跳过 %s：%s", path, exc)
        return "error"

    if not before:
        return "empty"                       # 断言非空：拒绝为"归一"写回任何空内容
    if b"\r" not in before:
        return "clean"                       # 已是纯 LF：不开写句柄，幂等
    if len(before) > MAX_FILE_BYTES:
        logger.warning("lf-normalizer: 文件超过上限，跳过 %s（%d 字节）", path, len(before))
        return "too_large"

    crlf = before.count(b"\r\n")
    lone_cr = before.count(b"\r") - crlf
    after = before.replace(b"\r\n", b"\n").replace(b"\r", b"\n")

    try:
        path.write_bytes(after)
    except OSError as exc:
        logger.warning("lf-normalizer: 写回失败 %s：%s", path, exc)
        return "error"

    try:
        check = path.read_bytes()
    except OSError as exc:  # pragma: no cover - 极端IO
        logger.warning("lf-normalizer: 校验读取失败 %s：%s", path, exc)
        return "error"

    cr_left = check.count(b"\r")
    # 校验不变式：重读内容必须与"期望字节"精确相等，且不残留 CR。
    # 期望字节 = 原字节把 \r\n 与孤立 \r 统一成 \n —— 用精确相等而不是
    # "check 换回 CRLF 是否等于原文"，后者在混合行尾输入下必然误判（会把正确
    # 的归一回滚掉）。
    expected = before.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
    content_ok = cr_left == 0 and check == expected
    if not content_ok:
        # 校验不过：立刻用原始字节回滚，绝不留下半截内容
        try:
            path.write_bytes(before)
        except OSError as exc:  # pragma: no cover - 极端IO
            logger.error("lf-normalizer: 校验失败且回滚失败 %s：%s —— 需人工处理", path, exc)
            return "error"
        logger.error("lf-normalizer: 归一后校验不通过，已回滚原内容 %s（CR 残留=%d）", path, cr_left)
        return "rolled_back"

    # 关键事件必须 WARNING 级：Hermes 侧 `hermes_logging.setup_logging()` 把 config.yaml
    # 的 `logging.level` 同时用作 root logger 与 agent.log handler 的级别，当前配置为
    # WARNING 时 INFO 在 root 处就被过滤、永不落盘——归一成功若记 INFO 等于零留痕，
    # "fail-open 静默失效"将无从验收。级别选择是验收前提，不是风格偏好。
    logger.warning(
        "lf-normalizer: 归一 %s（CRLF=%d 孤立CR=%d，字节 %d→%d）",
        path, crlf, lone_cr, len(before), len(check),
    )
    return "normalized"


def on_post_tool_call(tool_name: str | None = None, args: Any = None, **_kwargs: Any) -> None:
    """`post_tool_call` 观察者：仅对 `skill_manage` 生效，其余工具零副作用。

    返回值恒 None（观察者不得改写工具结果）。任何异常都在此吞掉并告警 —— 框架侧对
    hook 异常只做 debug 级兜底，插件绝不能干扰被观察的工具调用本身。
    """
    if tool_name != TARGET_TOOL:
        return None

    try:
        names = _skill_names_from_args(args)
        if not names:
            return None

        counts: dict[str, int] = {}
        for name in names:
            skill_dir = _resolve_skill_dir(name)
            if skill_dir is None:
                # 降级分支必须 WARNING：目录解析不到意味着"工具写了盘、插件却没核对过"，
                # 静默跳过与"插件根本没运行"无法区分（delete 操作后目录消失也会到这里，
                # 属预期内降级，频率与 delete 同阶，不构成刷屏）。
                logger.warning("lf-normalizer: 未解析到 skill 目录，跳过：%s", name)
                continue
            for target in _iter_candidate_files(skill_dir):
                status = normalize_file(target)
                counts[status] = counts.get(status, 0) + 1

        # 汇总只走 DEBUG：留痕与可见性已由 normalize_file 的逐文件 WARNING/ERROR 承担
        # （normalized→WARNING，rolled_back→ERROR，error/too_large→WARNING），汇总行纯属
        # 重复且违反"动一次盘只记一条"的降噪要求；当前日志级别下 INFO 本就不落盘，
        # 保留 INFO 分支只会制造"看起来有日志"的假象。
        logger.debug("lf-normalizer: skill=%s 明细=%s", ",".join(names), counts)
        return None
    except Exception as exc:
        logger.warning("lf-normalizer: 处理异常，已忽略（不影响 skill_manage 结果）：%s", exc)
        return None
