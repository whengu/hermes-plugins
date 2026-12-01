# time-tick 验证记录 verify-001

验证人：主 Agent（独立于实现 subagent 与修复 subagent）
环境：Windows / git-bash / Hermes 本地安装（`D:\Project\guwh\hermes-agent`）
验证对象：已部署到 `D:\myagent\.hermes\plugins\time-tick\` 的 v1.0.0

## 1. 门禁（真实执行，非自述）

| 门禁 | 命令 | 结果 |
|---|---|---|
| 单元测试 | `python -m pytest tests/ -q`（源目录与部署目录各一次） | **14 passed**，exit 0 |
| 静态类型 | `pyright .` | **0 errors, 0 warnings, 0 informations**，exit 0 |
| 静态类型（第二实现） | `ty check .` | **All checks passed!**，exit 0 |
| 启动期语法扫描 | `python -W error::SyntaxWarning -c "ast.parse(...)"` 全量 .py | 无输出，exit 0 |

## 2. 加载验证（部署副本，非源目录）

以宿主同一命名规则加载部署副本：

```
loaded  : hermes_plugins.time_tick
hooks   : [('pre_llm_call', 'on_pre_llm_call')]
interval: 900
sample  : [time-tick] Now: 2026-12-01 18:01 Tue UTC+08:00 (auto-injected; no stamp = under 15 min since the last; do not reply to this line)
```

- 只注册 `pre_llm_call` 一个 hook，与设计一致。
- 相对导入在 `hermes_plugins.time_tick` 包上下文中正常解析。
- 采样行全 ASCII、分钟精度、`UTC+08:00` 偏移正确。

## 3. 安装验证

| 项 | 结果 |
|---|---|
| 同名冲突检查（`grep '^name: *time-tick *$'`） | 无冲突 |
| 落位文件 | `plugin.yaml` `__init__.py` `handler.py` `README.md` `tests/test_handler.py`（共 5 个，未拷 `__pycache__` / `.pytest_cache` / `pytest_run.log`） |
| 逐文件 sha256（源 vs 部署） | 5/5 一致 |
| `hermes plugins list` | `time-tick / enabled / 1.0.0 / user` |
| 启用副作用 | `hermes plugins enable time-tick` 输出 `Gateway reloaded plugins — active in the running gateway now: hooks`（无需手动重启 gateway） |

## 4. 端到端注入验证（真机跑一轮）

```
hermes -z "只回复两个字：收到。不要调用任何工具。"
→ 收到。
```

查 `state.db` 该会话（`local-8c689f03…`）用户行：

- `content`：`只回复两个字：收到。不要调用任何工具。` —— **干净，无注入**
- `api_content`：同上 + `\n\n[time-tick] Now: 2026-12-01 18:01 Tue UTC+08:00 (auto-injected; ...)`

**结论：注入确实只落在请求态的 `api_content` 侧车，正文（也就是会被展示、被普通读取的历史内容）保持干净。**

## 5. A8「不改写历史」的全库断言

| 断言 | 结果 |
|---|---|
| 全库消息行数 | 116815 |
| `api_content LIKE '%[time-tick] Now:%'` | **1**（就是第 4 节那条验证会话的首轮） |
| `content LIKE '%[time-tick]%'` | 29，**逐条核对后全部排除**：24 条是 tool 结果（我读代码/跑测试的输出）、3 条是 assistant 回复、2 条是 user 角色但实际是**派给 subagent 的任务描述**（session `20261201_173019_198a10…`，内容以 `CONTEXT: ## 你的任务 实现一个 Hermes Agent 插件…` 开头） |
| `role='user' AND content LIKE '%do not reply to this line)%'` | 1，即上述派单 prompt；**真实用户消息 0 条** |

**结论：没有任何一条真实用户/助手消息的正文被注入或改写；注入只出现在本轮新行的侧车里。**

## 6. 覆盖到与未覆盖到的（诚实边界）

已覆盖：首轮注入、冷却内不注入、到期注入、会话隔离、确定性、格式、无 `hermes_time` 降级、异常 fail-open、注册契约、静态检查、安装、真机端到端、全库历史未被污染。

**未覆盖（需用户知情）**：
- `/retry`、`/undo` 后重新上报首轮的行为只有**单元测试**覆盖（假 `is_first_turn=True`），未在真机交互会话中实跑。
- 多模态消息（内容为 list）路径未真机验证；按宿主实现走 durable text part，插件零分支。
- 多 profile 场景未部署验证（插件的 profile 镜像问题见 `hermes-plugin-dev` 运维坑位：profile 会话看不到主目录插件，需要时另行镜像）。
- 部署目录未放 `__pycache__`，首次加载会重新编译，属正常。

## 7. 结论

**通过。** 三个门禁全绿、装机 sha 一致、插件已在网关进程内激活、真机注入链路可用且不污染历史。

## 8. 追加：v1.0.1 话术精简后的复验

改动：注入行由

```
[time-tick] Now: 2026-12-01 18:01 Tue UTC+08:00 (auto-injected; no stamp = under 15 min since the last; do not reply to this line)
```

精简为

```
[system: time-tick] 2026-12-01 18:14 Tue UTC+08:00
```

`system:` 前缀本身表达"系统注入的事实、不是用户消息、无需回应"，故删除括号内的说明与"勿回复"指令。字符数由 134 降到 49（约 −63%）。

复验结果：

| 项 | 结果 |
|---|---|
| pytest | 14 passed，真实 exit 0 |
| pyright / ty | 0 errors / All checks passed |
| 部署 sha（4 个变更文件） | 全部一致 |
| `hermes plugins list` | `time-tick / enabled / 1.0.1` |
| 真机一轮 | `content` 干净；`api_content` = 原文 + `\n\n[system: time-tick] 2026-12-01 18:14 Tue UTC+08:00` |
| 旧格式残留 | 无 |

连带修正：测试 A7 中 `line.split("Now: ")` 的解析改为 `split("] ")`（原写法依赖已删除的 `Now:` 前缀）。

