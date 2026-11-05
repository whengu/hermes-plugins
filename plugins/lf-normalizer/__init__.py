#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# ════════════════════════════════════════════════════════════════════════════
# 【改动须知 · 必读】可编辑源在 hermes-plugins 工程：plugins/lf-normalizer/__init__.py
#   部署目录（D:\myagent\.hermes\plugins\... 与各 profile 的 plugins\...）是**只读副本**，
#   在部署目录手改会在下次部署时被静默覆盖。改源 → 自检 → 复制部署 → md5 校验。
#   详见 handler.py 顶部说明、design/design.md 与工程根 README.md。
# ════════════════════════════════════════════════════════════════════════════
"""lf-normalizer 插件入口：注册 post_tool_call hook。"""


def register(ctx):
    import importlib.util
    import logging
    from pathlib import Path

    # 按文件路径加载为唯一模块身份（lf_normalizer_handler），不进 sys.path、不占通用
    # 模块名 —— 多个插件的 handler.py 同名，若在 sys.modules 里共用 "handler" 会互相遮蔽。
    path = Path(__file__).resolve().parent / "handler.py"
    spec = importlib.util.spec_from_file_location("lf_normalizer_handler", str(path))
    if spec is None or spec.loader is None:  # pragma: no cover - 仅异常环境
        logging.getLogger(__name__).error("lf-normalizer: 无法加载 handler.py（%s）", path)
        return
    handler = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(handler)

    ctx.register_hook("post_tool_call", handler.on_post_tool_call)
    logging.getLogger(__name__).info("lf-normalizer loaded from %s", path)
