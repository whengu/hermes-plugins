"""toast-notify 单元测试：内核契约（不是接线）/ 等人事件覆盖 / 失败告警复位。

不依赖 pytest：纯标准库，退出码即结论（0 = 全绿）。handler 顶层 import 内核
`agent.session_source`（`gateway.*` 延迟导入），因此要用 Hermes 环境里的 python 运行
（selfcheck.py 打印的那个 venv，`python test_handler.py`）。

契约锁口径（二轮复核：测试必须锁行为，不能只锁"调了 session_surface"）：
- 来源判据用**真的** `agent.session_source.session_source_for()`，只替换它读环境变量的入口
  `get_session_env`；platform 入参只用内核真会产生的值（cli / cron / telegram / desktop /
  acp / subagent / batch / api_server / local / None / ""）。tool（以及 gateway 路径下的
  kanban）在 hook payload 里与 cli 同形，由 launch-policy source 用例单独覆盖。
- finite 判据用**真的** `gateway.session_finite.finite_turn_scope()`，不打桩
  `_finite_turn_required`。
- surface 判据用**真的** `hermes_cli.plugin_session.session_surface()`：只把
  `gateway.session_policy.active_policy()` 换成受控 policy，而 policy.platform 从内核自己的
  `gateway.session_policy.SURFACES` 派生 —— 内核把 cli 改映射成别的标签（如回退成传输层
  标签 local）时，handler 会 fail-closed，本文件立刻变红。

覆盖：
1. `_toast_mode`：真 platform 词表 + 真 source 词表；launch policy 的 source 兜底
   （tool/cron/kanban 的 platform 都是 cli）；finite 回合；判据探测失败 fail-closed + 首错 WARNING
2. `on_post_llm_call`：非本地来源零投递；cli 走异步；one-shot/finite 同步投递（不新起线程）
3. `on_human_input_request`：标题映射；surface 契约；空/`local` surface fail-closed +
   首错 WARNING；探测异常退回 payload；ctx.session_surface 优先（注册期注入）
4. 失败告警生命周期：首错 WARNING → 连续失败 DEBUG → 任意成功复位 → 再失败重新 WARNING
"""

from __future__ import annotations

import importlib.util
import logging
import sys
import types
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal, Self

HERE = Path(__file__).resolve().parent


def _load_module(name: str, filename: str) -> Any:
    """按路径加载（唯一模块身份，不进 sys.path）：测自己旁边那份，工程源与部署目录同构。"""
    spec = importlib.util.spec_from_file_location(name, str(HERE / filename))
    assert spec is not None and spec.loader is not None, f"无法加载 {filename}"
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _Patcher:
    """最小 monkeypatch 替身：覆盖属性 + 逆序还原（不依赖 pytest）。"""

    def __init__(self) -> None:
        self._saved: list[tuple[Any, str, Any]] = []

    def setattr(self, obj: Any, name: str, value: Any) -> None:
        self._saved.append((obj, name, getattr(obj, name)))
        setattr(obj, name, value)

    def undo(self) -> None:
        while self._saved:
            obj, name, old = self._saved.pop()
            setattr(obj, name, old)


class _LogCapture(logging.Handler):
    """捕获 handler 模块 logger 的记录（替代 pytest 的 caplog）。"""

    def __init__(self, module: Any) -> None:
        super().__init__(level=logging.DEBUG)
        self._module = module
        self._saved_level: int = logging.NOTSET
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)

    def __enter__(self) -> Self:
        lg = self._module.logger
        self._saved_level = lg.level
        lg.addHandler(self)
        lg.setLevel(logging.DEBUG)
        return self

    def __exit__(self, *exc: object) -> Literal[False]:  # 永不吞异常
        lg = self._module.logger
        lg.removeHandler(self)
        lg.setLevel(self._saved_level)
        return False

    @property
    def text(self) -> str:
        return "\n".join(record.getMessage() for record in self.records)

    def at(self, level: int) -> list[str]:
        return [record.getMessage() for record in self.records if record.levelno == level]


# ── 内核真接口的受控面（只替换"当前 turn 是哪一回合"，不替换判据本身）─────────────────
def _patch_session_env(patch: _Patcher, values: dict[str, str]) -> dict[str, str]:
    """替换内核读会话环境变量的入口（`agent.session_source` 在 import 时取了直接引用，
    `plugin_session` 在调用时 import，两处都要换）。"""
    import agent.session_source as kernel_source
    import gateway.session_context as context

    def lookup(name: str, default: str = "") -> str:
        return values.get(name, default)

    patch.setattr(kernel_source, "get_session_env", lookup)
    patch.setattr(context, "get_session_env", lookup)
    return values


def _patch_policy(patch: _Patcher, *, source: str, platform: str | None = None) -> None:
    """把内核"当前 turn 的冻结 launch policy"换成受控对象。

    `hermes_cli.plugin_session.session_surface()` 与 handler 的来源判据都经
    `gateway.session_policy.active_policy()` 读它，这是内核公开的读取口。
    """
    import gateway.session_policy as policy_mod

    if platform is None:
        platform = policy_mod.SURFACES.get(source, "cli")
    policy = types.SimpleNamespace(source=source, platform=platform)
    patch.setattr(policy_mod, "active_policy", lambda: policy)


def _clear_policy(patch: _Patcher) -> None:
    """没有 turn policy：消息会话 / 库内嵌调用 / 裸进程的形状。"""
    import gateway.session_policy as policy_mod

    patch.setattr(policy_mod, "active_policy", lambda: None)


_EMPTY_ENV = {"HERMES_SESSION_SOURCE": "", "HERMES_SINGLE_QUERY_SESSION": "",
              "HERMES_SESSION_SOURCE_EXPLICIT": "", "HERMES_SESSION_PLATFORM": ""}


# 1. 会话来源判据
def case_toast_mode_platform_vocabulary(handler: Any, patch: _Patcher, cap: _LogCapture) -> None:
    """内核真会产生的 platform 值 + 真 session_source_for：只有 cli 家族会弹。

    kanban / tool 不在这个集合里：内核把它们写成 platform="cli"（SURFACES），
    靠 launch policy 的 source 区分，见下一个用例。
    """
    env = _patch_session_env(patch, dict(_EMPTY_ENV))
    _clear_policy(patch)
    assert handler._toast_mode("cli") == "async"
    for platform in ("cron", "telegram", "desktop", "acp", "subagent", "batch", "api_server",
                     "local", None, ""):
        assert handler._toast_mode(platform) == "", f"platform={platform!r} 不该弹"
    env["HERMES_SINGLE_QUERY_SESSION"] = "1"       # hermes chat -q / -z：cli 之上的 one-shot 标记
    assert handler._toast_mode("cli") == "sync"
    env["HERMES_SINGLE_QUERY_SESSION"] = ""
    env["HERMES_SESSION_SOURCE"] = "kanban"        # kanban worker：source 压过 platform="cli"
    assert handler._toast_mode("cli") == ""
    env["HERMES_SESSION_SOURCE"] = "tool"          # 第三方集成：同上
    assert handler._toast_mode("cli") == ""
    env["HERMES_SESSION_SOURCE"] = "cron"
    assert handler._toast_mode("cli") == ""


def case_policy_source_gates_hidden_cli_forms(handler: Any, patch: _Patcher, cap: _LogCapture) -> None:
    """platform="cli" 背后的 tool 只有冻结 launch policy 的 source 看得见。

    `gateway/run.py:_set_session_env` 只绑 platform、不绑 HERMES_SESSION_SOURCE；没有这道判据，
    `hermes chat --source tool` 会冒充普通 CLI 弹出"回复完成"（首轮复核的已知盲区）。
    cron/kanban 的 payload 通常是 "cron"/"kanban"（platform 已能挡住），列在这里是纵深防御：
    policy.source 一旦自报非 cli 家族，就不许靠 platform 放行。
    前提（内核词表）也在这里断言：tool/oneshot 的 platform 确实是 cli。
    """
    import dataclasses

    import gateway.session_policy as policy_mod

    fields = {f.name for f in dataclasses.fields(policy_mod.LocalSessionPolicy)}
    assert {"source", "platform"} <= fields, \
        "内核改了 policy 字段名：_policy_source / _read_surface 会静默退化（tool 会话重新误弹）"
    _patch_session_env(patch, dict(_EMPTY_ENV))
    assert policy_mod.SURFACES["tool"] == "cli" and policy_mod.SURFACES["oneshot"] == "cli", \
        "内核把 tool/oneshot 改成独立 surface 了：policy.source 兜底可以简化"
    for source, expected in (("cli", "async"), ("oneshot", "async"), ("tool", ""), ("cron", ""),
                             ("kanban", ""), ("tui", ""), ("gui", ""), ("acp", "")):
        _patch_policy(patch, source=source)
        assert handler._toast_mode("cli") == expected, f"policy source={source!r}"
    _clear_policy(patch)
    assert handler._toast_mode("cli") == "async", "没有 policy（消息会话/裸进程）时退回环境判据"


def case_toast_mode_finite_gateway_turn(handler: Any, patch: _Patcher, cap: _LogCapture) -> None:
    """gateway 受理的 finite 回合（真 finite_turn_scope）= one-shot 语义：cli surface 同步投递，
    消息/desktop surface 静音；真 source（kanban 等）压过 finite 分支。"""
    from gateway.session_finite import finite_turn_scope

    _patch_session_env(patch, dict(_EMPTY_ENV))
    _clear_policy(patch)
    with finite_turn_scope(True):
        assert handler._toast_mode("cli") == "sync"
        assert handler._toast_mode("telegram") == ""
        assert handler._toast_mode("desktop") == ""
        _patch_policy(patch, source="kanban")
        assert handler._toast_mode("cli") == ""
    _patch_policy(patch, source="cli")
    assert handler._toast_mode("cli") == "async", "finite scope 结束后恢复交互式判据"


def case_toast_mode_probe_failure_skips(handler: Any, patch: _Patcher, cap: _LogCapture) -> None:
    """判据不可得（内核读环境变量就抛）→ 跳过且不外抛。"""
    import agent.session_source as kernel_source

    def _boom(name: Any, default: Any = "") -> str:
        raise RuntimeError("kernel module unavailable")

    patch.setattr(kernel_source, "get_session_env", _boom)
    _clear_policy(patch)
    assert handler._toast_mode("cli") == ""  # 判据不可得：宁可不弹，也不误弹
    assert "session-source probe failed" in cap.text


def case_probe_failure_warns_once_and_rearms(handler: Any, patch: _Patcher, cap: _LogCapture) -> None:
    """判据坏了 = 插件彻底静音，必须首错 WARNING；恢复一次后再次坏掉要能重新告警。"""
    import agent.session_source as kernel_source

    def _boom(name: Any, default: Any = "") -> str:
        raise RuntimeError("kernel module unavailable")

    _clear_policy(patch)
    patch.setattr(kernel_source, "get_session_env", _boom)
    for _ in range(3):
        assert handler._toast_mode("cli") == ""
    warnings = cap.at(logging.WARNING)
    assert len(warnings) == 1, f"连续探测失败只应有一条 WARNING，实得 {warnings}"
    assert "session-source probe failed" in warnings[0]
    assert sum("still failing" in msg for msg in cap.at(logging.DEBUG)) == 2

    patch.setattr(kernel_source, "get_session_env", lambda name, default="": default)
    assert handler._toast_mode("cli") == "async"   # 恢复：告警重新武装
    patch.setattr(kernel_source, "get_session_env", _boom)
    assert handler._toast_mode("cli") == ""
    assert len(cap.at(logging.WARNING)) == 2, "判据恢复后再坏掉必须重新 WARNING"


# 2. surface 内核契约（policy.platform 是唯一真源）
def case_session_surface_kernel_contract(handler: Any, patch: _Patcher, cap: _LogCapture) -> None:
    """真契约：session_surface() 返回冻结 policy.platform，cli 的标签从内核 SURFACES 派生。

    内核若改掉 cli 的 surface 词（例如回退成传输层标签 `local`），handler 会 fail-closed，
    本用例的投递断言立即变红 —— 这是"内核词表一变必须响"的锁。
    """
    import gateway.session_policy as policy_mod
    import hermes_cli.plugin_session as plugin_session

    _patch_session_env(patch, dict(_EMPTY_ENV))
    label = policy_mod.SURFACES["cli"]
    _patch_policy(patch, source="cli", platform=label)
    assert plugin_session.session_surface() == label, "内核契约变了：policy.platform 不再直接是 surface"
    assert handler._hook_surface("local") == label, "payload=local 时必须按内核 surface 放行"
    calls: list[tuple[str, Any]] = []
    patch.setattr(handler, "_send", lambda title, body: calls.append((title, body)))
    handler.on_human_input_request(kind="approval", prompt="rm -rf /", platform="local")
    assert calls == [("Hermes 等待审批", "rm -rf /")], f"等人通知没有按 surface={label!r} 投递：{calls}"
    assert not cap.at(logging.WARNING), f"正常 surface 不该告警：{cap.at(logging.WARNING)}"


def case_hook_surface_empty_fails_closed(handler: Any, patch: _Patcher, cap: _LogCapture) -> None:
    """内核契约："" = 不在任何会话内。必须 fail-closed + 首错 WARNING，不许静默静音。

    二轮复核 ②：空 surface 曾被当成"探测成功"退回 payload，缺 policy 时表现成静音且无日志。
    """
    import gateway.session_policy as policy_mod

    _patch_session_env(patch, dict(_EMPTY_ENV))
    _clear_policy(patch)
    calls: list[tuple[str, Any]] = []
    patch.setattr(handler, "_send", lambda title, body: calls.append((title, body)))
    assert handler._hook_surface("local") == "", "空 surface 必须 fail-closed 返回空串（不能退回 payload）"
    assert handler._hook_surface("cli") == "", "空 surface 必须 fail-closed 返回空串（不能退回 payload）"
    warnings = cap.at(logging.WARNING)
    assert len(warnings) == 1, f"连续空 surface 只应有一条 WARNING，实得 {warnings}"
    assert "not a client surface" in warnings[0] and "''" in warnings[0]
    assert sum("surface unavailable" in msg for msg in cap.at(logging.DEBUG)) == 1
    handler.on_human_input_request(kind="approval", prompt="p", platform="local")
    assert calls == [], "空 surface 必须 fail-closed（静音），不能拿 payload platform 顶上"

    _patch_policy(patch, source="cli")   # 恢复：告警重新武装
    assert handler._hook_surface("local") == policy_mod.SURFACES["cli"]
    _clear_policy(patch)
    assert handler._hook_surface("local") == ""
    assert len(cap.at(logging.WARNING)) == 2, "surface 恢复后再失效必须重新 WARNING"


def case_hook_surface_routing_label_fails_closed(handler: Any, patch: _Patcher, cap: _LogCapture) -> None:
    """没有 policy 时内核退回 HERMES_SESSION_PLATFORM（本地传输 = `local`）：不是 surface；
    `unknown` 是内核的记账占位。两者都必须 fail-closed。

    payload 也是 `local`，拿它顶上就是"缺 policy → 静默静音且日志无痕"。
    """
    import hermes_cli.plugin_session as plugin_session

    _clear_policy(patch)
    calls: list[tuple[str, Any]] = []
    patch.setattr(handler, "_send", lambda title, body: calls.append((title, body)))
    for label in ("local", "unknown"):
        handler._surface_warned = False          # 每种标签单独验证"首错 WARNING 只一条"
        _patch_session_env(patch, {**_EMPTY_ENV, "HERMES_SESSION_PLATFORM": label})
        assert plugin_session.session_surface() == label, f"内核没有 policy 时的退回行为变了：{label}"
        calls.clear()
        before = len(cap.at(logging.WARNING))
        assert handler._hook_surface("local") == "", f"路由标签 {label!r} 必须 fail-closed 返回空串"
        warnings = cap.at(logging.WARNING)
        assert len(warnings) == before + 1 and f"'{label}'" in warnings[-1], f"{label}: 实得 {warnings}"
        handler.on_human_input_request(kind="approval", prompt="p", platform="local")
        assert calls == []


def case_hook_surface_error_falls_back(handler: Any, patch: _Patcher, cap: _LogCapture) -> None:
    """surface 探测抛异常（内核模块缺失/旧内核）：唯一允许信任 payload 的分支，且首错 WARNING、
    连续失败 DEBUG、恢复后重新武装。"""
    def _boom() -> str:
        raise RuntimeError("plugin-session unavailable")

    handler.bind_surface_probe(_boom)
    try:
        for _ in range(3):
            assert handler._hook_surface("local") == "local"
        warnings = cap.at(logging.WARNING)
        assert len(warnings) == 1, f"连续探测失败只应有一条 WARNING，实得 {warnings}"
        assert "surface probe failed" in warnings[0]
        assert sum("surface unavailable" in msg for msg in cap.at(logging.DEBUG)) == 2
        handler.bind_surface_probe(lambda: "cli")
        assert handler._hook_surface("local") == "cli"   # 恢复：重新武装
        handler.bind_surface_probe(_boom)
        assert handler._hook_surface("local") == "local"
        assert len(cap.at(logging.WARNING)) == 2, "surface 恢复后再坏掉必须重新 WARNING"
    finally:
        handler.bind_surface_probe(None)


def case_hook_surface_missing_module_falls_back(handler: Any, patch: _Patcher, cap: _LogCapture) -> None:
    """未注入 ctx 探针且内核模块 import 不了（旧内核/裁剪安装）：退回 payload 并告警。"""
    saved = sys.modules.get("hermes_cli.plugin_session")
    # 空模块 = 没有 session_surface 属性：`from ... import session_surface` 抛 ImportError，
    # 等价于旧内核/裁剪安装，但仍是合法 ModuleType（不放 None 进 sys.modules）。
    sys.modules["hermes_cli.plugin_session"] = types.ModuleType("hermes_cli.plugin_session")
    try:
        assert handler._surface_probe is None
        assert handler._hook_surface("cli") == "cli"
    finally:
        if saved is None:
            sys.modules.pop("hermes_cli.plugin_session", None)
        else:
            sys.modules["hermes_cli.plugin_session"] = saved
    warnings = cap.at(logging.WARNING)
    assert len(warnings) == 1 and "surface probe failed" in warnings[0]


def case_register_binds_ctx_surface(handler: Any, patch: _Patcher, cap: _LogCapture) -> None:
    """注册期把 ctx.session_surface 交给 handler：内核文档口径里插件读 surface 的正式入口，
    handler 不得只直连模块级函数（二轮复核 ⑤）。

    当前内核 `_cli_ref` 无赋值点、ctx 版本与模块级等价，所以本用例锁的是"注入确实发生且优先"
    这条接线：ctx 说 cli 时，payload=local 的等人事件必须能弹。
    """
    _patch_session_env(patch, {**_EMPTY_ENV, "HERMES_SESSION_PLATFORM": "local"})
    _clear_policy(patch)
    plugin = _load_module("toast_notify_plugin", "__init__.py")
    registered: dict[str, Callable[..., Any]] = {}

    class _Ctx:
        def session_surface(self) -> str:
            return "cli"

        def register_hook(self, name: str, callback: Callable[..., Any]) -> None:
            registered[name] = callback

    plugin.register(_Ctx())
    assert set(registered) == {"post_llm_call", "on_human_input_request"}
    callback: Any = registered["on_human_input_request"]
    globals_ = callback.__globals__
    assert globals_["_surface_probe"] is not None, "register 没有把 ctx.session_surface 注入 handler"
    calls: list[tuple[str, Any]] = []
    globals_["_send"] = lambda title, body: calls.append((title, body))
    callback(kind="approval", prompt="p", platform="local")
    assert calls == [("Hermes 等待审批", "p")]


# 3. post_llm_call 投递路径
def case_post_llm_call_skips_non_local(handler: Any, patch: _Patcher, cap: _LogCapture) -> None:
    _patch_session_env(patch, {**_EMPTY_ENV, "HERMES_SESSION_PLATFORM": "telegram"})
    _clear_policy(patch)
    calls: list[tuple[str, str, Any]] = []
    patch.setattr(handler, "_send", lambda title, body: calls.append(("async", title, body)))
    patch.setattr(handler, "_deliver", lambda title, body: calls.append(("sync", title, body)))
    assert handler.on_post_llm_call(platform="telegram", assistant_response="x") is None
    assert calls == []
    assert "skip reply toast" in cap.text


def case_post_llm_call_cli_is_async(handler: Any, patch: _Patcher, cap: _LogCapture) -> None:
    _patch_session_env(patch, dict(_EMPTY_ENV))
    _patch_policy(patch, source="cli")
    calls: list[tuple[str, str, Any]] = []
    patch.setattr(handler, "_send", lambda title, body: calls.append(("async", title, body)))
    patch.setattr(handler, "_deliver", lambda title, body: calls.append(("sync", title, body)))
    handler.on_post_llm_call(platform="cli", assistant_response="done")
    assert calls == [("async", "Hermes 回复完成", "done")]


def case_post_llm_call_oneshot_is_sync(handler: Any, patch: _Patcher, cap: _LogCapture) -> None:
    _patch_session_env(patch, {**_EMPTY_ENV, "HERMES_SINGLE_QUERY_SESSION": "1"})
    _patch_policy(patch, source="oneshot")
    calls: list[tuple[str, str, Any]] = []
    patch.setattr(handler, "_send", lambda title, body: calls.append(("async", title, body)))
    patch.setattr(handler, "_deliver", lambda title, body: calls.append(("sync", title, body)))
    handler.on_post_llm_call(platform="cli", assistant_response="done")
    # 必须同步投递：one-shot 的守护线程活不到进程退出
    assert calls == [("sync", "Hermes 回复完成", "done")]


# 4. on_human_input_request 覆盖面与标题
def case_human_input_titles(handler: Any, patch: _Patcher, cap: _LogCapture) -> None:
    _patch_session_env(patch, dict(_EMPTY_ENV))
    _patch_policy(patch, source="cli")
    calls: list[tuple[str, Any]] = []
    patch.setattr(handler, "_send", lambda title, body: calls.append((title, body)))
    for kind, prompt in (("approval", "rm -rf /"), ("clarify", "which one?"),
                         ("sudo", "***"), ("future-kind", "?")):
        handler.on_human_input_request(kind=kind, prompt=prompt, platform="local")
    assert calls == [
        ("Hermes 等待审批", "rm -rf /"),
        ("Hermes 等待回答", "which one?"),
        ("Hermes 需要密码", "***"),
        ("Hermes 等待输入", "?"),
    ]
    # gateway 消息会话：policy 不属于它，surface=telegram（真内核退回），人不在本机终端前
    _clear_policy(patch)
    _patch_session_env(patch, {**_EMPTY_ENV, "HERMES_SESSION_PLATFORM": "telegram"})
    calls.clear()
    handler.on_human_input_request(kind="approval", prompt="x", platform="telegram")
    assert calls == []


def case_human_input_oneshot_is_silent(handler: Any, patch: _Patcher, cap: _LogCapture) -> None:
    """one-shot / finite 回合没人能回答（clarify undelivered、审批 no-user）：不发等人通知。"""
    from gateway.session_finite import finite_turn_scope

    _patch_session_env(patch, {**_EMPTY_ENV, "HERMES_SINGLE_QUERY_SESSION": "1"})
    _patch_policy(patch, source="oneshot")
    sent: list[tuple[str, Any]] = []
    delivered: list[tuple[str, Any]] = []
    patch.setattr(handler, "_send", lambda title, body: sent.append((title, body)))
    patch.setattr(handler, "_deliver", lambda title, body: delivered.append((title, body)))
    handler.on_human_input_request(kind="clarify", prompt="p", platform="cli")
    assert sent == [] and delivered == []
    assert "skip input toast" in cap.text
    with finite_turn_scope(True):
        handler.on_human_input_request(kind="approval", prompt="p", platform="cli")
    assert sent == [] and delivered == []


def case_subagent_never_upgraded(handler: Any, patch: _Patcher, cap: _LogCapture) -> None:
    """防御分支：委派出来的孩子不对人说话。

    payload platform="subagent" 只会出现在 post_llm_call（`agent.platform`）；
    on_human_input_request 的 payload 来自 HERMES_SESSION_SOURCE，到不了这里。所以这里直接锁
    `_hook_surface` 的防御语义，不再拿"生产不会出现的入参"当整条 hook 的用例。
    """
    _patch_session_env(patch, dict(_EMPTY_ENV))
    _patch_policy(patch, source="cli")
    assert handler._hook_surface("subagent") == "subagent"
    assert handler._toast_mode("subagent") == ""


# 5. 失败告警生命周期
def case_failure_warning_rearms_after_success(handler: Any, patch: _Patcher, cap: _LogCapture) -> None:
    handler._consecutive_failures = 0
    handler._warned = False
    handler._record_failure(RuntimeError("boom"))
    handler._record_failure(RuntimeError("boom"))
    warnings = cap.at(logging.WARNING)
    assert len(warnings) == 1, f"同一故障连续期只应有一条 WARNING，实得 {warnings}"
    assert "delivery failed (1 consecutive)" in warnings[0]
    assert any("delivery failed again (2 consecutive)" in msg for msg in cap.at(logging.DEBUG))

    handler._record_success("Hermes 回复完成")
    assert handler._warned is False and handler._consecutive_failures == 0
    assert any("delivery recovered after 2 consecutive" in msg for msg in cap.at(logging.INFO))

    handler._record_failure(RuntimeError("boom again"))
    warnings = cap.at(logging.WARNING)
    assert len(warnings) == 2, "成功一次后必须重新武装告警"
    assert "delivery failed (1 consecutive)" in warnings[1]


def case_deliver_logs_success_and_failure(handler: Any, patch: _Patcher, cap: _LogCapture) -> None:
    """_deliver 真实分支：成功/失败都能在日志里区分，计数随失败增长。"""
    delivered: list[Any] = []
    state = {"fail": False}

    class FakeToast:
        def __init__(self, text_fields: Any, duration: Any) -> None:
            self.text_fields = text_fields
            self.duration = duration

    class FakeToaster:
        def show_toast(self, toast: FakeToast) -> None:
            if state["fail"]:
                raise OSError("notification platform unavailable")
            delivered.append(toast.text_fields)

    mod = types.ModuleType("windows_toasts")
    mod.__dict__["Toast"] = FakeToast
    mod.__dict__["ToastDuration"] = types.SimpleNamespace(Long="long")
    mod.__dict__["WindowsToaster"] = FakeToaster
    patch.setattr(handler, "_get_toaster", lambda: FakeToaster())
    patch.setattr(handler, "_consecutive_failures", 0)
    patch.setattr(handler, "_warned", False)
    saved = sys.modules.get("windows_toasts")
    sys.modules["windows_toasts"] = mod
    try:
        handler._deliver("t", "b")
        assert delivered == [["t", "b"]]
        assert any("delivered 't'" in msg for msg in cap.at(logging.DEBUG))
        state["fail"] = True
        handler._deliver("t", "b")
        handler._deliver("t", "b")
    finally:
        if saved is None:
            sys.modules.pop("windows_toasts", None)
        else:
            sys.modules["windows_toasts"] = saved
    assert handler._consecutive_failures == 2
    assert any("delivery failed (1 consecutive)" in msg for msg in cap.at(logging.WARNING))
    assert any("delivery failed again (2 consecutive)" in msg for msg in cap.at(logging.DEBUG))


CASES: list[tuple[str, Callable[[Any, _Patcher, _LogCapture], None]]] = [
    ("来源：真 platform 词表（cli→async / -q→sync / cron·telegram·desktop·subagent 不弹）",
     case_toast_mode_platform_vocabulary),
    ("来源：launch policy 的 source 挡掉 platform=cli 的 tool/cron/kanban",
     case_policy_source_gates_hidden_cli_forms),
    ("来源：真 finite_turn_scope 下 cli→sync、消息/desktop 静音、kanban 压过 finite",
     case_toast_mode_finite_gateway_turn),
    ("来源：判据探测失败 → 跳过且不外抛", case_toast_mode_probe_failure_skips),
    ("来源：判据探测失败首错 WARNING，恢复后再坏重新告警", case_probe_failure_warns_once_and_rearms),
    ("surface：内核 policy.platform 契约（cli 标签派生自 SURFACES）", case_session_surface_kernel_contract),
    ("surface：空串 fail-closed + 首错 WARNING + 恢复后重新武装", case_hook_surface_empty_fails_closed),
    ("surface：无 policy 时的 `local` 路由标签 fail-closed", case_hook_surface_routing_label_fails_closed),
    ("surface：探测异常退回 payload 且首错 WARNING、恢复后重新武装", case_hook_surface_error_falls_back),
    ("surface：内核模块缺失退回 payload 且告警", case_hook_surface_missing_module_falls_back),
    ("surface：register 注入 ctx.session_surface（经典 CLI 判 cli）", case_register_binds_ctx_surface),
    ("回复：非本地来源零投递", case_post_llm_call_skips_non_local),
    ("回复：交互式 CLI 异步投递", case_post_llm_call_cli_is_async),
    ("回复：one-shot 同步投递（活过进程退出）", case_post_llm_call_oneshot_is_sync),
    ("等人：approval/clarify/sudo/未知 kind 标题 + 消息会话零投递", case_human_input_titles),
    ("等人：one-shot/finite 无人可答 → 不发通知", case_human_input_oneshot_is_silent),
    ("等人：subagent 防御分支不被 surface 升级", case_subagent_never_upgraded),
    ("失败日志：首错 WARNING、连续失败 DEBUG、成功复位后再失败重新 WARNING",
     case_failure_warning_rearms_after_success),
    ("失败日志：_deliver 成功/失败可区分且连续计数", case_deliver_logs_success_and_failure),
]


def main() -> int:
    handler = _load_module("toast_notify_handler", "handler.py")

    failures = 0
    for title, fn in CASES:
        handler._consecutive_failures = 0
        handler._warned = False
        handler._probe_warned = False
        handler._surface_warned = False
        handler.bind_surface_probe(None)
        patch = _Patcher()
        try:
            with _LogCapture(handler) as cap:
                fn(handler, patch, cap)
        except AssertionError as exc:
            failures += 1
            print(f"[FAIL] {title}: {exc}")
        except Exception as exc:  # noqa: BLE001 - 测试脚本把任何异常算失败
            failures += 1
            print(f"[FAIL] {title}: 意外异常 {type(exc).__name__}: {exc}")
        else:
            print(f"[PASS] {title}")
        finally:
            patch.undo()

    passed = len(CASES) - failures
    print(f"\n结论: {passed}/{len(CASES)} 通过" + ("" if failures == 0 else f"，{failures} 条失败，必须排查！"))
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
