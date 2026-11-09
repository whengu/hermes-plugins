#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# ════════════════════════════════════════════════════════════════════════════
# 【改动须知 · 必读】可编辑源在 hermes-plugins 工程：
#   plugins/terminal-path-isolation/__init__.py
#   部署目录（D:\myagent\.hermes\plugins\... 与各 profile 的 plugins\...）是**只读副本**，
#   在部署目录手改会在下次部署时被静默覆盖。改源 → 自检 → 复制部署 → md5 校验。
# ════════════════════════════════════════════════════════════════════════════
"""terminal-path-isolation 插件入口：register 阶段做终端 PATH 的运行时替换。

没有注册任何 hook —— 生效点不在事件上，而在
``tools.environments.local._user_tools_first``（终端子进程环境组装层）。
详见 handler.py 顶部说明。
"""


def register(ctx):
    import importlib.util
    import logging
    from pathlib import Path

    logger = logging.getLogger(__name__)

    # 按文件路径加载为唯一模块身份（terminal_path_isolation_handler），不进 sys.path、
    # 不占通用模块名 —— 多个插件的 handler.py 同名，共用 "handler" 会互相遮蔽。
    path = Path(__file__).resolve().parent / "handler.py"
    spec = importlib.util.spec_from_file_location("terminal_path_isolation_handler", str(path))
    if spec is None or spec.loader is None:
        logger.warning("terminal-path-isolation: 无法加载 handler.py（%s），PATH 策略未生效", path)
        return
    handler = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(handler)

    if handler.install():
        logger.warning("terminal-path-isolation: 已生效（终端子进程 PATH 不再含 Hermes 私有工具店目录）")
    else:
        logger.warning("terminal-path-isolation: 安装失败，终端 PATH 仍是上游行为")
    ctx.on_unload(handler.uninstall)
