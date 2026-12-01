# time-tick 代码评审（code-001）

- 评审对象：`plugins/time-tick/`（冻结版本），对照 `docs/time-tick/requirement.md`、`docs/time-tick/design.md`、Hooks 官方文档与 `D:\Project\guwh\hermes-agent\` 只读源码。
- 评审方式：静态走读、调用链分析、宿主契约核查；未运行被审代码与测试。

## 结论

**打回（NOT_READY）** — 最高严重度 **MAJOR**。

## Findings

### F1 MAJOR — `is_first_turn` 被忽略，FR1「首轮必注入」在真实宿主路径上失效，且构成对需求的静默变更

**位置**

- `handler.py:70-81`：`should_inject()` 完全不使用 `is_first_turn`，仅按 `last is None` 或 `(now_mono - last) >= INTERVAL_SECONDS` 判定。
- `handler.py:109`：`on_pre_llm_call` 把 `is_first_turn` 传入 `should_inject`，但判定结果与之无关。
- `design.md:29`：设计公式明确为 `inject = bool(is_first_turn) or last is None or ...`。
- `requirement.md:22`：FR1「`is_first_turn` 为真时无条件注入一次」。

**判定依据**

1. 宿主对 `is_first_turn` 的定义不是「会话第一次启动」，而是「本轮开始前的会话历史为空」：
   - `agent/turn_context.py:932`：`is_first_turn=(not bool(conversation_history))`。
   - `pre_llm_call` 由 `build_turn_context` 每用户轮次触发一次（`agent/conversation_loop.py:1672` → `agent/turn_context.py:1362`）。
2. 存在真实的「同一 session、历史被清空、宿主重新上报首轮」路径：
   - `/retry`：`hermes_cli/cli_session_mixin.py:776-820`，`retry_last()` 把历史截断到该用户消息之前（首轮会话即为空），`_publish_truncated_history()`（同文件 `758-774`）把 `self.conversation_history` 直接置为该截断结果；session_id 不变。
   - `/undo`：`hermes_cli/cli_session_mixin.py:822-886`，`undo_last()` / `_rewind_to_user_ordinal()` 可把历史截到首条用户消息之前（即空），session_id 不变。
   - 下一轮 CLI 把该历史传入 `run_conversation`（`hermes_cli/cli_chat_turn_mixin.py:503-505`），宿主在 `agent/turn_context.py:932` 重新得到 `is_first_turn=True`。
3. 插件侧状态按 `session_id` 保存（`handler.py:45-49`、`41`）。首次注入时 `_last[session_id]` 已写入；`/retry`、`/undo` 不触发插件状态清理。因此在这两条路径后，`last is not None` 且通常距首次注入不足 15 分钟，`should_inject()` 返回 `False`，**重试/回退后的新首轮拿不到 `[time-tick]` 时间行**。
4. 作者的代码注释（`handler.py:72-76`）称「上下文压缩/进程恢复后可能再次上报首轮」，该说法与宿主代码不符：
   - 压缩后的历史包含摘要/保留消息，不是空列表；轮前压缩在 `_collect_pre_llm_call_context` 之后执行（`agent/turn_context.py:1362-1379`），本轮回传的 `conversation_history` 仍非空。
   - 进程恢复时插件进程内状态本来就为空，`last is None` 会经 FR3 注入，不需要 `is_first_turn` 兜底。
   - 真正会再次产生 `is_first_turn=True` 的是 `/retry`、`/undo` 这类历史截断路径，而作者的理由没有覆盖它们。
5. 该行为变更只写进了 `handler.py` docstring 与 README（`README.md:8`），`requirement.md` 的 FR1 与 `design.md:29` 的公式均未同步；这不是实现细节差异，而是对需求可观察行为的收窄 —— 构成对需求的静默变更。

**影响**

在首次注入后 15 分钟内对首轮消息执行 `/retry`，或 `/undo` 回到空历史，重试/回退后的「首轮」请求不含时间行；模型在新的空上下文中失去当前时刻，最长持续到距上次注入满 15 分钟。插件「首轮必注入」这一核心保证在该常见操作上不成立，属于明确的功能错误，而非仅文档不一致。

**严重度：MAJOR**

### F2 MINOR — A1 单测把「新首轮」当成「同一轮重复调用」，掩盖了 F1

**位置**

- `tests/test_handler.py:86-93`（`test_a1_first_turn_injects_exactly_once`）。

**判定依据**

宿主对每个用户轮次只调用 `pre_llm_call` 一次（`agent/conversation_loop.py:1672` → `agent/turn_context.py:1362`）。测试里连续两次以 `is_first_turn=True` 调用 `on_pre_llm_call`，在真实宿主中对应的是**两个历史为空的轮次**（例如 `/retry` 后的首轮），而不是同一轮的重复调用。测试断言第二次必须返回 `None`，即把「新首轮」编码成「应跳过」，这与 FR1 的字面要求相反，因此该测试无法发现 F1，只验证了实现收窄后的行为。

**严重度：MINOR**（测试有效性缺陷；单独存在时不足以打回，但它是 F1 被放行的直接原因之一）

## 已核对且未发现问题的点（简要）

- **Hook 契约与注入落点**：`pre_llm_call` 的 payload 含 `session_id`、`is_first_turn` 等字段（`agent/turn_context.py:925-937`）；`{"context": ...}` 经 `_collect_pre_llm_call_context`（`912-973`）汇入 `plugin_user_context`，只作用于当前轮用户消息：字符串走 `_stamp_api_content_sidecar`（`1098-1135`），多模态 list 走 `_append_multimodal_context`（`1148+`），均定位 `messages[current_turn_user_idx]`（`1400-1412`）；历史消息与 system prompt 不被改写（`916-917`、`compose_user_api_content` `126-137`）。
- **格式与确定性**：实测 `datetime(2026,12,1,15,20, tz=+08:00)` 的 `%z` 为 `+0800`，切片得到 `UTC+08:00`；2026-12-01 为 Tuesday（`weekday()==1`），硬编码星期正确；`%Y-%m-%d %H:%M` 到分钟；整行 ASCII；`render_line` 只依赖输入 datetime，同一分钟内逐字节一致。
- **并发与状态**：`on_pre_llm_call` 在 `_lock` 内完成判定与 `_last[key]` 写入（`handler.py:106-123`）；`reset_state` 同锁（`84-87`）；`time.monotonic()` 不受墙钟回拨影响；session 键按 `session_id` 隔离，空值仅按设计退化为固定键。
- **失效模式**：整段回调 `try/except Exception` fail-open 返回 `None`（`handler.py:92-131`）；`hermes_time` 缺失/导入失败降级为 `datetime.now().astimezone()`（`23-27`、`52-56`）；插件加载/注册异常由宿主隔离并禁用该插件（`hermes_cli/plugins_loader.py:817-819`），hook 回调异常亦逐个隔离（`hermes_cli/plugins_dispatch.py:304-324`）。
- **测试覆盖**：A1–A7 均有对应测试；A5 冻结时钟 100 次集合为 1，A6 用需求原文正则 + 逐字节期望串 + `isascii`，A7 通过 meta_path 屏蔽 `hermes_time` 后重新执行模块并校验降级；A2/A3 的边界（14:59 跳过、恰好 15:00 注入）与 A4 的跨会话隔离均有断言。除 F2 的解释问题外，未发现自证/恒真断言。
- **安全**：无凭据、无写盘、无网络、无 `eval`/`exec`，无任意代码执行路径。
- **A8/A9**：按需求分别为真机实证与静态检查门槛，不属于单元测试可覆盖范围，本次也未将其作为正确性证据。
