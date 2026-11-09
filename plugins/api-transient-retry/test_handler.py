#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# ════════════════════════════════════════════════════════════════════════════
# 【改动须知 · 必读】可编辑源在 hermes-plugins 工程：plugins/api-transient-retry/test_handler.py
#   部署目录（D:\myagent\.hermes\plugins\... 与各 profile）是只读副本，改动请改工程源。
# ════════════════════════════════════════════════════════════════════════════
"""api-transient-retry 单测 —— 直接调回调，不起 Hermes。

运行：``python test_handler.py``（无需 pytest；退出码 0 = 全绿）。

覆盖面：
- 401/403 改写为 ``overloaded`` + ``retryable=True``，返回值形状严格受限（不夹带
  should_rotate_credential / should_fallback / message）；
- 401/403 全量改写：不同消息文本与 error_code（含订阅过期、额度不足、403 HTML 页、空消息）
  都不改变结论，证明没有关键词过滤；
- 400/402/429/500/503/None/非法形态一律不干预；
- 环境开关 ``HERMES_API_TRANSIENT_RETRY`` 的关闭语义与"空串仍算开"；
- WARNING 日志含 status/provider/model，且**不回显** error_message/error_body 里的敏感内容；
- 回调内部异常不外抛（返回 None，交内核原判）；
- ``register()`` 只注册官方 hook 名、manifest 一致、内核 VALID_HOOKS 缺该 hook 时拒绝注册；
- ``overloaded`` 确实是内核 FailoverReason 的成员（仅在能导入内核时校验，否则显式 SKIP）。
"""

from __future__ import annotations

import importlib.util
import json
import logging
import os
import sys
import types
from pathlib import Path
from typing import Any, Callable

HERE = Path(__file__).resolve().parent
SWITCH = "HERMES_API_TRANSIENT_RETRY"


class _Skip(Exception):
    """环境不满足（如缺内核模块）：单独计数，不算通过也不算失败。"""


def _ensure_kernel_on_path() -> None:
    """把 Hermes 内核源码目录加进 sys.path（仅在能唯一确定时），让内核契约用例真跑。

    解析口径与仓库 ``selfcheck.py`` 一致：``$HERMES_HOME/installs/*/facts.json`` 唯一时取
    其 ``venv.environment`` 同级的 ``workspace``；多份**不猜**。找不到就什么都不做，
    用例走 SKIP（并在结论行如实计数），绝不伪造通过。
    """
    home = Path(os.environ.get("HERMES_HOME") or (Path.home() / ".hermes"))
    try:
        facts = sorted(home.glob("installs/*/facts.json"))
    except OSError:
        return
    if len(facts) != 1:
        return
    try:
        data = json.loads(facts[0].read_text(encoding="utf-8"))
        workspace = Path(data["packages"]["venv"]["environment"]).parent / "workspace"
    except (OSError, KeyError, TypeError, ValueError):
        return
    if (workspace / "agent" / "error_classifier.py").is_file() and str(workspace) not in sys.path:
        sys.path.insert(0, str(workspace))


def _load_handler():
    spec = importlib.util.spec_from_file_location("api_transient_retry_handler_test", str(HERE / "handler.py"))
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _load_init():
    spec = importlib.util.spec_from_file_location("api_transient_retry_init_test", str(HERE / "__init__.py"))
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _Capture(logging.Handler):
    """收集本插件 logger 的日志记录（含格式化后的消息与参数）。"""

    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)

    def text(self) -> str:
        out = []
        for record in self.records:
            try:
                out.append(record.getMessage())
            except Exception:  # pragma: no cover - 格式化失败不该影响断言
                out.append(str(record.msg))
        return "\n".join(out)


def _call(handler, **kwargs: Any) -> Any:
    """按内核调用形态传参（全 kwargs，附带 telemetry_schema_version 这类附加字段）。"""
    payload: dict[str, Any] = {"telemetry_schema_version": 1}
    payload.update(kwargs)
    return handler.on_transform_api_error_classification(**payload)


def _assert_rewrite(result: Any, status: int) -> None:
    assert isinstance(result, dict), f"HTTP {status} 应返回 dict，实际 {result!r}"
    assert result.get("reason") == "overloaded", f"HTTP {status} reason 应为 overloaded，实际 {result.get('reason')!r}"
    assert result.get("retryable") is True, f"HTTP {status} retryable 应为 True，实际 {result.get('retryable')!r}"


def _assert_none(result: Any, label: str) -> None:
    assert result is None, f"{label} 不应干预，实际 {result!r}"


def case_401_rewritten(handler) -> None:
    _assert_rewrite(_call(handler, status_code=401, provider="llm-router", model="group/big-model"), 401)


def case_403_rewritten(handler) -> None:
    _assert_rewrite(_call(handler, status_code=403, provider="llm-router", model="group/big-model"), 403)


def case_no_keyword_filtering(handler) -> None:
    """不看消息内容：401/403 全量改写，任何消息文本 / error_code 都不得改变结论。

    刻意覆盖会被内核单独判成 billing / blocked 的措辞（insufficient credits、subscription
    expired、403 HTML 页），以及空消息——本插件按状态码一刀切，不做关键词分流。
    """
    samples = (
        ("subscription expired", "subscription_expired"),
        ("Invalid API key provided", "invalid_api_key"),
        ("temporarily unavailable, please retry", "upstream_unavailable"),
        ("Insufficient credits", "insufficient_quota"),
        ("Payment required", "payment_required"),
        ("", ""),
        ("<html><body>403 Forbidden</body></html>", ""),
    )
    for status in (401, 403):
        for message, code in samples:
            result = _call(
                handler, status_code=status, provider="llm-router", model="group/big-model",
                error_message=message, error_code=code, error_body={"error": {"message": message}},
            )
            assert isinstance(result, dict), f"HTTP {status} 消息 {message!r} 应改写，实际 {result!r}"
            assert result.get("reason") == "overloaded" and result.get("retryable") is True, (
                f"HTTP {status} 消息 {message!r} 应改写，实际 {result!r}")


def case_result_shape_is_minimal(handler) -> None:
    """返回值只带内核契约里的 reason+retryable：多带字段会改掉凭据轮换/fallback 语义。"""
    result = _call(handler, status_code=401, provider="p", model="m")
    assert isinstance(result, dict)
    assert set(result) == {"reason", "retryable"}, f"返回值形状越界：{sorted(result)}"
    for forbidden in ("should_rotate_credential", "should_fallback", "should_compress", "message", "error_context"):
        assert forbidden not in result, f"不应设置 {forbidden}：{result!r}"


def case_other_statuses_untouched(handler) -> None:
    for status in (400, 402, 404, 408, 413, 422, 429, 500, 502, 503, 529):
        _assert_none(_call(handler, status_code=status, provider="p", model="m"), f"HTTP {status}")


def case_none_status_untouched(handler) -> None:
    _assert_none(_call(handler, status_code=None, provider="p", model="m"), "status_code=None")
    _assert_none(_call(handler, provider="p", model="m"), "status_code 缺省")


def case_string_status_tolerated(handler) -> None:
    """部分 SDK 把状态码放在 body 里再被上游转成 str —— 能确定是 401/403 才改写。"""
    _assert_rewrite(_call(handler, status_code="401", provider="p", model="m"), 401)
    _assert_rewrite(_call(handler, status_code=" 403 ", provider="p", model="m"), 403)
    _assert_none(_call(handler, status_code="429", provider="p", model="m"), "字符串 429")


def case_invalid_status_forms_untouched(handler) -> None:
    """非法形态一律不猜：bool、非数字串、浮点、对象都不干预，且不能抛异常。"""
    for value in (True, False, "abc", "", "40x", 401.0, object()):
        _assert_none(_call(handler, status_code=value, provider="p", model="m"), f"非法 status={value!r}")


def case_env_switch_disables(handler) -> None:
    for value in ("0", "false", "FALSE", " no ", "off", "disabled"):
        os.environ[SWITCH] = value
        try:
            _assert_none(_call(handler, status_code=401, provider="p", model="m"), f"{SWITCH}={value!r} 下的 401")
            _assert_none(_call(handler, status_code=403, provider="p", model="m"), f"{SWITCH}={value!r} 下的 403")
        finally:
            os.environ.pop(SWITCH, None)


def case_env_default_and_empty_enabled(handler) -> None:
    os.environ.pop(SWITCH, None)
    assert handler.is_enabled() is True, "未设置时默认应开启"
    _assert_rewrite(_call(handler, status_code=401, provider="p", model="m"), 401)

    os.environ[SWITCH] = ""
    try:
        assert handler.is_enabled() is True, "空串应视为未设置（默认开）"
        _assert_rewrite(_call(handler, status_code=403, provider="p", model="m"), 403)
    finally:
        os.environ.pop(SWITCH, None)

    for value in ("1", "true", "yes", "on", "anything-else"):
        os.environ[SWITCH] = value
        try:
            assert handler.is_enabled() is True, f"{SWITCH}={value!r} 不应关闭"
        finally:
            os.environ.pop(SWITCH, None)


def case_switch_read_per_call(handler) -> None:
    """开关逐次读取：同一进程内改环境变量立刻生效，不需要重新加载插件。"""
    os.environ[SWITCH] = "0"
    try:
        _assert_none(_call(handler, status_code=401, provider="p", model="m"), "关闭态")
    finally:
        os.environ.pop(SWITCH, None)
    _assert_rewrite(_call(handler, status_code=401, provider="p", model="m"), 401)


def case_warning_log_has_context(handler) -> None:
    capture = _Capture()
    logger = logging.getLogger(handler.__name__)
    logger.addHandler(capture)
    try:
        _call(handler, status_code=403, provider="llm-router", model="group/big-model")
    finally:
        logger.removeHandler(capture)
    text = capture.text()
    assert text, "改写事实必须留 WARNING 日志"
    assert "403" in text, f"日志缺状态码：{text!r}"
    assert "llm-router" in text, f"日志缺 provider：{text!r}"
    assert "group/big-model" in text, f"日志缺 model：{text!r}"
    assert "overloaded" in text, f"日志缺改写后的 reason：{text!r}"
    assert "api_max_retries" in text, f"日志应写明重试上限来源：{text!r}"
    assert any(record.levelno == logging.WARNING for record in capture.records), "级别必须是 WARNING"


def case_log_does_not_leak_secrets(handler) -> None:
    """error_message / error_body 可能未脱敏：插件不读不记，日志里不得出现其内容。"""
    secret = "sk-live-SECRET-0123456789"
    capture = _Capture()
    logger = logging.getLogger(handler.__name__)
    logger.addHandler(capture)
    try:
        result = _call(
            handler,
            status_code=401,
            provider="llm-router",
            model="group/big-model",
            error_message=f"Incorrect API key provided: {secret}",
            error_body={"error": {"message": f"bad key {secret}", "code": "invalid_api_key"}},
            error_code="invalid_api_key",
            error=RuntimeError(f"boom {secret}"),
        )
    finally:
        logger.removeHandler(capture)
    _assert_rewrite(result, 401)
    text = capture.text()
    assert secret not in text, f"日志泄露了密钥：{text!r}"
    assert "bad key" not in text and "Incorrect API key" not in text, f"日志回显了原始报文：{text!r}"


def case_unexpected_kwargs_tolerated(handler) -> None:
    """内核按追加式扩展 payload：多出来的字段必须被忽略，不能报错。"""
    result = handler.on_transform_api_error_classification(
        status_code=401, provider="p", model="m",
        error_type="AuthenticationError", error_code="", error_message="x", error_body={},
        error=None, approx_tokens=1234, context_length=200000, num_messages=7,
        future_field="whatever", telemetry_schema_version=9,
    )
    _assert_rewrite(result, 401)


def case_internal_exception_swallowed(handler) -> None:
    """回调内部异常必须吞掉并返回 None：绝不把异常抛回内核分类路径。"""
    original = handler.is_enabled

    def _boom() -> bool:
        raise RuntimeError("模拟内部故障")

    handler.is_enabled = _boom
    try:
        _assert_none(_call(handler, status_code=401, provider="p", model="m"), "内部异常")
    finally:
        handler.is_enabled = original

    # 异常分支同样要留痕（否则与"没被调用"无法区分）
    capture = _Capture()
    logger = logging.getLogger(handler.__name__)
    logger.addHandler(capture)
    handler.is_enabled = _boom
    try:
        _call(handler, status_code=401, provider="p", model="m")
    finally:
        handler.is_enabled = original
        logger.removeHandler(capture)
    assert "内部故障" in capture.text(), f"异常分支应留 WARNING：{capture.text()!r}"


def case_reason_is_real_failover_member(handler) -> None:
    """``overloaded`` 必须是内核 FailoverReason 成员，且真在内核的重试集合里。

    直接 import 内核集合，不复制成员列表——复制等于把断言改成"锁定当前实现"，
    上游删掉 overloaded 也不会失败。
    """
    try:
        from agent.error_classifier import RETRYABLE_CLIENT_REASONS, FailoverReason
    except Exception as exc:  # 系统 python 里没有内核：显式 SKIP（单独计数），不伪装成通过
        raise _Skip(f"无法导入 agent.error_classifier（{type(exc).__name__}），需用 Hermes venv 的 python 运行") from exc
    assert FailoverReason(handler.REWRITE_REASON) is FailoverReason.overloaded
    assert FailoverReason.overloaded in RETRYABLE_CLIENT_REASONS, "overloaded 应属内核 RETRYABLE_CLIENT_REASONS"


def case_register_wires_official_hook(handler) -> None:
    init = _load_init()

    class _Ctx:
        def __init__(self) -> None:
            self.hooks: list[tuple[str, Callable[..., Any]]] = []

        def register_hook(self, name: str, callback: Callable[..., Any], **_kwargs: Any) -> None:
            self.hooks.append((name, callback))

    ctx = _Ctx()
    init.register(ctx)
    assert len(ctx.hooks) == 1, f"应只注册一个 hook，实际 {ctx.hooks!r}"
    name, callback = ctx.hooks[0]
    assert name == "transform_api_error_classification", f"hook 名不符：{name!r}"
    assert callable(callback)
    _assert_rewrite(callback(status_code=403, provider="p", model="m"), 403)


def case_register_skips_when_hook_unsupported(handler) -> None:
    """内核 VALID_HOOKS 不含该 hook 时必须拒绝注册（注册了也永不触发）。"""
    init = _load_init()
    fake = types.ModuleType("hermes_cli.plugins")
    setattr(fake, "VALID_HOOKS", {"pre_tool_call"})
    saved = sys.modules.get("hermes_cli.plugins")
    sys.modules["hermes_cli.plugins"] = fake
    try:
        class _Ctx:
            def __init__(self) -> None:
                self.hooks: list[str] = []

            def register_hook(self, name: str, callback: Callable[..., Any], **_kwargs: Any) -> None:
                self.hooks.append(name)

        ctx = _Ctx()
        init.register(ctx)
        assert ctx.hooks == [], f"内核不支持时不应注册，实际注册了 {ctx.hooks!r}"
    finally:
        if saved is None:
            sys.modules.pop("hermes_cli.plugins", None)
        else:
            sys.modules["hermes_cli.plugins"] = saved


def case_manifest_matches_handler(handler) -> None:
    """plugin.yaml 的 provides_hooks 必须与代码注册的 hook 一致，否则能力声明失真。

    有内核 manifest 解析器时按语义比对（键位置/写法变化不会假红）；没有时退回文本检查
    并打印一行提示，不静默降低强度。
    """
    manifest = HERE / "plugin.yaml"
    parse_manifest_file = None
    try:
        from hermes_cli.plugins_manifest import parse_manifest_file as _parse
    except Exception as exc:  # 系统 python 无内核：退回文本检查
        print(f"       [INFO] 无内核 manifest 解析器（{type(exc).__name__}），退回文本检查")
    else:
        parse_manifest_file = _parse
    if parse_manifest_file is not None:
        parsed = parse_manifest_file(manifest, HERE, "user", "api-transient-retry")
        assert parsed is not None, "内核 manifest 解析器返回 None（yaml 解析失败？）"
        assert parsed.name == "api-transient-retry", f"manifest name 不符：{parsed.name!r}"
        assert parsed.provides_hooks == [handler.HOOK_NAME], (
            f"manifest provides_hooks 与代码不一致：{parsed.provides_hooks!r}")
        return
    text = manifest.read_text(encoding="utf-8")
    assert f"  - {handler.HOOK_NAME}" in text, f"plugin.yaml 未声明 {handler.HOOK_NAME}"
    assert "name: api-transient-retry" in text, "plugin.yaml 的 name 与目录名不一致"


CASES: list[tuple[str, Callable[[Any], None]]] = [
    ("401 改写为可重试", case_401_rewritten),
    ("403 改写为可重试", case_403_rewritten),
    ("401/403 不做关键词过滤（全量改写）", case_no_keyword_filtering),
    ("返回值形状最小（不夹带凭据轮换/fallback/message）", case_result_shape_is_minimal),
    ("400/402/404/408/413/422/429/5xx 一律不干预", case_other_statuses_untouched),
    ("status_code 为 None 或缺省时不干预", case_none_status_untouched),
    ("字符串状态码按同一规则处理", case_string_status_tolerated),
    ("非法状态码形态不猜测且不抛异常", case_invalid_status_forms_untouched),
    ("环境开关禁用值全部生效", case_env_switch_disables),
    ("默认开 / 空串仍算开", case_env_default_and_empty_enabled),
    ("开关逐次读取（无需重载插件）", case_switch_read_per_call),
    ("WARNING 日志含 status/provider/model 与上限说明", case_warning_log_has_context),
    ("日志不回显 error_message/error_body 的敏感内容", case_log_does_not_leak_secrets),
    ("未知 kwargs 全部容忍", case_unexpected_kwargs_tolerated),
    ("内部异常吞掉并留 WARNING", case_internal_exception_swallowed),
    ("overloaded 是内核 FailoverReason 成员", case_reason_is_real_failover_member),
    ("register 只接线官方 hook", case_register_wires_official_hook),
    ("内核不支持该 hook 时拒绝注册", case_register_skips_when_hook_unsupported),
    ("plugin.yaml 的 provides_hooks 与代码一致", case_manifest_matches_handler),
]


def main() -> int:
    _ensure_kernel_on_path()
    handler = _load_handler()
    saved_env = os.environ.get(SWITCH)
    os.environ.pop(SWITCH, None)

    failures = 0
    skipped: list[tuple[str, str]] = []
    try:
        for title, fn in CASES:
            try:
                fn(handler)
            except _Skip as exc:
                skipped.append((title, str(exc)))
                print(f"[SKIP] {title}: {exc}")
            except AssertionError as exc:
                failures += 1
                print(f"[FAIL] {title}: {exc}")
            except Exception as exc:  # noqa: BLE001 - 测试脚本需把任何异常算失败
                failures += 1
                print(f"[FAIL] {title}: 意外异常 {type(exc).__name__}: {exc}")
            else:
                print(f"[PASS] {title}")
    finally:
        if saved_env is None:
            os.environ.pop(SWITCH, None)
        else:
            os.environ[SWITCH] = saved_env

    passed = len(CASES) - failures - len(skipped)
    # 跳过单独计数，绝不并进"通过"：环境不满足时退出码仍为 0，但结论行必须如实说少跑了几条。
    print(f"\n结论: {passed} 通过 / {failures} 失败 / {len(skipped)} 跳过（共 {len(CASES)} 条）")
    if skipped:
        print("提示: 跳过项需在 Hermes venv 的 python 下运行（能 import agent.* / hermes_cli.*）")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
