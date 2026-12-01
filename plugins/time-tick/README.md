# time-tick

Hermes Agent 插件：在长会话里按时间门槛补一行"当前时刻"，让模型知道现在几点，同时把注入次数压到最低。

## 作用

- 只挂 `pre_llm_call`：返回值 `{"context": line}` 由宿主追加到**本轮用户消息**，绝不进 system prompt。
- 三种时机注入一次：宿主上报**首轮**（`is_first_turn=True`；`/retry`、`/undo` 截空历史后宿主会重新上报）；该会话在本进程内**没有注入记录**（覆盖插件重启后的第一轮）；或距上次注入 **≥ 15 分钟**。
- 其余轮次返回 `None`，宿主不追加任何内容——不会每轮注入，也不会改写任何历史消息。

## 注入格式

```
[system: time-tick] 2026-11-30 15:20 Mon UTC+08:00
```

- 全 ASCII。星期用硬编码英文缩写（`Mon`…`Sun`），不用 `%a`——中文 locale 下 `%a` 会产出非 ASCII。
- 时间只到分钟：同一分钟内生成的内容逐字节一致，不会无谓击碎 prompt 尾部缓存。
- UTC 偏移由宿主时区决定：优先 `hermes_time.now`（跟随 `HERMES_TIMEZONE` / config 的 `timezone`），该模块不存在时降级为系统本地时区。
- 方括号里的 `system:` 告诉模型这是系统注入的事实，不是用户消息、无需回应——用格式表达语义，不靠括号里的说明书。

## 不做什么

- **无配置项**：间隔写死在 `handler.py` 的 `INTERVAL_SECONDS`，不改 Hermes 配置。
- **无斜杠命令**、不注册 tool、不注册 system prompt section。
- **不碰 system prompt**、**不改写历史消息**：只把内容追加到本轮用户消息。
- **不判断消息是字符串还是多模态 list**：字符串走宿主的 `api_content` 侧车，list 由宿主追加 text part，插件零分支。
- 不写盘、不持久化状态：只在进程内记 `time.monotonic()`，重启清零属预期。
- 不判断用户轮次、不接 `pre_api_request`、不做跨进程冷却、不识别 `/clear` 等任务边界。

## 部署

把本目录复制到 Hermes 的插件目录，然后启用：

```
cp -r plugins/time-tick ~/.hermes/plugins/time-tick
hermes plugins enable time-tick
```

**不热加载**：插件代码在 Hermes 启动时加载。首次部署、改代码、改 `plugin.yaml` 都需要**重启 Gateway 或新开会话**才生效；已存在的会话仍跑旧代码。

卸载即删除该目录，无残留状态、无配置残留。

## 验证

在插件目录下（`plugins/time-tick/`）：

```
python -m pytest tests/ -q
pyright .            # 或 ty check .
```

单测覆盖需求文档的验收判据 A1–A7（假时钟推进，不依赖真实 sleep）：
首轮必注入（含 `/retry`、`/undo` 后重新上报的新首轮）、冷却内零注入、到期注入、会话隔离、内容确定性、格式正则、无 `hermes_time` 时降级。
