"""Firecrawl web search + extract — plugin form.

Subclasses :class:`agent.web_search_provider.WebSearchProvider`. It
captures the inline firecrawl implementation that previously lived in
tools/web_tools.py:

  - :data:`Firecrawl` lazy proxy that defers the SDK import (httpcore
    plus the v1/v2 type trees) to first use. Nothing re-exports it:
    upstream ``tools/web_tools.py`` holds no ``Firecrawl`` binding at all
    (its own module comment says the lazy SDK proxy lives in the provider
    module), so the legacy ``patch("tools.web_tools.Firecrawl")`` target
    cannot reach this proxy — tests of this fork must patch this module.
  - :func:`_get_firecrawl_client` with direct + managed-gateway dual
    mode, controlled by the web selection for the capability at hand
    (``"nous"``, including its legacy ``web.use_gateway`` spelling) when
    both are configured. See :func:`_prefers_gateway`.
  - :func:`check_firecrawl_api_key` — reached only through this
    plugin's provider registration. ``tools.web_tools`` keeps a
    same-named module-level import, but it binds the *upstream bundled*
    provider (``plugins/web/firecrawl/provider.py``), not this file.
  - :func:`_extract_web_search_results` / :func:`_extract_scrape_payload`
    response-shape normalizers that handle SDK / direct API / gateway
    response variants.
  - Per-URL extract loop with a 60s per-page wait budget **and a whole-batch
    deadline** derived from the dispatcher's own ``web.extract_timeout`` cap
    (default 120s), redirect-aware SSRF re-check, website-policy gating, and
    format-aware content selection.

Async note: the underlying SDK is sync. ``extract()`` is declared
``async def`` because it performs per-URL I/O that benefits from
running in an executor; each scrape runs in :func:`asyncio.to_thread`
under :func:`asyncio.wait_for`. ``wait_for`` only cancels the await —
it cannot stop the worker thread — so the thread's lifetime is bounded by
the transport, not by the wait budget: the client is built with a 65s
socket timeout and every scrape asks the server for a 60_000ms execution
deadline (SDK unit is milliseconds). Those bound each *attempt*, not the
whole call: the SDK retries a failed request up to three times, so a
wedged container can hold one default-executor thread for roughly 3*65s
after the caller already gave up, and a slow-trickle response can stretch
a single attempt further (``requests`` timeouts cap each socket read, not
the total). The wait budget is what keeps the event loop free; the
worker-thread count is what stays exposed.

Batch budget (why one 60s cap per URL is not enough): the dispatcher calls
this provider inside ``asyncio.wait_for(web.extract_timeout)`` — 120s by
default, for the WHOLE batch — and when that fires it replaces every entry,
including pages that already succeeded, with one "Extract timed out" error.
Three URLs at 60s each therefore lost the entire batch in the worst case.
``extract()`` now keeps its own deadline at that cap minus a reserve for the
post-scrape gates (:func:`_batch_budget_seconds`) and gives each URL
``min(60s, remaining / URLs left)``: with the default cap a single URL still
gets the full 60s (the budget exceeds it, so nothing changes), a batch spreads
the same wall clock over its pages, and URLs whose share of what is left falls
below the minimum usable slice come back as explicit "budget exhausted, not
attempted" entries instead of being silently dropped with the batch. The page
cap and the batch share are decided separately on purpose — a configured
``SCRAPE_TIMEOUT`` below the minimum slice is not an exhausted budget. A cap
configured below the minimum slice yields a budget below it too (never a
budget above the cap), so such a batch returns "not attempted" entries instead
of overrunning the dispatcher deadline. Partial results are returned in request
order, so the dispatcher caches the successful pages and the model can retry
the rest.

Kernel boundary — NOT fixable here (FC-NEW-1): the dispatcher treats a batch
whose entries ALL carry an ``error`` (none of them an origin HTTP status) as a
backend outage and — while the keyless rescue is enabled (``web.keyless_rescue``,
default on, plus the keyless tier) — fires a one-shot rescue
(``tools/web_tools_rescue._rescue_extract``). Batches this plugin fails
wholesale — every URL refused by the redirect SSRF re-check, or every URL
reported "budget exhausted, not attempted" — match that shape, so the rescue
may re-fetch the requested URLs (each already passed the pre-scrape gate) from
the keyless ring and hand them back to the model; such a batch is never written
to the extract cache. Website-policy refusals are the exception: their entries
carry ``blocked_by_policy``, ``_policy_blocked_result`` preserves them verbatim,
and the ring is skipped entirely when every entry is a policy block. The plugin
only controls the per-entry error text and that marker; it cannot suppress the
rescue, and it must not weaken the SSRF/policy gates (or drop the marker) to
avoid it.

Config keys this provider responds to — the value must be this plugin's registered
name. It is **not** in the kernel's legacy preference list, so leaving it unset
silently falls back to the bundled ``firecrawl`` provider (no prefix fix)::

    web:
      search_backend: "firecrawl-selfhosted"   # explicit per-capability
      extract_backend: "firecrawl-selfhosted"  # explicit per-capability
      backend: "firecrawl-selfhosted"          # shared fallback
      use_gateway: false              # prefer managed gateway when both
                                      # direct + gateway credentials exist

Env vars::

    FIRECRAWL_API_KEY=...            # direct cloud auth
    FIRECRAWL_API_URL=...            # self-hosted Firecrawl
    FIRECRAWL_GATEWAY_URL=...        # Nous tool-gateway (subscribers)
    TOOL_GATEWAY_DOMAIN=...          # alternate gateway env
    TOOL_GATEWAY_SCHEME=...
    TOOL_GATEWAY_USER_TOKEN=...

Development note: edit this source-repo copy only — deployed plugin dirs
are read-only copies and get silently overwritten on the next deploy.
Maintenance fix: the old ``import tools.web_tools as _wt`` attribute
lookups referenced symbols that no longer exist there; they now import
from their real homes (``tools.managed_tool_gateway`` /
``tools.tool_backend_helpers``, mirroring upstream
plugins/web/firecrawl/provider.py), and the Firecrawl client cache moved
from the shared ``tools.web_tools`` slots onto this module.
Kernel-drift fix: ``is_safe_url`` moved to ``utils.url_safety`` (the
``tools.url_safety`` shim forwards dynamically, so static checkers cannot
see the symbol there), ``is_interrupted`` moved to ``tools.context``, and
``tool_backend_helpers.prefers_gateway`` was removed — its decision is now
the composite in :func:`_prefers_gateway` (see there for the basis).
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from typing import TYPE_CHECKING, Any, Dict, List, NoReturn, Optional
from urllib.parse import urlparse

from agent.web_search_provider import WebSearchProvider
from tools import managed_tool_gateway as _gateway
from tools import tool_backend_helpers as _backend_helpers
# SSRF gate home: ``utils.url_safety.is_safe_url`` (same import as upstream
# plugins/web/firecrawl/provider.py). ``tools.url_safety`` is now a generated
# shim that forwards dynamically, so checkers report the symbol as unknown
# there; importing the real home keeps the exact kernel implementation —
# no local re-implementation, so redirect SSRF semantics cannot drift down.
from utils.url_safety import is_safe_url
from tools.website_policy import check_website_access

logger = logging.getLogger(__name__)

#: Per-URL wait budget for a scrape (`asyncio.wait_for`), seconds.
_SCRAPE_TIMEOUT_S = 60
#: Server-side execution deadline passed to the API, milliseconds (SDK contract).
_SCRAPE_TIMEOUT_MS = 60_000
#: Socket timeout for every HTTP request the SDK makes, seconds. Slightly above
#: `_SCRAPE_TIMEOUT_S` so the server's own deadline wins the race and we surface a
#: real API error instead of a bare socket read timeout. It bounds one *attempt*:
#: the SDK retries a failed request (``max_retries=3``) and ``requests`` timeouts
#: cap each socket read rather than the whole call, so a hung scrape can keep its
#: worker thread alive for minutes after `_SCRAPE_TIMEOUT_S` released the caller.
_CLIENT_TIMEOUT_S = 65

#: Kernel dispatcher's wall-clock cap for one WHOLE ``extract()`` call, seconds
#: (``tools/web_tools_extract._DEFAULT_EXTRACT_TIMEOUT_S``; ``web.extract_timeout``
#: overrides it). When it fires, ``asyncio.wait_for`` replaces EVERY entry of the batch
#: with one "Extract timed out" error — pages that already succeeded included — so the
#: plugin has to come back before it, not at 60s per URL.
_DISPATCH_TIMEOUT_DEFAULT_S = 120.0
#: Seconds held back from that cap for the post-scrape gates (redirect SSRF + website
#: policy). They run after the last scrape and outside every wait budget, and a batch that
#: overruns the cap loses all of its results, so this reserve is not optional.
_DISPATCH_MARGIN_S = 15.0
#: Shortest per-URL slice worth attempting. Below it a scrape cannot plausibly finish, and
#: starting one only burns budget a later URL could use (it also pins a worker thread for
#: minutes after the caller gave up).
_MIN_URL_SLICE_S = 3.0


# ---------------------------------------------------------------------------
# Lazy Firecrawl SDK proxy
# ---------------------------------------------------------------------------
# The firecrawl SDK pulls a sizeable import tree (httpcore, firecrawl.v1/v2 type
# trees) on a cold CLI. We only need it when the backend is actually
# "firecrawl", so defer the import to first use via a callable proxy.
#
# Nothing outside this module references the proxy. Upstream
# ``tools/web_tools.py`` has no ``Firecrawl`` import (verified by grepping
# the module: the name only appears in prose), so
# ``patch("tools.web_tools.Firecrawl", ...)`` cannot retarget this
# instance — fork-side tests patch ``provider.Firecrawl`` here.

if TYPE_CHECKING:
    from firecrawl import Firecrawl as FirecrawlSDK  # noqa: F401 — type hints only

_FIRECRAWL_CLS_CACHE: Optional[type] = None


def _load_firecrawl_cls() -> type:
    """Import and cache ``firecrawl.Firecrawl``.

    用局部变量承接再返回：直接 `return _FIRECRAWL_CLS_CACHE` 时，全局变量的声明类型是
    `Optional[type]`，检查器无法在 `if ... is None:` 分支之后仍认定它非空，会报
    「返回 Unknown | type | None 而签名是 type」。
    """
    global _FIRECRAWL_CLS_CACHE
    cached = _FIRECRAWL_CLS_CACHE
    if cached is None:
        # ``tools.lazy_deps`` is a retired shim that always raises ImportError; the live
        # entry point is ``pm.extras.ensure_import`` keyed by the real extra name
        # (``pm/extras.py`` ANCHORS: "firecrawl" -> "firecrawl"). It no-ops when the
        # anchor imports, so the hot path stays one find_spec.
        try:
            from pm import ensure_import as _lazy_ensure

            _lazy_ensure("firecrawl")
        except ImportError:
            pass
        except Exception as exc:  # noqa: BLE001 — a failed auto-install must not mask an installed SDK
            logger.warning("firecrawl extra 自动安装失败: %s", exc)
        try:
            from firecrawl import Firecrawl as _cls  # noqa: WPS433 — deliberately lazy
        except ImportError as exc:
            raise ImportError(
                "firecrawl SDK 未安装：运行 `hermes pm install --extra firecrawl` 后重试"
            ) from exc

        cached = _cls
        _FIRECRAWL_CLS_CACHE = cached
    return cached


class _FirecrawlProxy:
    """Callable proxy that looks like ``firecrawl.Firecrawl`` but imports lazily."""

    __slots__ = ()

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        return _load_firecrawl_cls()(*args, **kwargs)

    def __instancecheck__(self, obj: Any) -> bool:
        return isinstance(obj, _load_firecrawl_cls())

    def __repr__(self) -> str:
        return "<lazy firecrawl.Firecrawl proxy>"


Firecrawl = _FirecrawlProxy()


# ---------------------------------------------------------------------------
# Client construction (direct vs managed-gateway)
# ---------------------------------------------------------------------------
#
# Client cache slots live on THIS module (`_firecrawl_client` /
# `_firecrawl_client_config`), not on :mod:`tools.web_tools`. Upstream's
# provider keeps them on tools.web_tools on purpose ("tests that reset
# _firecrawl_client there see it", plugins/web/firecrawl/provider.py); this
# fork deliberately diverges because:
#   1. this fork ships none of those tests that reset the web_tools slot;
#   2. config.yaml enables web-firecrawl and web-firecrawl-selfhosted at the
#      same time, so sharing the same-named slots lets the two providers
#      evict each other's cached client;
#   3. reading/writing leftover upstream module variables that nothing else
#      uses is exactly how this file's silent attribute drift went unnoticed.

_firecrawl_client: Any = None
_firecrawl_client_config: Optional[tuple] = None
#: Guards construction/caching. ``extract()`` builds clients in worker threads, so the
#: cache check-then-build must be atomic or two concurrent first calls build two clients.
_firecrawl_client_lock = threading.Lock()


def _get_direct_firecrawl_config() -> Optional[tuple]:
    """Return explicit direct Firecrawl kwargs + cache key, or None when unset."""
    from hermes_cli.config import get_env_value

    api_key = (get_env_value("FIRECRAWL_API_KEY") or "").strip()
    api_url = (get_env_value("FIRECRAWL_API_URL") or "").strip().rstrip("/")

    if not api_key and not api_url:
        return None

    kwargs: Dict[str, str] = {}
    if api_key:
        kwargs["api_key"] = api_key
    if api_url:
        kwargs["api_url"] = api_url

    return kwargs, ("direct", api_url or None, api_key or None)


def _is_tool_gateway_ready() -> bool:
    """Return True when gateway URL + Nous Subscriber token are available.

    Reads ``resolve_managed_tool_gateway`` / ``peek_nous_access_token`` from
    :mod:`tools.managed_tool_gateway` where they actually live (mirrors the
    upstream provider). The old ``tools.web_tools`` lookup targeted names
    that do not exist there and raised AttributeError at runtime.
    """
    return _gateway.resolve_managed_tool_gateway(
        "firecrawl", token_reader=_gateway.peek_nous_access_token
    ) is not None


def _has_direct_firecrawl_config() -> bool:
    """Return True when direct Firecrawl config is explicitly configured."""
    return _get_direct_firecrawl_config() is not None


def check_firecrawl_api_key() -> bool:
    """Return True when Firecrawl backend (direct or gateway) is usable.

    ``tools.web_tools`` exposes a same-named function, but only as a
    module-level import of the upstream bundled provider — it never
    re-exported this fork's copy, so patching or calling it through
    ``tools.web_tools`` does not affect this module (and vice versa).
    This copy is reached via ``register_web_search_provider`` only.
    """
    return _has_direct_firecrawl_config() or _is_tool_gateway_ready()


def _raise_web_backend_configuration_error() -> NoReturn:
    """Raise a clear error for unsupported web backend configuration.

    返回类型必须是 `NoReturn` 而不是 `None`：调用点写成
    `if x is None: _raise_...(); x.attr`，标成 `None` 时静态检查不知道这里
    不会返回，会把后面的 `x.attr` 判成 Optional 成员访问（真错误被当成假错误，
    反过来真漏检也会被掩盖）。
    """
    message = (
        "Web tools are not configured. "
        "Set FIRECRAWL_API_KEY for cloud Firecrawl or set FIRECRAWL_API_URL "
        "for a self-hosted Firecrawl instance."
    )
    if _backend_helpers.managed_nous_tools_enabled():
        message += (
            " With your Nous subscription you can also use the Tool Gateway. "
            "run `hermes tools` and select Nous Subscription as the web provider."
        )
    else:
        message += " " + _backend_helpers.nous_tool_gateway_unavailable_message(
            "managed Firecrawl web tools",
        )
    raise ValueError(message)


def _check_prefix_patch(http_client: Any, prefix_url: str) -> None:
    """Log once whether the ``api_url`` prefix patch actually took effect.

    Assigning ``_build_url`` cannot fail loudly — an object may ignore the
    assignment, and a future SDK may build its HTTP client lazily — yet an
    ineffective patch sends every request to the unprefixed path (404) with no
    hint. Probe the *resolved* URL instead of trusting the assignment. This is a
    diagnostic, so it must never become a failure mode of its own.
    """
    try:
        probe = http_client._build_url("/v2/scrape")
    except Exception as exc:  # noqa: BLE001 — a diagnostic must not break client construction
        logger.warning("Firecrawl api_url 前缀补丁自检失败: %s", exc)
        return
    if isinstance(probe, str) and probe.startswith(prefix_url + "/"):
        logger.debug("Firecrawl api_url 前缀补丁已生效: %s", probe)
        return
    logger.warning(
        "Firecrawl api_url 前缀补丁未生效：_build_url('/v2/scrape') = %r，"
        "期望以 %s/ 开头；请求会落到无前缀路径并返回 404，请核对 firecrawl-py 版本",
        probe,
        prefix_url,
    )


def _build_firecrawl_client(kwargs: Dict[str, str], client_config: tuple) -> Any:
    """Construct, prefix-patch, and cache the Firecrawl client.

    Called with ``_firecrawl_client_lock`` held. Lives in its own function because
    ``extract()`` runs it in a worker thread: the first call imports the SDK, and a
    lean install may actually run the ``firecrawl`` extra install through
    ``pm.ensure_import``.
    """
    global _firecrawl_client, _firecrawl_client_config

    # Construct via the module-level lazy Firecrawl proxy defined above —
    # same posture as the upstream provider — so the SDK import stays
    # deferred to first client construction.
    #
    # ``timeout`` is a *socket* timeout on every request (SDK: seconds, feeds
    # ``requests.post(timeout=...)``). Leaving it unset means ``timeout=None`` →
    # no read timeout at all: a wedged self-hosted instance would park the
    # ``asyncio.to_thread`` worker indefinitely, since ``wait_for`` cancels the await
    # but cannot kill the thread.
    client = Firecrawl(**kwargs, timeout=_CLIENT_TIMEOUT_S)
    # 修复 firecrawl v2 SDK 丢弃 api_url 路径前缀（如 /firecrawl）的问题：
    # v2 的 HttpClient._build_url 对绝对路径 endpoint 用 urljoin，会替换掉
    # base 路径部分。仅在 api_url 带非根路径时打补丁，无前缀用户不受影响。
    _firecrawl_cfg_url = kwargs.get("api_url") or ""
    _firecrawl_cfg_parsed = urlparse(_firecrawl_cfg_url)
    if _firecrawl_cfg_parsed.path and _firecrawl_cfg_parsed.path != "/":
        # ``_v2_client`` / ``http_client`` / ``_build_url`` are SDK *private* internals with
        # no compatibility promise. Probe each hop explicitly: when an upgrade renames one,
        # the failure must say "the api_url prefix fix no longer applies" instead of a bare
        # `AttributeError: 'Firecrawl' object has no attribute '_v2_client'` from deep inside
        # client construction.
        _firecrawl_v2 = getattr(client, "_v2_client", None)
        _firecrawl_v2hc = getattr(_firecrawl_v2, "http_client", None)
        if _firecrawl_v2hc is None:
            raise RuntimeError(
                "firecrawl SDK 内部契约已变化"
                "（_v2_client.http_client 不存在）："
                "API_URL 前缀修复无法应用，请核对 firecrawl-py 版本后更新本插件"
            )
        _firecrawl_v2hc_orig_build_url = getattr(_firecrawl_v2hc, "_build_url", None)
        if _firecrawl_v2hc_orig_build_url is None:
            raise RuntimeError(
                "firecrawl SDK 内部契约已变化"
                "（_v2_client.http_client._build_url 不存在）："
                "API_URL 前缀修复无法应用，请核对 firecrawl-py 版本后更新本插件"
            )
        _firecrawl_prefix_url = _firecrawl_cfg_url.rstrip("/")

        def _firecrawl_build_url_with_prefix(endpoint: str) -> str:
            if endpoint.startswith("http"):
                return _firecrawl_v2hc_orig_build_url(endpoint)
            return f"{_firecrawl_prefix_url}/{endpoint.lstrip('/')}"

        _firecrawl_v2hc._build_url = _firecrawl_build_url_with_prefix
        # The whole point of this plugin; verify it actually took (see helper).
        _check_prefix_patch(_firecrawl_v2hc, _firecrawl_prefix_url)
    _firecrawl_client = client
    _firecrawl_client_config = client_config
    return client


def _prefers_gateway(capability: Optional[str] = None) -> bool:
    """Whether *capability* is configured to route via the Nous Tool Gateway.

    Basis: the kernel removed ``tool_backend_helpers.prefers_gateway`` — no
    symbol of that name exists in the new ``tools/tool_backend_helpers.py``.
    The bundled upstream provider makes this same decision through the
    selection readers instead (``plugins/web/firecrawl/provider.py``):
    ``read_web_capability_selection(capability) == NOUS_MANAGED_PROVIDER``.
    That composite is the exact equivalent here, not a silent degradation:
    ``read_selection("web")`` maps the legacy ``web.use_gateway: true`` to
    ``"nous"`` just as the old helper read it, and
    ``read_web_capability_selection`` additionally honours the per-capability
    ``web.search_backend`` / ``web.extract_backend`` pins (``"nous"`` = managed,
    any other name = direct) before falling back to the shared selection.
    """
    return (
        _backend_helpers.read_web_capability_selection(capability)
        == _backend_helpers.NOUS_MANAGED_PROVIDER
    )


def _get_firecrawl_client(capability: Optional[str] = None) -> Any:
    """Get or create the cached Firecrawl client.

    When the web selection for *capability* is the Nous managed gateway
    (``"nous"`` — stored directly or via the legacy ``web.use_gateway: true``),
    the managed Tool Gateway is preferred even if direct Firecrawl credentials
    are present. Otherwise direct Firecrawl takes precedence when explicitly
    configured.

    Raises ValueError when neither path is usable.

    The cached client is stored on this module (``_firecrawl_client`` /
    ``_firecrawl_client_config``, defined next to the client-construction
    section header) — a deliberate divergence from upstream's shared
    :mod:`tools.web_tools` slots; see the rationale there. Gateway/direct
    helpers come from their real homes: :mod:`tools.tool_backend_helpers`
    (``read_web_capability_selection`` / ``NOUS_MANAGED_PROVIDER`` via
    :func:`_prefers_gateway`) and :mod:`tools.managed_tool_gateway`
    (``resolve_managed_tool_gateway``, ``read_nous_access_token``).
    """
    direct_config = _get_direct_firecrawl_config()
    if direct_config is not None and not _prefers_gateway(capability):
        kwargs, client_config = direct_config
    else:
        managed_gateway = _gateway.resolve_managed_tool_gateway(
            "firecrawl", token_reader=_gateway.read_nous_access_token
        )
        if managed_gateway is None:
            logger.error(
                "Firecrawl client initialization failed: "
                "missing direct config and tool-gateway auth."
            )
            # A managed (``nous``) selection overrides a perfectly good direct
            # config, so the generic "set FIRECRAWL_API_KEY / FIRECRAWL_API_URL"
            # text would send the user to re-check settings that are already
            # correct. Name the real cause instead. ``web.use_gateway: true``
            # is the legacy spelling of the same selection.
            if direct_config is not None:
                raise ValueError(
                    "Firecrawl is configured for the Nous Tool Gateway "
                    "(web selection is 'nous' — legacy web.use_gateway: true, "
                    "or web.backend / web.search_backend / web.extract_backend: "
                    "nous) but the gateway is not available "
                    "(not entitled, not logged in, or unreachable). Set "
                    "web.use_gateway: false (and the web backend selection) to "
                    "use the direct self-hosted FIRECRAWL_API_URL, or finish "
                    "the Nous login."
                )
            _raise_web_backend_configuration_error()

        kwargs = {
            "api_key": managed_gateway.nous_user_token,
            "api_url": managed_gateway.gateway_origin,
        }
        client_config = (
            "tool-gateway",
            kwargs["api_url"],
            managed_gateway.nous_user_token,
        )

    with _firecrawl_client_lock:
        # Double-checked: ``extract()`` constructs clients in worker threads, so two
        # concurrent first calls would otherwise build two clients — and, on a lean
        # install, run the ``firecrawl`` extra install twice.
        if _firecrawl_client is not None and _firecrawl_client_config == client_config:
            return _firecrawl_client
        return _build_firecrawl_client(kwargs, client_config)


def _reset_client_for_tests() -> None:
    """Drop the cached Firecrawl client so tests can re-instantiate cleanly.

    Clears this module's cache slots (where :func:`_get_firecrawl_client`
    reads/writes them).
    """
    global _firecrawl_client, _firecrawl_client_config

    _firecrawl_client = None
    _firecrawl_client_config = None


# ---------------------------------------------------------------------------
# Per-URL scrape execution
# ---------------------------------------------------------------------------


def _fmt_seconds(value: float) -> str:
    """Compact seconds for user-facing text: ``0.05``, ``3.5``, ``60`` (no ``0.0s``)."""
    if value >= 10:
        return f"{value:.0f}"
    return f"{value:.2f}".rstrip("0").rstrip(".")


def _dispatch_timeout_seconds() -> float:
    """The kernel's wall-clock cap for one whole ``extract()`` dispatch, seconds.

    Read through the public ``hermes_cli.config.load_config`` (the same ``web`` section the
    dispatcher reads) rather than importing ``tools.web_tools_extract._extract_timeout_seconds``:
    that helper is kernel-private and an upgrade may move it, while a wrong budget is exactly
    the failure this function exists to prevent. A missing/unparseable value falls back to the
    documented default; ``0`` or a negative value means the kernel cap is off, and the batch is
    still bounded here instead of running unbounded.
    """
    value = _DISPATCH_TIMEOUT_DEFAULT_S
    try:
        from hermes_cli.config import load_config

        raw = (load_config().get("web") or {}).get("extract_timeout")
        if raw is not None:
            value = float(raw)
    except Exception:  # noqa: BLE001 — a config read must never fail the extraction
        value = _DISPATCH_TIMEOUT_DEFAULT_S
    if value <= 0:
        return _DISPATCH_TIMEOUT_DEFAULT_S
    return value


def _batch_budget_seconds() -> float:
    """Scrape window for one batch: the dispatcher cap minus the post-gate reserve.

    For a single URL this is larger than ``_SCRAPE_TIMEOUT_S``, so the per-page budget is
    unchanged; for N URLs it is what stops the batch from being killed as a whole. It is
    deliberately not floored up to ``_MIN_URL_SLICE_S``: a cap smaller than that floor
    would make the floor itself exceed the dispatcher cap, and the batch would die whole —
    the exact failure this function exists to prevent. A tiny configured cap therefore
    yields a tiny budget, and every URL comes back as "not attempted" instead.
    """
    cap = _dispatch_timeout_seconds()
    margin = min(_DISPATCH_MARGIN_S, cap * 0.2)
    return max(cap - margin, 0.0)


def _budget_share_seconds(remaining_s: float, urls_left: int) -> float:
    """One URL's fair share of what is left of the batch budget, before the page cap.

    This is the *batch* half of the scheduling decision — whether the batch still has wall
    clock for this page. :func:`_url_slice_seconds` is the other half — how long the page
    itself may run. The two must stay separate: testing the page-capped slice against
    ``_MIN_URL_SLICE_S`` conflated them, so any ``_SCRAPE_TIMEOUT_S`` below that minimum
    reported every URL as "budget exhausted" even with a full batch budget left.
    """
    return max(remaining_s, 0.0) / max(urls_left, 1)


def _url_slice_seconds(remaining_s: float, urls_left: int) -> float:
    """Wait budget for one URL: the page cap, capped again by its fair share of the batch.

    For a single URL (or a batch that has already spent its other pages) this is exactly
    ``_SCRAPE_TIMEOUT_S`` whenever the dispatcher cap allows it, so single-page behaviour is
    unchanged; it only shrinks when other pages still have to be attempted with the same
    deadline — or when the configured cap itself is smaller than the page cap.
    """
    return min(float(_SCRAPE_TIMEOUT_S), _budget_share_seconds(remaining_s, urls_left))


def _scrape_timeout_message(slice_s: float) -> str:
    """Timeout text for one URL; names the batch deadline when it shortened the budget."""
    detail = ""
    if slice_s < _SCRAPE_TIMEOUT_S:
        detail = (
            f" (per-page cap {_fmt_seconds(_SCRAPE_TIMEOUT_S)}s shortened by the batch "
            "deadline)"
        )
    return (
        f"Scrape timed out after {_fmt_seconds(slice_s)}s{detail} — page may be too "
        "large or unresponsive. Try browser_navigate instead."
    )


def _budget_exhausted_message(remaining_s: float, urls_left: int) -> str:
    """Error for a URL that was never attempted because the batch ran out of budget."""
    share_s = _budget_share_seconds(remaining_s, urls_left)
    minimum_txt = _fmt_seconds(float(_MIN_URL_SLICE_S))
    share_txt = _fmt_seconds(share_s)
    if share_txt == minimum_txt:
        # ``_fmt_seconds`` rounds 2.9999 to "3": saying "3s each, below the 3s minimum"
        # would read as a contradiction, so spell out that it is just under.
        share_txt = f"just under {share_txt}"
    return (
        f"Extract budget exhausted: {_fmt_seconds(max(remaining_s, 0.0))}s left for "
        f"{urls_left} URL(s), below the {minimum_txt}s minimum per URL "
        f"({share_txt}s available each) — page not attempted. "
        "Retry it on its own, or raise web.extract_timeout."
    )


def _scrape_once(url: str, formats: List[str]) -> Any:
    """Scrape one URL synchronously; meant to run inside ``asyncio.to_thread``.

    Client construction lives here on purpose: the first call imports the SDK,
    and on a lean install ``pm.ensure_import`` can run a real package install.
    Evaluating ``_get_firecrawl_client().scrape`` as a ``to_thread`` argument
    would do that work on the event-loop thread, outside the wait budget, and
    stall every other task in the process.
    """
    return _get_firecrawl_client("extract").scrape(
        url=url,
        formats=formats,
        # Server-side execution deadline, milliseconds (SDK contract). Without it
        # the API falls back to its own default, which is shorter than our wait
        # budget — the request dies with a vendor SCRAPE_TIMEOUT instead of our
        # own clear message.
        timeout=_SCRAPE_TIMEOUT_MS,
    )


# ---------------------------------------------------------------------------
# Response shape normalization (SDK / direct / gateway differ)
# ---------------------------------------------------------------------------


def _to_plain_object(value: Any) -> Any:
    """Convert SDK objects to plain python data structures when possible."""
    if value is None:
        return None

    if isinstance(value, (dict, list, str, int, float, bool)):
        return value

    if hasattr(value, "model_dump"):
        try:
            return value.model_dump()
        except Exception:  # noqa: BLE001
            pass

    if hasattr(value, "__dict__"):
        try:
            return {k: v for k, v in value.__dict__.items() if not k.startswith("_")}
        except Exception:  # noqa: BLE001
            pass

    return value


def _normalize_result_list(values: Any) -> List[Dict[str, Any]]:
    """Normalize mixed SDK/list payloads into a list of dicts."""
    if not isinstance(values, list):
        return []

    normalized: List[Dict[str, Any]] = []
    for item in values:
        plain = _to_plain_object(item)
        if isinstance(plain, dict):
            normalized.append(plain)
    return normalized


def _extract_web_search_results(response: Any) -> List[Dict[str, Any]]:
    """Extract Firecrawl search results across SDK/direct/gateway response shapes."""
    response_plain = _to_plain_object(response)

    if isinstance(response_plain, dict):
        data = response_plain.get("data")
        if isinstance(data, list):
            return _normalize_result_list(data)

        if isinstance(data, dict):
            data_web = _normalize_result_list(data.get("web"))
            if data_web:
                return data_web
            data_results = _normalize_result_list(data.get("results"))
            if data_results:
                return data_results

        top_web = _normalize_result_list(response_plain.get("web"))
        if top_web:
            return top_web

        top_results = _normalize_result_list(response_plain.get("results"))
        if top_results:
            return top_results

    if hasattr(response, "web"):
        return _normalize_result_list(getattr(response, "web", []))

    return []


def _extract_scrape_payload(scrape_result: Any) -> Dict[str, Any]:
    """Normalize Firecrawl scrape payload shape across SDK and gateway variants."""
    result_plain = _to_plain_object(scrape_result)
    if not isinstance(result_plain, dict):
        return {}

    nested = result_plain.get("data")
    if isinstance(nested, dict):
        return nested

    return result_plain


# ---------------------------------------------------------------------------
# Origin HTTP status (the target page's answer, not the vendor API's)
# ---------------------------------------------------------------------------
# Firecrawl reports the target's own status inside a *successful* API reply
# (``metadata.statusCode`` on the REST shape, ``metadata.status_code`` after the
# SDK normalizes it). Unread, a 403/404 page looks like a successful extraction:
# the agent cannot tell "blocked" from "blank", and the error page body gets
# written to the extract cache. The backend did its job, so the string keeps the
# ``HTTP <code> from origin`` prefix that the dispatcher's
# ``is_origin_http_error()`` matches — that stops the keyless rescue from treating
# the target's own refusal as a broken vendor.
#
# Deliberately re-implemented here (3 lines) instead of importing
# ``plugins.web._common``: that module is kernel-private and its location is not
# part of the plugin contract.


def _origin_http_error(status: Any, reason: Any = None) -> Optional[str]:
    """``HTTP <status> from origin[: reason]`` when the target answered >= 400."""
    if isinstance(status, bool):
        return None
    try:
        code = int(status)
    except (TypeError, ValueError):
        return None
    if code < 400:
        return None
    detail = str(reason or "").strip()
    return f"HTTP {code} from origin: {detail}" if detail else f"HTTP {code} from origin"


# ---------------------------------------------------------------------------
# Provider class
# ---------------------------------------------------------------------------


class FirecrawlWebSearchProvider(WebSearchProvider):
    """Firecrawl search + extract provider with dual auth paths."""

    @property
    def name(self) -> str:
        return "firecrawl-selfhosted"

    @property
    def display_name(self) -> str:
        return "Firecrawl (自建)"

    def is_available(self) -> bool:
        """Return True when direct Firecrawl OR managed-gateway path is configured."""
        return check_firecrawl_api_key()

    def supports_search(self) -> bool:
        return True

    def supports_extract(self) -> bool:
        return True

    def search(self, query: str, limit: int = 5) -> Dict[str, Any]:
        """Execute a Firecrawl search.

        Sync; matches the legacy ``_get_firecrawl_client().search(...)``
        call directly. Normalizes the response across SDK/direct/gateway
        shapes via :func:`_extract_web_search_results`.

        Pre-flight errors (``ValueError`` from configuration check,
        ``ImportError`` from missing SDK) propagate to the dispatcher's
        top-level handler, which wraps them as ``tool_error(...)`` —
        matching the legacy ``{"error": "Error searching web: ..."}``
        envelope. Only in-flight errors are caught and surfaced as
        ``{"success": False, "error": ...}``.
        """
        # ``tools.interrupt`` was retired; ``is_interrupted`` now lives in
        # ``tools.context`` (same lazy import as upstream's firecrawl provider).
        from tools.context import is_interrupted

        if is_interrupted():
            return {"success": False, "error": "Interrupted"}

        logger.info("Firecrawl search: '%s' (limit=%d)", query, limit)
        # ``ValueError`` (unconfigured) is deliberate: it must propagate so the dispatcher
        # emits the legacy ``tool_error`` envelope (see the docstring above). But SDK
        # internal drift — e.g. the private ``_v2_client`` the api_url prefix patch needs —
        # used to escape as a bare ``AttributeError`` with no relation to the actual cause;
        # surface that as a structured failure instead.
        try:
            client = _get_firecrawl_client("search")
        except (AttributeError, RuntimeError) as config_exc:
            logger.warning("Firecrawl client unavailable: %s", config_exc)
            return {
                "success": False,
                "error": f"Firecrawl client unavailable: {config_exc}",
            }
        try:
            response = client.search(query=query, limit=limit)
            web_results = _extract_web_search_results(response)
            logger.info("Firecrawl: found %d search results", len(web_results))
            return {"success": True, "data": {"web": web_results}}
        except Exception as exc:  # noqa: BLE001
            logger.warning("Firecrawl search error: %s", exc)
            return {"success": False, "error": f"Firecrawl search failed: {exc}"}

    async def extract(self, urls: List[str], **kwargs: Any) -> List[Dict[str, Any]]:
        """Extract content from one or more URLs via Firecrawl.

        Async; each URL is scraped in a background thread with a 60s
        per-page wait budget (the SDK call itself is bounded by the
        client's socket timeout and the server-side deadline, not by this
        budget), and the whole batch shares one deadline derived from the
        dispatcher's ``web.extract_timeout`` cap so the batch is never
        killed as a whole (see the module docstring). After scraping, the
        final URL (post-redirect) is re-checked against website-access
        policy.

        Accepted kwargs (others ignored for forward compat):
          - ``format``: ``"markdown"`` or ``"html"``; default is both
            (request both, return markdown when available).

        Returns the legacy per-URL list-of-results shape. Per-URL failures
        (timeout, SSRF block, scrape error, policy block) become items
        with an ``error`` field rather than raising.
        """
        from tools.context import is_interrupted as _is_interrupted

        if _is_interrupted():
            return [{"url": u, "error": "Interrupted", "title": ""} for u in urls]

        format = kwargs.get("format")
        formats: List[str] = []
        if format == "markdown":
            formats = ["markdown"]
        elif format == "html":
            formats = ["html"]
        else:
            formats = ["markdown", "html"]

        # check_website_access is the legacy policy gate; imported at
        # module level (lazy-friendly because the website_policy import is
        # cheap) so monkeypatching it in tests works as expected.

        results: List[Dict[str, Any]] = []
        # One deadline for the WHOLE batch. The dispatcher wraps this call in
        # ``asyncio.wait_for(web.extract_timeout)`` and a dispatch timeout throws away every
        # entry, so the batch must end on its own terms — see ``_batch_budget_seconds``.
        deadline = time.monotonic() + _batch_budget_seconds()

        for index, url in enumerate(urls):
            if _is_interrupted():
                results.append({"url": url, "error": "Interrupted", "title": ""})
                continue

            # Pre-scrape website policy gate
            blocked = check_website_access(url)
            if blocked:
                logger.info(
                    "Blocked web_extract for %s by rule %s",
                    blocked["host"],
                    blocked["rule"],
                )
                results.append(
                    {
                        "url": url,
                        "title": "",
                        "content": "",
                        "error": blocked["message"],
                        "blocked_by_policy": {
                            "host": blocked["host"],
                            "rule": blocked["rule"],
                            "source": blocked["source"],
                        },
                    }
                )
                continue

            # Per-URL slice: never above the single-page cap, never above this page's fair
            # share of what is left. Without the share, one wedged page spends the budget
            # every later page needs and the batch still dies at the dispatcher cap; with it,
            # a slow page costs its slice and the rest are still attempted.
            urls_left = len(urls) - index
            remaining_s = deadline - time.monotonic()
            share_s = _budget_share_seconds(remaining_s, urls_left)
            slice_s = _url_slice_seconds(remaining_s, urls_left)
            # The skip test must look at the SHARE, never at ``slice_s``: the page cap can
            # legitimately be below ``_MIN_URL_SLICE_S`` (operator override, tests), and
            # that is not an exhausted budget. Only "the batch has nothing left to give
            # this page" may produce a not-attempted entry.
            if share_s < _MIN_URL_SLICE_S:
                logger.warning(
                    "Firecrawl extract budget exhausted before %s (%.1fs left, %.1fs per "
                    "URL, %d URL(s))",
                    url,
                    max(remaining_s, 0.0),
                    share_s,
                    urls_left,
                )
                results.append(
                    {
                        "url": url,
                        "title": "",
                        "content": "",
                        "raw_content": "",
                        "error": _budget_exhausted_message(remaining_s, urls_left),
                    }
                )
                continue

            try:
                logger.info("Firecrawl scraping: %s", url)
                try:
                    scrape_result = await asyncio.wait_for(
                        asyncio.to_thread(_scrape_once, url, formats),
                        timeout=slice_s,
                    )
                except asyncio.TimeoutError:
                    logger.warning("Firecrawl scrape timed out for %s", url)
                    results.append(
                        {
                            "url": url,
                            "title": "",
                            "content": "",
                            "error": _scrape_timeout_message(slice_s),
                        }
                    )
                    continue

                scrape_payload = _extract_scrape_payload(scrape_result)
                metadata = scrape_payload.get("metadata", {})
                content_markdown = scrape_payload.get("markdown")
                content_html = scrape_payload.get("html")

                # Ensure metadata is a dict (SDK may return a typed object)
                if not isinstance(metadata, dict):
                    if hasattr(metadata, "model_dump"):
                        metadata = metadata.model_dump()
                    elif hasattr(metadata, "__dict__"):
                        # Copy: ``__dict__`` is the live attribute dict, and the
                        # ``sourceURL`` backfill below must not write into the SDK object.
                        metadata = dict(metadata.__dict__)
                    else:
                        metadata = {}

                title = metadata.get("title") or ""
                # ``url`` is the URL the scrape engine actually fetched (post-redirect);
                # ``source_url`` (v4 SDK ``model_dump``) / ``sourceURL`` (bare REST and the
                # Tool Gateway) only echo the URL we *requested*. Reading ``sourceURL`` for
                # the final URL therefore never saw a redirect — it re-checked the URL that
                # had already passed the pre-scrape gate, and reported it as ``url`` so the
                # dispatcher's own re-gate (which only fires for ``url not in requested``)
                # was skipped too. Normalize to the kernel convention:
                # ``metadata["sourceURL"] == requested`` and ``final_url == metadata["url"]``
                # (``sourceURL`` stays readable for the extract cache keying).
                metadata.setdefault("sourceURL", metadata.get("source_url") or url)
                final_url = metadata.get("url") or url

                # Re-check SSRF safety after any redirect reported by Firecrawl.
                if not is_safe_url(final_url):
                    logger.info(
                        "Blocked redirected web_extract for unsafe final URL: %s",
                        final_url,
                    )
                    results.append(
                        {
                            "url": final_url,
                            "title": title,
                            "content": "",
                            "raw_content": "",
                            "error": (
                                "Blocked: URL targets a private or internal "
                                "network address"
                            ),
                        }
                    )
                    continue

                # Re-check website-access policy after any redirect
                final_blocked = check_website_access(final_url)
                if final_blocked:
                    logger.info(
                        "Blocked redirected web_extract for %s by rule %s",
                        final_blocked["host"],
                        final_blocked["rule"],
                    )
                    results.append(
                        {
                            "url": final_url,
                            "title": title,
                            "content": "",
                            "raw_content": "",
                            "error": final_blocked["message"],
                            "blocked_by_policy": {
                                "host": final_blocked["host"],
                                "rule": final_blocked["rule"],
                                "source": final_blocked["source"],
                            },
                        }
                    )
                    continue

                # Choose markdown vs html according to the requested format.
                # ``content_markdown`` is None when the server degrades to html-only, which
                # would break the ``content: str`` contract every consumer assumes.
                if format == "markdown" or (format is None and content_markdown):
                    chosen_content = content_markdown or ""
                else:
                    chosen_content = content_html or content_markdown or ""

                # The origin's own HTTP status rides inside a *successful* API reply
                # (``statusCode`` on the bare REST shape, ``status_code`` after the SDK
                # normalizes it). Unread, a 403/404 page is served as real content and
                # cached for the whole TTL — the agent cannot tell "blocked" from "blank".
                status_code = metadata.get("statusCode")
                if status_code is None:
                    status_code = metadata.get("status_code")

                entry: Dict[str, Any] = {
                    "url": final_url,
                    "title": title,
                    "content": chosen_content,
                    "raw_content": chosen_content,
                    "metadata": metadata,
                }
                origin_error = _origin_http_error(status_code, metadata.get("error"))
                if origin_error:
                    # Content is kept on purpose: an error page body can still explain
                    # the refusal (matches the kernel's ``with_origin_status``).
                    entry["error"] = origin_error
                results.append(entry)
            except Exception as scrape_err:  # noqa: BLE001
                logger.warning("Firecrawl scrape failed for %s: %s", url, scrape_err)
                results.append(
                    {
                        "url": url,
                        "title": "",
                        "content": "",
                        "raw_content": "",
                        "error": str(scrape_err),
                    }
                )

        return results

    def get_setup_schema(self) -> Dict[str, Any]:
        """``hermes tools`` picker row.

        Two things were wrong here: the row was named ``"Firecrawl"`` (identical to the
        bundled ``web-firecrawl`` row, so the picker showed two indistinguishable lines —
        only the value written on selection differed), and ``env_vars`` listed the API key
        but not ``FIRECRAWL_API_URL``, i.e. the one setting this plugin exists for. The
        prompt even said "leave blank for self-hosted", which yields *no* direct config at
        all and fails with "Web tools are not configured".

        Only the URL is declared, mirroring the kernel's own self-hosted Firecrawl row:
        ``hermes_cli.tools_config._provider_env_ready`` requires **every** declared env var
        (``all(...)``), so adding the optional key here would mark a working self-hosted
        install as "not configured". A cloud key can still be set in ``.env``.
        """
        return {
            "name": self.display_name,
            "badge": "self-hosted · optional gateway",
            "tag": (
                "自建 Firecrawl（修复 api_url 路径前缀被 SDK 吞掉）。"
                "需在 web.extract_backend 显式写 firecrawl-selfhosted —— "
                "该名字不在 legacy 自动选型列表里，缺省时会落回内置 firecrawl。"
                "Full search + extract; direct API and Nous tool-gateway routing."
            ),
            "env_vars": [
                {
                    "key": "FIRECRAWL_API_URL",
                    "prompt": (
                        "自建 Firecrawl 基础地址，含路径前缀"
                        "（如 http://host:9801/firecrawl）；"
                        "自建实例通常不需要 API key，云端才需要"
                    ),
                    "url": "https://docs.firecrawl.dev/introduction",
                },
            ],
        }
