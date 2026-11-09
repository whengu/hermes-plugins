#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# ════════════════════════════════════════════════════════════════════════════
# 【改动须知 · 必读】可编辑源在 hermes-plugins 工程：plugins/lf-normalizer/__init__.py
#   部署目录（D:\myagent\.hermes\plugins\... 与各 profile 的 plugins\...）是**只读副本**，
#   在部署目录手改会在下次部署时被静默覆盖。改源 → 自检 → 复制部署 → md5 校验。
#   详见 handler.py 顶部说明、design/design.md 与工程根 README.md。
# ════════════════════════════════════════════════════════════════════════════
"""lf-normalizer 插件入口：注册 post_tool_call hook。

边界：只覆盖即时写盘的 `skill_manage`。`skills.write_approval: true` 时写入被暂存、
真正落盘发生在 `/skills approve` 的回放里（不经 model_tools，无 `post_tool_call`），
那条路径上本插件不生效。
"""


def register(ctx):
    import importlib.util
    import logging
    from pathlib import Path

    log = logging.getLogger(__name__)

    # 按文件路径加载为唯一模块身份（lf_normalizer_handler），不进 sys.path、不占通用
    # 模块名 —— 多个插件的 handler.py 同名，若在 sys.modules 里共用 "handler" 会互相遮蔽。
    path = Path(__file__).resolve().parent / "handler.py"
    spec = importlib.util.spec_from_file_location("lf_normalizer_handler", str(path))
    if spec is None or spec.loader is None:  # pragma: no cover - 仅异常环境
        log.error("lf-normalizer: 无法加载 handler.py（%s）", path)
        return
    handler = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(handler)

    # 加载期探测：定位 skill 目录唯一依赖内核私有 `tools.skill_manager_tool._find_skill`。
    # 该函数是下划线私有、不在内核插件准入白名单里（lint 报 private core imports），
    # 上游改版会直接抽掉它。留到第一次调用才发现，失效形态与"插件没运行"无法区分；
    # 这里在加载期 import 模块并 getattr 探测一次，把隐性失效提前成启动期一条 ERROR，
    # 并干脆不注册（注册了也不干活）。
    if not handler.resolver_available():
        log.error(
            "lf-normalizer: tools.skill_manager_tool 不可用（内核改版？）—— 不注册 post_tool_call，"
            "本插件的行尾归一是停用状态，需按 handler._resolve_skill_dir 的耦合说明决定修法",
        )
        return

    ctx.register_hook("post_tool_call", handler.on_post_tool_call)
    log.info("lf-normalizer loaded from %s", path)
