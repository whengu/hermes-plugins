#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# ════════════════════════════════════════════════════════════════════════════
# 【改动须知 · 必读】可编辑源在 hermes-plugins 工程：plugins/api-transient-retry/__init__.py
#   部署目录（D:\myagent\.hermes\plugins\... 与各 profile 的 plugins\...）是**只读副本**，
#   在部署目录手改会在下次部署时被静默覆盖。改源 → 自检 → 复制部署 → md5 校验。
#   详见 handler.py 顶部说明与工程根 README.md。
# ════════════════════════════════════════════════════════════════════════════
"""api-transient-retry 插件入口：注册 transform_api_error_classification hook。

作用：把 HTTP 401/403 从内核默认的「auth + retryable=False」改写成
「overloaded + retryable=True」，让上游网关（llm-router）与订阅续费间隙这类
瞬时抖动走内核既有的退避重试，而不是一次不试就判死。返回值的源码依据与全部
防护边界见 handler.py 的模块 docstring。

关闭：环境变量 ``HERMES_API_TRANSIENT_RETRY=0``（false/no/off/disabled 同义），
默认开。开关在每次回调时读取**进程环境变量**——进程内 export 立即可见；写进 ``.env``
仍需重启进程才会被载入。
"""


def register(ctx):
    import importlib.util
    import logging
    from pathlib import Path

    log = logging.getLogger(__name__)

    # 按文件路径加载为唯一模块身份（api_transient_retry_handler），不进 sys.path、不占通用
    # 模块名 —— 多个插件的 handler.py 同名，若在 sys.modules 里共用 "handler" 会互相遮蔽。
    path = Path(__file__).resolve().parent / "handler.py"
    spec = importlib.util.spec_from_file_location("api_transient_retry_handler", str(path))
    if spec is None or spec.loader is None:  # pragma: no cover - 仅异常环境
        log.error("api-transient-retry: 无法加载 handler.py（%s）", path)
        return
    handler = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(handler)
    except Exception as exc:  # 加载失败必须显式留痕：注册了空壳等于插件不存在
        log.error("api-transient-retry: handler.py 执行失败（%s）：%s —— 未注册 hook", path, exc)
        return

    # 加载期能力探测：hook 名不在内核 VALID_HOOKS 里时，注册会被"未知 hook 只告警但仍存下"，
    # 之后永不触发 —— 那种静默失效与"插件没生效"在日志上无法区分。这里提前判一次：
    # 内核明确不支持就不注册并留 ERROR；探测本身失败（导入不到）不阻断，交内核告警。
    # 已知代价：`hermes_cli.plugins` 属内核私有面，官方 validate_plugin_dir 会就此告警
    # "private core imports"；本次接受该告警——探测带来的"版本不支持立刻可见"比 lint 干净更重要，
    # 且导入失败已降级处理，不会连带把插件打死。
    try:
        from hermes_cli.plugins import VALID_HOOKS

        supported = handler.HOOK_NAME in VALID_HOOKS
    except Exception:  # pragma: no cover - 仅异常环境
        supported = True
        log.warning("api-transient-retry: 无法探测 VALID_HOOKS，按支持处理")
    if not supported:
        log.error(
            "api-transient-retry: 内核 VALID_HOOKS 不含 %s（Hermes 版本不支持该 hook）—— 不注册，"
            "401/403 仍是不可重试，需按 handler.py 的耦合说明决定修法",
            handler.HOOK_NAME,
        )
        return

    ctx.register_hook(handler.HOOK_NAME, handler.on_transform_api_error_classification)

    # 关键状态用 WARNING：Hermes 的 logging.level 同时作用于 root 与 agent.log handler，
    # 当前配置为 WARNING 时 INFO 永不落盘，"已武装/已关闭"记 INFO 等于零留痕。
    state = "启用" if handler.is_enabled() else f"关闭（{handler.ENV_SWITCH} 已设为禁用值）"
    log.warning(
        "api-transient-retry 已加载：401/403 → %s + retryable，当前%s；重试上限由 agent.api_max_retries 决定",
        handler.REWRITE_REASON, state,
    )
