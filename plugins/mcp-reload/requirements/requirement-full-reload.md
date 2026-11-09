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
- 注册 `pre_gateway_dispatch` hook；每次事件从 payload 取 `gateway`（**不缓存** runner 引用）
- 每次 dispatch 做**只读检测**：`get_mcp_status()` 只读缓存状态、不碰连接；检测会读一次配置与
  profile secret 映射（均带缓存），不改变任何连接/注册表状态；`pre_gateway_dispatch` 本身没有
  hook 超时预算，但回调必须立即返回（不得在回调内 await 重载）
- **命中定义（v2.1，取代“connected && tools==0 单点命中”）**：
  - 该 server 在**本 profile、本进程内**曾注册过 ≥1 个工具（有基线）；
  - 当前 `status == "connected"` 且 `tools == 0`；
  - 该零工具状态经 **≥2 次、相邻间隔 ≥5s** 的采样确认，且从首次观测起**持续 ≥30s**；
  - 不在 `expected_zero_tool_servers` 允许列表内。
  - 从未注册过工具的 server（resources-only / 工具名全被过滤）视为**合法零工具**，不触发。
- 任何一次采样不命中（工具回来、断开、进入 connecting/lazy）即清零该 server 的采样；
  命中才触发修复，未命中零动作
- 连续 3 次重载后指纹仍命中 → 停止该 profile 的自动重载并 WARNING（见 R3）

> 为什么不是裸 `connected && tools==0`：该形态同时是“合法零工具 server”和“session 已发布、
> 工具名尚未写入”的连接中间态（HIGH-1 / HIGH-3），单点命中会把普通重连放大成全量拆建。

### R2 修复执行（用户拍板：全量重载方案 B；可行性已验证，design/feasibility-pathB.md）

**首选路径（已验证可行，无需后台线程）**：
- `pre_gateway_dispatch` hook 用 **async 回调**（主事件循环线程 await，plugins_dispatch.py:504-506），回调内：
  `asyncio.create_task(gateway._execute_mcp_reload(event))`——直接复用 hook 入站的 event（`_execute_mcp_reload` 只用 `event.source`，run_turn.py:2579/2628/2642），multiplex scope 官方自带（run_turn.py:2576-2581）
- 回调本身立即返回，严禁在回调内 await/阻塞

**降级路径（拿不到 gateway/非网关进程，已验证可行）**：
- 后台线程执行三步：`shutdown_mcp_servers(scope=...)` + `reprobe_tool_availability()` + `discover_mcp_tools()`（全同步、内部调度 MCP loop，任意线程安全）；不做 refresh（prologue 自动补）
- multiplex 下必须先 `set_hermes_home_override` + 进 profile secret scope，否则 scope=None 通配拆所有 profile
- **scope 真值来源（v2.1）**：`gateway.config.multiplex_profiles` 优先，进程级
  `is_multiplex_active()/serves_routed_profile()` 兜底；只有确认是单 profile 进程才允许
  `scope=None`。解析不出 profile home 或 scope key 为空 → **拒绝执行并 WARNING**，
  绝不退化成进程级通配
- 三步返回后必须做收尾复查（与首选路径同一口径）：仍命中 → 计入连续失败；达到 3 次 →
  停止该 profile 的自动重载（降级路径同样有界，不能每 5 分钟无限拆）

**共同前提（必须实现）**：
- 插件自备互斥锁**仅串行化插件自身发起的重载**；用户 `/reload-mcp`、config watcher、TUI RPC
  不经过它（已知残留，内核内部锁保证数据结构安全）
- 互斥锁占用超过 900s → 看门狗接管（换新锁对象 + 推进代际令牌），旧 worker 的释放不会
  影响新持有者；连续接管 3 次后停止自动重载（防无限起线程）
- 协程提交用 `loop.create_task`；提交失败时显式 `coro.close()`，防 loop 关闭竞态泄漏
  “coroutine was never awaited”
- `suppress_interactive_oauth` 的跨线程传播未证实（`mcp_oauth.py` vs `mcp_tool_loop.py`）——按官方同上下文姿势使用并依赖网关非 console stdin 兜底，标注不确定

### R3 节流与防抖
- 同一 profile 的同一签名连续命中时，**最多每 5 分钟触发一次全量重载**（时间窗内命中直接跳过并计数）；节流按 profile 记账，一个 profile 的重载不得压住另一个 profile 的自愈
- 重载失败不崩溃：捕获异常、打 WARNING 日志（含 server 名、tools 数、异常类型），等待下个窗口再试
- **有界停止（v2.1）**：连续 3 次重载后指纹仍命中 → 该 profile 停止自动重载并 WARNING 要求人工
  介入；指纹自然消失（工具回来/配置变化）后自动恢复。首选路径与降级路径都适用
- 互斥锁被占用超过 900s → 看门狗接管；连续接管 3 次仍无法推进 → 停止自动重载（同上有界）

### R4 观测
- 触发/跳过/失败/停止都打清晰日志，且关键事件必须落在 **WARNING 级**（部署默认
  `logging.level: WARNING`，INFO/DEBUG 不落 `agent.log`）：
  - `触发：detect mcp-stale (server=router tools=0 connected) → full reload scheduled`（WARNING）
  - `跳过：节流窗内（上次 HH:MM，距上次 Ns）`（每个窗口首条 WARNING，重复降 DEBUG）
  - `失败：reload failed: <异常>（将在下个窗口重试）`（WARNING）
  - `成功：full reload 完成，MCP 工具恢复`（WARNING，作为“确实跑过”的验收证据）
  - `停止：该 profile 连续 3 次重载后仍命中…`（WARNING）
- 检测异常：首次 + 每 50 次 WARNING，其余 DEBUG；能力缺失/返回契约不符 → 一次 WARNING + 自禁用

## 验证（测试）
- 指纹检测：mock `get_mcp_status`，**从未注册过工具**的 connected/tools=0 不触发；**曾注册过工具**
  后归零需两次采样且持续 30s 才触发；status=configured / tools>0 不触发
- 触发链路：mock runner → 断言以异步/后台方式调用 `_execute_mcp_reload` 且 hook 立即返回
- 节流：5 分钟窗内第二/三次命中 → 不重复触发；节流按 profile 隔离
- 降级：无 runner → 走三步路径且不做 refresh；multiplex 下只拆目标 profile，scope 不可证明则拒绝
- 失败：`_execute_mcp_reload` 抛异常 / 降级三步抛异常 → 捕获、WARNING、不崩溃、锁不泄漏
- 静态检查：`python selfcheck.py mcp-reload`（ty + pyright 均 0 诊断）
- 内核契约：`test_kernel_contract.py` 用 Hermes 运行环境的 python 跑（真实 `get_mcp_status` /
  `shutdown_mcp_servers` / `_profile_scope`，不启动服务）

## 修订留痕

- **改了什么**：R1 的命中定义改为 v2.1（本 profile 曾有工具的基线 + ≥2 次间隔 ≥5s 采样 + 持续
  ≥30s + 允许列表；从未注册过工具视为合法零工具）；修正“缓存 runner 引用”“耗时不计入 hook
  预算”等与实现不符的表述；R2 补 scope 真值来源、拒绝语义、降级路径收尾复查、互斥真实覆盖面、
  `create_task` + `coro.close()`；R3 补有界停止与看门狗接管；R4 把关键事件提升为 WARNING 并补
  成功/停止事件；验证节同步为行为级断言。
- **为什么**：审查报告 HIGH-1/HIGH-3 证明裸 `connected && tools==0` 与合法状态不可区分；
  MEDIUM-1/2/3 证明原观测与互斥表述不成立；requirements 是交付验收依据，继续保留旧口径会让
  后来者按“单点命中”实现或验收。
- **影响面**：只改需求文本，不改代码；当前实现（v2.1）已按本口径落地，测试与内核契约用例覆盖。
  原“验证”节里的固定 venv 路径改为运行时解析（`selfcheck.py` / Hermes 运行环境 python），
  避免内核升级后指向废弃环境。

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