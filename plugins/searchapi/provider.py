"""元搜索引擎 web search provider。

通过自建元搜索 API（Playwright + CDP 真实浏览器聚合多个搜索引擎）提供
web_search 能力。入口地址不写死在代码里，由 ``SEARCHAPI_URL`` 提供
（见 README / .env）；具体反代与端口属部署信息，不随插件走。

环境变量：
    SEARCHAPI_URL              元搜索 API 基础地址（必填；未配置则本 provider 不可用）
    SEARCHAPI_TIMEOUT          读超时秒数（默认 90）
    SEARCHAPI_CONNECT_TIMEOUT  连接超时秒数（默认 5，连不上应快速失败）

Search-only —— 网页提取仍由 web.extract_backend（firecrawl）负责。
"""

from __future__ import annotations

import logging
from typing import Any, Dict

import httpx

from agent.web_search_provider import WebSearchProvider

logger = logging.getLogger(__name__)

# 服务端 OpenAPI（GET /api/search 的 max_results）声明 integer, minimum=1, maximum=50。
# provider 必须自己按 vendor 上限收敛：Hermes 侧 limit 允许到 100（tools/web_tools.py），
# 且结果缓存把 51..100 抬成 100，原样透传必然被 FastAPI 判 422。
_MAX_RESULTS = 50

# 连不上要快速失败；聚合搜索本身可能较慢，读超时由 SEARCHAPI_TIMEOUT 覆盖。
_DEFAULT_CONNECT_TIMEOUT_S = 5.0
_DEFAULT_READ_TIMEOUT_S = 90.0
_MIN_TIMEOUT_S = 1.0
_MAX_TIMEOUT_S = 600.0


def _provider_env(name: str) -> str:
    """走内核的配置读取入口：``os.environ`` → ``~/.hermes/.env``，并自带 profile secret
    scope 语义（多 profile 下被路由的 profile 没配置就拒绝，不拿 launch profile 的值顶替）。

    延迟 import 是为了让测试/内核的 monkeypatch 生效（与 plugins/web/_common 同一取向）。
    """
    from agent.web_search_provider import get_provider_env

    return get_provider_env(name)


def _api_base() -> str:
    """元搜索 API 基础地址；未配置时返回空串，由 is_available()/search() 各自拒绝。"""
    return _provider_env("SEARCHAPI_URL").strip().rstrip("/")


def _clamp_limit(limit: Any) -> int:
    """按服务端上限收敛请求条数（>50 必 422），非法入参退回默认 5。"""
    try:
        value = int(limit)
    except (TypeError, ValueError):
        value = 5
    return max(1, min(value, _MAX_RESULTS))


def _seconds_from_env(name: str, default: float) -> float:
    """读取秒数型 env：缺失/非数字/非正数都退回默认值，并夹在 [1, 600] 内。"""
    raw = _provider_env(name)
    try:
        value = float(raw) if raw else default
    except (TypeError, ValueError):
        value = default
    if value <= 0:
        value = default
    return max(_MIN_TIMEOUT_S, min(value, _MAX_TIMEOUT_S))


def _http_timeout() -> httpx.Timeout:
    """connect 与 read 分开：连不上 5s 内失败，而不是耗尽整个读超时。"""
    read = _seconds_from_env("SEARCHAPI_TIMEOUT", _DEFAULT_READ_TIMEOUT_S)
    connect = _seconds_from_env("SEARCHAPI_CONNECT_TIMEOUT", _DEFAULT_CONNECT_TIMEOUT_S)
    return httpx.Timeout(connect=connect, read=read, write=read, pool=connect)


def _interrupted() -> bool:
    try:
        from tools.context import is_interrupted
    except ImportError:
        # 中断能力的新位置是 tools.context；若运行环境连该模块也不可见，
        # 降级为“未中断”，让 search() 继续走 SEARCHAPI_URL 可用性检查，
        # 并按真实请求结果返回 success（不外抛异常、也不伪造成功）。
        return False

    return is_interrupted()


def _response_detail(response: Any) -> str:
    """4xx/5xx 的响应体原文（如 422 的 detail 会直接指出参数越界），空体给占位符。"""
    text = (getattr(response, "text", "") or "").strip()
    return text[:300] if text else "<empty body>"


def _engine_status_map(value: Any) -> Dict[str, Any]:
    """``engine_status`` 只在确实是对象时才有意义（OpenAPI 声明为 object）。"""
    return value if isinstance(value, dict) else {}


def _engine_state(info: Any) -> str:
    state = info.get("status") if isinstance(info, dict) else None
    return str(state).strip().lower() if state is not None else ""


def _all_engines_failed(engine_status: Dict[str, Any]) -> bool:
    """全部引擎都不是 ``ok`` 才算失败。

    ``engine_status`` 为空表示服务端没报告任何引擎——无法区分"没配引擎"和"确实没搜到"，
    按合法的空结果放行；有任一引擎 ``ok`` 时同理（空结果是真实结果）。
    """
    if not engine_status:
        return False
    return all(_engine_state(info) != "ok" for info in engine_status.values())


def _engine_summary(engine_status: Dict[str, Any]) -> str:
    """引擎状态摘要。

    服务端在"整体不可用"时会用 ``error`` 键塞一条总因（形如
    ``{"error": {"status": "failed", "error": "所有 CDP 节点不可用"}}``），
    把它的文本直接展示出来，避免对外只剩一句无信息量的 ``error(failed)``。
    """
    parts: list[str] = []
    for name, info in engine_status.items():
        state = _engine_state(info) or "unknown"
        detail = info.get("error") if isinstance(info, dict) else None
        if name == "error" and detail:
            parts.append(str(detail)[:160])
            continue
        parts.append(f"{name}({state})")
    return ", ".join(parts)


def _log_engine_failures(engine_status: Dict[str, Any]) -> None:
    for name, info in engine_status.items():
        error = info.get("error") if isinstance(info, dict) else None
        if error:
            logger.warning(
                "元搜索引擎 %s %s: %s", name, _engine_state(info) or "unknown", str(error)[:200]
            )


class SearchAPIWebSearchProvider(WebSearchProvider):
    """Search via the self-hosted metasearch engine API."""

    @property
    def name(self) -> str:
        return "searchapi"

    @property
    def display_name(self) -> str:
        return "元搜索API (68)"

    def is_available(self) -> bool:
        """配置入口存在才可用——未配置不能算"可服务"，否则会被注册表自动选为全局后端。"""
        return bool(_api_base())

    def supports_search(self) -> bool:
        return True

    def supports_extract(self) -> bool:
        return False

    def search(self, query: str, limit: int = 5) -> Dict[str, Any]:
        if _interrupted():
            return {"success": False, "error": "Interrupted"}

        base_url = _api_base()
        if not base_url:
            return {"success": False, "error": "SEARCHAPI_URL is not set"}

        max_results = _clamp_limit(limit)
        params: Dict[str, Any] = {
            "keyword": query,
            "max_results": max_results,
        }

        try:
            resp = httpx.get(
                f"{base_url}/api/search",
                params=params,
                timeout=_http_timeout(),
                headers={"Accept": "application/json"},
            )
            resp.raise_for_status()
        except httpx.HTTPStatusError as exc:
            detail = _response_detail(exc.response)
            logger.warning("元搜索 API HTTP error: %s", exc)
            return {
                "success": False,
                "error": f"元搜索 API returned HTTP {exc.response.status_code}: {detail}",
            }
        except httpx.RequestError as exc:
            logger.warning("元搜索 API request error: %s", exc)
            return {
                "success": False,
                "error": f"Could not reach 元搜索 API at {base_url}: {exc}",
            }

        try:
            data = resp.json()
        except Exception as exc:  # noqa: BLE001
            logger.warning("元搜索 API response parse error: %s", exc)
            return {
                "success": False,
                "error": "Could not parse 元搜索 API response as JSON",
            }

        if not isinstance(data, dict):
            logger.warning("元搜索 API 返回了非对象 JSON: %s", type(data).__name__)
            return {"success": False, "error": "元搜索 API 返回了非对象 JSON"}

        stale = bool(data.get("stale"))
        if stale:
            logger.warning("元搜索 API 返回过期缓存结果（stale=true）: %s", query)

        raw = data.get("results") or []
        if not isinstance(raw, list):
            logger.warning("元搜索 API 的 results 字段不是数组: %s", type(raw).__name__)
            return {"success": False, "error": "元搜索 API 的 results 字段不是数组"}
        raw_results = [r for r in raw if isinstance(r, dict)][:max_results]

        engine_status = _engine_status_map(data.get("engine_status"))
        if not raw_results and _all_engines_failed(engine_status):
            _log_engine_failures(engine_status)
            summary = _engine_summary(engine_status)
            # 必须在返回前判掉：success=True 的空结果会被内核写进 TTL 缓存，故障期间
            # 后续同 query 连后端都不再访问（默认 20 分钟），故障影响被放大。
            logger.warning("元搜索 API 全部引擎失败（%s）: %s", summary, query)
            return {
                "success": False,
                "error": f"元搜索 API 全部引擎失败（{summary}）",
            }

        web_results = [
            {
                "title": str(r.get("title", "")),
                "url": str(r.get("url", "")),
                "description": str(r.get("content", "")),
                "position": i + 1,
            }
            for i, r in enumerate(raw_results)
        ]

        logger.info(
            # ``limit`` 允许非 int（``_clamp_limit`` 容忍并退回默认），用 %s 记原文：
            # %d 遇到 str 会抛 TypeError，把 INFO 记录变成 logging traceback。
            "元搜索 API '%s': %d results (limit %s -> max_results %d, total %s, cached=%s, stale=%s)",
            query,
            len(web_results),
            limit,
            max_results,
            data.get("total"),
            bool(data.get("cached")),
            stale,
        )

        return {"success": True, "data": {"web": web_results}}

    def get_setup_schema(self) -> Dict[str, Any]:
        return {
            "name": "元搜索API (68)",
            "badge": "self-hosted",
            "tag": "自建元搜索引擎（多引擎聚合），Search-only；入口地址与超时由 SEARCHAPI_* 环境变量配置。",
            "env_vars": [
                {
                    "key": "SEARCHAPI_URL",
                    "prompt": "元搜索 API 基础地址（如 http://<host>:<port>/to68/searchAPI，必填）",
                    "url": "",
                },
            ],
        }