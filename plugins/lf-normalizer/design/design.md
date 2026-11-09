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
- 不做全库批量转换（不遍历整个 skill 库）。被 `skill_manage` 触碰的**单个 skill 目录**内，
  白名单文本文件会一并收敛（含该目录里的历史 CRLF 文件）；范围与理由见 §4.2。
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
- `_find_skill` 是下划线私有函数，不在内核插件准入白名单 `_PUBLIC` 内；内核插件 lint 会把
  `importlib.import_module("tools.skill_manager_tool")` 报成 `private core imports`。这是本
  插件对内核唯一一处强耦合，失效形态与可观测信号见 §10。
- 写盘根因位置（仅作说明，不在本插件修改）：`utils.py` 的 `_atomic_write` 文本分支缺 `newline` 参数。

## 4. 方案

注册 `post_tool_call` 观察者回调 `on_post_tool_call(tool_name, args, **kwargs)`：

1. `tool_name != "skill_manage"` → 立即 `return None`（零副作用、零日志）。
2. 从 `args` 取 `operations`（兼容单操作形态：`args` 直接含 `name`/`action` 时视作单元素；
   op 缺 `name` 时回退顶层 `name`，与内核 `default_name` 语义一致），收集名字去重；无有效名字 → `return None`。
3. 对每个 skill 名调 `_find_skill(name)` 解析目录；解析失败/目录不存在（如 `delete` 操作后）→ 跳过，
   并按 §6 记一条 WARNING（降级不许静默）。
4. 目录内按**扩展名白名单**（`.md .py .sh .json .yaml .yml .txt`）收集候选文件，逐个归一；
   后缀只是候选集，写入前再做内容级判定（见 §4.1）。递归不跟随 symlink / junction / 其他
   链接形态，跳过点号开头子目录与 `SKIP_DIR_NAMES`（缓存/锁/版本库），单个 skill 最多处理
   `MAX_FILES_PER_SKILL` 个文件；截断时记 WARNING。
5. 全程异常 → `logger.warning` + `return None`，绝不抛出。

### 4.1 单文件归一算法（防数据损毁，硬性顺序）

```
读前取版本签名 version_before = (st_dev, st_ino, st_mtime_ns, st_size)
st_size > MAX_FILE_BYTES      → too_large（读之前挡，不把大文件读进内存）
读满字节 before               # 一次 read() 读全，禁止流式半读
读完再次断言 len(before) <= MAX_FILE_BYTES → too_large（防读期间文件增长）
before 为空                   → empty（拒绝写回空内容；曾因先 open('w') 截断把文件清成 0 字节）
before 不含 b"\r"             → clean（无 CR 可归一，不打开写句柄、不动 mtime，幂等）
内容级文本判定                 # UTF-16/UTF-32 BOM、含 NUL、严格 UTF-8 解码失败 → skipped_binary
读后再次取版本签名             # 与 version_before 不一致 → changed（放弃，不覆盖）
after = _to_lf(before)        # 先把 \r+\n 折叠成单个 \n，再把孤立 \r 换成 \n（唯一实现）
原子落位                       # 同目录 temp + write + flush + fsync + os.replace；
                              # os.replace 前再比对版本签名，不一致 → changed
重读校验                       # 盘上内容必须与 after 精确相等
  ├ 相等                       → normalized（WARNING 记录路径/CR 数/字节变化）
  ├ 不等且盘上签名 == published → 原子回滚 before，rolled_back（ERROR）
  └ 不等且盘上已被第三方改写     → 放弃回滚，changed（ERROR；绝不覆盖对方内容）
```

只写"确实含 CR 的文件"，其余一律不打开写句柄。`after` 与校验共用同一变量，禁止另写一份
公式（"把结果换回 CRLF 是否等于原文"在混合行尾输入下必然误判，会把正确的归一回滚掉；
该错误已被单测 `case_mixed_endings` 抓到过）。回滚前必须先确认盘上仍是自己刚写入的那一份
（版本签名 == `published`），否则回滚等于拿更旧的内容覆盖并发写者。

### 4.2 为什么归一整个 skill 目录而不是 `args.file_path` 指的那一个

`operations` 可含多操作、`file_path` 可缺省（`create`/`patch` 默认 SKILL.md），逐个推算落点要复刻
一遍工具语义，脆且易漂。改为"归一该 skill 目录内白名单文本文件"：范围有界（单个 skill 目录）、
幂等（已 LF 不写）、且顺带把同目录历史 CRLF 文件一并收敛，正向服务于"统一"目标。

这与 §2 的"不做全库批量转换"不矛盾：范围仅限被 `skill_manage` 点名的**单个 skill 目录**，
不是全库扫描；目录内的历史 CRLF 文件属于"随目录收敛"，不是"全库转换"。

## 5. 边界与安全

- 只写 `_find_skill` 解析出的目录内的文件：被点名的每个 skill 各自只写**它自己**解析出的
  那一个目录，**不扫盘、不往解析结果之外的目录写、不碰 `plugins/`**。
- 不硬编码任何绝对路径；解析完全委托 `_find_skill`，因此 external skill 目录、多 profile、
  `skills.create_dir` 都跟随工具的真实落点。该函数是内核私有接口（不在插件准入白名单内，
  lint 归类 `private core imports`），属于已知耦合，不是可长期依赖的公共 API；失效信号与
  探测方式见 §10。
- 目录遍历拒绝 symlink / junction 及其他链接形态，不进入 skill 目录之外。
- `.sh` 必须 LF——本插件的方向就是 LF，不存在把 `.sh` 写坏的可能。
- 不引入第三方依赖（`python_dependencies` 留空）。
- 回调由 hook 调度器在**独立 daemon 线程**执行，调用方最多等待调度器设定的超时（默认 30s）；
  超时后调用方放弃等待，但工作线程不会被取消、会继续完成本轮归一。因此禁止任何网络/
  子进程/全盘扫描；工作量由 handler.py 的三个模块级常量给出硬上界：单次调用 skill 数
  `MAX_SKILLS_PER_CALL`（收集名字到上限即止，超限 WARNING）、单 skill 文件数
  `MAX_FILES_PER_SKILL`（收集到上限即止，截断 WARNING）、单文件字节数 `MAX_FILE_BYTES`
  （超限跳过并记 WARNING）。具体数值以 handler.py 常量定义现值为准，本文件不复制快照。
- **已知失效条件（write_approval）**：`skills.write_approval: true` 时，`skill_manage` 只
  暂存，真正落盘发生在用户 `/skills approve` 的 `apply_skill_pending()` 回放路径；该路径
  不经 `model_tools`、不产生 `post_tool_call`，本插件**完全不生效**，且没有可观测日志能
  区分"没触发"与"没生效"。配置现值以 `hermes config get skills.write_approval` 现查为准。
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
  - 内容级判定为 UTF-16/UTF-32（BOM）、含 NUL 或非 UTF-8 → `skipped_binary`（说明原因，一个字节不改）；
  - 读到写期间版本签名变化 / 落位前被并发写者改动 → `changed`（放弃，不覆盖）；
  - 降级分支（运行期）：`tools.skill_manager_tool` 取不到 `_find_skill`、`_find_skill` 调用抛异常、
    skill 目录解析不到或已不存在（含 `delete` 之后）、单文件读取/写回失败、超字节上限跳过、
    候选文件/skill 名达到上限截断、顶层兜底异常。
- **ERROR**：加载期探测不到 `_find_skill` → 一条 ERROR 且不注册 hook（启动期显式失效）；
  归一后重读校验不通过且盘上仍是自己那份 → 已原子回滚（`rolled_back`）；校验失败且回滚也失败
  （需人工处理）；校验失败但盘上已被第三方改写 → 放弃回滚（`changed`，保留对方内容）。
- **DEBUG**（当前日志级别下不可见，不作为验收证据）：每次调用的按状态计数汇总——只统计
  白名单内被检视过的文件（已 LF / 空 / 超字节上限等状态），非白名单文件根本不进入统计；
  防刷屏，刻意留痕于不可见级别。

**已知失效条件（write_approval）**：`skills.write_approval: true` 时，`skill_manage` 只暂存，
真正落盘发生在 `/skills approve` 的回放路径；该路径没有 `post_tool_call`，本插件不会执行，
因此**既无 WARNING 也无 ERROR**。在该配置下，"日志里没有记录"不能推断"插件运行正常"或
"没有需要归一的内容"；边界与处置见 §5、§10。

## 7. 测试矩阵（`test_handler.py`，直接调回调，不起 Hermes）

| # | 场景 | 期望 |
|---|---|---|
| 1 | 非 `skill_manage` 工具 | 不触碰文件系统，返回 None |
| 2 | CRLF 的 SKILL.md | 变纯 LF，内容等价，日志留痕 |
| 3 | 已纯 LF | 不改写（mtime/字节不变） |
| 4 | CRLF 与 LF 混合 | 归一为纯 LF |
| 5 | 空文件 | 拒绝写回，保持 0 字节（防截断回归） |
| 6 | 二进制内容（含 `\r\n` 字节序列） | 后缀在候选集内也按内容判定跳过（`skipped_binary`）；非白名单后缀不进入候选集 |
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

> 实现用例还覆盖内容级二进制判定（UTF-16/32、NUL、非 UTF-8）、真实双线程并发与写锁互斥、
> 回滚不覆盖第三方内容、原子落位失败、junction、`default_name`、上限截断、加载期探测与
> register 接线。本表是设计级场景清单，逐条用例名以 `test_handler.py` 的 `CASES` 为准。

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
| 写坏文件（截断/内容漂移） | 算法硬性"读满 → 断言非空 → 内容级文本判定 → 版本签名 CAS → 同目录原子落位 → 重读校验 → 仅在确认盘上是自己那份时原子回滚"；测试 #5 专门锁截断回归，另有 UTF-16/NUL 与原子落位用例 |
| 并发写者（同进程另一回调 / 外部编辑器）覆盖彼此内容 | 进程内模块级 `_WRITE_LOCK` 把"收集 + 归一"整段串行化；跨进程/外部写者用版本签名（dev/ino/mtime_ns/size）做 CAS：读后、落位前各比对一次，变化即 `changed` 放弃；回滚前先确认盘上仍是自己写入的那一份，否则保留对方内容 |
| 依赖内核私有 `_find_skill`（下划线私有，内核插件准入 lint 归类为 `private core imports`；上游可能改名/删除） | 加载期 `resolver_available()` 实际 import 模块并 `getattr(module, "_find_skill")` 探测：不可用 → 启动期一条 ERROR 且不注册 hook；运行期 `_resolve_skill_dir` 的每个失败分支（导入/属性、调用异常、返回结构、缺 `path`、`Path()` 失败、目录不存在）都留 WARNING。彻底解耦（按 `result` 分流、仅 `patch` 走 `_find_skill`）未做，属后续项 |
| `skills.write_approval: true` 时插件完全不生效 | 暂存 → `/skills approve` 的回放路径不经 `model_tools`，没有 `post_tool_call`，本插件无可挂入口；已在 §5/§6 与 `plugin.yaml` 声明边界。要覆盖必须改内核回放入口（超出本插件授权），或等下一次即时 `skill_manage` 顺带收敛。配置值现查 |
| 备份目录顶替主插件 | 备份出 `plugins/`；部署后核对 `hermes plugins list` 该 key 仅一条 |
| 回调线程拖慢工具调用 | 回调由 hook 调度器在独立 daemon 线程执行，调用方最多等待调度器超时（默认 30s）；无网络无子进程；已 LF 文件不写句柄；工作量由三个上限约束。**未做耗时计量**——测试矩阵不含计时代码；如需评估，用 `time.perf_counter` 包 `on_post_tool_call` 在真实 skill 库采样，不作为自动测试 |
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
- 已知残余（本轮不修）：`__init__.py` 仍按文件路径手工加载 handler（非当前 bug；将来若
  handler 需要相对导入，应改为 `from . import handler`）；后缀白名单未覆盖 `.tsx/.ts/.toml`
  与无后缀文本（产品口径未定）；S1（按 `result` 分流定位、仅 `patch` 依赖 `_find_skill`）
  与 S2（按 `status` 短路）未做。

## 13. 规格变更记录

> 本节只记"改了什么 / 为什么 / 影响面"，不记时间点。历史正文已按当前口径直接改写，
> 不保留过期表述，避免后来者按旧文施工。

- **回调执行模型（§5、§10）**：由"工具调用同步路径上执行"改为"hook 调度器在独立 daemon
  线程执行，调用方最多等待调度器超时（默认 30s），超时不取消工作线程"。**为什么**：原文
  与内核调度模型不符，会把并发风险误读成串行。**影响面**：仅文档口径；实现的模块级锁与
  版本签名 CAS 正是按并发模型设计，行为不变。同步删除 §10"实测在测试中计量"的不实表述，
  改为"未做耗时计量，评估方式为……"。
- **目录收敛范围（§2、§4.2）**：统一为"不做全库批量转换；被 `skill_manage` 触碰的单个
  skill 目录内，白名单文本文件一并收敛（含该目录里的历史 CRLF 文件）"。**为什么**：§2 与
  §4.2 对同一行为定性相反。**影响面**：范围仍限于单个 skill 目录，不扩大写盘范围。
- **write_approval 失效边界（§5、§6、§10）**：增加"`skills.write_approval: true` 时写入
  被暂存，`/skills approve` 回放路径不产生 `post_tool_call`，插件完全不生效"，并注明配置
  现值现查。**为什么**：MEDIUM-5 代码侧不可达（回放在内核，插件无入口），只能声明边界。
  **影响面**：该配置下插件零作用，用户需知情。
- **私有 `_find_skill` 耦合（§3、§5、§6、§10）**：增加"下划线私有、内核 lint 归类
  `private core imports`"的承认，以及"加载期 import + `getattr` 探测失败 → 一条 ERROR 且
  不注册；运行期每个解析失败分支 WARNING"的可观测信号。**为什么**：MEDIUM-6 的耦合未在
  设计中承认，且只判模块存在会漏掉 `_find_skill` 改名/删除。**影响面**：无新增耦合；探测
  从"模块存在"收紧为"符号可调用"。
- **单文件算法（§4、§4.1、§5）**：更新为"候选后缀 → 内容级文本判定 → 版本签名 CAS →
  同目录原子落位 → 重读校验 → 仅在确认盘上是自己那份时原子回滚"，并写明拒绝
  symlink/junction。**为什么**：HIGH-1/HIGH-2/MEDIUM-1/2/3 的修复已落地，旧描述（直接
  `write_bytes`、仅按后缀判文本、`\r\n`→`\n` 后再 `\r`→`\n`）会误导后续维护者。
  **影响面**：设计口径变更，代码不变。
