# 守卫 A 的 O(n²) 性能缺陷（已修复）

- 发现日期：2026-09-29
- 发现途径：守卫 D 修复的独立对抗测试
- 确认方式：PM 独立复现测量
- 状态：**已修复并验证**（2026-09-29，用户批准一并处理）

## 问题

守卫 A（`_guard_hermes_config` → `_judge_terminal` → `_judge_terminal_segment`）
对**裸词无分隔符**的长命令呈二次增长。一条 96KB 的 terminal 命令即可让同步的
`on_pre_tool_call` 阻塞超过 45 秒。

## 实测标度

环境：Windows 10 + git-bash，Python 3.14.7，每档独立子进程 + 45s 超时。

| token 数 | 字符数 | 裸词输入 | 分号分隔输入 |
|---|---|---|---|
| 500 | 4 KB | 0.126 s | 0.060 s |
| 1000 | 8 KB | 0.432 s | 0.122 s |
| 2000 | 16 KB | 1.650 s | 0.239 s |
| 4000 | 32 KB | 6.361 s | 0.471 s |
| 8000 | 64 KB | 25.470 s | 0.956 s |
| 12000 | 96 KB | **> 45 s（超时）** | 1.425 s |
| 16000 | 128 KB | **> 45 s（超时）** | 1.907 s |

裸词输入每翻倍涨约 4 倍（干净二次）；分号分隔形态为线性。

## 根因

`_command_word(seg)` 是 `seg` 的纯函数（只读模块级正则 + `seg`），但有 **5 处调用点**，
其中 3 处在逐 token 的循环体内（`_judge_terminal_segment` 的
`for m in _PATH_TOKEN_RE.finditer(seg)` 与随后的 `protected` 结果循环），
使得：

    复杂度 = token 数 × 段长 = O(n²)

> **踩坑记录（2026-09-29）**：PM 最初只改了 `handler.py:1079` 一处（把调用提到
> 循环外），实测仅从 25.47s 降到 12.61s，**仍是二次**。用 cProfile 定位后才发现
> `_command_word` 总共被调用 4001 次（= 1 + token 数），其余 4 处调用点未改。
> 最终改为在函数内部加有界记忆化——一处修复全部调用点，diff 更小。
> 教训：优化热点前先用 profiler 确认真实调用次数，不要凭代码阅读推断。

## 修复

在 `handler.py` 的 `_command_word()` 内加有界记忆化（`_CMD_WORD_CACHE`，上限 16，
超出即 clear）。判定逻辑逐字节未动，纯性能优化。同时把 `handler.py:1079` 的
局部提升回退，保持单一机制、diff 最小。

## 修复后实测

| token 数 | 字符数 | 裸词输入 | 修复前 |
|---|---|---|---|
| 500 | 4 KB | 0.027 s | 0.126 s |
| 1000 | 8 KB | 0.052 s | 0.432 s |
| 2000 | 16 KB | 0.106 s | 1.650 s |
| 4000 | 32 KB | 0.214 s | 6.361 s |
| 8000 | 64 KB | 0.422 s | 25.470 s |
| 12000 | 96 KB | 0.637 s | **> 45 s（超时）** |
| 16000 | 128 KB | 0.838 s | **> 45 s（超时）** |

每翻倍涨约 2 倍 → **线性**。128KB 命令从超时降到 0.84s。

## 验证

1. 既有测试：`test_handler.py` → `ALL PASS (29 scan + 4 hook + 442 new)` 零回归
2. 差分验证：加载修复前/后两个 handler，对 35 条命令（写操作 / 读操作 /
   wrapper 前缀 / 嵌套载体 / 路径形态 / 空输入）逐条比对判定 → **0 条不一致**

## 与守卫 D 修复的关系

**无关且不冲突**。守卫 D 修复只替换 `GUARDS[0]`（`_guard_gateway_cmd`），
不触碰守卫 A。本缺陷独立存在、独立修复、独立验证。

## 复现

```
python D:\myagent\.hermes\cache\scratch\guard_d_verify\pm_guardA_scale.py
python D:\myagent\workspace\project\hermes-plugins\plugins\write-guard\test_guardA_diff.py
```
