# mcp-reload v2 需求：全量重载自愈（2026-09-28 用户拍板方案 B）

## 目标
Hermes 运行中 MCP 工具丢失（注册表被清空但连接健康）后，自动检测并执行**官方全量重载**（shutdown→reprobe→discover→refresh 所有会话），实现自愈。检测→修复的架构依据：dc/project 架构文档 design/reload-architecture.md（每条结论带源码行号）。

## 核心事实（架构研究结论，直接采信）
1. **丢工具指纹**：`tools.mcp_tool_discovery.get_mcp_status()` 返回 `status=="connected"` **且** `tools==0`（mcp_tool_discovery.py:709-719）——与本 bug 精确对应，与被 park/断开的 server（status=configured）可区分
2. **唯一能拿到 runner 的插件入口**：`pre_gateway_dispatch` hook（gateway/run_inbound.py:74-79，:76 传 `gateway=self`）→ gateway 上有 `_execute_mcp_reload(event)`（run_turn.py:2568-2649，官方全量链路：scope→shutdown→reprobe→discover→差量→遍历 `_agent_cache` 全量 refresh→transcript）
3. **on_session_start / post_auxiliary_call 拿不到 agent/runner**，且官方定位为有界观察者（plugins_dispatch.py:42-46）——**不得**在里面做 15–60s 的 shutdown+discover
4. 会话层不需要插件自己 refresh：注册表修好后 `has_registered_mcp_tools()` 转 True，运行中会话下个 turn prologue 自动追加（turn_context.py:1024），新会话构建期直接拿到；仅"当前 turn 立即生效"才需要 runner 的 refresh_cached_agents（__execute_mcp_reload 已含）
5. 降级路径（拿不到 runner）：`shutdown_mcp_servers(scope=...)` + `reprobe_tool_availability()` + `discover_mcp_tools()` 三步（带 `suppress_interactive_oauth()`、后台线程、与官方 reload 互斥），**不做 refresh**，依赖 prologue

## 需求

### R1 检测触发链路
- 注册 `pre_gateway_dispatch` hook，收到 `gateway` 参数时**缓存 runner 引用**（不缓存则每次从事件取）
- 每次 dispatch 时做**轻量只读检测**：`get_mcp_status()` 检查是否命中指纹（connected && tools==0）；纯读不碰连接，耗时不计入 hook 预算
- 命中指纹才触发修复，未命中零动作

### R2 修复执行（用户拍板：全量重载方案 B；可行性已验证，design/feasibility-pathB.md）

**首选路径（已验证可行，无需后台线程）**：
- `pre_gateway_dispatch` hook 用 **async 回调**（主事件循环线程 await，plugins_dispatch.py:504-506），回调内：
  `asyncio.create_task(gateway._execute_mcp_reload(event))`——直接复用 hook 入站的 event（`_execute_mcp_reload` 只用 `event.source`，run_turn.py:2579/2628/2642），multiplex scope 官方自带（run_turn.py:2576-2581）
- 回调本身立即返回，严禁在回调内 await/阻塞

**降级路径（拿不到 gateway/非网关进程，已验证可行）**：
- 后台线程执行三步：`shutdown_mcp_servers(scope=...)` + `reprobe_tool_availability()` + `discover_mcp_tools()`（全同步、内部调度 MCP loop，任意线程安全）；不做 refresh（prologue 自动补）
- multiplex 下必须先 `set_hermes_home_override` + 进 profile secret scope，否则 scope=None 通配拆所有 profile

**共同前提（必须实现）**：
- 插件自备互斥锁（网关官方路径无锁，防与 config watcher / 用户 /reload-mcp 并发）
- 协程提交用 `safe_schedule_threadsafe`（防 loop 关闭泄漏）
- `suppress_interactive_oauth` 的跨线程传播未证实（mcp_oauth.py:365-371 vs mcp_tool_loop.py:103-121）——按官方同上下文姿势使用并依赖网关非 console stdin 兜底，标注不确定

### R3 节流与防抖
- 同一签名连续命中时，**最多每 5 分钟触发一次全量重载**（时间窗内命中直接跳过并计数）
- 重载失败不崩溃：捕获异常、打 WARNING 日志（含 server 名、tools 数、异常类型），等待下个窗口再试

### R4 观测
- 触发/跳过/失败都打清晰日志：
  - `触发：detect mcp-stale (server=router tools=0 connected) → full reload scheduled`
  - `跳过：节流窗内（上次 HH:MM，距上次 Ns）`
  - `失败：reload failed: <异常>（将在下个窗口重试）`

## 验证（测试）
- 指纹检测：mock `get_mcp_status` 返回 connected&&tools==0 → 触发；status=configured → 不触发；tools>0 → 不触发
- 触发链路：mock runner → 断言以异步/后台方式调用 `_execute_mcp_reload` 且 hook 立即返回
- 节流：5 分钟窗内第二/三次命中 → 不重复触发
- 降级：无 runner → 走三步路径且不做 refresh
- 失败：`_execute_mcp_reload` 抛异常 → 捕获、WARNING、不崩溃
- pyright 0 errors（D:\Project\guwh\hermes-agent\venv\Scripts\python.exe）

## 红线
- 只允许修改 plugins/mcp-reload/ 下的文件（handler.py、__init__.py、plugin.yaml、test_handler.py）
- 禁止修改 D:\Project\guwh\hermes-agent\ 任何源码（只读研究、import 使用，绝不修改）
- 禁止修改生产目录 <HERMES_HOME>/plugins/
- 禁止 git commit / push
- 禁止在 hook 回调线程里同步执行阻塞操作（shutdown/discover/reload 一律后台线程）

## 验收流程（必须严格执行）
1. 开发完成后派独立只读子智能体严格 code review（对照本需求逐条 + 对照架构文档结论）
2. 所有 findings 修掉后复审，直至 PASS
3. 每轮 review 结果写入 reviews/
4. 审查 PASS 后由主 Agent 呈用户验收，部署需用户另行授权