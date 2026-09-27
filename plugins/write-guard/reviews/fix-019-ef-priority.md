# fix-019：E/F 优先级修复 + 需求文档修改审计链记录

日期：2026-09-27 ｜ 范围：plugins/write-guard/（handler.py / test_handler.py / plugin.yaml /
reviews/ 新增本文件）｜ 触发：终端命令审批需求（requirement-20260927）验收 CODE_REVIEW，
发现 1 MEDIUM + 1 LOW。

## 1. CODE_REVIEW 发现与处置

### MEDIUM：E 与 F 同时命中时处置矛盾
- **现象**：轮询顺序 [D, C, E, F, G, A, B] 中 E（approve）排在 F（block）之前。对同时含
  gateway+动词与 py_compile 的命令（如 `gateway restart; python -m py_compile x.py`），E 先命中
  返回 approve 弹卡，F 的「直接阻止、不弹审批」不成立；与 D 的 block 优先处理不一致；且无
  E+F 组合测试锁定该行为。
- **处置**：GUARDS 轮询顺序调整为 **[D, C, F, E, G, A, B]**——F 提至 E 之前，与 D 的
  block 优先保持一致（fail-closed）：同时命中 F 与 E 时直接阻止、不弹审批。
- **影响面**：仅「同时含 py_compile 与 gateway+动词」的命令处置由 approve 变为 block。
  E 单独命中（TC-EF-01/02/03、TC-EG-01~11）与 F 单独命中（TC-EF-06~09）行为零变化
  （既有测试全部原样通过，无需调整——TC-EF-01/02/03 命令不含 py_compile，不在受影响面内）。
- **新增组合测试**：TC-EF-11~16（terminal/execute_code 双工具、段序正反转、D+F 组合、
  E/F 单独命中负例对照），锁定「E+F → block」行为防回潮。

### LOW：需求文档被修改超出三文件清单
- **事实**：requirements/requirement-20260927-terminal-approve.md 在开发期间被修改
  （当前实现状态/验收流程节更新、红线路径改相对路径、验收流程节更新）。
- **审计结论**：修改来源是**主 Agent 的任务 setup 更新**，不是开发子智能体越界；修改内容
  与实现现状一致，**无需恢复**。
- **审计链落档**：本文件即为该修改的审计链记录（按 CODE_REVIEW 要求落 reviews/，
  保持需求文档现状不动）。

## 2. 改动清单

| 文件 | 改动 |
|---|---|
| handler.py | GUARDS 顺序 [D,C,E,F,G,A,B] → [D,C,F,E,G,A,B]；模块 docstring 守卫总览 E/F 对调；轮询顺序注释补 fix-019 理由；on_pre_tool_call docstring 顺序同步 |
| test_handler.py | run_operation_guards 新增 TC-EF-11~16（E+F 组合 → block，含消息精确断言） |
| plugin.yaml | description 守卫总览 [E]/[F] 顺序对调与新轮询顺序一致；version 1.4.0 → 1.4.1 |
| reviews/fix-019-ef-priority.md | 本文件（新增） |

红线遵守：未触碰生产目录 `<HERMES_HOME>/plugins/write-guard/` 下任何文件；未 git
commit / push；未修改 `__init__.py`；requirements/ 未做恢复性修改（LOW 项结论=无需恢复）；
改动前已备份 .bak（handler.py.bak / test_handler.py.bak / plugin.yaml.bak）。

## 3. 验证结果（实跑）

- `python test_handler.py`（Hermes venv Python 3.11.16）：**ALL PASS**
  （29 scan cases + 4 hook cases + 435 new cases，含新增 TC-EF-11~16）。
- `npx pyright handler.py test_handler.py`：**0 errors, 0 warnings, 0 informations**。
- 行为核对：`gateway restart; python -m py_compile x.py`（terminal）与
  `subprocess.run(['gateway', 'restart']); import py_compile`（execute_code）均由 F 先命中
  返回 block（无 rule_key、消息=_PY_COMPILE_BLOCK_MESSAGE），不再弹审批卡。
