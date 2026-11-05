# lf-normalizer 设计

## 1. 背景与根因

本工程 `.gitattributes` 已定 `* text=auto eol=lf`（统一 LF）。但 `skill_manage` 工具落盘走
`atomic_write_text()` → `_atomic_write()`，其文本分支 `os.fdopen(fd, "w", ...)` **未传 `newline`**，
Python 默认按 `os.linesep` 翻译换行：Windows 落 CRLF，Linux/macOS 落 LF。且它是临时文件+rename
整体覆盖，不读原文件行尾，所以一个原本 LF 的 skill 文件被 `skill_manage` 改一次就整变 CRLF。

后果：与工程 `eol=lf` 标准持续背离；`.sh` 脚本若被转成 CRLF，在 bash 下 `$'\r': command not found`
直接坏；每次 `skill_manage` 之后都要人工查行尾、手工归一，靠记性维持。

`write_file` / `patch` 工具是字节透传（不翻译换行），所以问题**只出在 `skill_manage` 一条路**。

## 2. 目标 / 非目标

目标：`skill_manage` 落盘后，被触碰 skill 目录内的文本文件自动保持 LF，无人工介入。

非目标：
- 不改 `write_file` / `patch`（它们本来就字节透传，无问题）。
- 不做全库批量转换（历史 CRLF 文件随下次编辑自然收敛；本插件只处理刚被 `skill_manage` 触碰的 skill）。
- 不改上游 `hermes-agent` 源码（避免 fork 漂移）。
- 不做任何 block / 审批 / 改写工具结果——纯观察者。

## 3. 已核实事实（实现依据，非推测）

- 工具名就是 `skill_manage` 一个，无独立批量工具名；批量走同工具 `operations` 参数，schema
  `SKILL_MANAGE_SCHEMA` 顶层 `required: ["operations"]`，每个 operation 至少含 `name` / `action`。
- `post_tool_call` 发射：`model_tools._emit_post_tool_call_hook()` → `invoke_hook("post_tool_call", ...)`，
  回调实参为 `tool_name` / `args` / `result` / `duration_ms` / `status` / `error_type` /
  `error_message` / `middleware_trace` + `_CallIds` 提供的一组调用 id。
- 该 hook 是观察者：发射点在 `except` 里只 `logger.debug`，插件异常不影响工具结果（fail-open）。
- **不依赖 `result` 定位文件**：`create` 成功结果里根本没有 `file_path` 字段
  （只有 `path` / `skill_md` 等），`result` 不能作为可靠的文件级定位来源。
- skill 名 → 目录的权威解析是 `tools/skill_manager_tool._find_skill(name)`，它遍历
  `get_all_skills_dirs()`（**含 `skills.external_dirs`**）。本插件复用同一解析，因此不产生
  "工具能写到、插件归一不到" 的死角。
- 写盘根因位置（仅作说明，不在本插件修改）：`utils.py` 的 `_atomic_write` 文本分支缺 `newline` 参数。

## 4. 方案

注册 `post_tool_call` 观察者回调 `on_post_tool_call(tool_name, args, **kwargs)`：

1. `tool_name != "skill_manage"` → 立即 `return None`（零副作用、零日志）。
2. 从 `args` 取 `operations`（兼容单操作形态：`args` 直接含 `name`/`action` 时视作单元素），
   收集 `operations[*].name` 去重；无有效名字 → `return None`。
3. 对每个 skill 名调 `_find_skill(name)` 解析目录；解析失败/目录不存在（如 `delete` 操作后）→ 跳过，
   并按 §6 记一条 WARNING（降级不许静默）。
4. 目录内按**扩展名白名单**（`.md .py .sh .json .yaml .yml .txt`）收集文本文件，逐个归一；
   递归不跟随符号链接，跳过点号开头子目录与 `SKIP_DIR_NAMES`（缓存/锁/版本库），
   单个 skill 最多处理 `MAX_FILES_PER_SKILL` 个文件。
5. 全程异常 → `logger.warning` + `return None`，绝不抛出。

### 4.1 单文件归一算法（防数据损毁，硬性顺序）

```
读满字节 before            # 一次 read() 读全，禁止流式半读
assert before 非空          # 空内容一律拒绝写回（曾因先 open('w') 截断把文件清成 0 字节）
after = before.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
after == before            → 跳过（已是纯 LF，不写、不动 mtime，幂等）
before 不含 b"\r"          → 跳过（无换行可归一，或二进制）
超单文件字节上限           → 跳过（上限常量 `MAX_FILE_BYTES`，记 WARNING，见 §6）
写回必须二进制模式 open(p,"wb")   # 文本模式会再次触发 os.linesep 翻译，等于白干
重读校验：重读内容必须与 expected = before.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
        **精确相等**，且 CR 计数归零
        （不可写成"把结果换回 CRLF 是否等于原文"—— 混合行尾输入下必然误判，会把
        正确的归一回滚掉；该错误已被单测 case_mixed_endings 抓到过）
校验不过 → 立即用 before 原样写回并告警
```

只写"确实含 CR 的文件"，其余一律不打开写句柄。

### 4.2 为什么归一整个 skill 目录而不是 `args.file_path` 指的那一个

`operations` 可含多操作、`file_path` 可缺省（`create`/`patch` 默认 SKILL.md），逐个推算落点要复刻
一遍工具语义，脆且易漂。改为"归一该 skill 目录内白名单文本文件"：范围有界（单个 skill 目录）、
幂等（已 LF 不写）、且顺带把同目录历史 CRLF 文件一并收敛，正向服务于"统一"目标。

## 5. 边界与安全

- 只写 `_find_skill` 解析出的目录内的文件：被点名的每个 skill 各自只写**它自己**解析出的
  那一个目录，**不扫盘、不往解析结果之外的目录写、不碰 `plugins/`**。
- 不硬编码任何绝对路径；解析完全委托 `_find_skill`，因此 external skill 目录、多 profile、
  `skills.create_dir` 都跟随工具的真实落点。
- `.sh` 必须 LF——本插件的方向就是 LF，不存在把 `.sh` 写坏的可能。
- 不引入第三方依赖（`python_dependencies` 留空）。
- 回调在工具调用同步路径上执行，因此禁止任何网络/子进程/全盘扫描；工作量由 handler.py 的
  三个模块级常量给出硬上界：单次调用 skill 数 `MAX_SKILLS_PER_CALL`（收集姓名到上限即止）、
  单 skill 文件数 `MAX_FILES_PER_SKILL`（收集到上限即止）、单文件字节数 `MAX_FILE_BYTES`
  （超限跳过并记 WARNING）。具体数值以 handler.py 常量定义现值为准，本文件不复制快照。
- 自身幂等，重复触发无害。

## 6. 可观测性

**级别传导机制（源码依据：`hermes-agent` 的 `hermes_logging.setup_logging()`）**：config.yaml 的
`logging.level` 会被**同时**用作 root logger 级别与 `agent.log` 文件 handler 级别；当该值为
WARNING（当前部署配置，现查 config.yaml 为准；本插件方案不得依赖调低此配置）时，INFO/DEBUG
记录在 root logger 处即被过滤，**永不落盘**。因此日志能否作为验收证据只取决于级别：
WARNING 及以上必可见，INFO 及以下必不可见。"日志里没有记录"由此**不能**当作"插件没运行"的判据。
观察者语义不变：无论记什么级别，返回值恒 None、异常一律不上抛（fail-open 但不静默）。

各级别分工（这是验收前提，不是风格偏好）：

- **WARNING**（每条都对应"真的动了盘"或"真的降级"，动一次盘只记一条）：
  - 实际归一并写入成功：文件路径、CRLF 数、孤立 CR 数、字节变化 before→after；
  - 降级分支：`tools.skill_manager_tool` 模块/import 取不到 `_find_skill`、`_find_skill` 调用抛异常、
    skill 目录解析不到或已不存在（含 `delete` 之后）、单文件读取/写回失败、超字节上限跳过、顶层兜底异常。
- **ERROR**：归一后重读校验不通过、已用原字节回滚；校验失败且回滚也失败（需人工处理）。
- **DEBUG**（当前日志级别下不可见，不作为验收证据）：每次调用的按状态计数汇总——只统计
  白名单内被检视过的文件（已 LF / 空 / 超字节上限等状态），非白名单文件根本不进入统计；
  防刷屏，刻意留痕于不可见级别。

## 7. 测试矩阵（`test_handler.py`，直接调回调，不起 Hermes）

| # | 场景 | 期望 |
|---|---|---|
| 1 | 非 `skill_manage` 工具 | 不触碰文件系统，返回 None |
| 2 | CRLF 的 SKILL.md | 变纯 LF，内容等价，日志留痕 |
| 3 | 已纯 LF | 不改写（mtime/字节不变） |
| 4 | CRLF 与 LF 混合 | 归一为纯 LF |
| 5 | 空文件 | 拒绝写回，保持 0 字节（防截断回归） |
| 6 | 二进制文件（含 `\r\n` 字节序列） | 跳过（不在白名单扩展名内） |
| 7 | `.sh` 含 CRLF | 归一为 LF |
| 8 | `operations` 多元素 | 全部覆盖 |
| 9 | 单操作形态（`name`/`action` 在顶层） | 兼容 |
| 10 | skill 名解析不到 / 目录已删 | 跳过不抛 |
| 11 | `_find_skill` 抛异常 | WARNING + 返回 None，不上抛 |
| 12 | `args` 非 dict / 为 None | 返回 None，不上抛 |
| 13 | skill 目录内点号开头/缓存子目录（如 `.locks/`） | 不触碰；常规子目录（如 `references/`）照常归一 |
| 14 | 写回抛 `OSError` | 状态 `error`，文件保持原始字节，不留半截内容 |
| 15 | `normalize_file` 状态机 | CRLF 文件 / 已 LF 文件 / 空文件分别返回 `normalized` / `clean` / `empty` |
| 16 | 归一成功 | 恰好记 WARNING，含路径、CRLF 数、前后字节数（标准库 logging 捕获断言级别） |
| 17 | 纯 LF 命中 | 不产生 WARNING 及以上日志（降噪回归护栏） |
| 18 | skill 目录解析不到 | 记 WARNING（降级分支必须可见，不许静默） |

## 8. 部署与生效

- 源：本工程 `plugins/lf-normalizer/`；部署：复制 `__init__.py handler.py plugin.yaml` 到
  `get_hermes_home()/plugins/lf-normalizer/` **顶层**（嵌进子目录会被加名字空间前缀），
  并同步到各 worker profile。逐文件 `md5sum` 校验。
- **备份一律放 `plugins/` 之外**：`plugins/` 下任何含 `plugin.yaml` 的子目录都会被当独立插件扫描，
  同 key 冲突时后来者胜 → 备份目录会顶掉主插件。
- 插件**不热加载**：已部署 ≠ 已生效。新开进程/新会话加载；运行中的 gateway 需重启（由用户执行）。

## 9. Alternatives（考虑过且不选的理由）

| 方案 | 不选理由 |
|---|---|
| 以 CRLF 为标准，反向统一全库 | 与本工程已提交的 `eol=lf` 直接冲突；git blob 现为 LF，反向统一等于把仓库标准推翻；且 8 个 `.sh` 转 CRLF 后在 bash 下直接不可用 |
| 改上游 `utils.py` 的 `_atomic_write` 补 `newline="\n"` | 一处修复最彻底，但它影响**所有**文本写入路径（不止 skill），并产生 fork 漂移，升级需持续 rebase；且该行为变更应由上游决策。留作向上游提 PR 的内容 |
| 在 `skill_manage` 调用点包一层（改 `tools/skill_manager_tool.py`） | 仍是改上游源码；且只覆盖 skill_manage，未来新增写盘路径照样漏 |
| cron 定时全库扫描归一 | 有时间窗（cron 间隔内文件是 CRLF，期间被消费）；全库扫描与"不扫盘"纪律冲突；且无法解释"是谁改的" |
| 纯人工：每次 `skill_manage` 后自查行尾 | 靠记性，正是本轮已实际踩到的失效模式（忘了查 → 文件悄悄变 CRLF → 下次 diff 整文件翻动） |
| `pre_tool_call` 拦截改写 args | 改的是入参不是落盘结果，`skill_manage` 内部仍会翻译换行；且观察者无需拦截能力 |

## 10. Risks 与对策

| 风险 | 对策 |
|---|---|
| fail-open 静默失效（handler 半损坏时归一不干活、无感知）——**最危险** | 测试矩阵覆盖异常路径**与日志级别（#16~#18）**：归一成功、降级、回滚全部落在 WARNING/ERROR，在当前 `logging.level: WARNING`（现查配置为准）下必然落盘。曾经的失效模式正是"成功路径记 INFO→被日志级别过滤→0 行日志"，让"没日志"被误读成"没运行"（可验收性缺陷，已修复并把级别钉进测试）；部署后必须打一发"已知 CRLF 靶形"做现场自证，证据 = `agent.log` 出现 WARNING 归一记录**或**靶文件磁盘 CR 计数归零，仅看 `plugins list` 为 enabled 不算部署完成 |
| 写坏文件（截断/内容漂移） | 算法硬性"读满→断言非空→二进制写→重读校验→不过则回滚原字节"；测试 #5 专门锁这个回归 |
| 备份目录顶替主插件 | 备份出 `plugins/`；部署后核对 `hermes plugins list` 该 key 仅一条 |
| 同步路径上拖慢工具调用 | 无网络无子进程；已 LF 文件不写句柄；实测在测试中计量 |
| 误触非 skill 目录 | 唯一入口是 `_find_skill` 解析结果，范围限制在单个 skill 目录内 |
| 与 write-guard 抢 `post_tool_call`？ | write-guard 只注册 `pre_tool_call`，无交集 |

## 11. 验收标准（缺一不可，做不到判"没通"）

1. 静态检查：`ty check` 与 `pyright` 对该插件 0 error；`python test_handler.py` 全绿。
2. 部署后 `hermes plugins list` 中 `lf-normalizer` 为 enabled、version 正确、**同 key 仅一条**。
3. 新会话内用 `skill_manage` 修改一个已知纯 LF 的 skill 文件 → 改完该文件 CR 计数仍为 0。
4. 同次操作在 `agent.log` 中看到本插件 **WARNING 级**归一记录（文件路径 + CRLF 数 + 前后字节数）。
   **验收证据口径**：INFO/DEBUG 在当前 `logging.level`（WARNING，现查 config.yaml 为准，本方案不依赖
   改此配置）下被 root logger 过滤、根本不落盘——"日志里没看到"**不构成**"插件没运行"的证据。
   判据只认二者之一：WARNING 级日志，或磁盘上目标文件 CR 计数为 0。
5. 反证：先人为把某 skill 的 SKILL.md 造成 CRLF，再对该 skill 发一次 `skill_manage` 操作 → 该文件被归一回 LF（证明链路真的在干活，不是"本来就 LF"）。

## 12. 未决 / 后续

- 向上游提 PR：`_atomic_write` 文本分支补 `newline` 参数（根因侧，本插件是本地兜底）。
- 若上游修复合入，本插件可退役（保留亦无害，幂等且近零开销）。
