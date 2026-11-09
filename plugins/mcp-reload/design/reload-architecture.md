# Hermes MCP 重载机制与“运行中丢工具不自愈”根因 —— 架构研究文档

> 源码根目录：`D:\Project\guwh\hermes-agent\`（全程只读研究；本文档为唯一写入产物）
> 本轮研究日期：2026-09-28（前一轮 2026-09-27/28 已产出初稿，本轮逐条实读源码复核、补全并修订）
> 范围：Hermes 侧 MCP 工具丢失与重载链路。**服务端（1MCP 聚合器）已实测健康（tools/list 返回 30 个工具、后端 4/4 connected），不是问题源**，本文不展开。

## 文档状态与修订留痕

本文是架构研究快照，不是当前实现的验收依据。引用前请注意三条已修订的边界：

1. **检测签名必须加限定**：`get_mcp_status()` 的 `connected && tools==0` 只是**候选**，不是“本 bug 的
   精确指纹”——它同时是合法零工具 server 与“session 已发布、工具名未写入”的连接中间态。
   插件 v2.1 的命中定义是「本 profile 曾注册过工具的基线 + ≥2 次间隔 ≥5s 采样 + 持续 ≥30s」，
   见 `requirements/requirement-full-reload.md` R1 与审查报告 HIGH-1/HIGH-3。
2. **`plugin-compat` 名单背书已过期**：§4.3 / §5.1 A2 / §7 曾以“这些 MCP 函数在官方
   plugin-compat 名单里”为插件依赖背书。当前内核已无该名单（`hermes_cli/plugin_compat.py`
   自述该层已移除，`tools/mcp_tool.py` 不再有对应名单）。插件对这些符号的依赖**没有官方兼容
   承诺**，运行期由 handler 的加载期能力探测兜底（缺符号 → 一次 WARNING + 自禁用）。
3. **行号是当时快照**：文中所有 `file.py:NNN` 只对研究当天的 checkout 成立，复核一律以符号名
   为准；不要把行号当契约。

修订影响面：只改研究结论的适用边界与引用口径，不改变 §1 的因果链与 §2 的官方法链路分析；
不涉及任何代码变更。

为什么改：复核时发现这三处会被后来者当成“现行契约”直接引用——裸指纹会导致误触发、
plugin-compat 名单已在内核中移除、行号随升级必然漂移；不先在文首收口，后续审查会继续
引用过期结论。

---

## 证据标注约定

| 标记 | 含义 |
|---|---|
| 【实读】 | 本轮（2026-09-28）直接读取源码/源码 grep 验证的行号 |
| 【日志·继承】 | 引自前一轮事故排查的日志读取记录；本轮受红线约束**未重读** `D:\myagent\.hermes\`，故不重新背书其行号 |
| 【未验证】 | 未在本轮独立核实，明说“不确定”，不作为论据 |

---

## 0. 结论速览

1. **会话工具是快照**：`AIAgent.tools` / `agent.valid_tool_names` 构建期从注册表取值（`tools/mcp_tool_agent.py:99-101` docstring：“The agent snapshots `agent.tools` at build time”），之后只有 4 条路径能改写它（见 §3）。`tui_gateway/methods_tools.py:294` 原话：“agents never re-read the registry”【实读】。
2. **注册表是唯一事实源**，其与服务端实况的一致性只由 3 个事件维持：(a) 服务端 `notifications/tools/list_changed`；(b) 传输层重建（`_serve_session → _discover_tools`）；(c) 人工 `/reload-mcp` / 配置 reconcile。**没有任何周期性“重列 tools/list 并与注册表比对”的机制**——这是“丢工具永不自愈”的结构性根源。
3. **本次丢工具恰好落在三条维持机制的盲区**：`_refresh_tools` 在**连接仍然存活**的情况下把注册表清空，制造出一个全系统**没有任何路径认识的状态**（见 §1.7 的“不变量被打破”）。
4. **恢复后为什么不回来（一句话）**：后续所有“该不该重拉 tools/list”的判定，看的都是**连接对象**（`_core._servers` 里有没有 key、`session` 是否为 None），而**从不看注册表里还有没有工具**；连接一直是好的，于是每次都判“一切正常”，一个 RPC 都不发。
5. **会话层损害是不对称的**（本轮新增，见 §1.6）：
   - 已缓存的运行中 agent：每 turn 的刷新被 `has_registered_mcp_tools()` 门挡住 → **保留一份含 30 个工具的陈旧快照**（连接还活着，往往还能用）；
   - **压缩边界不受该门保护**（`agent/conversation_compression.py:3122 → :159-166`）→ 压缩一次就把运行中会话的工具清掉；
   - 新建 agent（新会话 / 缓存淘汰 / 新进程 resume）：`get_tool_definitions` 读空注册表 → **0 个 MCP 工具**（17:43 现象）。
6. **修复的正确落点在“注册表层”，不在“会话层”**：注册表/连接表是**模块级全局**（官方 `/reload-mcp` 自己就是 `from tools.mcp_tool import _servers, _lock, _server_visible_in_scope`，`gateway/run_turn.py:2585`【实读】），插件可以合法读写；而 agent 容器是 **`GatewayRunner` 实例属性**，官方只在 `pre_gateway_dispatch` 里交出 `gateway=self`（`gateway/run_inbound.py:76`【实读】），全仓唯一一处。
7. **修复不必然是“全量 reload”**：本轮新发现两条更便宜的官方通道（§5 方案 A/B）：
   - `tools.mcp_tool_loop.reconnect_mcp_server(name)` —— 官方 plugin-compat 名单里的公开函数（`tools/mcp_tool.py:729`【实读】），只重建**一个** server 的传输，随后 `_register_discovered_tools_if_needed` 因注册表为空而自动补注册；
   - 更轻的：在活连接上直接跑 `_refresh_tools()`（官方测试 `test_refresh_after_session_restored_succeeds` 证明“注册表空 + session 活 → 重拉即可回填”）。
   全量 `/reload-mcp`（shutdown→reprobe→discover→refresh）只在“配置变了 / 连接本身可疑”时才需要，因为它会拆掉所有连接并使 provider prompt cache 失效。
8. **mcp-reload 现设计的错误**：自己逆向“agent 存在哪个模块的全局容器里”（`cli._active_agent_ref` / `tui_gateway.server._sessions`），在 gateway 进程必然失败 → 退化成“shutdown+discover 后跳过 refresh”的半截状态；同时缺 reprobe、缺 scope、缺互斥，触发点挂在会话层而病灶在注册表层，且“每次会话开始/压缩后都全量 shutdown”与 hook 的“有界观察者”定位相悖。详见 §6。

---

## 1. 核心章节：“丢工具不自愈”的完整因果链

### 1.1 已实证事故时间线

【日志·继承】日志文件 `D:\myagent\.hermes\logs\agent.log.1`（前一轮读取，本轮未重读）：

| 时间 | 证据 |
|---|---|
| 2026-09-24 00:43:51,372 | `agent.log.1:41667` `tools.mcp_tool: MCP server 'router': tools changed dynamically — removed: <27 个工具>` |
| 2026-09-24 00:43:51,407 | `agent.log.1:41668` `ERROR ... dynamic tool refresh failed`（**对照组**：刷新失败时会留 ERROR） |
| 2026-09-25 10:04:28,247 | `agent.log.1:43047` `WARNING ... tools changed dynamically — removed: <全部 30 个 mcp__router__*>`，**其后无同款 ERROR** |
| 10:04:28 之后至 15:15 轮转 | `grep -i mcp` 零命中：无 reconnect / park / revived / Failed to connect / dynamic tool refresh failed |
| 配置 | `config.yaml:384-387`：`mcp_servers` 下只有一个 `router`（http://127.0.0.1:3050/mcp）→ “删掉 30 个”＝注册表 MCP 工具清零 |
| 结果 | 10:04:35 服务端已恢复但注册表未恢复；17:43 新建会话仍拿到空工具表 |

日志级别限制（影响推断强度）：`agent.log*` 基本只落 WARNING 及以上【日志·继承】。因此“发生过 DEBUG 级静默重连”无法从日志证伪；但“工具最终没回来”是实测结果，且无任何 WARNING 级恢复事件。下面的因果链不依赖日志级别推断，只依赖**源码逻辑的必然性**（见 §1.7 末尾的逻辑闭合）。

### 1.2 瞬断瞬间：连接对象销毁吗？警告从哪发出？发完做了什么？

**警告的唯一发出点**：`tools/mcp_tool_health.py:163-164`【实读】

```python
logger.warning("MCP server '%s': tools changed dynamically — %s. "
               "Verify these changes are expected.", self.name, "; ".join(changes))
```

它位于 `MCPServerHealthMixin._refresh_tools()`（`mcp_tool_health.py:132-167`）【实读】。

**触发链（全仓唯一入口）**
1. MCP SDK 收到 `notifications/tools/list_changed` → `_make_message_handler()`（`mcp_tool_health.py:99-123`）识别 `ToolListChangedNotification`（`:111`）→ `_schedule_tools_refresh()`（`:115`）；`prompts/list_changed`、`resources/list_changed` 明确忽略（`:117-120`）【实读】。
2. `_schedule_tools_refresh`（`:61-71`）`asyncio.create_task(self._refresh_tools())`，失败走 `logger.exception(... "dynamic tool refresh failed")`（`:66-67`）【实读】。
3. handler 的安装点：`tools/mcp_tool_transport.py:137-138`（`_session_kwargs` 内），**每个新建的 `ClientSession` 都装**，门控只看 SDK 能力 `_MCP_NOTIFICATION_TYPES and _MCP_MESSAGE_HANDLER_SUPPORTED`，**不看服务端是否声明 `capabilities.tools.listChanged`**（全仓 grep `listChanged` 只命中测试与文档）【实读】。
4. 全仓 grep `_schedule_tools_refresh|_refresh_tools`：生产代码**只有 `mcp_tool_health.py:115` 一处调用**，其余全是测试【实读】。
   → **这条 WARNING 只可能由 listChanged 通知引起**，不是 keepalive、不是断线、不是 reconcile。

**连接对象销毁了吗？——没有。** 证据链（不依赖日志级别）：
- `_refresh_tools` 在 `:139-148` 持 `_rpc_lock` 后快照 `session = self.session`；`session is None` 时只打 **DEBUG** 并 return（`:146-148`），**不会有任何 WARNING**；
- 而 `:163` 的 WARNING 打出来了 ⇒ 执行流**走过了 `:149` 的 `list_tools` 和 `:152` 的注销** ⇒ 快照到的 `session` **非 None**。
- 结论：**瞬断那一刻 Hermes 侧的连接对象（`MCPServerTask.session`）仍然活着**；`run()` 的 `finally: self.session = None`（`mcp_tool_server_run.py:360-363`）没有执行。

**在活连接上发生了什么**（`mcp_tool_health.py:132-167`）【实读】：
- `:135` `_advertises_tools()` 不通过则直接 return；
- `:137` `_refresh_lock` 串行化连发通知；
- `:149` `new_mcp_tools = await _core._paginate_full_list(session.list_tools, "tools", self.name)` —— 真的重新拉了一次 `tools/list`；
- `:152` `self._deregister_owned(old_tool_names − 新名字)` → `_deregister_mcp_tool_all_scopes`（`mcp_tool_registration.py:98-111`）把差集**从注册表逐个注销**；
- `:155-158` `self._tools = new_mcp_tools` → `_register_server_tools(...)` → `self._registered_tool_names = registered_names`；
- `:160-164` 有增删则打 WARNING，无变化打 INFO（`:166-167`）。

**关键推论**：`removed = old − new` 覆盖全部 30 个 ⇒ `session.list_tools()` 在一条**活连接**上成功返回了**空列表**（若抛异常，走的是 `:66-67` 的 ERROR，9-24 就是那个形态，9-25 没有）。
`_paginate_full_list`（`tools/mcp_tool.py:256-302`）【实读】是纯分页拼接，**无客户端缓存**、失败即抛 ⇒ “空”只能是**服务端如实返回空**。

**发完之后触发了什么动作：什么都没有。**
`_refresh_tools` 函数体到 `:167` 为止：只改注册表 + 打日志；**不通知任何会话、不触发重连、不安排复查、不做空结果二次确认**。对比官方 reload 路径有 `refresh_cached_agents`（§2.3），动态刷新路径没有等价物。

> **设计缺口（本轮新增）**：`_keepalive_probe` 对“疑似死连接”都要**二次确认**——ping 超时时先用 `list_tools` 确认再决定是否判死（`mcp_tool_health.py:186-195`）【实读】；而 `_refresh_tools` 收到**一次空清单**就把 30 个工具全注销，**没有下限保护、没有“空结果复核”**。同一模块里对“误判死连接”很谨慎，对“误判空工具表”毫不设防。

**发完之后对会话层的影响路径**：注册表变了 → `registry._generation` 变了 → 理论上下一 turn 的 prologue 会重算；但注册表被清空时 `has_registered_mcp_tools()` 转 False，prologue 反而**跳过**（`agent/turn_context.py:526`）——见 §1.6。

### 1.3 恢复后为什么不回来：discovery 的幂等跳过

`discover_mcp_tools()`（`tools/mcp_tool_discovery.py:552-603`）docstring 明写：**“idempotent (only servers missing from a previous call are retried)”**【实读】。

幂等判定的全部条件（`_select_new_servers`，`mcp_tool_discovery.py:317-353`）【实读】：

```python
new_servers = {k: v for k, v in servers.items()
    if keys[k] not in _core._servers            # ← 判定“连接还在”的对象：_servers: key → MCPServerTask
    and keys[k] not in _core._server_connecting
    and keys[k] not in _core._lazy_server_configs
    and mcp_server_enabled(v) and not _connect_cooldown_active(k)}
stale_cached = [_core._servers[keys[k]] for k, v in servers.items()
                if keys[k] in _core._servers and ... and getattr(_core._servers[keys[k]], "session", None) is None]
for srv in stale_cached:
    _loop._signal_reconnect(srv)          # :351-352 —— 只对 session is None 的发重连信号
```

- **判定“连接还在”的对象**：`_core._servers`（dict，key = 解析后的 server key）；判定字段是“key 在不在”与“`session` 是不是 None”。
- **“key 在、`session` 非 None、但注册表 0 工具”这种状态，两条分支都不命中**：既不进 `new_servers`（不重连、不重拉），也不进 `stale_cached`（不发重连信号）。
- 于是 `_register_mcp_servers`（`:507-526`）在 `new_servers` 为空时**直接 `return _registration._existing_tool_names()`**（`:515-516`），**一个 RPC 都不发**。
- `register_connected_into_current_scope(servers)`（`:508` → `mcp_tool_registration.py:442-448`）在 `scope is None`（非 multiplex 单 profile）时 `return 0`，救不了【实读】。
- `_reregister_orphaned_adopters()`（`mcp_tool_lifecycle.py:99-130`）只处理“共享连接被 owner 拆掉”的跨 profile 孤儿，同样不命中【实读】。

**gateway 的周期 reconcile 同样只看连接、不看工具**：
- `reconcile_mcp_servers_with_config()`（`mcp_tool_discovery.py:606-648`）：`known` = key 在 `_servers` / `_server_connecting` / `_lazy_server_configs` 之一（`:637-639`）；`added = wanted − known`（`:644`）；`if added: discover_mcp_tools()`（`:646`）。router 一直在 `_servers` ⇒ 永远 `known` ⇒ **每个 tick 都是 no-op**【实读】。
- 该 chore 是 `_mcp_config_reconciler`（`gateway/run_profile_reconcile.py:316-341`），docstring 自陈职责是 “keeping live MCP **servers** in step with `mcp_servers` on disk”——**连接集合，不是工具集合**；且首个 tick 直接跳过（`:332-334`）【实读】。

### 1.4 `listChanged` 通知：订阅了吗？收到会重拉吗？

- **订阅了**：`mcp_tool_health.py:99-123`（安装于 `mcp_tool_transport.py:137-138`），只认 `ToolListChangedNotification`【实读】。
- **收到就重拉并回写注册表**：`_refresh_tools()`（`:132-167`），锁保护、差量注销/注册【实读】。
- 但它是**边沿触发**：只有服务端在“它认为列表变了”时发一次。Hermes 侧：
  - **不周期性补拉**；
  - **没有“通知通道失联”的检测**：服务端进程换代后，旧 session 上没送达的通知永远补不回来；HTTP 传输的流掉线会经 `_reconnect_or_reraise_group`（`mcp_tool_transport.py:420-446`）转成 reconnect（该日志是 **DEBUG**，`:444-445`），但“POST 还能通、通知流已断”这种半开状态不会被识别；
  - **没有“注册表与实况不一致 ⇒ 再拉一次”的兜底**。
- 服务端侧是否在恢复后再次发出 listChanged：**不确定**（服务端行为，按方向要求不展开）。但无论它发没发，Hermes 侧的处理能力只有“再来一次通知”这一条——见 §1.7 第 5 环。

### 1.5 keepalive：ping 成功后会发现工具表为空并重拉吗？

**不会。** `_keepalive_probe()`（`mcp_tool_health.py:169-199`）【实读】：
- `:177` `session.send_ping()` 成功即 `return`（`:178`）——**根本不发 `tools/list`**；
- ping 不支持（-32601，`:180-185`）或超时（`:186-195`）时回退 `list_tools()`（`:173-174`、`:199`），但**返回值只用于“连接活着吗”，既不与 `self._registered_tool_names` 比对，也不触发注册**；
- 间���默认 **180s**（`tools/mcp_tool.py:246`：`_DEFAULT_KEEPALIVE_INTERVAL, _MIN_KEEPALIVE_INTERVAL = 180, 5`），由 `_wait_for_lifecycle_event` 驱动（`mcp_tool_server_run.py:58-156`，超时→`:131-146` 探活，成功→`_mark_session_proven()` `:146`；失败→`_reconnect_event.set()` `:142`）【实读】。

**恢复后的真实走向**：1MCP 起来 → 下一次 ping 成功 → `_mark_session_proven()`（`mcp_tool_health.py:201-220`）把会话标记为“健康、清零重连预算” → **从任何角度看都是 healthy**，注册表仍是 0。即 keepalive 越正常，越掩盖病灶。

> 顺带一提：工具调用期的调用时自愈（`mcp_tool_handlers.py:135` `_signal_reconnect(server)`）在本场景**不可达**——工具已被注销，模型根本看不到、调不到。`_park` 的注释自己点明了这个机理（`mcp_tool_server_run.py:196-199`：“Because parking deregisters the tools, no tool call can reach the circuit-breaker half-open probe or `_signal_reconnect`”）【实读】。

### 1.6 会话层：注册表恢复后（或没恢复时）会话怎么拿到工具

**唯一的注册表→会话通道（每 turn 一次）**：`agent/turn_context.py:511-529` `_refresh_mcp_tools_between_turns(agent)`，调用点 `:1024`（`build_turn_context()` 内）【实读】：

```python
if not getattr(agent, "_skip_mcp_refresh", False) and "tools.mcp_tool" in sys.modules:
    from tools.mcp_tool_discovery import has_registered_mcp_tools
    from tools.mcp_tool_agent import refresh_agent_mcp_tools
    if has_registered_mcp_tools():                      # ← :526 注册表空 = False = 跳过
        refresh_agent_mcp_tools(agent, quiet_mode=True, preserve_prefix=True)   # :527
```

`has_registered_mcp_tools()` = `_core._mcp_tool_server_names` 非空（`mcp_tool_discovery.py:782-786`）【实读】。

**因此会话层的损害是不对称的（本轮新增）**：

| 对象 | 走哪条路径 | 注册表被清空后的结果 |
|---|---|---|
| 已缓存的运行中 agent | 每 turn prologue（`turn_context.py:526`） | gate=False → **跳过刷新，保留含 30 个工具的陈旧快照**；连接仍活着，往往还能用 |
| 同一个运行中 agent 恰好发生压缩 | `_refresh_agent_tool_definitions`（`conversation_compression.py:159-166`，调用点 `:3122`）`refresh_agent_mcp_tools(content_aware=True)` | **没有 gate** → 从空注册表重建 → **运行中会话的工具被清掉** |
| 新建 agent（新会话 / 缓存淘汰 / 新进程 resume） | 构建期 `get_tool_definitions` | **0 个 MCP 工具**（17:43 实测） |
| 已有会话被 pin 恢复 | `restore_agent_tool_prefix`（`mcp_tool_agent.py:194-238`） | `:222-223` `carried &= ... in registered_names` 硬约束 → 注册表里没有的名字一律不带 → **pin 也救不回来** |

**注册表恢复后的路径**：下一次 turn 的 prologue 用 `preserve_prefix=True` 重算，`_merge_preserving_prefix`（`mcp_tool_agent.py:241-264`）把新工具**追加到尾部**、仍注册的原位换 schema、已注销的丢弃 → 前缀缓存不破。**这就是“插件只需修注册表、不必自己 refresh agent”的官方依据。**
（注：这条通道要生效，前提是 `has_registered_mcp_tools()` 已经转 True，即注册表已被修好。）

**gateway 侧每条消息如何拿到 agent**：`gateway/run_turn_runner.py:1132-1169` `_resolve_turn_agent()`——命中 `runner._agent_cache` 复用，未命中则新建并 `cache[ctx.session_key] = (agent, sig, msg_count, ctx.session_id)`（`:1166`）+ `_enforce_agent_cache_cap()`（`:1167`）【实读】。容器定义在 `gateway/run.py:3655-3656`【实读】。

### 1.7 完整因果链（逐环带证据）+ 结构性缺陷

| # | 环节 | 证据 |
|---|---|---|
| 1 | 1MCP 瞬断期间，Hermes 的 `MCPServerTask.session` **仍然活着** | 走到了 `:149` 并打出了 `:163` 的 WARNING；`session is None` 分支只打 DEBUG 并 return（`mcp_tool_health.py:146-149,163`） |
| 2 | 收到 `notifications/tools/list_changed` → 后台 `_refresh_tools` | `mcp_tool_health.py:111-115` → `:61-71` → `:132`；全仓唯一触发点 |
| 3 | 活连接上 `tools/list` 成功返回空 → 注销全部 30 个，`_registered_tool_names` 置空 | `mcp_tool_health.py:149,152,155-158`；`_paginate_full_list` 无缓存（`mcp_tool.py:256-302`）；日志 `agent.log.1:43047`【日志·继承】 |
| 4 | **该动作不通知会话、不重连、不安排复查、不复核空结果** | `_refresh_tools` 函数体 `mcp_tool_health.py:132-167`；唯一调用点 `:115` |
| 5 | 服务端恢复后，Hermes 要拿到新清单**只能再等一条 listChanged**（或断线重连、或人工 reload） | §1.4；日志中 43047 行后无任何 MCP WARNING【日志·继承】 |
| 6 | 每 turn 的 discovery 因 `_servers` 里 key 还在而跳过；`session is not None` 也不触发 `_signal_reconnect` | `mcp_tool_discovery.py:330-337,351-352,515-516` |
| 7 | gateway 的 config reconcile 只比对“连接集合”，router 恒为 `known`，`added` 恒空 | `mcp_tool_discovery.py:637-646`；chore `gateway/run_profile_reconcile.py:316-341` |
| 8 | keepalive 每 180s ping 成功 → `_mark_session_proven` → 系统认定“连接健康”，从不比对工具清单 | `mcp_tool_health.py:169-199,201-220`；`mcp_tool.py:246` |
| 9 | 调用时自愈（tool call 失败 → `_signal_reconnect`）不可达：工具已从注册表消失 | `mcp_tool_handlers.py:135`；`mcp_tool_server_run.py:196-199` |
| 10 | 唯一能自动补注册的路径是**传输重建**：`_serve_session → _discover_tools → _register_discovered_tools_if_needed`（因 `_registered_tool_names` 为空而放行） | `mcp_tool_transport.py:219,601-637`（`:627` 早退条件）；全仓 `_discover_tools` 生产调用点**只有 `:219` 一处** |
| 11 | 会话层：运行中缓存 agent 被 gate 挡住保留陈旧快照；压缩一次即被清空；**新建 agent 拿到 0 个 MCP 工具** | `turn_context.py:526`；`conversation_compression.py:159-166,3122`；`mcp_tool_agent.py:222-223` |
| 12 | 结果：注册表 MCP 工具 = 0，持续到人工干预 | 17:43 实测；`config.yaml:384-387`【日志·继承】 |

**结构性缺陷（本轮提炼为“一个被打破的隐式不变量”）**：

Hermes 的恢复机制全都建立在一条**从未被写下来的前提**上：

> **“注册表里的工具被注销” ⇔ “该 server 的连接已经不可用”（`session is None` / parked / shutdown）**

- `_park` 注销工具（`mcp_tool_server_run.py:203` `self._deregister_tools()`）并把 `self.session = None`、`_park_reason` 留档，**同时**在 `_select_new_servers` 里被 `stale_cached` 抓到并 `_signal_reconnect`（`mcp_tool_discovery.py:335-352`）；
- `shutdown()` 同样注销（`server_run.py:549`）并把 key 从 `_servers` 弹掉（`mcp_tool_lifecycle.py:189-193`），于是下一次 discover 把它当新 server 重连；
- 而 **`_refresh_tools` 是全仓唯一“注销了工具但连接仍然健康”的路径**，它制造的状态（`_servers` 有 key + `session` 非 None + 注册表 0 工具 + `status='connected'`）**不在任何恢复分支的输入集合里**。

再补一条对称性事实（本轮实读确认）：`_register_discovered_tools_if_needed`（`mcp_tool_transport.py:622-637`）只在 `_registered_tool_names` **为空**时才发布（`:627` 早退）——也就是说，**普通传输重建“只补空、不纠偏”**：注册表非空时，服务端新增/删除的工具同样不会被重连同步（那部分只归 listChanged 和显式 reload 管）。这解释了为什么“重连”在设计上并没有承担一致性校验职责。

**逻辑闭合（不依赖日志级别）**：
若 10:04:28 之后发生过**任何一次成功的传输重建**（`_serve_session` 走完 `:219` 的 `_discover_tools`），且那一刻服务端已恢复 30 个工具，则因 `_registered_tool_names` 为空，`_register_discovered_tools_if_needed` 必然放行 → 工具必然回来。**工具没回来 ⇒ 之后不存在“服务端已恢复之后的一次成功 `tools/list` 回读被写回注册表”**：要么从未成功重建过传输，要么重建/重拉发生时服务端仍返回空、且此后再无 listChanged。两种情况的共同点，正是 §1.7 表里第 5、6、7、8 环描述的盲区。

### 1.8 结构性缺口清单（治什么）

1. **没有周期性一致性校验**：不存在“注册表 vs 服务端实况”的定期比对。
2. **三条兜底路径都只判活不判表**：discovery 看 `_servers`+`session`、reconcile 看连接集合、keepalive 只 ping。
3. **空结果没有护栏**：`_refresh_tools` 一次空清单即全量注销，没有“连续两次空才注销 / 注销前确认连接真的重建过”的保护。
4. **状态可观测但无人消费**：`get_mcp_status()` 能直接读出 `connected=True, tools=0`（见 §5 检测签名），但没有任何代码消费这个矛盾信号。
5. **恢复依赖事件（边沿）而非状态（电平）**。

---

## 2. 官方 `/reload-mcp` 链路（样板）

### 2.1 入口与调用链

| 入口 | 位置 | 去向 |
|---|---|---|
| Gateway idle 命令表 | `gateway/run_busy.py:876-879` `_IDLE_COMMANDS` 含 `"reload-mcp"`；`:884` `_command_handler_table` | `gateway/slash_commands.py:1063` |
| Gateway 确认门 | `slash_commands.py:1063-1094` `_handle_reload_mcp_command`：读 `approvals.mcp_reload_confirm`，False（always）→ `:1073` 直接 `_execute_mcp_reload(event)`；否则 Once/Always/Cancel（`:1085-1094`） | `gateway/run_turn.py:2568` |
| CLI 交互 TUI | `hermes_cli/cli_info_mixin.py:909-958` `_reload_mcp`：`:922` shutdown → `:923` reprobe → `:924` discover → `:956` `refresh_agent_mcp_tools(self.agent, enabled_override=..., quiet_mode=True)` | 同构 |
| CLI 配置自动重载 | `cli_info_mixin.py:824-889` `_check_config_mcp_changes`，`:874` 读 `mcp.auto_reload_on_config_change`（默认 true，`hermes_cli/config_defaults.py:521`） | 同上 |
| TUI/RPC（桌面） | `tui_gateway/methods_tools.py:330-406` `@_rpc("reload.mcp")` → `_do_full_reload()` | 同构且最完整 |

Gateway 完整链（文件:行号）：

```
入站消息 → gateway/run_inbound.py
  → run_busy._IDLE_COMMANDS 分发 (run_busy.py:876-879, 884)
  → GatewaySlashMixin._handle_reload_mcp_command (gateway/slash_commands.py:1063-1094)
  → 确认门 approvals.mcp_reload_confirm (1070-1094)
  → GatewayTurnMixin._execute_mcp_reload (gateway/run_turn.py:2568-2649)
      ① multiplex 作用域 (2576-2581)
      ② shutdown_mcp_servers(scope)         (2600)
      ③ reprobe_tool_availability()         (2602)
      ④ discover_mcp_tools()                (2605-2607, suppress_interactive_oauth)
      ⑤ 差异汇总 + scope 过滤               (2609-2626)
      ⑥ _mcp_reload_refresh_cached_agents   (2628 → 2546-2566)
      ⑦ 追加 transcript 提示                (2631-2643)
      失败统一 logger.warning("MCP reload failed") + 失败文案 (2647-2649)
```

以上全部【实读】。

### 2.2 各步实现细节

- **① shutdown**（`run_turn.py:2600` → `tools/mcp_tool_lifecycle.py:133-219`）【实读】：
  - `wildcard = scope is None and names is None`（`:148`）；**裸调 `shutdown_mcp_servers()` = 进程级通配**（docstring `:140-143` 明说），会拆掉所有 profile 的连接；
  - 并行 `server.shutdown()`（`:184-185`，内部 `_deregister_tools()` + `session=None`，`server_run.py:549-550`）→ **从 `_servers` pop key**（`:189-191`）→ 清 connecting/error/scope/cooldown（`:172-177, 193-194, 210-213`）。
  - **为什么必须 shutdown 才算“强制重载”**：只有把 key 从 `_servers` 弹掉，下一次 `discover_mcp_tools` 才会把它当“新 server”重新连接并重拉 `tools/list`（见 §1.3 的幂等判定）——这是插件“必须 shutdown”的认知来源，但也正是**代价最大**的一步。
- **② reprobe**（`run_turn.py:2602` → `tools/mcp_tool_agent.py:141-148`）：`invalidate_check_fn_cache()` + `model_tools._clear_tool_defs_cache()`。docstring 自陈这是“显式 reload 才有的破除 tools[] 冻结”。不 reprobe 的代价有界但真实：`check_fn` 判定缓存 30s TTL + 60s 失败宽限（`tools/registry.py:223, 226`【实读】）。
- **③ discover**（`:2605-2607`）：`with suppress_interactive_oauth(): await self._run_in_executor_with_context(discover_mcp_tools)`——重活进线程池（避免阻塞事件循环），并禁止交互式 OAuth。
- **⑤ 差异**（`:2592-2626`）：`old_servers`/`connected_servers` 按 `_server_visible_in_scope` 过滤；multiplex 下 `new_tools` 再按 connected 过滤（`:2610-2613`）。
- **⑦ transcript**（`:2631-2643`）：只往**发起者**一个会话追加 `[IMPORTANT: MCP servers have been reloaded...]`，注释写明“Append a note at the END of the history (preserves the prompt-cache prefix)”。
- **代价**：每次 reload 重建工具面并使 provider prompt cache 失效（`cli_info_mixin.py:829-836` 有专门警告）。
- **CLI 差异**：`cli_info_mixin.py:944-956` 额外把本会话新启用的 server 名合并进 `enabled_toolsets`（gateway 版没有这一步）。
- **TUI 最完整**（`methods_tools.py:359-406`）【实读】：`_mcp_reload_lock` 互斥（`:396`）+ **config 变更复检循环**（`:369-377`，`_MCP_RELOAD_MAX_PASSES` 内反复 shutdown/reprobe/discover 直到 rev 稳定）+ **逐 profile 补 discover**（`:381-388`）+ 最后 `_refresh_session_agent()`（`:389`）+ 跟随者按 generation 合并（`:402-405`）。

### 2.3 **最关键**：`refresh_cached_agents` 怎么拿到“所有运行中的 agent”

`gateway/run_turn.py:2546-2566` `_mcp_reload_refresh_cached_agents(multiplex, profile)`【实读】：

```python
_cache      = getattr(self, "_agent_cache", None)         # :2552
_cache_lock = getattr(self, "_agent_cache_lock", None)    # :2553
if _cache_lock is None or not _cache: return              # :2554-2555
_ns_prefix = _session_key_namespace(profile) + ":" if multiplex else None   # :2557
with _cache_lock:                                         # :2558
    for _sess_key, _entry in list(_cache.items()):        # :2559  ← 遍历的容器
        if _ns_prefix and not str(_sess_key).startswith(_ns_prefix): continue
        _agent = _entry[0] if isinstance(_entry, tuple) else _entry
        if _agent is not None:
            refresh_agent_mcp_tools(_agent, quiet_mode=True)   # :2564
```

- **遍历的容器**：`GatewayRunner._agent_cache` —— `OrderedDict[str, tuple]`，key = `session_key`（multiplex 下带 `<profile_ns>:` 前缀），value = `(AIAgent, config_signature, message_count, session_id)`（写入点 `gateway/run_turn_runner.py:1166`）。
- **初始化**：`gateway/run.py:3655-3656`（`OrderedDict()` + `threading.Lock()`）。
- **它在进程里怎么被访问**：**是 runner 的实例属性，只能通过 runner 实例拿到**；没有模块级全局、没有注册表、`PluginContext` 不暴露它。读法是 `getattr(self, "_agent_cache_lock"/"_agent_cache")`（同款还有 `gateway/run_inbound.py`、`run_shutdown.py`、`run_profile_reconcile.py`、`run.py:210-213`）。
- **官方把它交给插件的唯一入口**：`pre_gateway_dispatch` 的 `gateway=self`（`gateway/run_inbound.py:76`，全仓 grep `gateway=self` **唯一命中**）【实读】。

**同类官方“遍历容器刷新全部会话”的旁证**（说明这是既定做法）：
- TUI：`tui_gateway/methods_tools.py:292-320` `_refresh_live_sessions()` —— `with _sessions_lock: live = [...sess.get("agent") is not None...]`，逐个 `refresh(...)` 并 `_emit("session.info", ...)`；docstring `:294`：“agents never re-read the registry”，`:295-297` 解释为何只刷发起者会留下兄弟会话陈旧。
- ACP：`acp_adapter/server.py:473,508-510`（late-refresh 走 `refresh_agent_mcp_tools`，与 `/reload-mcp` 同构）【grep 实读，未通读全文】。

### 2.4 `/reload-mcp` 执行时的上下文

- 进程：`hermes gateway run`（GatewayRunner 所在进程）；CLI 版在交互 TUI 进程，TUI/RPC 版在 tui_gateway 进程。
- 线程/事件循环：`_execute_mcp_reload` 是 async 协程，跑在 gateway 主循环；shutdown/discover 通过 `_run_in_executor_with_context` 进线程池（`:2600, :2607`）。
- 持有对象：`self = GatewayRunner`（因此天然持有 `_agent_cache`/`_agent_cache_lock`/`config`/`async_session_store`）+ `event: MessageEvent`。
- multiplex：显式进入 `_profile_runtime_scope`（`:2576-2581`），必要时**递归调用自身**以绑定 profile 作用域。
- 副作用：改全进程共享注册表 + 写发起者 transcript + 使 provider prompt cache 失效。

---

## 3. 注册表变更 → 会话刷新的既有机制

### 3.1 四条能改写 `agent.tools` 的路径（`refresh_agent_mcp_tools` docstring 自陈）

`tools/mcp_tool_agent.py:99-112`【实读】列出共用者；grep 实证：

| 路径 | 位置 | 时机 | 是否 gate `has_registered_mcp_tools()` |
|---|---|---|---|
| 每 turn prologue | `agent/turn_context.py:511-529`（调用 `:1024`） | 每个 turn 开始 | **是**（`:526`）→ 注册表空则跳过 |
| 压缩提交边界 | `agent/conversation_compression.py:159-166`（调用 `:3122`） | 压缩完成 | **否** → 注册表空会清空会话工具 |
| 显式 reload | `run_turn.py:2564` / `cli_info_mixin.py:956` / `methods_tools.py:314` | 用户/配置触发 | 否（但 reload 会先重建注册表） |
| ACP late-refresh | `acp_adapter/server.py:508-510` | 首 turn 前 | 否 |

另有 `restore_agent_tool_prefix`（`mcp_tool_agent.py:194-238`）把会话 pin 折回新 agent，但 `:222-223` 要求名字**仍在注册表**——注册表空则 pin 无效。

### 3.2 **没有**的东西（同样重要）

- **没有**“注册表变更 → 事件总线广播”：插件事件命名空间限定 `<plugin_key>:<event>`，`hermes:` 前缀保留给 core；全仓无 core 侧 emit MCP/registry 变更事件的调用点【未验证（引自前一轮 grep），本轮未复核】。
- **没有**“注册表变更 → 立即遍历 agent 刷新”的自动钩子；只有**显式 reload** 才即时 refresh。
- **没有**周期性“工具清单 vs 服务端”一致性校验（§1.8）。

**对方案的直接含义**：只要把**注册表层**修对，会话层可完全不管——运行中会话下个 turn 自动同步、新会话构建时直接拿到。唯一需要额外处理的是“当前 turn 就要生效”。

---

## 4. 插件 hook 的执行上下文与能力边界

### 4.1 `on_session_start` / `post_auxiliary_call` 的 payload

- **`on_session_start`**（触发点 `agent/conversation_loop.py:792-795`）【实读】：
  ```python
  _invoke_hook("on_session_start", session_id=agent.session_id, model=agent.model,
               platform=getattr(agent, "platform", None) or "")
  ```
  **只有 `session_id`、`model`、`platform`**；没有 `agent`、没有 `session_key`、没有 runner。
- **`post_auxiliary_call`**（`agent/auxiliary_hooks.py:140-177`，`_fire(POST_AUXILIARY_CALL, **payload)` 在 `:177`）【实读】：
  payload = `self.base`（`:101-114`：`_parent_turn_identity()` + `aux_task`、`api_request_id`、`retry_count`、`api_call_count`、`model`、`provider`、`base_url`、`api_mode`、`streaming`、`started_at`、`message_count`）+ 结果字段（`:146-176`：`ended_at`、`api_duration`、`error`/`error_type`、`finish_reason`、`usage`、`response` 摘要、`assistant_*`）。**同样没有 `agent`、没有 runner。**
- 派发机制（`hermes_cli/plugins_dispatch.py`）【实读】：
  - `_HOOK_TIMEOUT_BOUNDED_HOOKS`（`:42-46`）**包含** `on_session_start`、`post_auxiliary_call` → 受 `plugins.hook_callback_timeout` 约束，**超时即放弃（abandon，不 join）并抑制 60s**（`:53`）；
  - `pre_gateway_dispatch` **不在**该名单（注释 `:29`：“policy gate — neither fail mode is acceptable”）→ 同步跑完；
  - 单回调异常只 warn 一次，不影响其它回调。

→ **结论**：这两个 hook 拿不到 agent/runner，且被定位为“有界观察者”，不适合在里面做 15–60s 的 shutdown+discover。

### 4.2 `PluginContext`（`hermes_cli/plugins.py:230` 起）的能力边界

与本任务相关的【实读/grep 实读】：
- `inject_message(...)`（`:603-642`）：gateway 需 `plugins.entries.<id>.allow_gateway_injection: true`（`:621, :642`）；
- `dispatch_tool` 里拿 parent agent 只能走 `self._manager._cli_ref`（`:692`），而 **`:690` 明写 “In gateway mode `_cli_ref` is None”**；`:1173` `self._cli_ref = None  # Set by CLI after plugin discovery`；
- `profile_name` 从 `HERMES_HOME` 派生，**不读 `_cli_ref`**（`:401` 注释）。

**没有的东西**：拿当前会话 agent 的 API；拿 runner / 会话表 / agent cache 的 API；触发官方 MCP reload 的 API；core 侧 registry 变更事件。

**真正的旁路**：`pre_gateway_dispatch`（`gateway/run_inbound.py:74-79`，`:76` 传 `gateway=self` + `event` + `session_store`）——拿到它就等于拿到 `_agent_cache`、`_execute_mcp_reload(event)`、`_mcp_reload_refresh_cached_agents(...)`。全仓唯一一处 `gateway=self`【实读】。

### 4.3 注册表/连接层反而是插件**可直接访问**的（本轮新增，关键）

| 层 | 载体 | 插件可达性 |
|---|---|---|
| MCP 连接表 / 注册表 | **模块级全局**：`from tools.mcp_tool import _servers, _lock, _server_visible_in_scope`（官方 `/reload-mcp` 自己就这么 import，`run_turn.py:2585`）；`tools.mcp_tool_discovery.*`、`tools.mcp_tool_lifecycle.*`、`tools.mcp_tool_agent.reprobe_tool_availability` | **可达**。~~这些名字已在官方 plugin-compat 名单里~~ ——**该背书已过期**：当前内核无此名单（见文首修订说明），依赖无官方兼容承诺，运行期靠能力探测 |
| 会话 agent | `GatewayRunner._agent_cache` 实例属性 | 仅经 `pre_gateway_dispatch` 拿 runner |

这决定了方案的分层：**注册表层的检测与修复，插件可以独立完成；会话层的即时刷新才需要 runner。**

---

## 5. 方案对比与推荐

### 5.0 检测（只读：不碰连接；会读配置与密钥文件，均带缓存）——三个可直接用的签名

1. `tools.mcp_tool_discovery.get_mcp_status()`（`:672-727`，docstring：“Reads cached runtime state only; never connects”）【实读】：
   - **候选指纹（不是判决）**：`status == "connected"` **且** `tools == 0`（`:709-719`：`live = server is not None and server.session is not None` → `status="connected"`、`entry["tools"] = len(server._registered_tool_names)`）。
   - **必须二次判定**：该形态同时是合法零工具 server 与连接中间态（session 已发布、工具名未写入）。插件 v2.1 只在「本 profile 曾注册过工具的基线 + ≥2 次间隔 ≥5s 采样 + 持续 ≥30s」时才当事故；见 `requirements/requirement-full-reload.md` R1。
   - 对照：**被 park/断开的 server** 是 `session is None` → `live=False` → `status="configured"`（或 `failed`/`connecting`），`tools=0` —— 与本 bug **可区分**。
2. `has_registered_mcp_tools()` 为 False 而 `mcp_servers` 里有 enabled 条目。
3. `hermes mcp list`/banner 走的就是 `get_mcp_status`，因此该矛盾**已经对用户可见**，只是没人消费。

推荐：低频（5–10 分钟）只读巡检，命中签名才触发修复；99% 的时刻纯读、不碰连接、不失效 prompt cache、不占 hook 超时预算。

### 5.1 修复的三档（按代价递增）

#### 方案 A（推荐首选）：最小修复 —— 只重拉一个 server 的 tools/list

- **A1（最轻）**：对“连接活着但注册表空”的 server，在 **MCP 事件循环**上跑一次 `_refresh_tools()`：
  - 两个入口都必须在 MCP loop 上执行：`server._schedule_tools_refresh()`（`mcp_tool_health.py:61-71`，内部 `asyncio.create_task`，从插件线程直接调会因为“无 running loop”失败）；或 `_run_on_mcp_loop(lambda: server._refresh_tools(), timeout=...)`（`mcp_tool_loop.py:148-184`，线程安全调度 + 轮询等待 + 超时，**它是阻塞调用**——只能在后台线程/executor 里跑，绝不能在 gateway 事件循环线程上同步调用，否则卡住整个网关）。
  - **官方测试背书**：`tests/tools/test_mcp_dynamic_discovery.py:168-185` `test_refresh_after_session_restored_succeeds` —— “注册表空 + session 活 → refresh 即回填 live 工具”【实读】。
  - 若回填后仍为 0（服务端此刻真的没工具），**不要空转**：降级到 A2。
- **A2（次选）**：`tools.mcp_tool_loop.reconnect_mcp_server(server_name)`（`:201-206`）—— 只重建**这一个** server 的传输；~~在 plugin-compat 名单 `tools/mcp_tool.py:729`~~（**该背书已过期**，见文首修订说明）`_serve_session → _discover_tools → _register_discovered_tools_if_needed` 因 `_registered_tool_names` 为空而放行（`mcp_tool_transport.py:627,633`），**docstring 自陈 “a revival ... never comes back with zero tools”**（`:626`）【实读】。
  - 代价：该 server 短暂断连（HTTP 重连，无进程 spawn、无配置重读、无 OAuth 交互风险）；
  - **prompt cache 通常不失效**：工具名/结构不变 → `_publish_tool_snapshot` 返回 None（`mcp_tool_agent.py:84-85`）→ agent 的 tools[] 字节不变。
- 共同优点：不动其它连接、不需要 runner、不需要 shutdown、作用域天然限于单 server。
- 风险与边界：都是下划线/compat 名字，无兼容承诺；必须在 MCP loop 上执行（见 `_run_on_mcp_loop`），不能在 hook 线程里裸调 async；multiplex 下若要按 profile 作用域操作，需先确认 `_servers` key 的 scope 归属（`_server_visible_in_scope`）。

#### 方案 B：复用官方全量链路（配置变化 / 连接本身可疑时才用）

- 首选：`pre_gateway_dispatch` 缓存 runner → `await runner._execute_mcp_reload(event)`（一次拿到 scope→shutdown→reprobe→discover→差量→**遍历 `_agent_cache` 全量 refresh**→transcript，失败统一处理）。
- 降级（拿不到 runner）：三步 `shutdown_mcp_servers(scope=...)` + `reprobe_tool_availability()` + `discover_mcp_tools()`（带 `suppress_interactive_oauth()`、executor/后台线程、与官方 reload 互斥），**不做 refresh**，依赖 §3.1 的 prologue。
- 再降级：`ctx.inject_message("/reload-mcp", ...)`（需配置 + 用户确认）。
- 代价：拆掉所有连接、**必然使 provider prompt cache 失效**（`cli_info_mixin.py:829-836`）、多 profile 下必须自己做 scope（否则 wildcard 通配拆别人）。

#### 方案 C：只改注册表层、会话层交给官方 prologue

即方案 B 的“三步”版但**不动会话**（与 A 的区别是 A 不 shutdown）。适用于“配置确实改了”但能拿到 runner 之外的对象时。

### 5.2 方案对比表

| 维度 | A 最小修复（refresh / reconnect 单 server） | B 官方全量链路 | C 只做注册表三步 |
|---|---|---|---|
| 触碰连接 | 否（A1）/ 仅单 server（A2） | 全部拆掉重建 | 全部拆掉重建 |
| 需要 runner | **否** | 是（否则降级） | 否 |
| prompt cache | 通常不失效 | **必然失效** | 必然失效 |
| reprobe（check_fn 30–60s 陈旧） | 不需要（未动连接） | 官方含 | 需自行补 |
| multiplex scope | 天然单 server | 官方含 | 需自行实现 |
| 与官方 reload 并发 | 影响面小，仍建议互斥 | 需互斥（TUI 用 `_mcp_reload_lock`） | 需互斥 |
| 适用场景 | **连接健康、注册表空**（本事故形态） | 配置变更 / 连接可疑 / 需即时生效 | 同 B 但接受下个 turn 生效 |
| 依赖私有 API | 部分（`_refresh_tools`/`reconnect_mcp_server`，后者在 compat 名单） | 是（`_execute_mcp_reload`） | 公开模块函数 |

### 5.3 推荐结论

1. **检测**以 `get_mcp_status()` 的 `connected && tools==0` 为候选（只读、低频巡检），**必须**叠加“本 profile 曾有工具的基线 + 连续采样确认”；命中才动。裸签名不可直接当判决（见文首修订说明）。
2. **修复**默认走**方案 A**（先 `_refresh_tools`，不成再 `reconnect_mcp_server`）；只有检测到“配置变了 / 连接状态本身异常（failed/connecting/parked）”才升级到**方案 B**。
3. **会话层一律不碰**：注册表修好后，`has_registered_mcp_tools()` 转 True，运行中会话下个 turn prologue 自动追加（`turn_context.py:1024`，`preserve_prefix` 保前缀缓存），新会话构建期直接拿到。仅当要求“当前 turn 立即生效”才需要 runner 的 `refresh_cached_agents`。
4. **并发与作用域**：与官方 reload 互斥（参照 `methods_tools.py:396` 的 `_mcp_reload_lock`）；multiplex 下按 profile scope 过滤 `_servers`。
5. **根因方向（可选，给上游）**：Hermes 缺的是“注册表 vs 服务端实况”的周期一致性校验，以及 `_refresh_tools` 对空结果的护栏——这两个是上游 issue 级别的修复点，插件只是补丁。

---

## 6. mcp-reload 现有设计的缺陷与正确方向

现状代码：`plugins/mcp-reload/__init__.py`、`handler.py`（`_resolve_agent` → `_do_reload`）、`plugin.yaml`、`test_handler.py`。

### E.1 错在哪（逐条带源码证据）

1. **agent 解析策略在目标进程里必然失败（根本错误）**
   - 策略 1 `cli._active_agent_ref`（`handler.py:64-74`）：只在交互 CLI 进程存在；跑会话的是 gateway。
   - 策略 2 `tui_gateway.server._sessions`（`handler.py:77-86`）：只在 **TUI gateway** 进程存在；普通 `hermes gateway run` 不加载它。
   - gateway 进程真正的容器是 `GatewayRunner._agent_cache`（`run.py:3655`），**只能通过 runner 实例访问**；官方唯一交出 runner 的入口是 `pre_gateway_dispatch`（`run_inbound.py:76`）。
   - `PluginContext` 无此能力；`_cli_ref` 在 gateway 恒为 `None`（`plugins.py:690,1173`）。
   → `_resolve_agent` 恒返回 None → `handler.py:129-133` 走“跳过 refresh（shutdown+discover 仍已执行）” → **正是被定性的半截状态**。
2. **即使拿到 agent，也只刷一个会话，与官方语义不符**：官方遍历整个 `_agent_cache` 并按 multiplex namespace 过滤（`run_turn.py:2552-2564`）；TUI 版遍历全部 `_sessions` 并广播 `session.info`，理由写在 `methods_tools.py:295-297`（只刷发起者会让兄弟会话停在旧工具表）。
3. **缺 `reprobe_tool_availability()`**（`handler.py:101-106` 写成“PM 决策不补齐”）：不 reprobe，`check_fn` 判定与 `get_tool_definitions` memo 会在 reload 后最长 30–60s 内回放旧结论（`registry.py:223,226`）。
4. **缺 profile scope 与 OAuth 抑制**：裸 `_shutdown_mcp_servers()`（`handler.py:119`）是 process-wide wildcard（`mcp_tool_lifecycle.py:140-148`），会拆掉所有 profile；官方还有 `_profile_runtime_scope`（`run_turn.py:2576-2581`）与 `suppress_interactive_oauth()`（`:2605-2606`）。
5. **无互斥 / 无 config 变更复检**：TUI 用 `_mcp_reload_lock` + rev 复检循环（`methods_tools.py:369-377,396`）。插件后台 daemon 线程可能与 config watcher、gateway reconcile、用户 `/reload-mcp` 并发 shutdown/discover。
6. **触发时机与病灶错位 + hook 预算不符**：病灶在注册表层，插件却挂会话层事件（每会话一次 + 每次压缩 attempt 一次）→ 多数时候无意义地拆掉全部连接，少数时候（正是丢工具时）又因拿不到 agent 而半截。`on_session_start`/`post_auxiliary_call` 属 `_HOOK_TIMEOUT_BOUNDED_HOOKS`（`plugins_dispatch.py:42-46`），官方定位是“有界观察者”。
7. **（本轮补充）方向本身选错了“修复档位”**：对“连接健康、注册表空”的形态，shutdown+discover 是**最重**的一档（拆全部连接 + prompt cache 必失效）；存在 A 档（§5.1）这种只重拉一个 server 的路径，成本低一到两个数量级且无需 agent 引用。

### E.2 为什么会在错误基础上缝补

`_resolve_agent` 是在逆向“agent 存放在哪个模块的全局容器”，而不是使用官方契约：
- agent 容器是 runner 实例属性，官方只在 `pre_gateway_dispatch` 交出 runner；
- 注册表→会话的同步由 core 在每个 turn 自己完成（`turn_context.py:1024`），**插件不需要也不应该自己 refresh**；
- 真要即时刷新，官方样板是“遍历容器 + `refresh_agent_mcp_tools`”（`run_turn.py:2546`、`methods_tools.py:292`），入口同样是 runner/session 表，不是按 `session_id` 反查。

**拿不到 agent 不是 bug，是“插件本来就不该走这条路径”的信号。**

### E.3 正确方向

1. **删掉 `_resolve_agent` 及单点 refresh**；会话层交给 core 的每 turn prologue。
2. **触发改成“只读检测”**：`get_mcp_status()` 的 `connected && tools==0` / `has_registered_mcp_tools()` 判定，低频巡检。
3. **修复按档位升级**：A（`_refresh_tools` → `reconnect_mcp_server`，单 server、无需 runner）→ B（`runner._execute_mcp_reload(event)`）→ C（三步注册表修复）→ D（`ctx.inject_message("/reload-mcp")`）。
4. **补齐作用域/互斥/OAuth 三项**（若走 B/C），参照 `run_turn.py:2576-2607` 与 `methods_tools.py:359-391`。
5. **重量操作移出有界 hook**：检测放 hook 里（纯读），修复放后台线程/executor，并与官方 reload 互斥。
6. （根因方向）把“注册表 vs 服务端一致性巡检”做成常态，替代“每会话/每压缩都全量 shutdown”。

---

## 7. 证据索引（快速定位）

| 主题 | 位置 | 标记 |
|---|---|---|
| 动态刷新 WARNING / `_refresh_tools` | `tools/mcp_tool_health.py:132-167`（`:163` WARNING） | 实读 |
| listChanged handler / 唯一触发点 | `tools/mcp_tool_health.py:99-123`（`:111,:115`）；`_schedule_tools_refresh :61-71` | 实读 |
| handler 安装（不校验 listChanged 能力） | `tools/mcp_tool_transport.py:137-138` | 实读 |
| `_paginate_full_list`（无缓存，空=服务端空） | `tools/mcp_tool.py:256-302` | 实读 |
| keepalive 只判活不判表 / 180s | `tools/mcp_tool_health.py:169-199,201-220`；`tools/mcp_tool.py:246` | 实读 |
| keepalive 的“二次确认”对比 | `tools/mcp_tool_health.py:186-195` | 实读 |
| 传输重建 → 重列+补注册（`:627` 早退=只补空不纠偏） | `tools/mcp_tool_transport.py:210-221,601-637`；`_discover_tools` 生产调用点仅 `:219` | 实读 |
| run 状态机 / park / shutdown 注销 | `tools/mcp_tool_server_run.py:58-156,188-240,329-364,513-557` | 实读 |
| discover 幂等 / `stale_cached` 只看 session | `tools/mcp_tool_discovery.py:552-603,317-353,492-526` | 实读 |
| reconcile（只看连接） | `tools/mcp_tool_discovery.py:606-648`；`gateway/run_profile_reconcile.py:316-341` | 实读 |
| `get_mcp_status` 检测签名 | `tools/mcp_tool_discovery.py:672-727`（`:709-719`） | 实读 |
| 注册/注销 | `tools/mcp_tool_registration.py:76-111,394-408,442-448` | 实读 |
| shutdown 语义（wildcard / pop key） | `tools/mcp_tool_lifecycle.py:133-219` | 实读 |
| `reconnect_mcp_server`（公开 compat） | `tools/mcp_tool_loop.py:201-206`；别名 `tools/mcp_tool.py:729`；`_signal_reconnect :186-198`；`_run_on_mcp_loop :148-184` | 实读 |
| plugin-compat 名单（**已过期：当前内核无此名单**） | `tools/mcp_tool.py:716-751` | 实读（仅对当时 checkout） |
| 每 turn 注册表→会话（含 gate） | `agent/turn_context.py:511-529,1024` | 实读 |
| 压缩边界刷新（**无 gate**） | `agent/conversation_compression.py:159-166,3122` | 实读 |
| refresh 内部 / pin 恢复 / 前缀合并 | `tools/mcp_tool_agent.py:32-42,63-93,96-138,141-148,194-238,241-264` | 实读 |
| gateway `/reload-mcp` | `gateway/slash_commands.py:1063-1094`；`gateway/run_turn.py:2546-2649`；`run_busy.py:876-884` | 实读 |
| agent cache 定义/写入 | `gateway/run.py:3655-3656`；`gateway/run_turn_runner.py:1132-1169` | 实读 |
| 拿到 runner 的唯一 hook | `gateway/run_inbound.py:67-90`（`:76`） | 实读 |
| CLI reload + 配置 watcher | `hermes_cli/cli_info_mixin.py:824-889,909-958` | 实读 |
| TUI 全会话 refresh / reload RPC | `tui_gateway/methods_tools.py:292-320,330-406` | 实读 |
| hook 超时名单 / 抑制 60s | `hermes_cli/plugins_dispatch.py:26-56` | 实读 |
| PluginContext 边界 | `hermes_cli/plugins.py:401,603-642,690-694,1173` | 实读 |
| hook payload | `agent/conversation_loop.py:789-797`；`agent/auxiliary_hooks.py:101-177` | 实读 |
| check_fn TTL / 失败宽限 | `tools/registry.py:214-260`（`:223,:226`） | 实读 |
| 空注册表回填的官方测试 | `tests/tools/test_mcp_dynamic_discovery.py:167-185`（另 `:108-130,:132-165`） | 实读 |
| 日志证据 | `D:\myagent\.hermes\logs\agent.log.1:41667-41668, 43047` | 日志·继承 |
| 配置（唯一 MCP server） | `D:\myagent\.hermes\config.yaml:384-387` | 日志·继承 |

---

## 8. 本轮验证说明与不确定项

**本轮（2026-09-28）新完成的实读验证**：
- 警告唯一发出点、`_refresh_tools` 全函数、handler 唯一触发点、handler 安装点与能力门控；
- `_paginate_full_list` 无缓存 ⇒ “空”只能来自服务端；
- discover 幂等判定与 `_register_mcp_servers` 的空转返回；`register_connected_into_current_scope` 在 scope=None 时恒 0；
- reconcile 只看连接；`_mcp_config_reconciler` 首 tick 跳过；
- keepalive 全链路 + 180s 默认值 + `_mark_session_proven`；
- `_serve_session → _discover_tools → _register_discovered_tools_if_needed` 的 `:627` 早退，以及 `_discover_tools` 全仓唯一生产调用点；
- 会话层四条刷新路径及其 gate 差异（**压缩路径无 gate** 为本轮新增）；
- `/reload-mcp` 全链路、`_mcp_reload_refresh_cached_agents`、`_agent_cache` 定义与写入点；
- hook payload（两个 hook 均无 agent/runner）、超时名单、`_cli_ref` gateway=None、`pre_gateway_dispatch` 唯一 `gateway=self`；
- **新增发现**：`reconnect_mcp_server` 公开 compat API、plugin-compat 名单、`get_mcp_status` 的 `connected && tools==0` 签名、park/shutdown 与 `_refresh_tools` 的“注销-连接”配对差异。

**不确定项（不做断言）**：
1. 1MCP 在 10:04:35 之后**为什么没有再发 listChanged**（或发了但 Hermes 侧未能处理）——服务端侧行为，按方向要求不展开；Hermes 侧的结论不依赖它（§1.7 逻辑闭合）。
2. 10:04:28 那次空 `tools/list` 是“服务端在重启窗口内如实返回空”还是别的半开状态——需服务端日志才能定论。
3. 10:04:28 之后是否发生过 DEBUG 级静默重连——日志级别不含 DEBUG/INFO，**无法证伪也无法证实**；但即使发生过，只要没形成“恢复后的一次成功 tools/list 回读”，结果一致。
4. 事件总线命名空间限制（§3.2 第 1 条）引自前一轮 grep，本轮未复核。
5. `acp_adapter/server.py:470-519` 只做了 grep 级核对，未通读。

---

> 本文档为只读研究产物：未修改任何源码、未修改 `D:\myagent\.hermes\`、未重启 gateway、未执行任何变更命令。
