#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""firecrawl-selfhosted 单测 —— 直接调 provider，不起 Hermes。

运行：``python test_provider.py``（无需 pytest；退出码 0 = 全绿）。

覆盖的都是「静态可判定、出过错或正在出错」的分支：
  - 重定向后 URL（HIGH-1）：``final_url`` 取 ``metadata["url"]`` 而不是回显的请求 URL；
  - 超时（HIGH-2）：客户端 socket 超时与 scrape 的服务端 deadline 都必须传下去；
  - 目标站状态码（MEDIUM-1）：403/404 页要变成 ``HTTP <code> from origin`` 错误；
  - SDK 缺失（MEDIUM-2）：报错里必须带 ``hermes pm install --extra firecrawl``；
  - 自建 URL（MEDIUM-3）：picker 行的 name 与 env_vars 指向自建入口；
  - 网关分支（MEDIUM-4）：``"nous"`` 选择（旧 ``use_gateway: true`` 的映射值）且网关
    不可用时不能叫用户去设 key/url；选择按能力分（search/extract 各自的 pin 优先于
    共享选择）；
  - 中断短路：``tools.context.is_interrupted`` 为真时 search/extract 都不建客户端；
  - 前缀补丁（MEDIUM-5）：SDK 内部结构漂移要报有指向性的错，而不是裸 AttributeError；
    补丁被静默忽略时必须在 WARNING 级别可见（本机 ``logging.level: WARNING``）；
  - 线程/超时边界：客户端构造（首次会 import SDK、lean 安装时还可能真装包）必须发生在
    worker 线程；超时文案必须引用 ``_SCRAPE_TIMEOUT_S`` 常量；
  - 批次预算（FC-NEW-2）：整批共享一个由调度层 ``web.extract_timeout`` 派生的预算。
    单 URL 必须拿满单页上限（预算不得误伤），批量按「剩余 / 剩余个数」公平分摊，慢页
    只吃掉自己那份，预算不够的 URL 返回明确错误（不静默丢弃、不拖垮整批）；
  - 空值契约（LOW-6）：``title`` / ``content`` 不允许是 None。

宿主模块（agent.* / tools.* / pm.* / hermes_cli.*）全部用桩替换，因为单测要在没有
Hermes 进程的机器上跑；桩只实现本插件真正用到的少数几个符号。
"""

from __future__ import annotations

import asyncio
import importlib.util
import logging
import re
import sys
import threading
import time
import types
from collections.abc import Callable
from pathlib import Path
from typing import Any, ClassVar
from urllib.parse import urljoin

HERE = Path(__file__).resolve().parent

#: 桩的共享状态：每个用例开头调用 :func:`_reset` 复位。
BEHAVIOR: dict[str, Any] = {}
CALLS: dict[str, list[Any]] = {}

#: 调度层 ``plugins/web/_common.is_origin_http_error`` 用的形状。
ORIGIN_ERROR_RE = re.compile(r"HTTP \d{3} from origin(?::|$)")


def _reset() -> None:
    BEHAVIOR.clear()
    BEHAVIOR.update(
        {
            # 默认给自建地址：否则每条用例都会先在 _get_firecrawl_client 里撞
            # "Web tools are not configured"，测不到真正的分支。
            "env": {"FIRECRAWL_API_URL": "http://host:9801/firecrawl"},
            # 存储的 web 选择（None=未配置）。``"nous"`` = 管理网关（旧
            # ``web.use_gateway: true`` 在内核里映射到同一个值）；
            # ``web_selection_by_capability`` 按 search/extract 分开给值时优先。
            "web_selection": None,
            "web_selection_by_capability": {},
            "interrupted": False,
            "managed_gateway": None,
            "safe": True,
            "safe_for": {},
            "policy": None,
            "scrape": {},
            "client_factory": _default_client_factory,
            "config": {},
        }
    )
    CALLS.clear()
    _FakeFirecrawl.instances.clear()


# ---------------------------------------------------------------------------
# 桩：宿主模块
# ---------------------------------------------------------------------------


class _BaseProvider:
    """``agent.web_search_provider.WebSearchProvider`` 的最小替身。"""


def _record(name: str, value: Any) -> None:
    CALLS.setdefault(name, []).append(value)


def _is_safe_url(url: str) -> bool:
    _record("is_safe_url", url)
    return bool(BEHAVIOR["safe_for"].get(url, BEHAVIOR["safe"]))


def _check_website_access(url: str) -> Any:
    _record("policy", url)
    override = BEHAVIOR["policy"]
    return override(url) if callable(override) else override


def _is_interrupted() -> bool:
    return bool(BEHAVIOR.get("interrupted"))


def _read_web_capability_selection(capability: str | None = None) -> Any:
    by_capability = BEHAVIOR.get("web_selection_by_capability") or {}
    if capability is not None and capability in by_capability:
        return by_capability[capability]
    return BEHAVIOR.get("web_selection")


def _resolve_managed_tool_gateway(vendor: str, token_reader: Any = None) -> Any:
    return BEHAVIOR["managed_gateway"]


def _token_reader() -> Any:
    return None


def _managed_nous_tools_enabled() -> bool:
    return False


def _nous_tool_gateway_unavailable_message(feature: str) -> str:
    return ""


def _get_env_value(key: str) -> Any:
    return BEHAVIOR["env"].get(key)


def _load_config() -> dict[str, Any]:
    """``hermes_cli.config.load_config`` 桩：批次预算要从 ``web.extract_timeout`` 派生。"""
    boom = BEHAVIOR.get("config_boom")
    if boom is not None:
        raise boom
    return BEHAVIOR.get("config", {})


def _ensure_import(extra: str) -> None:
    _record("ensure_import", extra)


def _stub(name: str, **attrs: Any) -> Any:
    """注册一个桩模块并返回它（返回 ``Any``：调用点要往模块上挂子模块）。"""
    module = types.ModuleType(name)
    for key, value in attrs.items():
        setattr(module, key, value)
    sys.modules[name] = module
    return module


def _install_stubs() -> None:
    agent_pkg = _stub("agent")
    agent_pkg.web_search_provider = _stub(
        "agent.web_search_provider", WebSearchProvider=_BaseProvider
    )

    tools_pkg = _stub("tools")
    gateway = _stub(
        "tools.managed_tool_gateway",
        resolve_managed_tool_gateway=_resolve_managed_tool_gateway,
        peek_nous_access_token=_token_reader,
        read_nous_access_token=_token_reader,
    )
    backend = _stub(
        "tools.tool_backend_helpers",
        NOUS_MANAGED_PROVIDER="nous",
        read_web_capability_selection=_read_web_capability_selection,
        managed_nous_tools_enabled=_managed_nous_tools_enabled,
        nous_tool_gateway_unavailable_message=_nous_tool_gateway_unavailable_message,
    )
    # SSRF 门与中断谓词的内核新家：provider 从真实模块导入，桩必须装在同名模块上，
    # 否则导入路径漂移回去时用例会直接 ImportError，而不是被 mock 静默放行。
    utils_pkg = _stub("utils")
    url_safety = _stub("utils.url_safety", is_safe_url=_is_safe_url)
    utils_pkg.url_safety = url_safety
    website_policy = _stub("tools.website_policy", check_website_access=_check_website_access)
    context = _stub("tools.context", is_interrupted=_is_interrupted)
    for name, module in (
        ("managed_tool_gateway", gateway),
        ("tool_backend_helpers", backend),
        ("website_policy", website_policy),
        ("context", context),
    ):
        setattr(tools_pkg, name, module)

    hermes_cli = _stub("hermes_cli")
    hermes_cli.config = _stub(
        "hermes_cli.config", get_env_value=_get_env_value, load_config=_load_config
    )

    pm_pkg = _stub("pm")
    pm_pkg.ensure_import = _ensure_import
    pm_pkg.extras = _stub("pm.extras", ensure_import=_ensure_import)


# ---------------------------------------------------------------------------
# 桩：firecrawl 客户端
# ---------------------------------------------------------------------------


class _FakeHttpClient:
    """形状对齐 firecrawl v2 ``HttpClient``：``_build_url`` 用 urljoin 吞掉 base 路径。

    必须忠实复刻 urljoin 而不是简单拼接：否则补丁完全没生效时用例也会通过，
    测试就变成「锁当前实现」而不是锁修复。
    """

    def __init__(self, api_url: str) -> None:
        self.api_url = api_url

    def _build_url(self, endpoint: str) -> str:
        base = self.api_url if self.api_url.endswith("/") else f"{self.api_url}/"
        return urljoin(base, endpoint)


class _NoBuildUrlHttpClient:
    """模拟 SDK 升级后 ``_build_url`` 改名/移除。"""

    def __init__(self, api_url: str) -> None:
        self.api_url = api_url


class _FrozenHttpClient(_FakeHttpClient):
    """模拟「补丁赋值被静默忽略」：属性写入不生效，urljoin 继续吞前缀。"""

    def __setattr__(self, name: str, value: Any) -> None:
        if name == "_build_url":
            return
        super().__setattr__(name, value)


class _FakeV2Client:
    def __init__(self, http_client: Any) -> None:
        self.http_client = http_client


class _FakeFirecrawl:
    """最小 Firecrawl 客户端：记录构造与 scrape 的实参。"""

    instances: ClassVar[list[_FakeFirecrawl]] = []

    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs
        self.scrape_calls: list[dict[str, Any]] = []
        self.search_calls: list[dict[str, Any]] = []
        http_cls = BEHAVIOR.get("http_client_cls", _FakeHttpClient)
        self._v2_client = _FakeV2Client(http_cls(kwargs.get("api_url") or ""))
        _FakeFirecrawl.instances.append(self)

    def scrape(self, **kwargs: Any) -> Any:
        self.scrape_calls.append(kwargs)
        payload = BEHAVIOR["scrape"]
        if isinstance(payload, BaseException):
            raise payload
        return payload

    def search(self, **kwargs: Any) -> Any:
        self.search_calls.append(kwargs)
        payload = BEHAVIOR.get("search", {"web": []})
        if isinstance(payload, BaseException):
            raise payload
        return payload


def _default_client_factory(**kwargs: Any) -> _FakeFirecrawl:
    return _FakeFirecrawl(**kwargs)


class _SlowFirecrawl(_FakeFirecrawl):
    """scrape 挂住不返回，用来走 ``asyncio.wait_for`` 的超时分支。"""

    def scrape(self, **kwargs: Any) -> Any:
        self.scrape_calls.append(kwargs)
        time.sleep(0.5)
        return _shape(url="https://example.com/slow", status_code=200)


class _DelayedFirecrawl(_FakeFirecrawl):
    """按 URL 决定耗时：慢 URL 撞批次预算，快 URL 证明部分结果还在。

    ``time.sleep`` 是刻意的——真实 SDK 是同步的，``wait_for`` 取消不了线程，
    这里必须复刻「调用本身占着 worker 线程」的形态，否则预算上界是假的。
    """

    def scrape(self, **kwargs: Any) -> Any:
        self.scrape_calls.append(kwargs)
        url = kwargs.get("url") or ""
        delay = BEHAVIOR.get("scrape_delay", {}).get(url, 0.0)
        if delay:
            time.sleep(delay)
        return _shape(url=url, status_code=200)


class _WarningCapture(logging.Handler):
    """收集模块 logger 的 WARNING（本机 ``logging.level: WARNING``，这是唯一可见级别）。"""

    def __init__(self) -> None:
        super().__init__(level=logging.WARNING)
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(record.getMessage())


def _capture_warnings(provider: Any) -> _WarningCapture:
    """把 provider 模块 logger 的级别放开并挂上收集器；用完必须 ``_stop_capture``。"""
    capture = _WarningCapture()
    logger = logging.getLogger(provider.__name__)
    logger.setLevel(logging.WARNING)
    logger.addHandler(capture)
    return capture


def _stop_capture(provider: Any, capture: _WarningCapture) -> None:
    logging.getLogger(provider.__name__).removeHandler(capture)


def _load_provider() -> Any:
    """每次加载一份新模块，客户端缓存与 SDK 类缓存都是干净的。"""
    spec = importlib.util.spec_from_file_location(
        "firecrawl_selfhosted_provider_under_test", str(HERE / "provider.py")
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    # 预期内的告警（网关不可用、SDK 契约漂移）由用例自己断言，不要刷到测试输出里。
    logging.getLogger(module.__name__).setLevel(logging.CRITICAL)
    # 绕开真实 SDK：直接换掉惰性代理，避免测试机器没装 firecrawl 时误判。
    setattr(module, "Firecrawl", _make_client)
    return module


def _make_client(**kwargs: Any) -> Any:
    return BEHAVIOR["client_factory"](**kwargs)


def _extract(provider: Any, urls: list[str], **kwargs: Any) -> list[dict[str, Any]]:
    results = asyncio.run(provider.FirecrawlWebSearchProvider().extract(urls, **kwargs))
    assert isinstance(results, list)
    return results


def _extract_timed(
    provider: Any, urls: list[str], **kwargs: Any
) -> tuple[list[dict[str, Any]], float]:
    """跑一次 extract 并返回 ``(results, 耗时)``；耗时**在事件循环内**测。

    不能在 ``asyncio.run`` 外面掐表：``asyncio.run`` 收尾会
    ``shutdown_default_executor()``，等所有卡住的 worker 线程退出——那是
    「线程收不回来」的既有边界，不是本插件的批次耗时。外面掐表会把这段等待
    算进预算上界，测出来的就不是被测行为。
    """

    async def _run() -> tuple[list[dict[str, Any]], float]:
        started = time.monotonic()
        results = await provider.FirecrawlWebSearchProvider().extract(urls, **kwargs)
        return results, time.monotonic() - started

    results, elapsed = asyncio.run(_run())
    assert isinstance(results, list)
    return results, elapsed


def _shape(**metadata: Any) -> dict[str, Any]:
    """构造 SDK 形状的 scrape 返回（``Document.model_dump()`` 的等价物）。"""
    return {"markdown": "body", "metadata": metadata}


# ---------------------------------------------------------------------------
# 用例
# ---------------------------------------------------------------------------


def test_final_url_uses_redirect_target() -> None:
    """HIGH-1：v4 SDK 形状（``source_url`` 回显请求 URL）也必须取到重定向后的 url。"""
    _reset()
    provider = _load_provider()
    BEHAVIOR["scrape"] = _shape(
        url="https://target.example/final",
        source_url="https://start.example/r",
        title="T",
        status_code=200,
    )

    results = _extract(provider, ["https://start.example/r"])

    entry = results[0]
    assert entry["url"] == "https://target.example/final", entry
    # 复核必须落在重定向目标上——之前它复核的是已经放行过的请求 URL。
    assert CALLS["is_safe_url"] == ["https://target.example/final"], CALLS["is_safe_url"]
    assert CALLS["policy"] == ["https://start.example/r", "https://target.example/final"]
    # 请求 URL 要留在 sourceURL，缓存按它归档。
    assert entry["metadata"]["sourceURL"] == "https://start.example/r", entry["metadata"]


def test_final_url_rest_shape_sourceurl_echo() -> None:
    """HIGH-1：裸 REST/网关形状里 ``sourceURL`` 是回显的请求 URL，不能当最终 URL。"""
    _reset()
    provider = _load_provider()
    BEHAVIOR["scrape"] = _shape(
        url="https://target.example/final",
        sourceURL="https://start.example/r",
        status_code=200,
    )

    entry = _extract(provider, ["https://start.example/r"])[0]

    assert entry["url"] == "https://target.example/final", entry
    assert entry["metadata"]["sourceURL"] == "https://start.example/r", entry["metadata"]


def test_redirect_target_blocked_by_ssrf_gate() -> None:
    """HIGH-1 的另一面：重定向到内网地址必须真的被拦下（此前恒通过）。"""
    _reset()
    provider = _load_provider()
    BEHAVIOR["scrape"] = _shape(url="http://169.254.169.254/latest", status_code=200)
    BEHAVIOR["safe_for"] = {"http://169.254.169.254/latest": False}

    entry = _extract(provider, ["https://start.example/r"])[0]

    assert "error" in entry, entry
    assert "private or internal" in entry["error"], entry
    assert entry["url"] == "http://169.254.169.254/latest", entry


def test_client_and_scrape_timeouts_wired() -> None:
    """HIGH-2：socket 超时与 scrape 的服务端 deadline 必须同时传下去。"""
    _reset()
    provider = _load_provider()
    BEHAVIOR["env"] = {"FIRECRAWL_API_URL": "http://127.0.0.1:9801/firecrawl"}
    BEHAVIOR["scrape"] = _shape(url="https://example.com/", status_code=200)

    _extract(provider, ["https://example.com/"])

    client = _FakeFirecrawl.instances[-1]
    assert client.kwargs.get("timeout") == provider._CLIENT_TIMEOUT_S, client.kwargs
    assert provider._CLIENT_TIMEOUT_S > provider._SCRAPE_TIMEOUT_S, (
        "socket 超时必须大于服务端 deadline，否则客户端先放弃、报错变成哑的读超时"
    )
    call = client.scrape_calls[-1]
    assert call.get("timeout") == provider._SCRAPE_TIMEOUT_MS, call
    assert provider._SCRAPE_TIMEOUT_MS == provider._SCRAPE_TIMEOUT_S * 1000


def test_client_construction_runs_off_event_loop() -> None:
    """首次构造客户端会 import SDK（lean 安装时还可能真装包），不能压在事件循环线程上。"""
    _reset()
    provider = _load_provider()
    BEHAVIOR["scrape"] = _shape(url="https://example.com/", status_code=200)
    threads: list[bool] = []

    def factory(**kwargs: Any) -> _FakeFirecrawl:
        threads.append(threading.current_thread() is threading.main_thread())
        return _FakeFirecrawl(**kwargs)

    BEHAVIOR["client_factory"] = factory

    _extract(provider, ["https://example.com/"])

    assert threads == [False], threads


def test_concurrent_client_construction_builds_once() -> None:
    """客户端构造已移到 worker 线程：并发首次调用只能构造一个实例（缓存检查要原子）。"""
    _reset()
    provider = _load_provider()
    built: list[int] = []

    def factory(**kwargs: Any) -> _FakeFirecrawl:
        built.append(1)
        time.sleep(0.1)
        return _FakeFirecrawl(**kwargs)

    BEHAVIOR["client_factory"] = factory

    workers = [threading.Thread(target=provider._get_firecrawl_client) for _ in range(4)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join()

    assert len(built) == 1, built


def test_timeout_message_uses_the_timeout_constant() -> None:
    """超时文案必须引用 ``_SCRAPE_TIMEOUT_S``；写死 60 会在常量变化后撒谎。"""
    _reset()
    provider = _load_provider()
    provider._SCRAPE_TIMEOUT_S = 0.05
    BEHAVIOR["client_factory"] = _SlowFirecrawl

    entry = _extract(provider, ["https://example.com/slow"])[0]

    assert entry["error"].startswith("Scrape timed out after 0.05s"), entry
    assert entry["content"] == "", entry


def test_batch_budget_tracks_the_dispatch_timeout() -> None:
    """FC-NEW-2：批次预算必须由调度层 ``web.extract_timeout`` 派生，不能写死。

    调度层在 ``asyncio.wait_for(web.extract_timeout)``（默认 120s）里跑整批，
    超时会把**所有**条目（含已成功的）换成一条超时错误。插件必须留出后置门禁
    （重定向 SSRF / 站点策略）的时间，先于它返回。
    """
    _reset()
    provider = _load_provider()

    # 默认（未配置 web.extract_timeout）→ 120 - 15 = 105s，且大于单页 60s 上限。
    assert provider._batch_budget_seconds() == 105.0, provider._batch_budget_seconds()
    assert provider._batch_budget_seconds() > provider._SCRAPE_TIMEOUT_S
    assert provider._batch_budget_seconds() < provider._DISPATCH_TIMEOUT_DEFAULT_S

    # 用户把 cap 调低时必须跟着降，而不是继续按 120s 算（否则整批照样被内核丢弃）。
    BEHAVIOR["config"] = {"web": {"extract_timeout": 40}}
    assert provider._batch_budget_seconds() == 32.0, provider._batch_budget_seconds()

    # cap 关闭（0/负数）时内核不再兜底，插件仍要给自己上界。
    BEHAVIOR["config"] = {"web": {"extract_timeout": 0}}
    assert provider._batch_budget_seconds() == 105.0, provider._batch_budget_seconds()
    BEHAVIOR["config"] = {"web": {"extract_timeout": -5}}
    assert provider._batch_budget_seconds() == 105.0, provider._batch_budget_seconds()

    # 小 cap：预算必须始终 <= cap。写死 3s 地板会让预算反超 cap，整批仍被内核
    # wait_for 丢弃——那正是本机制要消灭的故障（变异测试：恢复地板后必须有用例变红）。
    for tiny in (0.5, 1.0, 2.0, 4.0):
        BEHAVIOR["config"] = {"web": {"extract_timeout": tiny}}
        budget = provider._batch_budget_seconds()
        assert 0 < budget <= tiny, (tiny, budget)

    # 配置读不出来（load_config 抛异常）不能把抓取搞失败，回落到默认。
    # 用桩自己的失败开关表达，而不是给 ``hermes_cli.config`` 模块属性赋值：那既不是
    # 本用例要验的契约（内核会自己抛），也会让静态检查把「给模块级函数赋值」判成
    # invalid-assignment，给整套检查加一条永久噪音。
    BEHAVIOR["config_boom"] = RuntimeError("config unreadable")
    assert provider._dispatch_timeout_seconds() == 120.0, provider._dispatch_timeout_seconds()


def test_single_url_keeps_the_full_page_budget() -> None:
    """FC-NEW-2 不能靠降低单 URL 可靠性来换：单页仍拿满 ``_SCRAPE_TIMEOUT_S``。"""
    _reset()
    provider = _load_provider()

    budget = provider._batch_budget_seconds()
    assert provider._url_slice_seconds(budget, 1) == provider._SCRAPE_TIMEOUT_S, (
        provider._url_slice_seconds(budget, 1)
    )
    # 3 个 URL 时才分摊；分摊值必须是「剩余 / 剩余个数」，不是固定 10s 之类的硬编码。
    assert provider._url_slice_seconds(budget, 3) == budget / 3, (
        provider._url_slice_seconds(budget, 3)
    )

    # 行为面：默认预算下，一个正常返回的单 URL 抓取不受任何影响。
    BEHAVIOR["client_factory"] = _DelayedFirecrawl
    entry = _extract(provider, ["https://example.com/ok"])[0]
    assert entry.get("error") is None, entry
    assert entry["content"] == "body", entry


def test_batch_returns_partial_results_within_the_budget() -> None:
    """FC-NEW-2：慢 URL 只能吃掉自己那份，整批按时返回且已成功的结果不丢。

    这是原始故障形态：3×60s = 180s > 调度层 120s → 整批被替换成超时错误。
    现在把预算压到 0.4s 复现同一形态：第一个 URL 快、后两个挂死，必须拿回
    「1 成功 + 2 条明确超时」，而不是「3 条内核超时」。
    """
    _reset()
    provider = _load_provider()
    provider._DISPATCH_TIMEOUT_DEFAULT_S = 0.5  # margin = min(15, 0.1) → 预算 0.4s
    provider._MIN_URL_SLICE_S = 0.02
    budget = provider._batch_budget_seconds()
    assert budget == 0.4, budget

    urls = ["https://example.com/fast", "https://example.com/slow1", "https://example.com/slow2"]
    BEHAVIOR["client_factory"] = _DelayedFirecrawl
    BEHAVIOR["scrape_delay"] = {urls[1]: 0.6, urls[2]: 0.6}

    results, elapsed = _extract_timed(provider, urls)

    # 上界：预算 + 线程调度余量，远小于「3×60s」和调度层 120s。
    assert elapsed < budget + 0.4, elapsed
    assert [entry["url"] for entry in results] == urls, results
    # 部分结果：快页正常返回，不能因为同批有慢页而一起丢掉。
    assert results[0].get("error") is None, results[0]
    assert results[0]["content"] == "body", results[0]
    # 慢页各自拿到自己的超时，且文案说明是批次预算把单页预算压短了。
    for entry in results[1:]:
        assert entry["error"].startswith("Scrape timed out after "), entry
        assert "shortened by the batch deadline" in entry["error"], entry
        assert entry["content"] == "", entry
    # 三个 URL 都被尝试过（不是被提前跳过）。
    assert len(_FakeFirecrawl.instances[-1].scrape_calls) == 3, (
        _FakeFirecrawl.instances[-1].scrape_calls
    )


def test_budget_exhausted_urls_are_reported_not_dropped() -> None:
    """FC-NEW-2：预算不够的 URL 必须是「明确错误」，不能静默消失、也不能空转。"""
    _reset()
    provider = _load_provider()
    provider._DISPATCH_TIMEOUT_DEFAULT_S = 0.2  # margin = 0.04 → 预算 0.16s
    provider._MIN_URL_SLICE_S = 1.0  # 每个 URL 至少 1s 才值得尝试 → 全都不够

    urls = [f"https://example.com/{i}" for i in range(3)]
    BEHAVIOR["client_factory"] = _DelayedFirecrawl

    started = time.monotonic()
    results = _extract(provider, urls)
    elapsed = time.monotonic() - started

    assert elapsed < 0.2, elapsed  # 一个 scrape 都没发起
    assert [entry["url"] for entry in results] == urls, results
    for index, entry in enumerate(results):
        assert "Extract budget exhausted" in entry["error"], entry
        assert "page not attempted" in entry["error"], entry
        # 报的是「此刻还剩几个 URL 要分同一份预算」，随下标递减——不是固定的批次总数。
        assert f"{len(urls) - index} URL(s)" in entry["error"], entry
        assert "web.extract_timeout" in entry["error"], entry
        assert entry["content"] == "", entry
    assert not _FakeFirecrawl.instances, "预算不足时不得发起任何抓取"


def test_tiny_dispatch_cap_returns_early_instead_of_overrunning() -> None:
    """小 cap 不得被最小份额地板反超：整批立刻返回「未尝试」，不撞内核 wait_for 全丢。

    用户把 ``web.extract_timeout`` 配到 1s 时预算只有 0.8s，每个 URL 分到 0.4s，低于
    3s 最小份额 → 一个请求都不该发起，且必须在 1s 内核 cap 之前返回。
    """
    _reset()
    provider = _load_provider()
    provider._DISPATCH_TIMEOUT_DEFAULT_S = 1.0  # margin = min(15, 0.2) → 预算 0.8s
    assert provider._batch_budget_seconds() <= 1.0, provider._batch_budget_seconds()

    urls = ["https://example.com/a", "https://example.com/b"]
    BEHAVIOR["client_factory"] = _DelayedFirecrawl
    BEHAVIOR["scrape_delay"] = {url: 5.0 for url in urls}

    results, elapsed = _extract_timed(provider, urls)

    assert elapsed < 1.0, elapsed
    assert [entry["url"] for entry in results] == urls, results
    assert all("Extract budget exhausted" in entry["error"] for entry in results), results
    assert not _FakeFirecrawl.instances, "预算低于最小份额时不得发起抓取"


def test_origin_http_status_becomes_error() -> None:
    """MEDIUM-1：403/404 页不能当成功内容返回，且错误串要能被调度层识别。"""
    _reset()
    provider = _load_provider()

    BEHAVIOR["scrape"] = _shape(url="https://example.com/missing", status_code=404)
    entry = _extract(provider, ["https://example.com/missing"])[0]
    assert ORIGIN_ERROR_RE.match(entry.get("error", "")), entry
    assert entry["error"] == "HTTP 404 from origin", entry

    # 裸 REST 形状用 camelCase，且状态码可能是字符串。
    BEHAVIOR["scrape"] = _shape(url="https://example.com/no", statusCode="403")
    entry = _extract(provider, ["https://example.com/no"])[0]
    assert entry["error"] == "HTTP 403 from origin", entry

    # 2xx 不该带 error，也不能因为 bool 被 int() 强转成 1。
    BEHAVIOR["scrape"] = _shape(url="https://example.com/ok", status_code=200)
    entry = _extract(provider, ["https://example.com/ok"])[0]
    assert "error" not in entry, entry

    BEHAVIOR["scrape"] = _shape(url="https://example.com/weird", status_code=True)
    entry = _extract(provider, ["https://example.com/weird"])[0]
    assert "error" not in entry, entry


def test_origin_error_keeps_content() -> None:
    """MEDIUM-1：错误页正文仍然保留（它常是唯一解释拒绝原因的东西）。"""
    _reset()
    provider = _load_provider()
    BEHAVIOR["scrape"] = {
        "markdown": "Access denied by origin",
        "metadata": {"url": "https://example.com/x", "status_code": 403},
    }

    entry = _extract(provider, ["https://example.com/x"])[0]

    assert entry["content"] == "Access denied by origin", entry
    assert entry["error"] == "HTTP 403 from origin", entry


def test_missing_sdk_reports_install_hint() -> None:
    """MEDIUM-2：SDK 缺失时的报错必须带 ``hermes pm install --extra firecrawl``。"""
    _reset()
    provider = _load_provider()
    # 一个没有 Firecrawl 属性的 firecrawl 模块 → ``from firecrawl import Firecrawl`` 抛 ImportError。
    sys.modules["firecrawl"] = types.ModuleType("firecrawl")
    try:
        provider._FIRECRAWL_CLS_CACHE = None
        provider._load_firecrawl_cls()
    except ImportError as exc:
        assert "hermes pm install --extra firecrawl" in str(exc), str(exc)
    else:
        raise AssertionError("SDK 缺失时应抛 ImportError")
    finally:
        sys.modules.pop("firecrawl", None)
    assert CALLS["ensure_import"] == ["firecrawl"], CALLS.get("ensure_import")


def test_prefix_patch_applies_and_selfchecks() -> None:
    """MEDIUM-5：前缀补丁生效时 ``_build_url`` 必须拼回 api_url 的路径前缀。"""
    _reset()
    provider = _load_provider()
    BEHAVIOR["env"] = {"FIRECRAWL_API_URL": "http://host:9801/firecrawl"}
    BEHAVIOR["scrape"] = _shape(url="https://example.com/", status_code=200)
    capture = _capture_warnings(provider)
    try:
        _extract(provider, ["https://example.com/"])
    finally:
        _stop_capture(provider, capture)

    http_client = _FakeFirecrawl.instances[-1]._v2_client.http_client
    # 未被补丁时 urljoin 会得到 http://host:9801/v2/scrape，所以这条断言真的在验证补丁。
    assert http_client._build_url("/v2/scrape") == "http://host:9801/firecrawl/v2/scrape", (
        http_client._build_url("/v2/scrape")
    )
    assert not [m for m in capture.messages if "前缀补丁未生效" in m], capture.messages


def test_prefix_patch_ineffective_is_reported_at_warning() -> None:
    """MEDIUM-5：补丁被静默忽略时必须留 WARNING（debug 在本机 WARNING 级别下永不落盘）。"""
    _reset()
    provider = _load_provider()
    BEHAVIOR["env"] = {"FIRECRAWL_API_URL": "http://host:9801/firecrawl"}
    BEHAVIOR["http_client_cls"] = _FrozenHttpClient
    capture = _capture_warnings(provider)
    try:
        provider._get_firecrawl_client()
    finally:
        _stop_capture(provider, capture)

    assert any("前缀补丁未生效" in message for message in capture.messages), capture.messages


def test_prefix_patch_contract_drift_is_named() -> None:
    """MEDIUM-5：SDK 私有结构漂移要报有指向性的错，而不是裸 AttributeError。"""
    _reset()
    provider = _load_provider()
    BEHAVIOR["env"] = {"FIRECRAWL_API_URL": "http://host:9801/firecrawl"}
    BEHAVIOR["http_client_cls"] = _NoBuildUrlHttpClient

    try:
        provider._get_firecrawl_client()
    except RuntimeError as exc:
        assert "前缀修复无法应用" in str(exc), str(exc)
    else:
        raise AssertionError("_build_url 缺失时应抛 RuntimeError")

    # search() 要把这种漂移变成结构化失败，而不是让 AttributeError 冒到工具层。
    result = provider.FirecrawlWebSearchProvider().search("q")
    assert result["success"] is False, result
    assert "源码" not in result["error"], result
    assert "前缀修复无法应用" in result["error"], result


def test_gateway_preferred_but_unavailable_names_real_cause() -> None:
    """MEDIUM-4：``"nous"`` 选择（含旧 ``use_gateway: true`` 映射）+ 直连配置齐全时，
    网关不可用不能叫用户去设 key/url，必须点名网关选择这个真实原因。"""
    _reset()
    provider = _load_provider()
    BEHAVIOR["env"] = {"FIRECRAWL_API_URL": "http://host:9801/firecrawl"}
    BEHAVIOR["web_selection"] = "nous"
    BEHAVIOR["managed_gateway"] = None

    try:
        provider._get_firecrawl_client()
    except ValueError as exc:
        message = str(exc)
    else:
        raise AssertionError("网关不可用时必须抛 ValueError")

    assert "use_gateway" in message, message
    assert "nous" in message, message
    assert "Set FIRECRAWL_API_KEY" not in message, message


def test_gateway_selection_is_per_capability() -> None:
    """内核选择按能力分：search 直连、extract 走网关时，两个能力各走各的路。

    这是 ``prefers_gateway`` 的复合等价（``read_web_capability_selection``）
    与旧的单点 ``use_gateway`` 语义的差别所在，必须锁住：``_scrape_once``
    传 ``"extract"``、``search()`` 传 ``"search"``，传错任何一个都会被本例抓到。
    """
    _reset()
    provider = _load_provider()
    BEHAVIOR["env"] = {"FIRECRAWL_API_URL": "http://host:9801/firecrawl"}
    BEHAVIOR["web_selection_by_capability"] = {"search": None, "extract": "nous"}
    BEHAVIOR["managed_gateway"] = types.SimpleNamespace(
        nous_user_token="gateway-token",
        gateway_origin="https://gateway.example",
    )

    provider._get_firecrawl_client("search")
    provider._get_firecrawl_client("extract")

    assert len(_FakeFirecrawl.instances) == 2, _FakeFirecrawl.instances
    direct, managed = _FakeFirecrawl.instances
    assert direct.kwargs.get("api_url") == "http://host:9801/firecrawl", direct.kwargs
    assert "api_key" not in direct.kwargs, direct.kwargs
    assert managed.kwargs.get("api_url") == "https://gateway.example", managed.kwargs
    assert managed.kwargs.get("api_key") == "gateway-token", managed.kwargs


def test_interrupted_short_circuits_search_and_extract() -> None:
    """``tools.context.is_interrupted`` 为真时两条入口都必须短路，不建客户端、不 scrape。"""
    _reset()
    provider = _load_provider()
    BEHAVIOR["interrupted"] = True
    BEHAVIOR["scrape"] = _shape(url="https://example.com/", status_code=200)

    search_result = provider.FirecrawlWebSearchProvider().search("q")
    assert search_result == {"success": False, "error": "Interrupted"}, search_result

    entries = _extract(provider, ["https://example.com/a", "https://example.com/b"])
    assert entries == [
        {"url": "https://example.com/a", "error": "Interrupted", "title": ""},
        {"url": "https://example.com/b", "error": "Interrupted", "title": ""},
    ], entries
    assert _FakeFirecrawl.instances == [], _FakeFirecrawl.instances


def test_none_title_and_content_become_empty_strings() -> None:
    """LOW-6：``content: str`` / ``title: str`` 契约不能被 None 破坏。"""
    _reset()
    provider = _load_provider()
    BEHAVIOR["scrape"] = {"markdown": None, "html": None, "metadata": {"title": None}}

    entry = _extract(provider, ["https://example.com/empty"], format="markdown")[0]

    assert entry["title"] == "", entry
    assert entry["content"] == "", entry
    assert entry["raw_content"] == "", entry


def test_setup_schema_points_at_selfhosted_entry() -> None:
    """MEDIUM-3：picker 行名不能与内置 Firecrawl 重名，且必须暴露自建 URL。"""
    _reset()
    provider = _load_provider()
    schema = provider.FirecrawlWebSearchProvider().get_setup_schema()

    assert schema["name"] == "Firecrawl (自建)", schema
    keys = [entry["key"] for entry in schema["env_vars"]]
    assert "FIRECRAWL_API_URL" in keys, keys
    # 只声明 URL：`_provider_env_ready` 对 env_vars 取 all()，把可选的 key 也列上会让
    # 纯自建实例在 `hermes tools` 里显示成「未配置」。
    assert keys == ["FIRECRAWL_API_URL"], keys
    assert "web.extract_backend" in schema["tag"], schema["tag"]


# ---------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------

TESTS: tuple[Callable[[], None], ...] = (
    test_final_url_uses_redirect_target,
    test_final_url_rest_shape_sourceurl_echo,
    test_redirect_target_blocked_by_ssrf_gate,
    test_client_and_scrape_timeouts_wired,
    test_client_construction_runs_off_event_loop,
    test_concurrent_client_construction_builds_once,
    test_timeout_message_uses_the_timeout_constant,
    test_batch_budget_tracks_the_dispatch_timeout,
    test_single_url_keeps_the_full_page_budget,
    test_batch_returns_partial_results_within_the_budget,
    test_budget_exhausted_urls_are_reported_not_dropped,
    test_tiny_dispatch_cap_returns_early_instead_of_overrunning,
    test_origin_http_status_becomes_error,
    test_origin_error_keeps_content,
    test_missing_sdk_reports_install_hint,
    test_prefix_patch_applies_and_selfchecks,
    test_prefix_patch_ineffective_is_reported_at_warning,
    test_prefix_patch_contract_drift_is_named,
    test_gateway_preferred_but_unavailable_names_real_cause,
    test_gateway_selection_is_per_capability,
    test_interrupted_short_circuits_search_and_extract,
    test_none_title_and_content_become_empty_strings,
    test_setup_schema_points_at_selfhosted_entry,
)


def main() -> int:
    _install_stubs()
    failures = 0
    for test in TESTS:
        # ``Callable`` has no ``__name__`` for the checker; the runtime object does.
        name = getattr(test, "__name__", repr(test))
        try:
            test()
        except AssertionError as exc:
            failures += 1
            print(f"FAIL {name}: {exc}")
        except Exception as exc:  # noqa: BLE001 — 任何异常都算失败，但要报出是哪个用例
            failures += 1
            print(f"ERROR {name}: {type(exc).__name__}: {exc}")
        else:
            print(f"ok   {name}")
    print(f"\n{len(TESTS) - failures}/{len(TESTS)} passed")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
