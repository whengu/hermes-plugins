# time-tick 设计定稿

## 1. Hook 选型

**只用 `pre_llm_call`**（官方文档公开的注入 hook）。

- 每轮用户消息触发一次，签名含 `session_id`、`is_first_turn`、`user_message`、`conversation_history`、`model`、`platform`，并必须接受 `**kwargs`。
- 返回值语义：`None` = 不注入；`{"context": "..."}` = 注入到当前轮 user 消息。
- 证据：`agent/turn_context.py:916` 注释 "their context is injected into the user message (never the system prompt)"；`agent/turn_context.py:932` 传入 `is_first_turn=(not bool(conversation_history))`。

**投递路径（插件不做任何判断）**：字符串消息由宿主写入 `api_content` 侧车（`compose_user_api_content`，`agent/turn_context.py:126`），发送时才由 `substitute_api_content` 替换进 `content`；多模态 list 消息由宿主作为 durable text part 追加。插件只返回字符串，两种情况都由宿主处理，插件零分支。

## 2. 状态模型

```python
_last: dict[str, float] = {}          # session_id -> time.monotonic()
_lock = threading.Lock()
```

- 键：`session_id`，缺省（None）时退化为固定键 `"__nosession__"`，避免全局共享状态。
- 值：`time.monotonic()`，不受系统时钟回拨影响。
- 进程内，不落盘；重启清零，由 FR3（`last is None` 即注入）自然处理。

## 3. 判定逻辑

```python
now_mono = time.monotonic()
last = _last.get(key)
inject = bool(is_first_turn) or last is None or (now_mono - last) >= _INTERVAL_SECONDS
if inject:
    _last[key] = now_mono
```

在锁内完成"判定 + 写状态"，避免并发重复注入。

`is_first_turn` 不限于会话开头：宿主按「本轮开始前会话历史为空」上报（`agent/turn_context.py:932`），`/retry`、`/undo` 会在同一 `session_id` 下截空历史并让宿主重新上报首轮，因此该分支优先于冷却判定。

## 4. 注入内容格式

```
[system: time-tick] 2026-12-01 15:20 Mon UTC+08:00
```

- 全 ASCII；星期用硬编码 `("Mon","Tue","Wed","Thu","Fri","Sat","Sun")[dt.weekday()]`，不用 `%a`（locale 在中文 Windows 上会产出非 ASCII）。
- 时间只到分钟：同一分钟内的所有请求逐字节一致（FR6）。
- UTC 偏移由 `%z` 得到 `+0800`，格式化为 `UTC+08:00`。
- 方括号内 `system:` 表明这是系统注入的事实，不是用户消息、也无需回应；行内不再堆说明书，也不占 system prompt。

## 5. 时间源

```python
try:
    from hermes_time import now as _hermes_now      # 跟随 HERMES_TIMEZONE / config.yaml timezone
except Exception:
    _hermes_now = None

def _now():
    return _hermes_now() if _hermes_now is not None else datetime.now().astimezone()
```

## 6. 失败策略

- 整个回调体用 `try/except Exception` 包裹，异常时 `logger.warning` 并返回 `None`（fail-open，绝不影响宿主推理）。
- 只抓业务异常，hook 系统自身的兜底不重复处理。

## 7. 文件与接口契约

```
plugins/time-tick/
  plugin.yaml          # name/version/description/provides_hooks: [pre_llm_call]
  __init__.py          # def register(ctx): ctx.register_hook("pre_llm_call", handler.on_pre_llm_call)
  handler.py           # 全部逻辑 + 可测入口（纯函数 + 模块级状态）
  tests/test_handler.py
  README.md
```

为了可测性，handler 暴露：
- `reset_state()`：清空状态（测试用）。
- `render_line(now)`：纯函数，输入 datetime，输出注入字符串（A5/A6 直接调它）。
- `should_inject(session_id, is_first_turn, now_mono)`：纯判定，便于用假时钟测试。

## 8. 测试计划

pytest，5 组：
1. 首轮（含 `/retry`、`/undo` 后重新上报）/ 冷却 / 到期 三态（A1–A3），用注入的假 clock。
2. 会话隔离（A4）。
3. 确定性 + 格式正则（A5/A6）。
4. 时区降级（A7）：monkeypatch 掉 `hermes_time`。
5. 异常安全：传入畸形参数（session_id 为 None、is_first_turn 为字符串）不抛异常，返回合法值。

## 9. 明确不做的（与需求非目标一致）

轮次门槛、配置项、斜杠命令、pre_api_request、多模态分支、持久化冷却、任务级重置。

## 10. 风险

| 风险 | 影响 | 处置 |
|---|---|---|
| `is_first_turn` 在压缩/恢复后为 False | 少注入一次 | FR3 兜底（`last is None`） |
| `api_content` 随新行持久化 | 该行留下时间戳 | 属宿主设计；15 分钟间隔限制频率 |
| 插件名与官方目录 `live-time` 冲突 | 装不上/覆盖 | 本插件名 `time-tick`，无冲突 |
| 不热加载 | 改代码需新会话生效 | README 写明 |
