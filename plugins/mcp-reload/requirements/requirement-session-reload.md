# mcp-reload 插件需求（2026-09-27）

## 目标
解决 Hermes MCP 工具表与服务端脱节后不自愈的问题：在会话开始时和上下文压缩后，自动强制重载 MCP 工具表，确保注册表与服务端一致，无需人工干预、无需重启 gateway。

## 技术路径（已论证可行，有源码依据）
1. **会话开始重载**：注册 `on_session_start` hook（Hermes 正式插件事件，`agent/conversation_loop.py` 触发，每会话一次），回调中执行 MCP 强制重载
2. **压缩后重载**：注册 `post_auxiliary_call` hook，判断 `aux_task == "compression"`（压缩是辅助模型调用，压缩完成后该 hook 触发），执行 MCP 强制重载
3. **重载逻辑（必须走强制重拉，非幂等）**：
   - shutdown 现有 MCP 连接（`tools.mcp_tool_lifecycle.shutdown_mcp_servers`）
   - 重新 discover（`tools.mcp_tool_discovery.discover_mcp_tools`，重新连接 + 拉取 tools/list）
   - 刷新会话 agent 工具（`tools.mcp_tool_agent.refresh_agent_mcp_tools`）
   - 注意：普通 `discover_mcp_tools` 是幂等的（连接存在就跳过），**不能用它做重载**；必须走 shutdown + discover + refresh 的强制路径（同 /reload-mcp 的实现）

## 约束
- 现有插件/guard 行为保持不变
- 实现方式由你自行决定；遇到项目内已有惯例遵循惯例

## 红线
- 只允许创建/修改本插件目录（plugins/mcp-reload/，相对于项目根）下的文件
- 禁止修改生产目录 `<HERMES_HOME>/plugins/` 下任何文件
- 禁止 git commit / push
- 禁止重启 gateway（插件通过 reload-plugins 热加载生效）

## 验证
- 单元测试：模拟 on_session_start 和 post_auxiliary_call（aux_task=compression）触发，验证重载逻辑被正确调用；验证非压缩的辅助调用不触发重载
- pyright 检查通过

## 验收流程（必须严格执行）
1. 开发完成后，必须派**独立的子智能体**（非开发智能体）对实现进行严格 code review
2. 审查标准：逐条对照本文档需求，检查实现是否正确、完整、无过度实现、无遗漏
3. 子智能体反映的所有问题必须全部修复
4. 修复后复审（可多轮），直至独立子智能体审查无任何问题
5. 每轮 review 结果写入 reviews/ 目录

## 交付
- 中文汇报：改动内容、自测结果（开发智能体）；review 结论（独立子智能体）