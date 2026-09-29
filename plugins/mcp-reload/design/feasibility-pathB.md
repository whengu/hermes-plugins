# MCP reload 两条触发路径可行性验证报告（feasibility-pathB）

> 任务：验证"插件触发官方全量 MCP reload"两条路径的真实可行性（只读源码，不写代码）
> 源码根：`D:\Project\guwh\hermes-agent\`（本报告为唯一写入产物）
> 日期：2026-09-28　验证方式：逐条实读源码，全部结论附行号
> 术语：**网关主 loop** = `hermes gateway run` 进程内唯一 asyncio 事件循环；**MCP loop** = MCP 连接专用后台事件循环（`_core._mcp_loop`）

---

## 0. 结论速览

| 路径 | 结论 | 一句话依据 |
|---|---|---|
| **路径1**：pre_gateway_dispatch hook 缓存 runner → 触发 `_execute_mcp_reload(event)` | **可行（有前提）** | hook payload 官方契约就是 `event, gateway, session_store`（`plugins.py:135-138`）；`gateway` = GatewayRunner 实例 = 官方 `/reload-mcp` 的 `self`；事件循环上 `create_task` 或后台线程 `run_coroutine_threadsafe` 均可提交，函数内部自带 multiplex scope 处理，event 直接用 hook 的入站事件 |
| **路径2**：三步（shutdown + reprobe + discover）从插件后台线程调用 | **可行（有前提）** | 三个函数全是**同步阻塞函数**，官方本身就是从线程池线程调用（`run_turn.py:2600,2607`）；线程安全由内部锁 + `safe_schedule_threadsafe` 调度到 MCP loop 保证；前提是**不在网关主 loop 线程同步调用**（会阻塞整网关 15~300s）、multiplex 下自行进入 profile 上下文 |

两个关键前提（两条路径共有）：
1. **互斥**：官方 gateway 路径没有 reload 互斥锁（TUI 才有，`methods_tools.py:396`），插件必须自备，否则与用户 `/reload-mcp`、config watcher 并发 shutdown/discover。
2. **multiplex 作用域**：路径1 官方函数自带（`run_turn.py:2576-2581`）；路径2 必须插件自己 `set_hermes_home_override` + 进入 profile secret scope，否则 `scope=None` 退化为**进程级通配拆所有 profile**。

---

## 1. 路径1：pre_gateway_dispatch hook 缓存 runner → `runner._execute_mcp_reload(event)`

### 1.1 问题1：hook payload 的确切字段名；event 是什么对象；session_key/scope 从哪来

**结论：可行。payload 字段 = `event`、`gateway`、`session_store`（无其他）。`event` 是 `MessageEvent` dataclass，没有 session_key 字段——session_key 由 runner 从 `event.source` 派生。**

证据：

`gateway/run_inbound.py:74-79`（hook 唯一触发点，全仓唯一 `gateway=self`）：
```python
from hermes_cli.lifecycle import ainvoke_hook as _ainvoke_hook
_hook_results = await _ainvoke_hook(
    "pre_gateway_dispatch", event=event, gateway=self,
    # getattr: bare-runner tests build GatewayRunner via object.__new__ without __init__.
    session_store=getattr(self, "session_store", None),
)
```

官方文档化契约（`hermes_cli/plugins.py:135-138`，VALID_HOOKS 内）：
```python
# pre_gateway_dispatch: once per incoming MessageEvent, after the internal-event guard, BEFORE
# auth/pairing and dispatch. Kwargs: event, gateway, session_store. Return {"action": "skip",
# "reason"} -> drop; {"action": "rewrite", "text"} -> replace event.text; "allow"/None -> normal.
"pre_gateway_dispatch",
```

- `event` = `gateway/platforms/event.py:35-90` 的 `MessageEvent` dataclass：字段 `text / message_type / user_id / user_name / source / raw_message / message_id / metadata / timestamp / allow_gateway_control` 等；**没有 session_key 字段**。
- `event.source` = `gateway/session.py:64-99` 的 `SessionSource`：`platform / chat_id / chat_type / user_id / thread_id / scope_id / profile(:87) / ...`。
- session_key 派生：`runner._session_key_for_source(event.source)`（`run.py:3933-3963`，经 `session_store._generate_session_key` 或 `build_session_key`）——**插件不需要自己算**。
- 参数字段裁剪：`plugins_dispatch.py:183-196` `_hook_callback_kwargs` 只把回调声明过的参数名传进去 → **插件回调必须声明 `event`、`gateway` 形参**（否则收不到）。
- `_execute_mcp_reload` 内部实际只用 `event.source`（见 1.3），`session_store` 只是顺带给出，reload 用不上（它用 `self.async_session_store`，见 `run.py:4129-4134` 惰性属性）。

### 1.2 问题2：hook 回调运行在什么线程/事件循环；同步还是 async

**结论：运行在网关主事件循环线程上；同步回调内联执行，async 回调被 await 在主 loop 上。`pre_gateway_dispatch` 不在超时名单，无 worker 线程、无超时、同步跑完（fail-open 到 allow）。**

证据链：
1. 网关进程入口：`hermes_cli/gateway.py:4139` `success = asyncio.run(start_gateway(...))` —— 进程内单事件循环。
2. 触发点在 async 入站管线内、auth 之前（`run_inbound.py:226`，`_handle_message` 定义于 `:1274`，hook 在 `:72` docstring “Runs BEFORE auth”）：
   ```python
   event = await self._hm_pre_gateway_dispatch_hook(event, source)   # run_inbound.py:226
   ```
3. 派发机制 `plugins_dispatch.py:483-519` `ainvoke_hook`：`ret = cb(**kwargs)`（`:504`）——**同步回调在调用线程（= 网关主 loop 线程）内联执行**；`inspect.isawaitable(ret)` 则 `await`（`:505-506`）——**async 回调在网关主 loop 上执行**。
4. `pre_gateway_dispatch` **不在** `_HOOK_TIMEOUT_BOUNDED_HOOKS`（`plugins_dispatch.py:42-46`，名单是 post_tool_call/on_session_start 等）——`:28-30` 注释明说 “pre_gateway_dispatch (policy gate — neither fail mode is acceptable)” → 无 30s 超时、无 abandon worker 线程、无抑制 60s。
5. `hermes_cli/lifecycle.py:32-38` `ainvoke_hook` → `plugins.ainvoke_hook`（同一函数），另有 `_observe(...)` 观察者，同样在本线程/loop。

推论：在 async 回调里 `asyncio.get_running_loop()` 直接拿到网关主 loop；同步回调虽在 loop 线程内联执行（此时 `_running_loop` contextvar 已由 `run_forever` 设置，`get_running_loop()` 同样可用），但**统一建议用 async 回调**。⚠️ hook 是 policy gate：回调里**不要**直接 `await gateway._execute_mcp_reload(event)`（会阻塞当前消息 dispatch 15~300s），应 `create_task` 或交后台线程（见 §4）。

### 1.3 问题3：`_execute_mcp_reload` 签名、event 字段需求、官方调用点怎么构造 event

**结论：签名 `async def _execute_mcp_reload(self, event: MessageEvent) -> str`（`run_turn.py:2568`）。event 只需 `source`（非 None 的 SessionSource）。官方调用点不构造任何东西——直接把入站 MessageEvent 传进去。插件同样直接复用 hook 的 event 即可。**

证据：
- 签名 `run_turn.py:2568`；内部对 event 的所有使用：
  - `:2579` `profile_home = self._resolve_profile_home_for_source(event.source)`（仅 multiplex 且无 home override 时）
  - `:2628` `self._mcp_reload_refresh_cached_agents(multiplex, event.source.profile)`（恒执行）
  - `:2642-2643` `session_entry = await self.async_session_store.get_or_create_session(event.source)` → `append_to_transcript(session_entry.session_id, ...)`（写发起者 transcript）
- `_resolve_profile_home_for_source`（`run.py:4489-4524`）：identity → source.profile → 路由 → active profile 逐级回退，**不依赖调用线程的 contextvar**。
- 官方调用点 `gateway/slash_commands.py:1063-1095`：
  ```python
  async def _handle_reload_mcp_command(self, event: MessageEvent) -> Optional[str]:
      ...
      if isinstance(approvals, dict) and not approvals.get("mcp_reload_confirm", True):
          return await self._execute_mcp_reload(event)          # :1073 直接传入站 event
      ...
      result = await self._execute_mcp_reload(event)            # :1089 确认后同样直接传
  ```
  指令分发入口 `run_busy.py:876-884`（`_IDLE_COMMANDS` 含 "reload-mcp"）。
- event 内部结构（`_execute_mcp_reload` 主体，`run_turn.py:2576-2649`）：
  ```python
  multiplex = bool(getattr(self.config, "multiplex_profiles", False))
  if multiplex and not get_hermes_home_override():
      profile_home = self._resolve_profile_home_for_source(event.source)
      with _profile_runtime_scope(Path(profile_home)):          # :2580 自带 multiplex scope 处理
          return await self._execute_mcp_reload(event)
  ...
  reload_scope = registry.current_scope_key() if multiplex else None   # :2590
  await self._run_in_executor_with_context(lambda: shutdown_mcp_servers(scope=reload_scope))  # :2600
  reprobe_tool_availability()                                       # :2602 同步
  with suppress_interactive_oauth():                                # :2605-2606
      new_tools = await self._run_in_executor_with_context(discover_mcp_tools)  # :2607
  ...
  self._mcp_reload_refresh_cached_agents(multiplex, event.source.profile)  # :2628 全量刷 agent cache
  ```
  注意 `registry.current_scope_key()`（`tools/registry.py:447-448`）= `hermes_home_key()`，在 `_profile_runtime_scope` 进入后即正确解析为 profile scope —— 函数**自洽**，插件无需自己算 scope。

### 1.4 问题4：`_execute_mcp_reload` 的线程/loop 模型；从插件线程调用的正确姿势

**结论：它是 async 协程，内部通过 `_run_in_executor_with_context`（依赖 `asyncio.get_running_loop()`）把 shutdown/discover 丢进线程池——设计上必须运行在**某个运行中的事件循环**上（官方 = 网关主 loop 上 await）。不能在裸后台线程里 `await`/直接调。正确姿势二选一：**

**(a) 首选 —— async hook 回调里 `asyncio.create_task`（任务在网关主 loop 上执行，与官方路径完全同构）**：
```python
task = asyncio.create_task(gateway._execute_mcp_reload(event))
_state.task = task                      # asyncio 对 task 是弱引用，必须持强引用
task.add_done_callback(_log_reload_result)
```
hook 立即返回，不阻塞 dispatch；整条 reload（shutdown/discover/refresh/transcript）在网关主 loop 上跑，与 `/reload-mcp` 执行环境逐位相同。

**(b) 次选 —— 后台线程 `asyncio.run_coroutine_threadsafe`**（loop 在 hook 里捕获）：
```python
_state.loop = asyncio.get_running_loop()          # hook（async 回调）里捕获
_state.gateway = gateway                            # 缓存 runner
# 后台线程里：
future = asyncio.run_coroutine_threadsafe(_state.gateway._execute_mcp_reload(event), _state.loop)
result = future.result(timeout=330)                 # 阻塞等待，勿在 hook/主 loop 线程里 .result()
```

证据：
- `_run_in_executor_with_context`（`run.py:4309-4313`）：`loop = asyncio.get_running_loop(); ctx = copy_context(); return await loop.run_in_executor(self._get_executor(), ctx.run, func, *args)` —— 第一行就要求**运行中的 loop**；executor = `GatewayRunner._executor`（hermes-gateway 线程池，`run.py:4346-4348`），关停期抛 `RuntimeError("Gateway is shutting down...")`（`:4338-4339`），插件应捕获。
- shutdown/discover 是**同步阻塞函数**，官方从线程池线程调用（`:2600,:2607`），不是在 MCP loop 上裸跑。
- 官方线程安全调度器样板 `safe_schedule_threadsafe`（`agent/async_utils.py:20-40`）= `asyncio.run_coroutine_threadsafe` + 失败时关闭协程防泄漏（docstring `:3-7` 明言裸 `run_coroutine_threadsafe` 在 loop 关闭竞态下会泄漏 “coroutine was never awaited”）→ **插件用 `safe_schedule_threadsafe` 更稳**（`from agent.async_utils import safe_schedule_threadsafe`，内部模块但官方自己在用）。
- `_run_on_mcp_loop`（`tools/mcp_tool_loop.py:148-184`）**不是**本路径需要的：它是"阻塞轮询等待 MCP loop 结果"的跨线程调度器（`future.result(timeout=min(0.1, remaining))` 轮询 + `is_interrupted()` 检查），**只能从后台线程用，绝不能在网关主 loop 线程同步调用**（会卡死网关）——这是给路径2 的 discover 内部用的。

### 1.5 问题5：hook 里缓存 gateway 对象、跨线程使用是否安全

**结论：安全，且是官方唯一设计的交接方式。gateway = 进程内单例 GatewayRunner；插件线程只持引用 + loop 句柄，所有状态访问都发生在主 loop 线程（经 create_task / run_coroutine_threadsafe 提交），与官方执行等位，不跨线程碰其状态。**

证据：
- 单例：`start_gateway` 仅在 `hermes_cli/gateway.py:4139` 的 `asyncio.run` 内创建一次 runner。
- 官方把 runner 交给插件的**全仓唯一入口**就是 `run_inbound.py:76`（`gateway=self`）。
- 被缓存对象的所有内部访问点（`_agent_cache`/`_agent_cache_lock` 遍历 `run_turn.py:2552-2564`、`async_session_store` `:2642`、executor `run.py:4346`）都在我们提交的协程内、即主 loop 线程执行。
- 无文档化"禁止跨线程持引用"；官方自身也在做等价传递（TUI `_sessions_lock`、ACP 等均是通过持有宿主对象在各自 loop 上操作）。
- 唯一跨线程动作 = 引用赋值 + `run_coroutine_threadsafe` 提交（线程安全 API）。**不要在后台线程直接读 runner 属性/调其同步方法。**

---

## 2. 路径2（降级）：三步从插件后台线程调用

### 2.1 问题6：`shutdown_mcp_servers` 签名、async？阻塞多久？scope 怎么传

**结论：同步函数，阻塞至多 `timeout=15.0`s，可从任意线程调用（线程安全由 `_core._lock` + 调度到 MCP loop 保证）。签名 `shutdown_mcp_servers(*, scope=None, names=None, timeout=15.0)`（`mcp_tool_lifecycle.py:133-134`）。裸调（无参数）= 进程级通配；multiplex 下必须传本 profile 的 scope。**

证据（`tools/mcp_tool_lifecycle.py:133-219`）：
- `:137-146` docstring：“`scope` restricts teardown to one multiplexed profile's servers ... Only the bare call (no `scope`, no `names`) is the process-wide wildcard: the launch profile's registry scope IS `None`”。
- `:148` `wildcard = scope is None and names is None`；`:150` `selected = [key for key in _core._servers if wildcard or _core._server_scope_keys.get(key) == scope]`。
- 内部 `_shutdown()` 是 async，经 `safe_schedule_threadsafe(_shutdown(), loop, ...)`（`:199-200`）调度到 **MCP loop** 执行，调用线程 `future.result(timeout=timeout)`（`:203`）阻塞等待 ≤15s；超时仅 DEBUG 日志（`:204-205`）。
- 所有状态读写都在 `with _core._lock:` 内（`:149-170, :189-193, :196-197, :210-213`）；`_core._servers.pop(key)`（`:191`）+ 清 connecting/error/scope/cooldown（`:210-213`）+ `_loop._stop_mcp_loop(only_if_idle=not wildcard)`（`:214`）。
- 官方调用姿势：`run_turn.py:2600` `await self._run_in_executor_with_context(lambda: shutdown_mcp_servers(scope=reload_scope))` —— 就是在线程池线程里同步调。插件后台线程 = 同等语境。

**scope 值怎么来**：官方 = `registry.current_scope_key()`（复用 `run_turn.py:2590`，仅 multiplex 时）。**⚠️ 插件后台线程没有 profile 的 contextvar（`hermes_home_override`/secret scope），直接 `registry.current_scope_key()` 会解析成 launch profile → 语义变成通配**。multiplex 下必须先 `set_hermes_home_override(profile_home)` 再取 scope（参照官方 `_profile_runtime_scope` 与 `_reregister_orphaned_adopters` 的姿势，见 §4 伪代码）。

### 2.2 问题7：`reprobe_tool_availability` 签名、async？线程安全

**结论：同步纯函数 `reprobe_tool_availability() -> None`（`mcp_tool_agent.py:141-148`），只做两个缓存失效，无 IO 无 loop 依赖，任意线程可调（官方就是在主 loop 线程同步调用的，`run_turn.py:2602`）。**

证据：
```python
def reprobe_tool_availability() -> None:
    from model_tools import _clear_tool_defs_cache
    from tools.registry import invalidate_check_fn_cache
    invalidate_check_fn_cache()
    _clear_tool_defs_cache()
```
（`tools/mcp_tool_agent.py:141-148`；docstring：破除 `check_fn` verdict cache 与 `get_tool_definitions` memo，memo 按 registry generation 键控。）

### 2.3 问题8：`discover_mcp_tools` 签名、async？从后台线程调会不会失败

**结论：同步函数 `discover_mcp_tools(allowed_mcp_names: Optional[List[str]] = None) -> List[str]`（`mcp_tool_discovery.py:552-603`），docstring（`:554`）自陈幂等（“only servers missing from a previous call are retried”）。可直接从插件后台线程调用——官方自己就是从线程池线程调的（`run_turn.py:2607`）；不需要在 MCP loop 上，内部已用 `_run_on_mcp_loop` 把实际连接调度到 MCP loop 并阻塞等待。**

证据：
- 幂等判定（`:582-586`）：`keys[name] not in _core._servers and keys[name] not in _core._server_connecting and mcp_server_enabled(cfg)` → 只有 shutdown 后才重连；连接在就跳过（= 文档说的"连接在就跳过"，这也正是 §1 事故里 recover 后 discover 空转的原因）。
- 实际连接：`register_mcp_servers`（`:492-526`）→ `_register_mcp_servers`（`:507-526`）→ `_run_discovery_pass`（`:420-458`）→ `_loop._run_on_mcp_loop(lambda: _discover_all(new_servers), timeout=min(120*waves, 300))`（`:436-439`）——**调用线程阻塞轮询等待、MCP loop 上执行连接**；超时清理 `_server_connecting` 并抛 `TimeoutError`（`:440-455`）。
- 跨进程互斥：`_acquire_discovery_lock_with_retry`（`:529-549`）：锁被别人持有则 0.5s 间隔重试，预算 `_MCP_DISCOVERY_LOCK_MAX_RETRIES = 300/0.5+20 = 620` 次 ≈ **320s**（`mcp_tool.py:689-693`），超时 fail-soft 无锁执行。→ 后台线程调用最坏情形会**阻塞 320s 等锁 + 300s 连接**。
- 配置读取带 own scope 兜底：`_owner_secret_scope()`（`:101-120`）+ `_owner_scope_home()`（`:75-79`）：调用线程无 secret scope 时绑定 owner scope（`_core._mcp_registry_scope()` 非 None 时），否则不绑（单 profile：scope None = launch profile，正常）。
  - ⚠️ multiplex：`_owner_scope_home` 从 `_core._mcp_registry_scope()` 取（该值来自 hermes_home_override contextvar）——后台线程无 override → 绑不了 owner scope → `${VAR}` 配置插值可能失败成 `{}`（docstring `:105-108` 明言 “an unscoped discover ... for a routed profile saw ZERO servers”）→ **multiplex 下插件必须先 set_hermes_home_override**（见 §4）。
- 结论：单 profile 直接调即安全；multiplex 先设 profile 上下文；不用手动 `_run_on_mcp_loop`。

### 2.4 问题9：`suppress_interactive_oauth()` 用法

**结论：ContextVar 型 context manager（`tools/mcp_oauth.py:365-373`）。官方用法 = 在调用 discover 的同一上下文里 `with` 包裹（`run_turn.py:2605-2606`）。插件后台线程直接把三步包在 `with` 里即可（同一线程上下文内调用，比官方经 `copy_context` 跨 executor 更直接）。**

证据：
- `mcp_oauth.py:365-373`：`return _contextvar_set(_oauth_interactive_enabled, False)`；`_oauth_interactive_enabled` ContextVar 默认 True（`:219`）。
- 检查点 `_is_interactive()`（`:333-339`）：`_oauth_interactive_enabled` False → 直接判非交互；否则还要 `_stdin_is_console()`（`:314-330`，Windows 需真实 console 句柄 → **网关作为服务/后台进程启动时 stdin 非 console，本来就判非交互**）。
- 触发点：OAuth 授权重定向 handler / 回调 waiter（`:806`, `:881` `_raise_if_non_interactive` → `:349-352` 抛 `OAuthNonInteractiveError`），失败即跳过该 server 并给 `hermes mcp login` 提示，不阻塞。
- 官方用法 `run_turn.py:2603-2607` 注释：“A chat command cannot finish a browser OAuth flow either: an expired token parks with a `hermes mcp login` hint”：
  ```python
  with suppress_interactive_oauth():
      new_tools = await self._run_in_executor_with_context(discover_mcp_tools)
  ```

**⚠️ 不确定项（如实标注）**：`mcp_oauth.py:365-371` docstring 声称 ContextVar “propagates from a background-discovery thread onto the coroutine scheduled (via run_coroutine_threadsafe) on the dedicated MCP event-loop thread”（#35927）；但源码中唯一显式跨线程搬运 contextvar 的机制是 `_wrap_with_home_override`（`mcp_tool_loop.py:103-121`，只搬 HERMES_HOME override），**`_oauth_interactive_enabled` 没有找到等价的显式载体**（`run_coroutine_threadsafe` 创建的 task 复制的是 MCP loop 线程的 context）。→ 跨线程传播机制**不确定**。实操上：插件与官方同姿势即可（官方行为即基准），且网关通常非 console 兜底；若追求双保险可考虑在进入 discover 前同上下文内 set（属私有 API 细节，报告不背书）。

---

## 3. 其他佐证（两条路径共用的事实）

- 注册表/连接层是**模块级全局**，插件可直接 import：官方 `/reload-mcp` 自己就 `from tools.mcp_tool import _servers, _lock, _server_visible_in_scope`（`run_turn.py:2585`）；`shutdown_mcp_servers` / `discover_mcp_tools` / `reprobe_tool_availability` / `reconnect_mcp_server` 等在官方 plugin-compat 名单（`tools/mcp_tool.py:696-751`，带 warn_once 兼容提示）。
- reload 的会话层刷新：官方链路在 `_execute_mcp_reload` 内完成（`_mcp_reload_refresh_cached_agents`，`run_turn.py:2546-2566,2628`，遍历 `_agent_cache` 逐个 `refresh_agent_mcp_tools`）；路径2 没有这一步 → 依赖每 turn prologue（`turn_context.py:511-529`，`has_registered_mcp_tools()` gate `:526`）→ **注册表修复后下一 turn 自动追回，当前 turn 不即时生效**（可接受性由插件设计决策）。
- reload 副作用：拆全部连接 + provider prompt cache 必然失效（`cli_info_mixin.py:829-836` 有专门警告）。
- 插件注册 hook 的官方 API：`PluginContext.register_hook("pre_gateway_dispatch", cb)`（`hermes_cli/plugins.py:912-914`），未知名 warn 但仍存储。

---

## 4. 确定可行的调用方式（伪代码级）

### 路径1 首选实现（hook 内 create_task，无需后台线程）

```python
# plugin/state.py —— 模块级单例（插件在 gateway 进程内被重复 import/热载，需防御性重建）
class _State:
    def __init__(self):
        self.reload_lock = threading.Lock()          # 互斥：防与用户 /reload-mcp、config watcher 并发
        self.task = None                             # 强引用，防 asyncio 弱引用回收
        self.last_reload_mono = 0.0                  # 节流时间戳（检测类插件必备）

# plugin/hooks.py
async def on_pre_gateway_dispatch(event, gateway, session_store, **kwargs):
    """pre_gateway_dispatch 回调：payload 官方契约 event/gateway/session_store（plugins.py:135-138, run_inbound.py:74-79）。
    必须 async —— 需要 asyncio.get_running_loop() 捕获主 loop；且本 hook 不在超时名单（plugins_dispatch.py:42-46），
    同步跑完，严禁在此阻塞。
    """
    if not _detect_anomaly():            # 只读检测（如 get_mcp_status() 的 connected && tools==0），纯读零副作用
        return None                      # allow 语义
    if not _State.reload_lock.acquire(blocking=False):
        return None                      # 已有 reload 在跑，跳过
    loop = asyncio.get_running_loop()    # 网关主 loop（plugins_dispatch.py:504-506：async 回调在主 loop 上 await）
    _State.loop = loop
    _State.gateway = gateway             # GatewayRunner 单例（hermes_cli/gateway.py:4139）
    _State.event = event                 # 原样持有入站 MessageEvent（含 .source，勿改）
    task = loop.create_task(_do_reload(gateway, event))
    _State.task = task                   # 强引用必须
    task.add_done_callback(_reload_done) # 消费异常 + 释放锁
    return None                          # 不阻塞 dispatch

async def _do_reload(gateway, event):
    try:
        await gateway._execute_mcp_reload(event)   # run_turn.py:2568-2649，event 只需 .source
        # multiplex scope 官方函数自带（run_turn.py:2576-2581）；refresh_cached_agents/transcript 都在内部完成
    finally:
        _State.reload_lock.release()

def _reload_done(task):
    try:
        exc = task.exception()           # 消费异常，避免 "exception was never retrieved"
        if exc: logger.warning("plugin mcp reload failed: %s", exc)
    except asyncio.CancelledError:
        pass
```

- event 长什么样：**就是 hook 收到的那个 `MessageEvent`**（`gateway/platforms/event.py:35-90`）。`_execute_mcp_reload` 只用 `event.source`（SessionSource：platform/chat_id/profile...，`session.py:64-99`）。**不需要、也不应该自己构造**。若担心后续 dispatch 改写 event（`dataclasses.replace`，`run_inbound.py:98`），可在回调里 `dataclasses.replace(event)` 浅拷贝一份再存。
- 若坚持后台线程方案：hook 里只存 `_State.loop`/`_State.gateway`/`_State.event`，后台线程 `safe_schedule_threadsafe(gateway._execute_mcp_reload(event), loop)`（`agent/async_utils.py:20-40`，比裸 `run_coroutine_threadsafe` 多防泄漏）+ `future.result(timeout=330)`，同样释放锁。

### 路径2 降级实现（后台线程三步；无 runner 可用时）

```python
# 后台线程（daemon，由 hook 的检测命中后 spawn，或定时巡检线程）
def _reload_three_step(profile_home: Optional[str], event_source_profile: Optional[str]):
    # 1) multiplex：进入目标 profile 上下文（参照官方 _profile_runtime_scope 与
    #    _reregister_orphaned_adopters 姿势：mcp_tool_lifecycle.py:116-130）
    home_token = secret_token = None
    try:
        if profile_home:
            from hermes_constants import set_hermes_home_override, reset_hermes_home_override
            from agent.secret_scope import build_profile_secret_scope, set_secret_scope, reset_secret_scope
            from pathlib import Path
            home_token = set_hermes_home_override(profile_home)
            secret_token = set_secret_scope(
                build_profile_secret_scope(Path(profile_home)), profile_home=profile_home)

        # 2) 官方等价 scope 计算（run_turn.py:2590）：registry.current_scope_key() 现在解析到本 profile
        from tools.registry import registry
        reload_scope = registry.current_scope_key() if _multiplex_enabled() else None

        # 3) 三步（全部同步阻塞；官方同款线程池语境 run_turn.py:2600-2607）
        from tools.mcp_tool_lifecycle import shutdown_mcp_servers      # 阻塞 ≤15s（timeout=15.0）
        from tools.mcp_tool_agent import reprobe_tool_availability     # 纯缓存失效，微秒级
        from tools.mcp_tool_discovery import discover_mcp_tools        # 阻塞：等锁≤320s + 连接≤300s
        from tools.mcp_oauth import suppress_interactive_oauth

        shutdown_mcp_servers(scope=reload_scope)
        reprobe_tool_availability()
        with suppress_interactive_oauth():
            discover_mcp_tools()
        # 4) 无 refresh：下个 turn prologue 自动追回（turn_context.py:526 gate 转 True 后走 :1024）
    finally:
        if secret_token is not None:
            reset_secret_scope(secret_token)
        if home_token is not None:
            reset_hermes_home_override(home_token)
    # 互斥：与主 loop 的官方 /reload-mcp 并发防护 = 插件级 threading.Lock（同 §4 路径1）
```

profile_home 的来源（无 runner 时）：缓存的 hook `event.source` → `gateway._resolve_profile_home_for_source(event.source)`（`run.py:4489`；若有 gateway 缓存）；或 `session_store` 里按 source 解析（`_generate_session_key` 带 profile 前缀）。

---

## 5. 不可行点 / 风险 / 不确定项汇总

| # | 事项 | 类型 |
|---|---|---|
| 1 | `pre_gateway_dispatch` 若无 mutation 语义误用（在回调里 `await` reload）→ 阻塞该消息 dispatch 15~300s；官方无超时保护（policy gate）。**解法：create_task/后台线程** | 风险（有解） |
| 2 | 无官方 reload 互斥（gateway 路径没有，TUI 才有 `methods_tools.py:396`）；插件须自备锁，防与用户 `/reload-mcp`、`_mcp_config_reconciler`（`run_profile_reconcile.py:316-341`）、config watcher 并发 | 风险（有解） |
| 3 | multiplex 下路径2 忘记 set profile 上下文 → shutdown 退化为进程级通配拆所有 profile；discover 读空配置（`_owner_secret_scope` 兜底失效，`mcp_tool_discovery.py:101-120`）。**路径1 无此问题**（官方函数自带 `_profile_runtime_scope`） | 风险（有解） |
| 4 | `_execute_mcp_reload` 是私有方法（下划线），`_run_in_executor_with_context`/`_agent_cache` 同理——无兼容承诺，跨版本可能改名/改签名 | 风险（接受） |
| 5 | 路径2 耗时上限：shutdown 15s/次 + discover 锁等待 320s + 连接 pass 300s —— 后台线程必须 daemon 且可放弃，绝不放主 loop | 风险（有解） |
| 6 | `suppress_interactive_oauth` 的 ContextVar 跨线程传播到 MCP loop 的机制：docstring 声称可传播（`mcp_oauth.py:365-371` #35927），但源码只找到 `_wrap_with_home_override` 一处显式搬运（`mcp_tool_loop.py:103-121`）→ **不确定**；实操以官方同姿势+网关非 console 兜底为准 | 不确定 |
| 7 | 路径2 不做 `refresh_cached_agents` → 运行中会话当前 turn 不生效，下 turn 生效（`turn_context.py:526` gate；压缩边界刷新 `conversation_compression.py:159-166` 无 gate） | 设计取舍 |
| 8 | 全量 reload 拆全部连接 + provider prompt cache 必失效（`cli_info_mixin.py:829-836`）——对"连接健康、注册表空"事故形态是最重一档；设计上应优先方案 A（`_refresh_tools`/`reconnect_mcp_server`，见 reload-architecture.md §5.1） | 设计取舍 |
| 9 | gateway 关停竞态：`_run_in_executor_with_context` 在 executor closing 时抛 `RuntimeError`（`run.py:4338-4339`）；`run_coroutine_threadsafe` 在 loop 关闭时失败且泄漏协程 → 用 `safe_schedule_threadsafe`（`async_utils.py:20-40`）并捕获 | 风险（有解） |

---

## 6. 证据索引（全为实读行号）

| 主题 | 位置 |
|---|---|
| hook 触发点/payload（`event, gateway, session_store`） | `gateway/run_inbound.py:74-79`；调用点 `:226`；`_handle_message` `:1274` |
| hook 官方契约文档 | `hermes_cli/plugins.py:135-138`（VALID_HOOKS `:108` 起）；`register_hook` `:912-914` |
| hook 派发（同步内联 / async await；pre_gateway_dispatch 无超时） | `hermes_cli/plugins_dispatch.py:42-46,29,483-519`；`hermes_cli/lifecycle.py:32-38` |
| gateway 单事件循环入口 | `hermes_cli/gateway.py:4139` |
| MessageEvent / SessionSource 字段 | `gateway/platforms/event.py:35-90`（source `:45`）；`gateway/session.py:64-99`（profile `:87`） |
| session_key 派生（event 无 session_key） | `gateway/run.py:3933-3963` |
| `_execute_mcp_reload` 全函数 | `gateway/run_turn.py:2568-2649`（scope 自洽 `:2576-2581`；shutdown `:2600`；reprobe `:2602`；discover+oauth `:2605-2607`；refresh cached `:2628`；transcript `:2641-2643`） |
| 官方调用点（直接传 event） | `gateway/slash_commands.py:1063-1095`（`:1073,:1089`）；入口 `run_busy.py:876-884` |
| `_run_in_executor_with_context` | `gateway/run.py:4309-4313`；executor `:4346-4348`；关停 guard `:4338-4339` |
| `_resolve_profile_home_for_source` | `gateway/run.py:4489-4524` |
| `async_session_store` 惰性属性 | `gateway/run.py:3563,4129-4134` |
| run_coroutine_threadsafe 泄漏防护 | `agent/async_utils.py:20-40` |
| shutdown_mcp_servers（签名/15s/线程安全/scope 语义） | `tools/mcp_tool_lifecycle.py:133-219`（`:134` timeout=15.0；`:148` wildcard；`:150` scope 匹配；`:199-205` 调度+等待；`:214` stop loop） |
| reprobe_tool_availability | `tools/mcp_tool_agent.py:141-148` |
| discover_mcp_tools（幂等/锁/接线） | `tools/mcp_tool_discovery.py:552-603`；`_register_mcp_servers` `:507-526`；`_run_discovery_pass` `:420-458`；`_acquire_discovery_lock_with_retry` `:529-549`；`_owner_secret_scope` `:101-120` |
| discover 锁/连接预算常量 | `tools/mcp_tool.py:689-693`（300s pass / 0.5s×620≈320s 等锁） |
| `_run_on_mcp_loop`（阻塞式，禁在主 loop 用） | `tools/mcp_tool_loop.py:148-184`；`_wrap_with_home_override` `:103-121` |
| suppress_interactive_oauth / ContextVar / 检查点 | `tools/mcp_oauth.py:219,314-339,342-352,365-373,806,881` |
| 每 turn 注册表→会话（gate） | `agent/turn_context.py:511-529`（`:526` gate，`:1024` 调用点） |
| TUI reload 互斥锁（参照物） | `tui_gateway/methods_tools.py:396` |
| plugin-compat 名单（公开函数背书） | `tools/mcp_tool.py:696-751` |

---

> 本报告为只读研究产物：未修改任何源码、未修改 `D:\myagent\.hermes\`、未重启 gateway、未执行任何变更命令。唯一写入文件即本文。