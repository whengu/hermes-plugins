#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# ════════════════════════════════════════════════════════════════════════════
# 【改动须知 · 必读】本文件的可编辑源在这里：
#     <工程根>/plugins/api-transient-retry/handler.py
#   （hermes-plugins git 仓库，用 git diff 审查、git 回滚）
#
# 绝对不要在部署目录改这个文件：
#     D:\myagent\.hermes\plugins\api-transient-retry\handler.py        ← 部署目标，只读
#     D:\myagent\.hermes\profiles\<p>\plugins\api-transient-retry\...  ← 部署目标，只读
#   部署目录的副本由部署流程从上面的源复制生成；在部署目录手改 = 下次部署被静默覆盖，
#   且线上与源不一致没人看得出来。
#
# 正确流程：改源 → python selfcheck.py api-transient-retry（ty + pyright）→ python test_handler.py
#           → 复制到各 profile → 逐文件 md5 校验 → 重启进程生效（不热加载）
# ════════════════════════════════════════════════════════════════════════════
"""api-transient-retry · transform_api_error_classification：把 HTTP 401/403 改成可退避重试。

## 为什么需要它（内核事实，改代码前先核对）

内核默认把 401/403 判成"凭据问题"，`retryable=False`：

- ``agent/error_classifier.py``：``_ABORT_FALLBACK = {"retryable": False, "should_fallback": True}``，
  ``_V_AUTH_FALLBACK = _v(_R.auth, **_ABORT_FALLBACK)``；403 的兜底分支 ``_status_403`` 直接返回它，
  401 走 ``_V_AUTH_ROTATE``（同样 ``retryable=False``）。
- 消费点 ``agent/turn_api_error.py::settle_unrecovered_error``：
  ``not classified.retryable and reason not in RETRYABLE_CLIENT_REASONS`` → 立刻走
  non-retryable 出口，重试预算一次不用（日志形态 ``attempt 1/N, not retryable``）。

但上游聚合网关（llm-router）与订阅续费间隙都会在抖动期返回 401/403，属瞬时故障；
一次都不重试就把整轮对话判死，代价远大于退避重试几次。

## 返回值怎么被消费（源码位置，改代码前先核对）

- ``retryable=True``：让 ``settle_unrecovered_error`` 的 ``is_client_error`` 为假（``agent/turn_api_error.py``
  的 ``not retryable and not should_compress and reason not in RETRYABLE_CLIENT_REASONS``）→
  进入 ``compute_error_backoff`` 的抖动指数退避（``agent/turn_recovery.py``，2s 起、封顶 60s、
  尊重 Retry-After）后重试。
- ``overloaded`` 属 ``RETRYABLE_CLIENT_REASONS``：只读 reason 的路径也仍重试——双保险。
- **不用 ``auth``**：``route_classified_error`` 对 ``classified.is_auth`` 无条件立即切 fallback 链
  （``auth_failover_attempted``），返回 auth 会绕开重试，与本插件目的相反；auth 还会打印
  "检查 API key"的误导指引。
- **不设 ``should_rotate_credential`` / ``should_fallback`` / ``message``**：返回值只带
  reason + retryable，其余提示保持 ``ClassifiedError`` 默认（rotate=False、fallback=False），
  也不改写用户可见的错误正文。

## 防护边界（读日志时必须知道，均为内核既有行为）

- 只改写 ``status_code in (401, 403)``。402（billing）、429（限流）、400、5xx、超时等一律
  返回 ``None``，交内核原判——本插件不碰已正确分类的错误。
- **不看消息内容**：不按 ``subscription`` / ``expired`` / ``temporarily`` 之类的关键词筛选，
  也不看 ``error_code`` / ``error_body``。实测环境里 401/403 都来自上游抖动或订阅续费间隙，
  重试即可解决；按文本分流只会引入关键词漂移与漏判。
- **凭据池不再轮换**：``agent_runtime_helpers.py::recover_with_credential_pool`` 按
  ``classified.reason`` 分派，``overloaded`` 落到末尾 ``return False`` —— 401/403 不再触发池内
  换 key（旧行为是 auth → ``_recover_auth_failure`` 刷新后轮换）。这正是"退避重试、不轮换凭据"
  的目的。注意 provider 级的**一次性凭据刷新**（``turn_recovery.py::_refresh_credentials_after_401``）
  仍按 ``status_code == 401`` 判断，与 reason 无关，照旧执行。
- **重试次数有硬上限，但不止一层**：
  ① 单轮重试 ``agent.api_max_retries``（``hermes_cli/config_defaults.py`` 默认 3，
  ``agent/agent_init.py`` 钳到 ≥1）；
  ② 耗尽且 fallback 链也已用尽时，``overloaded`` 属 ``turn_recovery_autorecover.py::_LADDER_REASONS``，
  内核还会跑 ``agent.auto_recovery_cycles``（默认 5，0 = 关闭）个 15/30/60s 停车周期，每周期
  重新进入重试循环。两层都是内核既有配置，插件不新增、不放大、也没有任何绕开它们的分支。
- **提前切 provider 有条件**：``overloaded`` 属 ``_TRANSPORT_FAILURE_REASONS``，``retry_count >= 2``
  时内核尝试 eager fallback，但前置了 ``_pool_may_recover_from_rate_limit`` 门——多 key 池里还有
  可用条目时不切，会把 ``api_max_retries`` 烧满再走 fallback 链。这是内核的判定，不是插件行为。
- **插件命中即整体替换内置判定**：``_plugin_verdict`` 是 ``_STAGES`` 的第一级，命中后
  ``next(...)`` 短路。因此内置的 auth/billing/WAF 判定与它们携带的 ``error_context``
  （如 Nous welcome-tier 的 refusal 上下文）对 401/403 不再参与，终态文案走
  "API failed after N retries" 而不是 auth 指引块。
- 隐私：回调收到的是**未脱敏**的 ``error_message`` / ``error_body``（内核注释明示）。
  本插件不读、不记这两个字段，日志只写 status / provider / model。
- 作用面：hook 在 ``classify_api_error`` 内部触发，主循环之外的上层调用（上下文压缩、
  auxiliary 调用）也会看到改写后的 reason；压缩侧的 access-error 判定仍按状态码
  401/402/403 兜底，行为不变。
"""

from __future__ import annotations

import logging
import os
from typing import Any, Optional

logger = logging.getLogger(__name__)

#: 内核 VALID_HOOKS 里的官方 hook 名（消费点 agent/error_classifier.py::_plugin_verdict）
HOOK_NAME = "transform_api_error_classification"

#: 关闭开关（默认开）。取值 0/false/no/off/disabled 时本插件完全不干预。
ENV_SWITCH = "HERMES_API_TRANSIENT_RETRY"

#: 视为"关闭"的取值（大小写不敏感）；空串与未设置都算开启。
_DISABLED_VALUES = frozenset({"0", "false", "no", "off", "disabled"})

#: 只改写这两个状态码：上游网关抖动期最常见的瞬时拒绝形状。
TRANSIENT_STATUS_CODES = frozenset({401, 403})

#: 改写后的 reason（必须是 FailoverReason 的成员名，内核按名解析）。
#: 选它的依据见模块 docstring：可退避重试、不轮换凭据、语义是"上游暂时不可用"。
REWRITE_REASON = "overloaded"


def is_enabled() -> bool:
    """读取环境开关：默认开，只有显式写成禁用值才关。逐次调用读取，不缓存。"""
    raw = os.environ.get(ENV_SWITCH)
    if raw is None:
        return True
    return raw.strip().lower() not in _DISABLED_VALUES


def _coerce_status_code(value: Any) -> Optional[int]:
    """把入参收敛成 int 状态码；非整数形态一律 None（→ 不干预）。

    内核给的 ``status_code`` 通常是 int 或 None，这里仍容忍字符串形态（部分 SDK 把
    状态码塞在 body 里再被上游转成 str），但绝不猜：解析不出就是 None。
    """
    if isinstance(value, bool):  # bool 是 int 子类，True 不能当 1
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        text = value.strip()
        # 只接受 ASCII 数字：全角 "４０１" 会被 int() 收下、上标 "⁴⁰¹" 又会让 int() 抛错
        # （内核只传 int/None，这里纯属把边界收紧）。
        if text.isascii() and text.isdigit():
            return int(text)
    return None


def on_transform_api_error_classification(
    *,
    status_code: Any = None,
    provider: Any = "",
    model: Any = "",
    **_kwargs: Any,
) -> Optional[dict[str, Any]]:
    """``transform_api_error_classification`` 回调：401/403 → ``overloaded`` + ``retryable``。

    返回 ``None`` = 不干预（交内核分类器原判）；返回 dict = 内核按
    ``get_plugin_error_classification`` 的契约清洗后交给 ``ClassifiedError``。
    任何异常都在此吞掉并告警——hook 异常会被框架隔离，但这里显式留痕，避免"插件静默失效"
    与"内核没调用"无法区分。
    """
    try:
        if not is_enabled():
            return None
        status = _coerce_status_code(status_code)
        if status is None or status not in TRANSIENT_STATUS_CODES:
            return None

        # 只记 status/provider/model：error_message 与 error_body 可能是未脱敏的原始报文。
        logger.warning(
            "api-transient-retry: HTTP %d reclassified as retryable "
            "(reason=%s, provider=%s, model=%s) — 退避重试上限仍由 agent.api_max_retries 决定",
            status, REWRITE_REASON, provider or "?", model or "?",
        )
        return {"reason": REWRITE_REASON, "retryable": True}
    except Exception as exc:  # noqa: BLE001 - 回调绝不能把异常抛回内核分类路径
        logger.warning("api-transient-retry: 回调异常，交回内核原判：%s", exc)
        return None
