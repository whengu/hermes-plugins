# mcp-reload v2 独立审查结论（历史轮次）

> **文档状态：历史结论，不构成当前实现的放行依据。**
> 本文审的是 v2 实现（`on_session_start` 之后的「全量重载」方案首版）；当前交付为 v2.1，
> 其独立审查见 `../../../../hermes-plugins-audit/mcp-reload.md`，修复与复核记录见同目录
> `fix-mcp-reload.md`。本文的 PASS 只对 v2 有效。
>
> **归位说明**：本文原在 `design/review-v2-20260928.md`。评审结论属于 `reviews/` 序列
> （`review-001.md`、`review-002.md` 之后），不应放在 `design/`；本次按 MEDIUM-6 归位，
> 并修正了两条以“当前部署为单 profile”为由关闭的项——该前提与运行事实相反。

审查人：独立只读子智能体
审查对象：`plugins/mcp-reload/` 下 `handler.py`、`__init__.py`、`plugin.yaml`、`test_handler.py`（v2 全新建）
审查轮次：2026-09-28（历史事实）

## Verdict：PASS（带关切项）——无 BLOCK

- v2 目标形态下 R1-R4 全部满足，与可行性报告伪代码一致
- 开发方声称全部独立核实属实（14 用例、pyright 0 errors、红线合规）
- 独立复跑：pytest 14 passed / pyright 0 errors, 0 warnings

## 处置决定

| 项 | 级别 | 处置 |
|---|---|---|
| MEDIUM-1 降级路径 profile 解析失败回退 scope=None → 通配拆所有 profile | 中 | **v2 登记边界，不修**。判定条件：`hermes config get gateway.multiplex_profiles` 为 true 时本项成立（原“当前部署为单 profile”的关闭理由与运行事实相反，已作废）。v2.1 已改为「解析不出可证明 scope 就拒绝执行（`_ScopeRefused`），绝不通配」，见审查报告 HIGH-2。 |
| MEDIUM-2 multiplex 下检测视图=launch 视图，与修复作用域错位 | 中 | **v2 登记边界，不修**。判定条件同上（`gateway.multiplex_profiles` 为 true 时成立）。补充：当前内核的主适配器路径已在 hook 之前绑定被路由 profile 的 scope（`gateway/run_adapters.py` 的 `_async_profile_runtime_scope`），因此“检测视图=launch 视图”对主路径不再成立；webhook/relay 入口的错位由 v2.1 的「检测与修复统一 scope」处置。 |
| LOW-1 首选路径失败观测缺口（官方吞异常，R4 失败日志不可达） | 低 | **v2 已修复**：`_on_reload_done` 在 `task.exception()` 为 None 时按状态语义复查指纹，仍命中即补打“失败：reload 完成但指纹仍命中”；成功打“成功：full reload 完成”。 |
| LOW-2 每次 dispatch `get_mcp_status` 亚毫秒开销 | 低 | 接受现状（与“轻量只读”表述相符；v2.1 措辞已改为“只读但会读配置与 profile secret 映射”） |
| LOW-3 状态簿记小瑕疵（task 锁外赋值注释不符、degraded_thread 不清理） | 低 | v2 接受现状；v2.1 已修（task 赋值进锁、worker 收尾清理线程引用） |
| 观察项：与官方 `/reload-mcp` 并发无法被插件锁串行化 | — | 设计残留（`feasibility-pathB.md` §5 风险 2 已声明），内核内部锁保证数据安全；v2.1 把 plugin.yaml 的互斥表述限定为“仅插件自身重载之间” |
| 不确定项：插件热载重复注册 | — | 未找到 Hermes 运行时热载证据；平台仅启动期注册则无影响 |

## 需求符合性

R1 ✅ / R2 ✅ / R3 ✅ / R4 ✅（LOW-1 修复后 R4 失败日志在首选路径亦可达）

> 注：以上 ✅ 针对 v2 交付时的需求文本。v2.1 的检测语义已收紧（基线 + 连续采样 + 持续时长），
> 需求文本同步见 `requirements/requirement-full-reload.md`。

## 文档修订留痕

- **改了什么**：从 `design/review-v2-20260928.md` 移到 `reviews/review-003.md`；标题去掉日期；
  两条 MEDIUM 的“当前部署为单 profile，不在实际路径”改为“`gateway.multiplex_profiles` 为 true
  时本项成立”；补充 v2.1 对这两条的处置与主适配器路径的内核事实；新增本留痕段。
- **为什么**：审查报告 MEDIUM-6 指出——评审结论放在 `design/` 会被当成设计输入；用易变事实
  （当前部署形态）关闭 finding 会让后来者把“已评估”误读成“已安全”。仓库规则也要求文档标题/
  文件名不带日期、不写易变断言。
- **影响面**：只影响文档引用路径与历史结论的适用边界；不改变任何代码行为。原
  `design/review-v2-20260928.md` 已删除，引用该路径的地方应改指本文。
