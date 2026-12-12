#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""searchapi provider 单测 —— 直接调 provider，不起 Hermes。

运行：``python test_provider.py``（无需 pytest；退出码 0 = 全绿）。

锁住静态检查覆盖不到的分支（审查报告 HIGH-1/HIGH-2/MEDIUM-1/MEDIUM-3）：
  1. 空 results + engine_status 全 failed → ``success=False``（否则空结果被 TTL 缓存放大）；
  2. 空 results + 有引擎 ok / 没有 engine_status → ``success=True``（真的没搜到）；
  3. 请求 ``max_results`` 按服务端上限 50 收敛（>50 必 422）；
  4. ``SEARCHAPI_URL`` 未配置时 ``is_available()`` 为 False；
  5. 内核 env 为空时不得回落到 ``os.environ``（多 profile 下会串用 launch profile 的入口）。
另覆盖：有结果时引擎报错不吞结果、服务端合成 ``error`` 总因的文案、``data``/``results``
形状防御、422 响应体透出、connect/read 超时分开且可配、中断短路、stale 告警、非 int limit 的日志格式化。
"""

from __future__ import annotations

import importlib.util
import logging
import os
import sys
import types
from pathlib import Path
from typing import Any, Callable, Dict, List

import httpx

HERE = Path(__file__).resolve().parent

ENV: Dict[str, str] = {}
INTERRUPTED = {"value": False}
CALLS: List[Dict[str, Any]] = []
RESPONSES: List[httpx.Response] = []


class _FakeProviderBase:
    """``WebSearchProvider`` 的最小替身：provider 只用它当基类，不依赖父类行为。"""


class _Capture(logging.Handler):
    """抓 provider 模块 logger 的记录，用于断言\"必须留痕\"的 WARNING。"""

    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.records: List[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


def _fake_provider_env(name: str) -> str:
    return ENV.get(name, "")


def _fake_is_interrupted() -> bool:
    return INTERRUPTED["value"]


def _fake_get(url: str, **kwargs: Any) -> httpx.Response:
    CALLS.append({"url": url, "kwargs": kwargs})
    assert RESPONSES, "用例未准备响应"
    return RESPONSES.pop(0)


def _install_stubs() -> None:
    agent_pkg = types.ModuleType("agent")
    wsp = types.ModuleType("agent.web_search_provider")
    setattr(wsp, "WebSearchProvider", _FakeProviderBase)
    setattr(wsp, "get_provider_env", _fake_provider_env)
    setattr(agent_pkg, "web_search_provider", wsp)

    tools_pkg = types.ModuleType("tools")
    context = types.ModuleType("tools.context")
    setattr(context, "is_interrupted", _fake_is_interrupted)
    setattr(tools_pkg, "context", context)

    sys.modules["agent"] = agent_pkg
    sys.modules["agent.web_search_provider"] = wsp
    sys.modules["tools"] = tools_pkg
    sys.modules["tools.context"] = context


def _load_provider() -> Any:
    spec = importlib.util.spec_from_file_location("searchapi_provider_test", str(HERE / "provider.py"))
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _json_response(payload: Any, status_code: int = 200) -> httpx.Response:
    request = httpx.Request("GET", "http://test/api/search")
    return httpx.Response(status_code, json=payload, request=request)


def _search(provider: Any, limit: Any, payload: Any, query: str = "x") -> Dict[str, Any]:
    CALLS.clear()
    RESPONSES[:] = [_json_response(payload)]
    return provider.search(query, limit)


def _sent_params() -> Dict[str, Any]:
    assert CALLS, "没有发出请求"
    params = CALLS[-1]["kwargs"].get("params")
    assert isinstance(params, dict), f"请求未带参数: {CALLS[-1]!r}"
    return params


# --------------------------------------------------------------------------- #
# 用例
# --------------------------------------------------------------------------- #

def case_all_engines_failed(provider: Any, _module: Any) -> None:
    payload = {
        "keyword": "x",
        "results": [],
        "total": 0,
        "engine_results": {},
        "engine_status": {
            "bing": {"status": "failed", "error": "socket hang up"},
            "baidu": {"status": "circuit_open"},
        },
        "cached": False,
        "stale": False,
    }
    resp = _search(provider, 3, payload)
    assert resp["success"] is False, f"全部引擎失败必须报失败，实得 {resp!r}"
    assert "全部引擎失败" in resp["error"], resp["error"]
    assert "bing(failed)" in resp["error"] and "baidu(circuit_open)" in resp["error"], resp["error"]


def case_empty_with_ok_engine(provider: Any, _module: Any) -> None:
    payload = {
        "results": [],
        "engine_status": {"bing": {"status": "ok"}, "baidu": {"status": "failed"}},
    }
    resp = _search(provider, 3, payload)
    assert resp["success"] is True, f"有引擎 ok 的空结果是合法结果，实得 {resp!r}"
    assert resp["data"]["web"] == []


def case_empty_without_engine_status(provider: Any, _module: Any) -> None:
    resp = _search(provider, 3, {"results": []})
    assert resp["success"] is True, f"没有引擎状态时无法判失败，实得 {resp!r}"


def case_limit_clamped_to_server_cap(provider: Any, _module: Any) -> None:
    ok_payload = {"results": [], "engine_status": {"bing": {"status": "ok"}}}
    _search(provider, 100, ok_payload)
    assert _sent_params()["max_results"] == 50, "limit=100 必须收敛成服务端上限 50"
    _search(provider, 51, ok_payload)
    assert _sent_params()["max_results"] == 50
    _search(provider, 7, ok_payload)
    assert _sent_params()["max_results"] == 7, "上限内不得改动调用方要求"
    _search(provider, 0, ok_payload)
    assert _sent_params()["max_results"] == 1, "下限 1 必须生效"
    _search(provider, "bad", ok_payload)
    assert _sent_params()["max_results"] == 5, "非法入参退回默认 5"


def case_is_available_requires_url(provider: Any, _module: Any) -> None:
    ENV.pop("SEARCHAPI_URL", None)
    assert provider.is_available() is False, "未配置 SEARCHAPI_URL 不得算可用"
    ENV["SEARCHAPI_URL"] = "http://h:1/to68/searchAPI/"
    try:
        assert provider.is_available() is True
        _search(provider, 3, {"results": []})
        assert CALLS[-1]["url"] == "http://h:1/to68/searchAPI/api/search", CALLS[-1]["url"]
    finally:
        ENV.pop("SEARCHAPI_URL", None)


def case_unset_url_does_not_call(provider: Any, _module: Any) -> None:
    ENV.pop("SEARCHAPI_URL", None)
    CALLS.clear()
    resp = provider.search("x", 3)
    assert resp["success"] is False and "SEARCHAPI_URL is not set" in resp["error"], resp
    assert CALLS == [], "未配置地址不得发起请求"


def case_http_error_keeps_body(provider: Any, _module: Any) -> None:
    ENV["SEARCHAPI_URL"] = "http://h:1/api"
    try:
        CALLS.clear()
        body = '{"detail":[{"msg":"Input should be less than or equal to 50","ctx":{"le":50}}]}'
        RESPONSES[:] = [
            httpx.Response(422, request=httpx.Request("GET", "http://h:1/api/search"), text=body)
        ]
        resp = provider.search("x", 3)
        assert resp["success"] is False, resp
        assert "422" in resp["error"] and "less than or equal to 50" in resp["error"], resp["error"]
    finally:
        ENV.pop("SEARCHAPI_URL", None)


def case_interrupted_short_circuits(provider: Any, _module: Any) -> None:
    INTERRUPTED["value"] = True
    try:
        CALLS.clear()
        resp = provider.search("x", 3)
    finally:
        INTERRUPTED["value"] = False
    assert resp == {"success": False, "error": "Interrupted"}, resp
    assert CALLS == [], "中断后不得继续发请求"


def case_missing_interrupt_module_degrades(provider: Any, _module: Any) -> None:
    """``tools.context`` 不可见时降级：不外抛异常、不伪造成功。

    未配置 URL 时仍走可用性检查返回 ``success=False``；配置齐全时落到真实
    （mock）请求路径，由请求结果决定 success，而不是靠 ImportError 假成功。
    """
    saved = sys.modules.pop("tools.context", None)
    tools_pkg = sys.modules.get("tools")
    saved_attr = getattr(tools_pkg, "context", None) if tools_pkg is not None else None
    if tools_pkg is not None and hasattr(tools_pkg, "context"):
        delattr(tools_pkg, "context")
    try:
        ENV.pop("SEARCHAPI_URL", None)
        CALLS.clear()
        resp = provider.search("x", 3)
        assert resp == {"success": False, "error": "SEARCHAPI_URL is not set"}, resp
        assert CALLS == [], "降级后未配置 URL 不得发起请求"

        ENV["SEARCHAPI_URL"] = "http://h:1/api"
        resp = _search(
            provider,
            3,
            {"results": [], "engine_status": {"bing": {"status": "ok"}}},
        )
        assert resp["success"] is True, f"降级后应走真实请求路径，实得 {resp!r}"
        assert CALLS, "降级后配置齐全必须真实发起请求（mock）"
    finally:
        if saved is not None:
            sys.modules["tools.context"] = saved
        if tools_pkg is not None and saved_attr is not None:
            setattr(tools_pkg, "context", saved_attr)


def case_timeout_split_and_configurable(provider: Any, _module: Any) -> None:
    ENV["SEARCHAPI_URL"] = "http://h:1/api"
    try:
        _search(provider, 3, {"results": []})
        timeout = CALLS[-1]["kwargs"].get("timeout")
        assert isinstance(timeout, httpx.Timeout), f"timeout 必须是 httpx.Timeout: {timeout!r}"
        assert timeout.connect == 5.0, f"默认 connect 应为 5s，实得 {timeout.connect}"
        assert timeout.read == 90.0, f"默认 read 应为 90s，实得 {timeout.read}"

        ENV["SEARCHAPI_TIMEOUT"] = "30"
        ENV["SEARCHAPI_CONNECT_TIMEOUT"] = "2"
        _search(provider, 3, {"results": []})
        timeout = CALLS[-1]["kwargs"]["timeout"]
        assert timeout.read == 30.0 and timeout.connect == 2.0, (timeout.read, timeout.connect)
        assert timeout.write == 30.0 and timeout.pool == 2.0, (timeout.write, timeout.pool)

        ENV["SEARCHAPI_TIMEOUT"] = "not-a-number"
        ENV.pop("SEARCHAPI_CONNECT_TIMEOUT", None)
        _search(provider, 3, {"results": []})
        timeout = CALLS[-1]["kwargs"]["timeout"]
        assert timeout.read == 90.0 and timeout.connect == 5.0, "非法/缺失 env 必须退回默认"
    finally:
        ENV.pop("SEARCHAPI_URL", None)
        ENV.pop("SEARCHAPI_TIMEOUT", None)
        ENV.pop("SEARCHAPI_CONNECT_TIMEOUT", None)


def case_rows_skip_junk(provider: Any, _module: Any) -> None:
    payload = {
        "results": [
            {"title": "a", "url": "u1", "content": "c1"},
            "junk",
            {"title": "b", "url": "u2"},
        ],
        "engine_status": {"bing": {"status": "ok"}},
    }
    resp = _search(provider, 5, payload)
    rows = resp["data"]["web"]
    assert [r["position"] for r in rows] == [1, 2], rows
    assert rows[0] == {"title": "a", "url": "u1", "description": "c1", "position": 1}, rows[0]
    assert rows[1]["description"] == "", "缺失 content 应为空串，不得是 None"


def case_stale_logs_warning(provider: Any, module: Any) -> None:
    cap = _Capture()
    module.logger.addHandler(cap)
    try:
        _search(provider, 3, {"results": [], "stale": True,
                              "engine_status": {"bing": {"status": "ok"}}})
    finally:
        module.logger.removeHandler(cap)
    warnings = [r for r in cap.records if r.levelno >= logging.WARNING]
    assert any("stale" in r.getMessage() for r in warnings), \
        f"stale=true 必须留 WARNING: {[r.getMessage() for r in cap.records]}"


def case_results_with_failed_engines_still_success(provider: Any, _module: Any) -> None:
    """失败判定只适用于空结果：有真实结果时，部分/全部引擎报错不得把结果吞掉。"""
    payload = {
        "results": [{"title": "a", "url": "u1", "content": "c1"}],
        "engine_status": {
            "bing": {"status": "failed", "error": "socket hang up"},
            "baidu": {"status": "circuit_open"},
        },
    }
    resp = _search(provider, 3, payload)
    assert resp["success"] is True, f"有结果就不是'全部引擎失败'，实得 {resp!r}"
    assert len(resp["data"]["web"]) == 1


def case_non_int_limit_log_formatting(provider: Any, module: Any) -> None:
    """``_clamp_limit`` 容忍非 int；INFO 日志必须也能格式化（%d 遇 str 会抛 TypeError）。"""
    cap = _Capture()
    old_level = module.logger.level
    module.logger.addHandler(cap)
    module.logger.setLevel(logging.INFO)
    try:
        resp = _search(provider, "bad", {"results": [], "engine_status": {"bing": {"status": "ok"}}})
    finally:
        module.logger.removeHandler(cap)
        module.logger.setLevel(old_level)
    assert resp["success"] is True, resp
    # getMessage() 正是真实 handler 格式化时走的路径，格式化失败会在这里抛 TypeError。
    messages = [record.getMessage() for record in cap.records if record.levelno == logging.INFO]
    assert any("max_results 5" in message for message in messages), messages


def case_no_os_environ_fallback(provider: Any, _module: Any) -> None:
    """多 profile：内核 env 为空时必须拒绝，不得回落到进程环境（launch profile 的值）。

    变异体（在 ``_api_base`` 里加 ``or os.getenv(...)``）只有本用例能杀死：
    其余用例的 ``ENV`` 与 ``os.environ`` 完全隔离，看不到这条回退。
    """
    saved = os.environ.get("SEARCHAPI_URL")
    ENV.pop("SEARCHAPI_URL", None)
    os.environ["SEARCHAPI_URL"] = "http://launch-profile:7777/to68/searchAPI"
    try:
        assert provider.is_available() is False, "内核 env 为空时不得回落到 os.environ"
        CALLS.clear()
        resp = provider.search("x", 3)
        assert resp["success"] is False and CALLS == [], resp
    finally:
        if saved is None:
            os.environ.pop("SEARCHAPI_URL", None)
        else:
            os.environ["SEARCHAPI_URL"] = saved


def case_non_dict_json_rejected(provider: Any, _module: Any) -> None:
    resp = _search(provider, 3, ["not", "an", "object"])
    assert resp["success"] is False and "非对象" in resp["error"], resp


def case_non_list_results_rejected(provider: Any, _module: Any) -> None:
    resp = _search(provider, 3, {"results": {"a": 1}, "engine_status": {"bing": {"status": "ok"}}})
    assert resp["success"] is False and "不是数组" in resp["error"], resp


def case_synthetic_error_engine_shows_detail(provider: Any, _module: Any) -> None:
    """服务端整体不可用时 `engine_status` 用 `error` 键塞总因，文案不得退化成 error(failed)。"""
    payload = {
        "results": [],
        "engine_status": {"error": {"status": "failed", "error": "所有 CDP 节点不可用，且无可用缓存"}},
    }
    resp = _search(provider, 3, payload)
    assert resp["success"] is False, resp
    assert "error(failed)" not in resp["error"], resp["error"]
    assert "所有 CDP 节点不可用" in resp["error"], resp["error"]


CASES: List[tuple[str, Callable[[Any, Any], None]]] = [
    ("全引擎失败 → success=False", case_all_engines_failed),
    ("有引擎 ok 的空结果 → success=True", case_empty_with_ok_engine),
    ("无 engine_status 的空结果 → success=True", case_empty_without_engine_status),
    ("有结果时引擎报错不吞结果", case_results_with_failed_engines_still_success),
    ("服务端合成 error 键 → 透出总因", case_synthetic_error_engine_shows_detail),
    ("max_results 收敛到服务端上限 50", case_limit_clamped_to_server_cap),
    ("未配置 URL 时 is_available=False", case_is_available_requires_url),
    ("未配置 URL 不发起请求", case_unset_url_does_not_call),
    ("内核 env 为空不回落 os.environ", case_no_os_environ_fallback),
    ("非对象 JSON → 失败字典", case_non_dict_json_rejected),
    ("results 非数组 → 失败字典", case_non_list_results_rejected),
    ("HTTP 错误保留响应体", case_http_error_keeps_body),
    ("中断短路", case_interrupted_short_circuits),
    ("中断模块缺失时降级不外抛", case_missing_interrupt_module_degrades),
    ("connect/read 超时分开且可配", case_timeout_split_and_configurable),
    ("结果行形状与 position 重排", case_rows_skip_junk),
    ("stale 留 WARNING", case_stale_logs_warning),
    ("非 int limit 的日志可格式化", case_non_int_limit_log_formatting),
]


def main() -> int:
    saved_modules = {k: sys.modules.get(k) for k in ("agent", "agent.web_search_provider", "tools", "tools.context")}
    saved_get = httpx.get
    _install_stubs()
    setattr(httpx, "get", _fake_get)
    module = _load_provider()
    provider = module.SearchAPIWebSearchProvider()

    failures = 0
    try:
        for title, fn in CASES:
            ENV.clear()
            ENV["SEARCHAPI_URL"] = "http://h:1/api"  # 默认已配置；需要"未配置"的用例自行 pop
            INTERRUPTED["value"] = False
            CALLS.clear()
            RESPONSES.clear()
            try:
                fn(provider, module)
            except AssertionError as exc:
                failures += 1
                print(f"[FAIL] {title}: {exc}")
            except Exception as exc:  # noqa: BLE001 - 测试脚本把任何异常算失败
                failures += 1
                print(f"[FAIL] {title}: 意外异常 {type(exc).__name__}: {exc}")
            else:
                print(f"[PASS] {title}")
    finally:
        setattr(httpx, "get", saved_get)
        ENV.clear()
        INTERRUPTED["value"] = False
        for key, value in saved_modules.items():
            if value is None:
                sys.modules.pop(key, None)
            else:
                sys.modules[key] = value

    print(f"\n结论: {len(CASES) - failures}/{len(CASES)} 通过")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
