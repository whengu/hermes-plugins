# time-tick 主 Agent 独立评审（code-001-main）

- 评审对象：`plugins/time-tick/`（`plugin.yaml` / `__init__.py` / `handler.py` / `tests/test_handler.py` / `README.md`）
- 评审时间点：实现 subagent 交付后、独立评审 subagent 进行中（代码冻结）
- 评审人：主 Agent（非实现者）

## 结论

**PASS（不阻断）**：无 BLOCKER / 无 MAJOR 级代码缺陷。存在 **1 条 MAJOR 级文档-实现不一致**（修正文档即可消除）与 **4 条 MINOR**。

## 核对通过的关键项（逐条有代码依据）

| 项 | 核对结果 |
|---|---|
| 绝不改写历史消息 | `pre_llm_call` 返回值走宿主 `compose_user_api_content` → `api_content` 侧车，只在发送时替换进请求副本；插件自身无任何历史写入口 |
| 绝不动 system prompt | 插件未调用 `register_system_prompt_section`，仅 `register_hook("pre_llm_call")` 一次 |
| 不每轮注入 | `INTERVAL_SECONDS = 900`；无记录才注入；冷却内 10 连调全返回 `None`（测试 A2 实证） |
| 并发安全 | 判定与写 `_last[key]` 在同一把 `threading.Lock` 内完成 |
| 会话隔离 | `_session_key()` 按 `session_id` 分键；空值退化为固定 `__nosession__` |
| 单调时钟 | `time.monotonic()`，不受系统时钟回拨影响 |
| fail-open | 回调整体 try/except → `logger.warning` + 返回 `None` |
| 内容确定性 | `render_line` 只取到分钟；A5 冻结时间 100 次生成集合大小 1 |
| 全 ASCII | 星期硬编码 `Mon..Sun`，未用 `%a`；A6 断言 `line.isascii()` |
| 软依赖降级 | `hermes_time` 导入失败 → `datetime.now().astimezone()`；A7 用 `sys.meta_path` 阻断真实复现 |
| 相对导入运行时安全 | 已核实 `hermes_cli/plugins_loader.py:_directory_module_name()` 执行 `manifest.key.replace("-", "_")`，插件以 `hermes_plugins.time_tick` 包 + `submodule_search_locations` 加载，`from . import handler` 可解析 |
| 插件名不冲突 | `time-tick`，与官方目录已占用的 `live-time` 无冲突 |

## Findings

### M-1（MAJOR，文档类）设计文档 §3 与实现不一致

`docs/time-tick/design.md` §3 写的是：

```python
inject = bool(is_first_turn) or last is None or (now_mono - last) >= _INTERVAL_SECONDS
```

但 `handler.py:70-81` 的实现**不使用 `is_first_turn` 做判定**，仅在 `reason` 字符串里使用。原因是需求 A1（`is_first_turn=True` 连续两次 → 首次注入、二次 `None`）与「`is_first_turn` 即注入」在逻辑上互斥。

实现选择满足需求（且满足硬性约束 3「不每轮注入」），但设计文档已成为错误描述。

**处置**：改 `design.md` §3，写明「`is_first_turn` 仅作语义标注，实际门槛是 `last is None` 或间隔到期」，并说明取舍理由。（文档修正，不涉代码。）

### m-1（MINOR）`should_inject()` 签名保留未用参数

`should_inject(session_id, is_first_turn, now_mono)` 中 `is_first_turn` 未参与计算，签名有误导性。保留原因（兼容设计文档的可测入口契约）可以接受，但属于死参数。

### m-2（MINOR）`render_line()` 对 naive datetime 会误标 UTC+00:00

`raw_offset = dt.strftime("%z") or "+0000"`：传入 naive datetime 时会输出 `UTC+00:00`，把本地时间说成 UTC。生产路径 `_now()` 永远返回 tz-aware，不触发；但这是对外纯函数，测试只喂 aware 值。
**建议**：`if dt.tzinfo is None: dt = dt.astimezone()`（一行，无复杂度增加）。

### m-3（MINOR）注入文案里的 "15 min" 与常量可能漂移

`render_line()` 内的 `"under 15 min since the last"` 是硬编码，若改 `INTERVAL_SECONDS` 会名实不符。
**建议**：`f"under {INTERVAL_SECONDS // 60} min since the last"`。

### m-4（MINOR）`_last` 无上限

长跑 Gateway 下每个 session 一条记录（float），无淘汰。量级极小（万级会话约 1MB），按"最简"原则可以不修，但应在 README 标注为已知边界。

### m-5（MINOR）入口/出口 INFO 日志每轮各一条

高频网关会话会刷日志。按 `hermes-plugin-dev` 规范（入口/出口 INFO、跳过点 DEBUG）保持现状可接受；若观测到噪声可降为 DEBUG。

## 已知风险（非缺陷，与需求一致）

- `api_content` 侧车随本轮新行持久化：注入的时间戳会成为该条消息的一部分并参与重放。这是"追加到新消息"的必然结果，15 分钟间隔把频率限制在很低水平。
- 插件不热加载：改代码需新会话或重启 Gateway。

## 与需求验收判据的对应

| 判据 | 结论 |
|---|---|
| A1 首轮且仅一次 | 通过（测试实测） |
| A2 冷却内零注入 | 通过 |
| A3 到期注入 | 通过（边界 899s 不注入 / 900s 注入） |
| A4 会话隔离 | 通过 |
| A5 确定性 | 通过 |
| A6 格式合规 | 通过（含字节级期望串与负偏移用例） |
| A7 降级 | 通过（meta_path 真阻断） |
| A8 不改写历史 | 计划在装机后用真机库比对验证（未做，见 verify-001） |
| A9 静态检查 | 通过（pytest 14 passed / pyright 0 / ty 0 / SyntaxWarning 扫描无输出） |
