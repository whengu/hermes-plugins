#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# ════════════════════════════════════════════════════════════════════════════
# 【改动须知 · 必读】可编辑源在 hermes-plugins 工程：
#   plugins/terminal-path-isolation/__init__.py
#   部署目录（D:\myagent\.hermes\plugins\... 与各 profile 的 plugins\...）是**只读副本**，
#   在部署目录手改会在下次部署时被静默覆盖。改源 → 自检 → 复制部署 → md5 校验。
# ════════════════════════════════════════════════════════════════════════════
"""terminal-path-isolation 插件入口：register 阶段做终端 PATH 的运行时替换。

PATH 策略的生效点不在事件上，而在 ``tools.environments.local._user_tools_first``
（终端子进程环境组装层），详见 handler.py 顶部说明。

注册的唯一 hook 是 ``pre_llm_call`` 会话内自检（TPI-3）：每轮判定 PATH 策略由谁生效
（本插件 / 源码补丁 / 都没有 / 判不出来），非本插件接管时在**该会话**注入一次说明，
让用户不用翻日志就知道隔离没生效。它只是观察者，返回 ``{"context": ...}`` 或 ``None``，
从不 block，异常一律内部吞掉。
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

    # 无条件注册（handler.py 能加载的前提下）——install() 失败时这条通道正是
    # 唯一能在会话里把「没接管」告诉用户的东西（日志 WARNING 用户不会看）。
    # register() 里抛异常会让内核把本插件已注册的东西全部 dispose，所以这里自己兜住。
    try:
        ctx.register_hook("pre_llm_call", handler.pre_llm_call)
    except Exception as exc:
        logger.warning("terminal-path-isolation: 注册 pre_llm_call 自检钩子失败，会话内提示不可用: %s", exc)

    ctx.on_unload(handler.uninstall)
