"""time-tick：按时间门槛向当前轮用户消息注入一行"当前时刻"。

需求与设计：``hermes-plugins/docs/time-tick/{requirement,design}.md``。

- 只挂 ``pre_llm_call``：返回 ``{"context": line}`` 由宿主追加到**本轮**用户消息，
  绝不改写任何历史消息，绝不进 system prompt。
- 注入门槛：宿主上报首轮（``is_first_turn``；``/retry``、``/undo`` 截空历史后宿主会
  重新上报）、本会话在本进程内没有记录（覆盖进程重启后的第一轮）、或距上次注入
  ≥ ``INTERVAL_SECONDS``；判定与写状态在同一把锁内完成。
- 状态只在进程内（``time.monotonic()``），不写盘、不持久化，重启清零属预期。
- 零外部依赖：时间源优先宿主 ``hermes_time.now``（跟随 HERMES_TIMEZONE），该模块
  不存在或导入失败时降级为 ``datetime.now().astimezone()``。
- 整段回调 fail-open：任何异常只记 WARNING 并返回 ``None``，绝不影响宿主推理。
"""

from __future__ import annotations

import logging
import threading
import time
from datetime import datetime
from typing import Any, Callable

_hermes_now: Callable[[], datetime] | None
try:  # 宿主提供 hermes_time 时跟随其配置时区；缺模块/导入失败均降级
    from hermes_time import now as _hermes_now  # type: ignore
except Exception:
    _hermes_now = None

logger = logging.getLogger(__name__)

#: 注入间隔（秒），写死在代码里，不引入配置项。
INTERVAL_SECONDS = 15 * 60

#: ``session_id`` 为空/None 时使用的固定键，避免污染其他会话的状态。
NOSESSION_KEY = "__nosession__"

#: 硬编码英文星期缩写：``%a`` 在中文 locale 下会输出非 ASCII，禁止使用。
_WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")

#: session key -> 上次注入时的 ``time.monotonic()``。进程内状态，不落盘。
_last: dict[str, float] = {}
_lock = threading.Lock()


def _session_key(session_id: str | None) -> str:
    """session_id → 状态键；空/None 退化为固定键。"""
    if not session_id:
        return NOSESSION_KEY
    return str(session_id)


def _now() -> datetime:
    """当前时刻：优先宿主 ``hermes_time.now``（tz-aware），否则系统本地时区。"""
    if _hermes_now is not None:
        return _hermes_now()
    return datetime.now().astimezone()


def render_line(dt: datetime) -> str:
    """纯函数：datetime → 注入行。不读全局时钟，同一分钟内逐字节一致（FR6）。"""
    if dt.tzinfo is None:  # naive 按系统本地时区解释，避免 %z 为空被误标成 UTC+00:00
        dt = dt.astimezone()
    raw_offset = dt.strftime("%z") or "+0000"  # 形如 +0800 / -0500
    utc_offset = f"UTC{raw_offset[:3]}:{raw_offset[3:5]}"
    stamp = dt.strftime("%Y-%m-%d %H:%M")
    # 话术：方括号内标 system，表明这是系统注入的事实，不是用户消息，也不是需要回应的指令。
    return f"[system: time-tick] {stamp} {_WEEKDAYS[dt.weekday()]} {utc_offset}"


def should_inject(session_id: str | None, is_first_turn: bool, now_mono: float) -> bool:
    """纯判定：本会话这一轮是否应注入。不写状态（写状态由调用方在锁内完成）。

    - ``last is None`` → 注入（FR3：覆盖插件重启、进程恢复等无记录场景）。
    - ``bool(is_first_turn)`` → 注入（FR1）。宿主把 ``is_first_turn`` 定义为「本轮
      开始前会话历史为空」，而 ``/retry``、``/undo`` 会在同一 ``session_id`` 下把历史
      截短甚至截空，宿主随后重新上报首轮；插件侧状态不随之清理，因此这里必须无视
      冷却期，否则重试/回退后的新首轮拿不到时间行。
    - 否则仅在距上次注入 ≥ ``INTERVAL_SECONDS`` 时注入（FR2）。
    """
    last = _last.get(_session_key(session_id))
    if last is None:
        return True
    if bool(is_first_turn):
        return True
    return (now_mono - last) >= INTERVAL_SECONDS


def reset_state() -> None:
    """清空进程内状态（测试用；生产没有重置入口，重启即清零）。"""
    with _lock:
        _last.clear()


def on_pre_llm_call(**kwargs: Any) -> dict[str, str] | None:
    """``pre_llm_call`` 回调：需要注入时返回 ``{"context": line}``，否则 ``None``。"""
    try:
        session_id: str | None = kwargs.get("session_id")
        is_first_turn = bool(kwargs.get("is_first_turn"))
        key = _session_key(session_id)
        logger.info(
            "time-tick: 进入 pre_llm_call — session=%r, is_first_turn=%r", key, is_first_turn
        )
        if key == NOSESSION_KEY:
            logger.debug(
                "time-tick: session_id 为空（%r），使用固定键 %r 做会话隔离",
                session_id,
                NOSESSION_KEY,
            )

        now_mono = time.monotonic()
        with _lock:
            last = _last.get(key)
            if not should_inject(session_id, is_first_turn, now_mono):
                logger.debug(
                    "time-tick: 跳过注入 — session=%r 仍在冷却中"
                    "（elapsed=%.1fs < INTERVAL_SECONDS=%ds）",
                    key,
                    now_mono - last if last is not None else 0.0,
                    INTERVAL_SECONDS,
                )
                logger.info("time-tick: 离开 pre_llm_call — session=%r 未注入", key)
                return None
            reason = (
                "first-turn"
                if is_first_turn
                else ("no-record" if last is None else "interval")
            )
            line = render_line(_now())
            _last[key] = now_mono

        logger.info(
            "time-tick: 离开 pre_llm_call — session=%r 已注入（%s）", key, reason
        )
        return {"context": line}
    except Exception as exc:
        logger.warning("time-tick: 回调异常，本轮不注入（fail-open）— %s", exc)
        return None
