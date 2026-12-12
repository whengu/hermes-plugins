# ════════════════════════════════════════════════════════════════════════════
# 【改动须知】本文件的可编辑源 = 本仓库 plugins/toast-notify/handler.py（git 管理）。
#   D:\myagent\.hermes\plugins\toast-notify\ 与 profiles\<name>\plugins\toast-notify\
#   是部署流程复制出来的只读副本：在部署目录手改，下次部署就被静默覆盖。
# 流程：改源 → python selfcheck.py toast-notify → python test_handler.py 全绿 → 按 README 复制。
# ════════════════════════════════════════════════════════════════════════════
"""toast-notify handler：Windows 桌面通知（windows-toasts / WinRT，进程内直发）。

API 依据（Context7 官方文档 windows-toasts 1.3.1）+ 独立评审意见修正：
- 单例 toaster + Lock 双检（评审 F2：post_llm_call 每回合在新 worker 线程上跑，
  per-thread 缓存永不命中且 ident 复用会交叉污染，故不做线程局部缓存）；
- 投递默认放专用 daemon 短线程（评审 F3：on_human_input_request 在阻塞 prompt 出现前
  于调用方线程同步执行，WinRT 首帧初始化绝不允许挂住审批 UI），回调本身毫秒级返回。
  例外是 one-shot：in-process `hermes chat -q` 回合结束即进程退出、gateway 受理的 finite
  回合之后也没有下一回合，守护线程都不保证活到 `show_toast` 完成，故在 post_llm_call 的
  worker 线程内同步投递（评审 M1）；
- 失败静默但可观测（评审 M2）：连续失败计数，首条 WARNING 带 traceback，之后同类失败
  降到 DEBUG，任意一次成功即复位告警 —— 一次瞬时故障不会把后续真实故障永久消音。

会话来源判据（评审 M1）：不再用 `platform == "cli"` 判断"人是否在终端前"——内核把
kanban worker 与 gateway 受理的 one-shot 也写成 platform="cli"。这里统一走内核词表
`agent.session_source.session_source_for()`（读 HERMES_SESSION_SOURCE /
HERMES_SINGLE_QUERY_SESSION）与 `gateway.session_finite.finite_turn_required()`，
只认 `cli` 与 `oneshot` 两种本地来源；kanban、gateway 消息会话、subagent、cron、tui/
desktop/acp 一律不弹。gateway 受理的 finite 回合（`hermes -z` / `--oneshot` / 非 TTY
的 `-q` / stream-json）与 one-shot 同义：cli surface 同步投递，其余 surface 静音。

来源判据的第二道：`tool` 的 launch policy 是 platform="cli"（`gateway/session_policy.SURFACES`），
而 `gateway/run.py:_set_session_env` 只绑定 platform、不绑定 HERMES_SESSION_SOURCE，所以
`hermes chat --source tool` 的 hook payload 与普通 CLI 完全一样，光看 `agent.session_source`
分不出。kanban 的 policy 同样是 platform="cli"（`gateway/session_kanban.py`），cron 的 payload
则是 "cron"。插件改读冻结 launch policy 的 `source`（`gateway.session_policy.active_policy()`，
本地会话每个 turn 都在 scope 内），一次覆盖这三类；仍分不出的只剩"既无 policy 又无 source
环境变量"的调用（库内嵌调用 / 未绑定会话的线程），此时按 fail-closed 静音——不猜。

surface 判据同理 fail-closed：`plugin_session.session_surface()` 只在有 turn policy 时返回
客户端 surface；没有 policy 时退回 `HERMES_SESSION_PLATFORM`（本地传输即 `local`），或者
干脆返回空串（不在任何会话内）。`local`/空串都不是客户端 surface，一律当"判据不可得"处理
（静音 + 首错 WARNING），不许拿 hook payload 的传输层标签冒充 surface —— 否则缺 policy 时
表现成静默静音且日志无痕。

等人事件覆盖（评审 M3）：不再订阅 `pre_approval_request`（surface 白名单只覆盖 cli，
且同一弹窗会与真实 prompt 重复计数），改订阅 `on_human_input_request`——内核在所有
"本地阻塞等人"的 prompt 之前统一发一次（危险命令审批 / MCP elicitation / MCP 信任 /
浏览器钱包付款 / clarify / sudo），prompt 已由内核 force-redact；并行审批合并
（coalesced）的跟随者不产生新 prompt，因此天然只有一条通知（评审 LOW-7）。

等人通知的 surface 判据不能用 hook payload 的 `platform`：gateway 把它绑成传输层标签
（classic CLI 也是 `local`），必须经 `plugin_session.session_surface()` 取客户端 surface
（cli/tui/desktop），否则交互式 CLI 的审批/密码通知会全部静音。且只对交互式 CLI 发：
one-shot / finite 回合没人能回答（clarify 直接 undelivered、审批按 no-user 处理），
弹"等待输入"只会误导。

用户裁定（2026-09-22）：通知正文**原样输出**，不做脱敏、不做 Bidi/零宽清洗——
仅保留让 toast 能正常渲染的最小处理（换行折叠、控制符剔除、截断）。

设计约束（不变）：纯观察者（返回值恒 None）；无子进程、无 shell；通知失败不拖垮回合。
"""

import importlib
import logging
import threading

from agent.session_source import ONESHOT_SOURCE, session_source_for

logger = logging.getLogger(__name__)

_CLEAN_MAX = 160
_TITLE_MAX = 60

_TITLE_DONE = "Hermes 回复完成"
_INPUT_TITLES = {
    "approval": "Hermes 等待审批",
    "clarify": "Hermes 等待回答",
    "sudo": "Hermes 需要密码",
}
_INPUT_TITLE_DEFAULT = "Hermes 等待输入"

_lock = threading.Lock()
_toaster = None

# `plugin_session.session_surface()` 里不构成客户端 surface 的返回值：
# "" = 不在任何会话内；`local` / `unknown` = 路由标签与记账占位（gateway.session_policy._NOT_A_SURFACE），
# 本地传输的 HERMES_SESSION_PLATFORM 就是 `local`。两者都按"判据不可得"处理。
_NOT_A_SURFACE = frozenset({"", "local", "unknown"})

_stats_lock = threading.Lock()
_consecutive_failures = 0
_warned = False
_probe_warned = False
_surface_warned = False

# 注册期由 __init__.py 注入 `ctx.session_surface`（内核给插件读 surface 的正式入口）。
_surface_probe = None


def bind_surface_probe(probe):
    """注册期注入 `ctx.session_surface`：内核文档口径里插件读 surface 的正式入口。

    与模块级 `plugin_session.session_surface()` 的差别只在经典 CLI 进程本身（`_cli_ref` 存在时
    ctx 版本返回 `cli`，模块级版本在那里既无 turn policy 也无 HERMES_SESSION_PLATFORM，只能返回
    空）。当前内核 `_cli_ref` 只有 None 初始化、没有赋值点（hook 都在 gateway/worker 里跑），
    所以两者等价；注入是为内核恢复该路径时仍然正确。未注入时（测试直接加载 handler，或旧内核
    没有该方法）退回模块级函数。
    """
    global _surface_probe
    _surface_probe = probe


def _record_failure(exc):
    """连续失败计数 + 首错 WARNING；成功后由 _record_success 复位告警。"""
    global _consecutive_failures, _warned
    with _stats_lock:
        _consecutive_failures += 1
        count = _consecutive_failures
        first = not _warned
        _warned = True
    if first:
        logger.warning(
            "toast-notify: delivery failed (%d consecutive); later failures log at DEBUG "
            "until one delivery succeeds",
            count, exc_info=exc,
        )
    elif count % 100 == 0:
        # 长期故障的周期性锚点：只看 WARNING 也能知道它还在失败，而不是"已经修好"。
        logger.warning("toast-notify: delivery still failing (%d consecutive): %s", count, exc)
    else:
        logger.debug("toast-notify: delivery failed again (%d consecutive): %s", count, exc)


def _record_success(title):
    """成功路径日志 + 重新武装告警（下一次失败仍会 WARNING）。"""
    global _consecutive_failures, _warned
    with _stats_lock:
        recovered = _consecutive_failures
        _consecutive_failures = 0
        _warned = False
    if recovered:
        logger.info("toast-notify: delivery recovered after %d consecutive failure(s): %s",
                    recovered, title)
    else:
        logger.debug("toast-notify: delivered %r", title)


def _clean(text, limit):
    """最小处理：换行折叠 + 剔除 C0 控制符 + 截断（保证 toast 可渲染），其余原样。"""
    text = str(text or "")[: limit * 4].replace("\r", " ").replace("\n", " ")
    text = "".join(ch for ch in text if ch >= " " and ch != "\x7f").strip()
    if len(text) > limit:
        text = text[: limit - 1] + "…"
    return text or "（无内容）"


def _get_toaster():
    global _toaster
    with _lock:
        if _toaster is None:
            # windows_toasts 是可选运行时依赖（Hermes venv 未装），用字符串模块名
            # 动态加载避免静态检查的 unresolved-import；ImportError 由 _deliver
            # 的 try/except 捕获后静默降级（见 _record_failure），不在此处吞。
            _wt = importlib.import_module("windows_toasts")
            _toaster = getattr(_wt, "WindowsToaster")("Hermes Agent")
    return _toaster


def _deliver(title, body):
    try:
        _wt = importlib.import_module("windows_toasts")
        Toast = getattr(_wt, "Toast")
        ToastDuration = getattr(_wt, "ToastDuration")
        toast = Toast(
            text_fields=[_clean(title, _TITLE_MAX), _clean(body, _CLEAN_MAX)],
            duration=ToastDuration.Long,  # ~25s；默认 Short(~7s) 用户实测来不及看
        )
        _get_toaster().show_toast(toast)
    except Exception as exc:
        _record_failure(exc)
    else:
        _record_success(title)


def _send(title, body):
    """专用 daemon 短线程投递：调用方（含阻塞式 prompt 路径）立即返回（评审 F3）。"""
    try:
        threading.Thread(
            target=_deliver, args=(title, body), daemon=True, name="toast-notify-deliver"
        ).start()
    except Exception as exc:
        _record_failure(exc)  # 连线程都起不了（极端资源枯竭），同样静默降级


def _finite_turn_required():
    """网关受理的 finite turn 判据。延迟 import：gateway.session_finite 不是 stdlib-only
    叶子（它拉 hermes_state_runtime），没必要让插件加载期就背这份依赖。"""
    from gateway.session_finite import finite_turn_required

    return finite_turn_required()


def _note_probe(ok):
    """会话来源判据的探测结果：失败只告警一次（此后 DEBUG），恢复后重新武装。

    这条路径是 fail-closed 的（判据不可得就不弹），所以它一旦坏掉，表现是"插件彻底不出声"。
    与投递失败同样对待——首条 WARNING 必须让日志里能看见；不能只留 DEBUG 变成第二个静默失效点。
    """
    global _probe_warned
    with _stats_lock:
        first = not _probe_warned
        _probe_warned = not ok
    if ok:
        return
    if first:
        logger.warning(
            "toast-notify: session-source probe failed; every notification is skipped until it "
            "recovers (agent.session_source / gateway.session_finite)",
            exc_info=True,
        )
    else:
        logger.debug("toast-notify: session-source probe still failing; skipping", exc_info=True)


def _note_surface(failure="", detail=""):
    """`plugin_session` surface 探测结果：'' 正常；'error' 取不到；'unknown' 空串/路由标签。

    两种失败都是 fail-closed 的（判据不可得就不发），所以它们一旦发生，表现是"等人通知彻底
    静音"。与投递失败同样对待——首条 WARNING 必须让日志里看得见；恢复后重新武装。
    """
    global _surface_warned
    with _stats_lock:
        first = not _surface_warned
        _surface_warned = bool(failure)
    if not failure:
        return
    if not first:
        logger.debug("toast-notify: plugin-session surface unavailable (%s %r)", failure, detail)
        return
    if failure == "error":
        logger.warning(
            "toast-notify: plugin-session surface probe failed; falling back to hook platform, "
            "human-input toasts may be muted on gateway-run CLI turns",
            exc_info=True,
        )
    else:
        logger.warning(
            "toast-notify: plugin-session surface is %r (not a client surface); human-input toasts "
            "are muted until a session surface is bound",
            detail,
        )


def _read_surface():
    """读客户端 surface：优先注册期注入的 `ctx.session_surface`，否则模块级内核函数。"""
    probe = _surface_probe
    if probe is not None:
        return str(probe() or "").strip()
    from hermes_cli.plugin_session import session_surface

    return str(session_surface() or "").strip()


def _hook_surface(platform):
    """hook payload 的 platform 是传输层标签，不是客户端 surface。

    gateway 每个回合把 `HERMES_SESSION_PLATFORM` 绑成 `SessionSource.platform.value`（本地
    传输即 `local`），而插件要判的是 `cli`/`tui`/`desktop` 这类客户端 surface。内核给插件
    读 surface 的正式入口是 `plugin_session.session_surface()`（有 turn policy 时返回
    `policy.platform`，classic CLI 回合按 session policy 返回 `cli`）。

    内核契约里空串 = 不在任何会话内，`local`/`unknown` 是路由标签：两者都不是 surface。
    此时 fail-closed 返回 ""（静音 + 首错 WARNING），不拿 payload 的传输层标签顶上——
    否则"缺 policy"会伪装成"探测成功"，静默静音且日志无痕。只有探测**抛异常**时才退回
    payload（内核模块缺失的降级路径，另有一条 WARNING 说明可能误静音），且不让 hook 外抛。
    防御性例外：payload 声称 subagent 时不升级——委派出来的孩子不对人说话。
    """
    if platform == "subagent":
        return "subagent"
    try:
        surface = _read_surface()
    except Exception:  # surface 拿不到就退回 payload；不让 hook 外抛
        _note_surface("error")
        return platform
    if surface in _NOT_A_SURFACE:
        _note_surface("unknown", surface)
        return ""
    _note_surface()
    return surface


def _policy_source():
    """当前 turn 的冻结 launch policy 的创建标签（gateway 本地会话才有；否则 ""）。

    `_set_session_env` 只绑定 platform，`tool` / `cron` / `kanban` 都会被写成 "cli"，光靠
    `agent.session_source` 看不出"这不是人坐在终端前的会话"。冻结 policy 自己带着 source。
    读不到就返回 ""（退回环境变量判据），绝不让 hook 外抛。
    """
    try:
        from gateway.session_policy import active_policy

        policy = active_policy()
    except Exception:
        return ""
    return str(getattr(policy, "source", "") or "").strip()


def _toast_mode(platform):
    """本回合该怎么投递：'sync'（one-shot，回合结束即退出）、'async'（交互式本地 CLI）、
    ''（不是终端前的人的回合 —— 不通知）。

    判据只来自内核词表：platform 字符串本身无法区分人 / kanban worker / gateway one-shot。
    两道判据：①冻结 launch policy 的 source（能看见 platform="cli" 背后的 tool/cron/kanban）；
    ②`agent.session_source.session_source_for()` + `gateway.session_finite`。
    """
    if not platform or platform == "subagent":
        return ""
    try:
        finite = _finite_turn_required() is True
        source = session_source_for(platform)
        launched = _policy_source()
    except Exception:  # 判据不可得时宁可不弹，也不误弹；hook 绝不外抛
        _note_probe(False)
        return ""
    _note_probe(True)
    if launched and launched not in (ONESHOT_SOURCE, "cli"):
        # 有 policy 就说实话：tool（以及 gateway 路径下的 kanban）platform 被写成 "cli"、
        # cron 写成 "cron"、desktop 写成 "desktop"，都不算"人在终端前"，不能靠 platform 放行。
        logger.debug("toast-notify: skip, launch source %r is not a local human CLI", launched)
        return ""
    if source not in (ONESHOT_SOURCE, "cli"):
        return ""
    if finite:
        # gateway 受理的 finite 回合（hermes -z / --oneshot / 非 TTY 的 -q / stream-json）：
        # 与 in-process one-shot 同义——这一回合之后没有下一回合，人在 CLI 前等结果，
        # 所以按 one-shot 处理（同步投递完再放行）；非 cli surface 的 finite 回合仍静音。
        return "sync" if platform == "cli" else ""
    return "sync" if source == ONESHOT_SOURCE else "async"


def on_post_llm_call(*, platform=None, assistant_response=None, session_id="", **kwargs):
    """一轮回复完成（agent/turn_finalizer 每回合一次）。只覆盖本地 CLI / one-shot。"""
    mode = _toast_mode(platform)
    if not mode:
        logger.debug("toast-notify: skip reply toast (platform=%r)", platform)
        return None
    if mode == "sync":
        # one-shot 在 finalize_turn 返回后即退出；同步跑在 hook 的 bounded worker 上，
        # 让进程活到 show_toast 完成（评审 M1 / A-3）。
        _deliver(_TITLE_DONE, assistant_response)
    else:
        _send(_TITLE_DONE, assistant_response)
    return None


def on_human_input_request(*, kind=None, prompt="", platform=None, **kwargs):
    """本地阻塞式等人（审批 / MCP 征询与信任 / 钱包付款 / clarify / sudo）出现前触发。

    覆盖面比 pre_approval_request 完整，且一条真实 prompt 只发一次（coalesced 跟随者
    不产生 prompt，故不重复）。prompt 已由内核 force-redact，本插件原样输出。

    只对交互式本地 CLI 发（async）：one-shot / finite 回合（`hermes -z`、`chat -q`）没人
    能回答 —— clarify 回调直接返回 undelivered、审批按 no-user 处理，弹窗只会误导。
    """
    surface = _hook_surface(platform)
    if _toast_mode(surface) != "async":
        logger.debug(
            "toast-notify: skip input toast (kind=%r platform=%r surface=%r)", kind, platform, surface
        )
        return None
    title = _INPUT_TITLES.get(kind or "", _INPUT_TITLE_DEFAULT)
    _send(title, prompt)
    return None
