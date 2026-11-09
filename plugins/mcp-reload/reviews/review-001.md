# mcp-reload 第一轮 CODE_REVIEW 结论（review-001）

> **已作废（v1 评审，不适用于当前实现）**：本文评审的是 2026-09-27 的 v1 设计
> （`on_session_start` / `post_auxiliary_call` 注册、`_resolve_agent` 取 agent）。
> 该实现已被 v2「全量重载」方案整体取代，当前代码见 `plugins/mcp-reload/handler.py`（v2.1）
> 与 `requirements/requirement-full-reload.md`。本文的 PASS 结论**不得**作为 v2 的放行依据。

**审查对象**：从零开发的 mcp-reload 插件（handler.py / __init__.py / plugin.yaml / test_handler.py）
**审查方式**：独立只读子智能体，逐条对照需求文档 requirement-session-reload.md
**审查时间**：2026-09-27

## 结论：PASS（无阻塞项）

## Findings

| 编号 | 严重度 | 位置 | 问题 | 建议 |
|------|--------|------|------|------|
| F1 | 低 | handler.py:101-116 | None 守卫不对称：只检查 _shutdown_mcp_servers 和 _discover_mcp_tools，未检查 _refresh_agent_mcp_tools；ty check 报 1 条真实诊断 | 守卫条件加 `or _refresh_agent_mcp_tools is None` |
| F1b | 低（环境性误报） | handler.py:29-31,66,79 | ty 5 条 unresolved-import（tools.mcp_tool_lifecycle 等），为环境性误报，模块在 hermes-agent 运行进程内均存在 | 无需改码 |
| F2 | 低 | handler.py:195 | 注释行号不准确：docstring 称 auxiliary_hooks.py:140，实际 _fire 在 177 行 | 注释改为 177 |
| F3 | 中（需人工确认） | handler.py:_do_reload | 与 /reload-mcp 的 parity 差异：①reprobe_tool_availability ②enabled_override，插件未做 | 由需求方确认是否补齐 |
| F4 | 提示 | test_handler.py | _resolve_agent 两策略无单元测试（需求未要求） | 加固建议 |
| F5 | 提示 | git/workspace | 红线核对通过；__pycache__ 副产物提交前清理 | 提示 |

## 审查要点验证（8 项全部通过）

1. on_session_start 注册正确（__init__.py:22 ctx.register_hook；真实触发点 conversation_loop.py:792-795）
2. post_auxiliary_call 的 aux_task=="compression" 判断正确（全链路核实）
3. 强制重载路径 shutdown → discover → refresh 顺序严格（TC-17 实测）
4. agent 获取两途径均真实可行（cli._active_agent_ref + tui_gateway.server._sessions）
5. 异步化正确（daemon 线程，回调毫秒返回）
6. 去抖正确（按 session_id 的 in_progress 集合 + 锁）
7. 测试覆盖完整（17 用例 ALL PASS）
8. 红线全部满足（未 commit、未碰生产目录、未重启 gateway）