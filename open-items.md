# hermes-plugins 问题登记（open-items）

> **用途**：登记全部插件问题、当前状态与处置决策。本文件只记问题与结论，不写操作步骤。
>
> **证据来源**：`../hermes-plugins-audit/` 下的审查报告（`<插件>.md`）与修复记录（`fix-<插件>.md`）。
> 每条问题的完整推导、代码位置与复现方式以对应报告为准，本文件只做索引与状态跟踪。
>
> **状态定义**
> - `FIXED*`：修复者自报已修，**尚未经独立复核**。带 `*` 是强制标记，复核 PASS 后才可去掉。
> - `BLOCKED`：需要决策或超出当前授权范围，未处理。
> - `WONTFIX`：明确决定不修，理由见对应 fix 记录。
> - `DEFERRED`：本轮有意不做，留待单独一批。
> - `OPEN`：未处理且无结论。

---

## 0. 复核轮结论（本轮处理结果）

6 个插件的 owner + 各自 depth-2 reviewer 已完成复核；toast-notify 仍在运行。

| 插件 | 复核结论 | 关键证据 |
|---|---|---|
| write-guard | **PASS** | 行为保真重构：`handler.py` 1754 → 239 行 + `write_guard_impl/` 8 模块（最大 383 ≤ 400）；40 个函数与基线源码 0 差异；3 HIGH 原形态判定一致（V4A→block、mv 绝对覆写→approve、`D:/../`→block）；测试 ALL PASS（29 scan + 4 hook + 489 new）、`test_refactor_verify` 14/14、selfcheck 0；reviewer 多副本加载对抗 PASS |
| agent-core-rules | **PASS（代码层）** | SPEC-1 真 fail-closed：三类不可信输入（`_agent_home=None`、home 非默认根/profile、内核报告与独立推导不一致）都在读规则文件之前判 unknown，只输出失效通知；32/32 + 集成测试全绿；reviewer 用 `Path.read_text` spy 证明三类输入下规则文件 **0 次读取**。**保留项：修复未部署，运行中 v1.2.0 仍只信 profile_name** |
| mcp-reload | **PASS-WITH-RESIDUALS** | `test_handler` 36/36（系统 + venv）、`test_kernel_contract` 8/8、独立复现探针 23/23、**变异测试 19/19**（把每条修复打回原形后自带用例全红）；文档类 BLOCKED 已闭合（`review-v2` 归入 `reviews/`、R1 改为 v2.1 语义） |
| lf-normalizer | **PASS** | 39/39（系统 + venv）；reviewer 探针 7 组全过（HIGH-1 9/9、HIGH-2 14/14、M-1 11/11、M-2/4 9/9、M-3 7/7、M-6/register 16/16、LOW-2 2/2）；`design/design.md` 已对齐并新增规格变更记录 |
| firecrawl-selfhosted | **PASS_WITH_NOTES** | 16/16；reviewer 指出 `requests.timeout` 是 per-socket-read 而非总时长，且 SDK `max_retries=3`，完全挂死时单 worker 约 196s——原「已被 timeout=65 封顶」的说法不成立，`provider.py` 已改为如实描述；`metadata['url']` 是否为重定向目标无法从 SDK 源码 100% 断定 |
| searchapi | **PASS** | `test_provider` 17/17、selfcheck 0、真内核探针 27 项；根 `README.md` 部署口径已改；复核另发现并修复 5 项 |
| toast-notify | 仍在运行 | — |

**状态换算**：上表 6 个插件的 `FIXED*` 已在本轮复核后转为 `FIXED`（除下方明确列为保留项者）。逐条证据见各插件 `fix-*.md` 与本表。

**跨路共性保留项**：所有修复**均未部署**，当前运行的仍是旧版本。部署与重启由用户执行。

---

## 1. 规格级错误（不可交付，单独处理）

| ID | 插件 | 问题 | 状态 | 决策 |
|---|---|---|---|---|
| SPEC-1 | agent-core-rules | 内核判不出 profile 时回落 `"default"`，插件收到 `"default"` 就注入 default 规则——**违反「注入失败必须显式提示，绝不默认注入」铁律**。代码注释把该偏差写成"已知边界"接受下来。 | **FIXED\***（代码层复核 PASS：三类不可信输入均在读规则前判 unknown、规则文件 0 次读取；**未部署，生产仍是旧行为**） | **已改插件实现**：运行时接管 `_plugin_session_info`，增加 `profile_resolved`；不可信 → 不注入任何规则 + 显式失效通知。未改 Hermes 源码文件。 |
| SPEC-2 | write-guard | 设计文档（`design/design-guard-d-fp.md`）与需求文档要求 D 守卫 `block + token 豁免`，实现是 `approve`。文档/实现冲突长期存在，18 轮审计未阻断。 | **FIXED\***（两份文档已按 approve 修订并留规格变更记录，随 write-guard 复核 PASS） | **保留 `approve`**（符合用户此前的明确决策「把判断权交还用户」），已修订文档口径并留痕。 |

---

## 2. write-guard（17 条）

证据：`write-guard.md`、`fix-write-guard.md`

| ID | 级别 | 问题摘要 | 状态 |
|---|---|---|---|
| H-1 | HIGH | `patch` V4A 模式（路径在正文 `*** Update File:` 头、无 `path` 参数）对 A/C 守卫完全不可见，可静默改写守卫自身源码 | FIXED* |
| H-2 | HIGH | `mv`/`ren` 以绝对路径覆写受保护目标时零拦截，与 `cp` 的处置矛盾 | FIXED* |
| H-3 | HIGH | `..` 越过盘符根时归一化把盘符当普通段弹出，`D:/../…` 绕过 A 与守卫目录判定 | FIXED* |
| M-1 | MEDIUM | D 守卫五处不一致：模块 docstring / manifest / 实际行为 / 死常量 / 设计文档 | FIXED*（代码/文案）；文档侧见 SPEC-2 |
| M-2 | MEDIUM | 守卫 G 对裸 `codex` 与 list 形 argv 无效，与 manifest 不符 | FIXED* |
| M-3 | MEDIUM | `\|\|` 被当管道分隔符，cd 链跟踪在 `\|\|` 处断裂（确定性漏拦），第二段是死分支 | FIXED* |
| M-4 | MEDIUM | 加载期无"已武装"自检，import 失败即七个守卫全部消失；用 `assert` 做运行时校验 | FIXED* |
| M-5 | MEDIUM | approve 类守卫 `rule_key` 粒度=工具名，一次"always"永久关闭该类全部审批 | FIXED* |
| M-6 | MEDIUM | 测试资产：永久 SKIP 且 exit 0 的差分脚本、断言语义错位、三个 HIGH 零用例 | FIXED* |
| M-7 | MEDIUM | D/E 对"文本提及"即弹审批且审批卡文案失实；F 有豁免说明而 D/E/G 没有 | FIXED* |
| M-8 | MEDIUM | A 覆盖集不含 `cronjob_manage`/`skill_manage` 等真实写 `HERMES_HOME` 的工具，manifest 未声明 | FIXED* |
| L-1 | LOW | `"config" in filename` 过宽，任何文件名含 config 子串都当配置文件 | FIXED* |
| L-2 | LOW | C 对非白名单只读工具按内容拦截，与"只读免拦"口径不一致 | FIXED*（文档声明） |
| L-3 | LOW | `_is_guard_dir_target` 注释与代码矛盾 | FIXED* |
| L-4 | LOW | A 守卫命中没有任何 WARNING 日志 | FIXED* |
| L-5 | LOW | `write_file`/`patch` 相对路径基准是进程 cwd，内核用 task workspace root | FIXED*（文档声明） |
| L-6 | LOW | 可维护性：单文件 1577 行、审计口述史、交付目录混入脚手架 | WONTFIX（重构类，另批） |

**残余边界**（fix 记录已登记，不修）：`xcopy`/`robocopy` 不在 A 复制族；glob 源 `mv` 静态不展开；符号链接目标不解析；无盘符 POSIX 绝对形 `/myagent/.hermes/...` 未收口（需按工具面拆两套归一化）。

---

## 3. mcp-reload（14 条 + 5 项 BLOCKED 的处置）

证据：`mcp-reload.md`、`fix-mcp-reload.md`

| ID | 级别 | 问题摘要 | 状态 |
|---|---|---|---|
| HIGH-1 | HIGH | `connected && tools==0` 同时是合法状态，检测命中后无退避/无放弃 → 每 5 分钟永久自伤 | FIXED（复核 PASS：合法零工具 20 轮 0 触发；3 次失败后停止并可恢复；降级路径同样有界） |
| HIGH-2 | HIGH | multiplex 降级路径退化为进程级通配，拆所有 profile 连接并停共享 MCP loop | FIXED（复核 PASS：真实内核账本下只拆目标 profile；scope 不可证明则拒绝） |
| HIGH-3 | HIGH | 单次瞬时采样把普通重连放大成全量拆建（session 先发布、工具后注册） | FIXED（复核 PASS：单次/间隔不足 5s/持续不足 30s 均不动作；工具回来清 pending） |
| MEDIUM-1 | MEDIUM | 观测级别低于落盘阈值，触发/跳过全不可见 | FIXED（复核 PASS：root logger=WARNING 下触发/首次跳过/成功/停止均落盘） |
| MEDIUM-2 | MEDIUM | 降级 worker 无看门狗，互斥锁可长期占用 | FIXED（复核 PASS：900s 接管 + 代际令牌 + 接管 3 次停止 + 旧任务异常被取走） |
| MEDIUM-3 | MEDIUM | 「自备互斥锁防并发重载」表述超出实际覆盖面 | FIXED（措辞收敛 + 2s 二次采样的行为用例） |
| MEDIUM-4 | MEDIUM | webhook/relay 入口检测在 launch scope、修复在被路由 profile → 拆错对象 | FIXED（复核 PASS：检测/三步/复查都在同一 profile scope） |
| MEDIUM-5 | MEDIUM | 依赖面全是无兼容承诺的私有符号，无加载期能力探测 | FIXED（能力探测）；`requires_hermes` BLOCKED（plugin.yaml 已注明不可写原因） |
| MEDIUM-6 | MEDIUM | `reviews/`/`design/review-v2` 不能作为放行依据（含已失效的「单 profile」前提） | FIXED（`reviews/review-003.md` 归位；前提改为「`multiplex_profiles` 为 true 时成立」；v1 两份已标作废） |
| LOW-1 | LOW | `_state.task` 锁外赋值，与 docstring 矛盾 | FIXED（行为用例断言赋值在锁内） |
| LOW-2 | LOW | `__init__.py` 用 `assert` 做加载期校验 | FIXED（spec None → 显式 RuntimeError，已实测） |
| LOW-3 | LOW | 测试无法在收尾复查坏掉时失败，成功分支从未执行 | FIXED（成功/失败分支 + 2s 等待均有行为用例；变异测试可杀死） |
| LOW-4 | LOW | `plugin.yaml` 与 handler docstring 技术表述不精确 | FIXED（只读但会读配置/密钥、互斥覆盖面、multiplex 拒绝通配） |
| LOW-5 | LOW | 注释里的内核行号已全部失效 | FIXED（统一符号名引用，交付文件无 `file.py:NNN`） |

**本轮独立复核（mcp-reload）**：3 HIGH + 6 MEDIUM + 5 LOW 已逐条按原始触发形态实测，不以
`test_handler.py` 自报为依据。复核手段：①独立探针 23/23（合法零工具多轮、multiplex 默认
profile、单次中间态、WARNING 落盘、看门狗、能力探测等）；②真实内核契约 8/8（真实
`get_mcp_status` 的中间态与 scope 过滤、真实 `shutdown_mcp_servers(scope=…)` 只拆目标 profile、
真实 `_profile_scope` 进出）；③变异测试 19/19（把每条修复打回原形，自带用例必须变红）；
④depth-2 独立只读复核者 verdict PASS-WITH-RESIDUALS。用例数：`test_handler.py` 36 条、
`test_kernel_contract.py` 8 条（`fix-mcp-reload.md` 里的 28/28、6/6 是上一轮快照，本轮复核扩了
用例；fix 记录本身按红线不改）。

复核中发现并补修的新问题（均已补测试）：

1. **降级路径无收尾复查**：`_run_degraded` 三步后直接释放锁，既不复查也不计失败 →
   `_execute_mcp_reload` 缺失时每 5 分钟无限拆。已改为与首选路径共用 `_known_loss` 复查 +
   2s 二次采样 + 连续失败停止。
2. **scope 计算未用 `gateway.config` 真值**：`_scope_key_for_teardown` 只查进程标志，
   `multiplex_profiles=true` 但 `is_multiplex_active()` 未置位时仍会传 `scope=None`。已把
   `requires_scope` 传入并按 profile key 拆除。
3. **收尾复查不清 pending**：`_known_loss` 看到 `tools>0` 只刷新基线，旧采样证据存活到
   节流窗之后，单个瞬时零采样即可确认（HIGH-3 回流）。已同步清 pending。
4. **看门狗无限接管**：接管只换锁不取消旧任务，挂死 worker 每 900s 再起一个线程。已取消
   首选路径旧任务，并加「3 次接管后停止自动重载」。
5. **节流全局**：A profile 的重载会把 B 的自愈压后 5 分钟。已按 profile scope 记账。
6. **路由拒绝被吞**：`ProfileRouteRejected` 被当作普通解析失败回退到另一个 home。已改为拒绝。

**仍无法在代码层闭合（需用户动作或属已声明边界）**

1. `requires_hermes` 版本区间：`running_hermes_version()` 返回 `unknown`，无法写出可验证区间。
   `plugin.yaml` 已注明原因；运行期由能力探测兜底（缺符号 → 一次 WARNING + 自禁用）。
2. **真网关运行期证据**：需用户授权部署 + 重启 + 隔离 profile 验证（触发/成功 WARNING 落盘、
   multiplex 只拆目标 profile、合法零工具 server 多轮不触发）。
3. `expected_zero_tool_servers` 生产取值：需用户确认现网是否存在合法零工具 server 并写入
   `plugins.entries.mcp-reload.settings.expected_zero_tool_servers`。
4. 已声明边界：工具在插件首次观测到 `tools>0` 之前就丢失 → 无基线不自动触发（人工
   `/reload-mcp` 兜底）；允许列表按裸 server 名全局生效（不按 profile 区分）；`reload_lock`
   是进程级，A 的长重载仍可把 B 压住最多 900s；日志去重标志（节流/scope 首次告警）是全局的。

**上线结论**：代码层与文档层已闭合（含复核中补修的 6 项），但**没有真网关证据前不得启用**。

---

## 4. lf-normalizer（19 条）

证据：`lf-normalizer.md`、`fix-lf-normalizer.md`

| ID | 级别 | 问题摘要 | 状态 |
|---|---|---|---|
| HIGH-1 | HIGH | 归一写入无锁 read-modify-write，可静默丢弃并发写入，回滚成陈旧内容 | FIXED* |
| HIGH-2 | HIGH | 白名单只看后缀不看内容：UTF-16/二进制被真实改写；`skipped_binary` 不存在 | FIXED* |
| MEDIUM-1 | MEDIUM | 回写/回滚非原子写，把内核 `atomic_replace` 降级为截断后写 | FIXED* |
| MEDIUM-2 | MEDIUM | `\r\r\n` 被归一成 `\n\n`，每行多空行 | FIXED* |
| MEDIUM-3 | MEDIUM | 目录 junction 绕不过 `is_symlink()`，可越出 skill 目录写盘 | FIXED* |
| MEDIUM-4 | MEDIUM | batch 顶层 `default_name` 解析不到 skill 名 → 整批静默跳过 | FIXED* |
| MEDIUM-5 | MEDIUM | `skills.write_approval: true` 时暂存→回放不产生 `post_tool_call`，插件完全失效 | FIXED*（代码侧边界声明 + `design.md` §5/§6/§10 已对齐） |
| MEDIUM-6 | MEDIUM | 依赖私有 `_find_skill`，语义与 lint 双向风险，失败只有每次调用的 WARNING | FIXED*（加载期 import+getattr 探测 + 不注册 + 全失败分支 WARNING；`design.md` 已承认耦合） |
| MEDIUM-7 | MEDIUM | 测试无法发现任一 HIGH/MEDIUM，关键路径零覆盖 | FIXED*（18→39 用例，含真实双线程互斥/灵敏度对照、manifest 解析断言） |
| LOW-1 | LOW | `normalize_file` docstring 声明了不存在的 `skipped_binary` | FIXED* |
| LOW-2 | LOW | 4 MiB 上限在整文件读入后才判断 | FIXED*（另有读前拦截用例） |
| LOW-3 | LOW | `MAX_FILES_PER_SKILL` 截断静默无日志 | FIXED* |
| LOW-4 | LOW | `__init__.py` 手工 `spec_from_file_location` 加载，模块身份不稳定 | WONTFIX |
| LOW-5 | LOW | 设计文档三处表述与实现不符 | FIXED*（`design.md` §2/§4.1/§4.2/§5/§10 已对齐，§13 留痕） |
| LOW-6 | LOW | 测试工具层两处名实不符 | FIXED* |
| LOW-7 | LOW | `MAX_SKILLS_PER_CALL = 32` 永不生效 | FIXED*（注释说明） |
| LOW-8 | LOW | 白名单后缀不完整，本机存在白名单外文本文件 | WONTFIX（产品口径） |
| S1 | 建议 | 按 result 字段分流定位，只让 patch 走 `_find_skill` | WONTFIX |
| S2 | 建议 | 按 status/error_type 短路整目录扫描 | WONTFIX |

**本轮独立复核（lf-normalizer）**：2 HIGH + 7 MEDIUM + 5 LOW 已按原始故障形态逐条复现；
MEDIUM-6/7 初版缺口在复核中补修（加载期 `import + getattr` 符号探测、真实双线程互斥/灵敏度
对照用例、`provides_hooks` 解析断言、读前超限拦截用例）；`design.md` 文档侧已按 §13
规格变更记录对齐。部署副本仍未同步（按红线不部署、不重启）。

---

## 5. firecrawl-selfhosted（13 条）

证据：`firecrawl-selfhosted.md`、`fix-firecrawl-selfhosted.md`

| ID | 级别 | 问题摘要 | 状态 |
|---|---|---|---|
| HIGH-1 | HIGH | `sourceURL`→`source_url` 改名后 `final_url` 恒回落请求 URL，重定向后 SSRF 复核永久失效 | FIXED* |
| HIGH-2 | HIGH | 客户端与服务端都没有超时，`wait_for` 不取消线程 → 默认线程池可被挂起 scrape 占满 | FIXED* |
| MEDIUM-1 | MEDIUM | 403/404 错误页当成功内容返回并写入 extract 缓存 | FIXED* |
| MEDIUM-2 | MEDIUM | SDK 缺失时既不自愈也无安装指引（`tools.lazy_deps` 是退役 shim） | FIXED* |
| MEDIUM-3 | MEDIUM | `hermes tools` 无法配置自建 URL，picker 行名与内置 Firecrawl 重名 | FIXED* |
| MEDIUM-4 | MEDIUM | `web.use_gateway: true` 且网关不可用时，错误文案指向已配置的 key | FIXED* |
| MEDIUM-5 | MEDIUM | 前缀补丁改写 SDK 私有内部，升级后失败形态是裸 `AttributeError` | FIXED* |
| LOW-1 | LOW | 死代码与 lint 噪音 | 部分 FIXED*；两个死函数未删 |
| LOW-2 | LOW | manifest 与文档漂移（版本、`独立可更新` 断言） | 部分 FIXED*；docstring 未重写 |
| LOW-3 | LOW | per-URL 失败只记 DEBUG，当前日志级别永远不可见 | FIXED* |
| LOW-4 | LOW | `extract()` 在事件循环线程做同步 DNS 解析 | WONTFIX（改并发语义） |
| LOW-5 | LOW | 只有显式 `web.extract_backend` 才选中本插件，约束未文档化 | WONTFIX |
| LOW-6 | LOW | 失败/边界路径 `title`/`content` 可能为 `None`，与契约 `str` 不符 | FIXED* |

---

## 6. searchapi（15 条）

证据：`searchapi.md`、`fix-searchapi.md`

| ID | 级别 | 问题摘要 | 状态 |
|---|---|---|---|
| HIGH-1 | HIGH | 「全部引擎失败」被上报为「搜索成功、0 条结果」，并被结果缓存固化 20 分钟 | FIXED（复核 PASS：全失败 `success=False`，内核 `search_memo` 不写失败响应） |
| HIGH-2 | HIGH | `limit>50` 必然 HTTP 422：`max_results` 未按服务端上限收敛 | FIXED（复核 PASS：100/51 实发 50，真实服务 200） |
| MEDIUM-1 | MEDIUM | `is_available()` 恒 True，硬编码默认地址使"未配置"分支不可达 | FIXED（复核 PASS：未配置 → False 且不发请求） |
| MEDIUM-2 | MEDIUM | 90s 硬编码超时 + 无中断检查，长期占用调度线程与 single-flight 锁 | FIXED（复核 PASS：connect/read 分开且 env 可配，中断短路） |
| MEDIUM-3 | MEDIUM | 自实现 env 读取丢失 profile secret scope，多 profile 串用入口 | FIXED（复核 PASS：走 `get_provider_env`，scope 缺失拒绝，无用例锁"不回落 os.environ"已补） |
| MEDIUM-4 | MEDIUM | 仓库 README 部署口径与真实部署位置冲突，按 README 操作会产生同名 provider 静默覆盖 | DONE（仓库 README 部署章节已改，见 REPO-1） |
| LOW-1 | LOW | `stale`/`cached` 标记被丢弃，过期结果当最新结果 | FIXED（日志侧） |
| LOW-2 | LOW | `data`/`results` 元素形状无防御，异常穿出 `search()` | FIXED（复核补形状用例） |
| LOW-3 | LOW | HTTP 错误丢弃响应体，422 可行动信息被抹掉 | FIXED |
| LOW-4 | LOW | 内网地址硬编码在 3 处，且出现在 manifest 与 picker 文案 | FIXED（地址零命中；`display_name` 仍带服务器标签 `(68)`，非地址，见复核新增 N-5） |
| LOW-5 | LOW | `provides_web_providers` 无运行时校验，与 `provider.name` 可能静默漂移 | WONTFIX |
| LOW-6 | LOW | 该插件无任何测试文件，与仓库对搜索类插件的要求相反 | FIXED（`test_provider.py`，现 17 用例） |
| 建议1 | 建议 | 抽 `_http_get_json`/`_rows` 通用 helper | WONTFIX |
| 建议2 | 建议 | 函数内 `import httpx` | FIXED |
| 建议3 | 建议 | 模块 docstring 的链路描述会漂移 | FIXED |

**复核新增（本轮独立复核）**

| ID | 级别 | 问题 | 状态 |
|---|---|---|---|
| N-1 | LOW | 非 int `limit` 触发 INFO 日志 `%d` 格式化 `TypeError`，真实 handler 会打 traceback | FIXED（改 `%s` + 用例） |
| N-2 | MEDIUM（测试缺口） | 未锁「内核 env 为空不得回落 `os.environ`」，加回退逻辑的变异体仍全绿 | FIXED（新增用例，变异体已杀死） |
| N-3 | LOW | `data` 非 dict / `results` 非 list 的防御没有用例，删掉仍全绿 | FIXED（新增 2 用例） |
| N-4 | LOW | 服务端用合成 `engine_status["error"]` 报总因时，文案退化为 `error(failed)` | FIXED（透出总因 + 用例） |
| N-5 | LOW | `display_name` 仍带服务器标签 `元搜索API (68)` | 接受（非地址；需要环境无关文案时再改） |

---

## 7. agent-core-rules（17 条）

证据：`agent-core-rules.md`、`fix-agent-core-rules.md`

| ID | 级别 | 问题摘要 | 状态 |
|---|---|---|---|
| HIGH-1 | HIGH | 只 `except OSError`，接不住 `UnicodeDecodeError`；异常穿出后被内核整段丢弃，规则与失效通知一起消失 | FIXED* |
| MEDIUM-1 | MEDIUM | `_profile_gate` 的 fail-closed 分支不可达：内核把"判不出"说成 `"default"`，于是"绝不"的承诺无人防守 | **BLOCKED → SPEC-1** |
| MEDIUM-2 | MEDIUM | 冲突检查名单漏 4 类文件，且只看硬编码目录不看 `session_info["cwd"]` | FIXED* |
| MEDIUM-3 | MEDIUM | 集成测试往真实 workspace 与规则目录写夹具，中断即残留 | FIXED* |
| MEDIUM-4 | MEDIUM | 没有任何脚本能发现"部署副本 ≠ 工程源" | FIXED* |
| LOW-1 | LOW | `_KERNEL_RESOLVED` 先置位后导入，并发首渲染可读半初始化态 | WONTFIX（需并发语义改动） |
| LOW-2 | LOW | 保留标记抄字面量，已有 `_kernel_marker()` 却没用 | WONTFIX |
| LOW-3 | LOW | 注释/文档里的实测数字全部过期 | FIXED* |
| LOW-4 | LOW | 提示词宣称"与文件逐字一致"严格不成立 | WONTFIX |
| LOW-5 | LOW | 失效通知在会话内被冻结，中途修好仍宣称无规则 | WONTFIX |
| LOW-6 | LOW | 降级通知自身超限时仍注册（必被丢弃），hook 兜底无去重 | WONTFIX |
| 建议1 | 建议 | 测试里一句恒等表达式，测试面偏窄 | 部分 FIXED*（新增用例覆盖） |
| 建议2 | 建议 | 10 个根目录脚本重叠；`_e2e_full.py` 往 workspace 根落整份 prompt | DEFERRED |
| 建议3 | 建议 | `selfcheck.py` 与 `_env.py` 各实现一份 facts.json 解析 | DEFERRED（门禁自身需独立评审） |
| 建议4 | 建议 | `plugin.yaml` description 未覆盖目录卫生检查 | FIXED* |
| 建议5 | 建议 | `_archive/` 该留，但要让人一眼看出"不可运行" | DEFERRED |
| 建议6 | 建议 | `_runtime_verify.py` 的判定只打印不参与退出码 | WONTFIX |

---

## 8. toast-notify（10 条）

证据：`toast-notify.md`、`fix-toast-notify.md`

| ID | 级别 | 问题摘要 | 状态 |
|---|---|---|---|
| MEDIUM-1 | MEDIUM | `platform == "cli"` 不等于"有人在 CLI 前"：kanban worker 误弹、one-shot 通知丢失 | FIXED*（第二轮复核发现 gateway finite 一支被误静音，已修 + 补测试） |
| MEDIUM-2 | MEDIUM | 静默降级只有一次性信号，一次失败后"永久损坏"与"一切正常"日志不可区分 | FIXED*（含新增的"来源判据探测失败"首错告警） |
| MEDIUM-3 | MEDIUM | `pre_approval_request` surface 白名单窄于"本地阻塞等人"，`on_human_input_request` 未订阅 | FIXED* |
| LOW-1 | LOW | 正文清洗不覆盖 U+2028/U+2029/U+0085、孤立代理项、U+FFFE/FFFF | WONTFIX |
| LOW-2 | LOW | 每事件一条新线程，无上限无收尾 | WONTFIX |
| LOW-3 | LOW | 中断的回合完全不通知 | WONTFIX（新功能） |
| LOW-4 | LOW | 依赖下限低于实测版本；缺 `platforms` 声明 | FIXED*（`>=1.3.1,<2` + `platforms: [windows]`；该键仅对 catalog 生效，已在 yaml 注明） |
| LOW-5 | LOW | 长度魔数散落、标题中文字面量无配置面 | FIXED*（常量已提；配置面按"无 schema 不加"的门禁不做） |
| LOW-6 | LOW | manifest 版本与交付代码不一致；三份文件无"源在这里"横幅 | FIXED*（版本 1.2.1 + 三份文件横幅） |
| LOW-7 | LOW | `coalesced` 跟随者重复通知 | FIXED*（换 hook 后结构性消除） |

---

## 9. 仓库级 / 跨插件

| ID | 问题 | 状态 | 决策 |
|---|---|---|---|
| REPO-1 | 根 `README.md` 的部署口径与真实部署位置冲突：web provider 部署在 `plugins/web/<name>/`，manifest name 是 `web-*`；按 README"部署必须在 plugins 顶层"操作会产生同名 provider 静默覆盖 | DONE | README 部署章节已改为按插件类型分派：web provider → `plugins\web\<name>\`（key `web/<name>`、manifest `web-*`），明确禁止顶层同名副本，并同步插件清单、目录树、多 profile 同步与最小文件集口径 |
| REPO-2 | `selfcheck.py` 对含连字符的目录名恒报 `Cannot resolve imported module '.provider'`（`astral-sh/ty #839`），门禁常驻红灯，且只打印诊断首行、丢失文件位置 | **DONE** | 盲区显式标记（附定性说明与行号）+ 诊断输出带 文件:行:列（无位置诊断单独判为不可信 exit 2）；只保留 1 条已标记盲区，其余真诊断照常拦住 |
| REPO-3 | 测试门禁存在两类失真：永久 SKIP 却 exit 0 的假绿灯；把"环境不适用"当 FAIL 的假红（terminal-path-isolation 已遇到） | **DONE** | 口径统一：`--tests` 0=通过 / 1=失败 / 2=不适用；SKIP 必须显式且计入统计；reviewer 首轮抓到 `_PASS_MARKER` 缺 `re.MULTILINE` 造成"SKIP 后 exit 0 被判 PASS"，已修并用探针复验四种组合 |
| REPO-4 | `plugins/write-guard/reviews/` 231 个历史文件混装结论与过程 | DONE | 已清理为 39 份结论文档 + 176 个删除（未 commit） |
| REPO-5 | 文档文件名带日期、`design-20260917.md` 散落在插件根、文档骨架不统一 | DONE | 15 个文档改为主题命名（对照见下方「文档改名对照」）；`design-20260917.md` 上轮已整体移入 `dev-tools/legacy/`，本轮改名 `design-initial-draft.md`；骨架统一为 `design/` + `requirements/` + `reviews/`（write-guard 的评审在 `dev-tools/reviews/`），无文档的插件不建空目录；根 README 插件清单/目录树已与现状对齐 |
| REPO-6 | 7 个插件的修复全部未部署、未 commit；`git status` 为 176 D + 29 M + 9 ?? | **DONE** | 已提交（`910481c`、`f245dbc` 等）并部署到 default profile（11-09 网关验证）；本轮 Dec 复审的后续改动见第 15 节 |

### 文档改名对照（REPO-5）

路径相对仓库根。历史文档正文与代码注释里的旧名不随改名逐条重写（不改业务代码），按本表换算。

| 旧名 | 现名 |
|---|---|
| `plugins/write-guard/design/design-20260929-guard-d-fp.md` | `plugins/write-guard/design/design-guard-d-fp.md` |
| `plugins/write-guard/design/review-20260929-guard-d-fp-design.md` | `plugins/write-guard/design/review-guard-d-fp-design.md` |
| `plugins/write-guard/requirements/requirement-20260921.md` | `plugins/write-guard/requirements/requirement-decision-set.md` |
| `plugins/write-guard/requirements/requirement-20260922-boundary.md` | `plugins/write-guard/requirements/requirement-boundary.md` |
| `plugins/write-guard/requirements/requirement-20260927-terminal-approve.md` | `plugins/write-guard/requirements/requirement-terminal-approve.md` |
| `plugins/write-guard/requirements/requirement-20260929-guard-d-fp.md` | `plugins/write-guard/requirements/requirement-guard-d-fp.md` |
| `plugins/write-guard/requirements/review-20260929-guard-d-fp-req.md` | `plugins/write-guard/requirements/review-guard-d-fp-req.md` |
| `plugins/write-guard/requirements/decision-20260922-terminal-scope.md` | `plugins/write-guard/requirements/decision-terminal-scope.md` |
| `plugins/write-guard/requirements/decision-20260923-complexity-freeze.md` | `plugins/write-guard/requirements/decision-complexity-freeze.md` |
| `plugins/write-guard/requirements/decision-20260923-cp-skills-explain.md` | `plugins/write-guard/requirements/decision-cp-skills-explain.md` |
| `plugins/write-guard/dev-tools/legacy/design-20260917.md` | `plugins/write-guard/dev-tools/legacy/design-initial-draft.md` |
| `plugins/write-guard/dev-tools/reviews/CHANGELOG-20260921.md` | `plugins/write-guard/dev-tools/reviews/CHANGELOG.md` |
| `plugins/write-guard/dev-tools/reviews/audit-round4/round4-review-20260922.md` | `plugins/write-guard/dev-tools/reviews/audit-round4/round4-review.md` |
| `plugins/mcp-reload/requirements/requirement-20260927-mcp-reload.md` | `plugins/mcp-reload/requirements/requirement-session-reload.md` |
| `plugins/mcp-reload/requirements/requirement-20260928-full-reload.md` | `plugins/mcp-reload/requirements/requirement-full-reload.md` |

仍带日期的代码注释引用（不改业务代码）：`plugins/write-guard/handler.py`、`plugins/write-guard/dev-tools/baseline/handler_pre_refactor.py`（后者是不可改的历史基线快照）里的 `CHANGELOG-20260921.md`，以及 `plugins/mcp-reload/handler.py` / `plugins/mcp-reload/test_handler.py` 里的 `requirement-20260928-full-reload.md`——均按上表换算。

---

## 10. terminal-path-isolation（PATH 零注入插件）

证据：`path-injection-plugin.md`

**当前状态：已部署（default profile，`plugins.enabled` 已启用，11-09 网关重启验证接管）。** Dec 复审确认部署副本的后续演进（PM 多代 environments 根识别 + PYTHONPATH 剥离）已回灌源码并补齐测试（113 通过，见第 15 节）。剩余：TPI-4/TPI-6（部署顺序与配置约束）、TPI-7（巡检 cron，等定稿）；源码补丁撤除仍待插件稳定运行后按既定顺序执行。

| ID | 问题 | 状态 |
|---|---|---|
| TPI-1 | 测试 `_runtime_bin_roots()` 假设当前解释器是 Hermes venv；用系统 python 跑必红（32 通过 / 1 失败），违反"退出码即结论" | **FIXED\***（实测 35 通过 / 0 失败 / 1 显式 SKIP，EXIT=0；owner 被停止，未留 fix 报告） |
| TPI-2 | 依赖私有符号 `_user_tools_first`/`_make_run_env`，官方 `validate` 标记 `private core imports` + `Isolation — in-process only` + `python_os_environ` | WONTFIX（方案固有代价，有退化链 + WARNING） |
| TPI-3 | 日志 WARNING 用户不会看；需要 `pre_llm_call` 会话内自检注入 | **FIXED**（70 通过 / 0 失败 / 1 SKIP，EXIT=0；四态判定 A=插件接管 / B=源码补丁 / C=都没有 / unknown；`session_id` 去重上限 512 FIFO，不永久关闭；子会话不提示；异常零输出 + 恰好一次 WARNING；reviewer 首轮 FAIL 抓到 `plugin.yaml` 漏声明 `pre_llm_call`（内核 `plugins validate` 会失败），已修后 PASS） |
| TPI-4 | 与源码补丁并存时无法区分谁在生效；部署前必须先撤补丁 | **大部分解决**：TPI-3 四态自检能直接报告「插件接管 / 源码补丁接管 / 都没有」；部署顺序约束仍在（先部署并确认插件接管，再撤补丁，再重启确认） |
| TPI-5 | 覆盖范围仅终端 spawn 面；`hermes_subprocess_env()`、docker/ssh 不在范围 | WONTFIX（设计边界） |
| TPI-6 | `plugins.isolation` 若改为 `host` 则插件失效 | OPEN（配置约束） |
| TPI-7 | 外部巡检 cron 未创建（按流程修正，等版本定稿后再建） | DEFERRED |

---

## 11. 待用户裁决

| 项 | 说明 |
|---|---|
| SPEC-1 修法确认 | 采用「运行时接管 `_plugin_session_info` + `profile_resolved`」；若你更倾向改内核加字段，需要另行授权 |
| SPEC-2 文档修订许可 | 按"改文档 = 改规格"流程，修 `design/design-guard-d-fp.md` 与对应 requirement，需你确认修订方向 |
| mcp-reload 上线 | 代码与文档已闭合（独立复核 + 复核中补修 6 项），但仍缺真网关证据；启用需你部署 + 重启 + 隔离 profile 验证；另需确认 `expected_zero_tool_servers` 生产取值 |
| 全部部署与 commit | 已执行：修复批次已提交（`910481c`、`f245dbc`）并部署（11-09）；Dec 复审轮改动在本轮提交（见第 15 节）。后续部署同步与重启仍按流程由用户执行重启 |

---

## 12. 复核状态

**7 个插件全部完成了 owner + depth-2 独立复核**（不再有"未复核"的 FIXED*）。各插件 verdict：

| 插件 | verdict | 备注 |
|---|---|---|
| write-guard | **PASS（二轮）** | 首轮 FAIL：抓到 1 个**本次引入**的 MEDIUM——多副本场景重载 A 时会从 B 副本导入 `write_guard_impl`（A2 实测执行 B 的守卫代码）；已修（先移除全部 `_DIR` 条目再 `insert(0)`，导入后撤除）并复验 PASS |
| agent-core-rules | PASS | 真 fail-closed 成立（三类不可信输入规则文件 0 次读取） |
| mcp-reload | PASS-WITH-RESIDUALS | 复核另提 3 项实质残余 + 2 项工程风险，已全部补修 |
| lf-normalizer | PASS | |
| firecrawl-selfhosted | PASS_WITH_NOTES | 见下方"对既有说法的更正" |
| searchapi | PASS | 复核另发现并修复 5 项 |
| toast-notify | 已修，**未二轮复核** | reviewer 首轮 **FAIL**：2 条 MEDIUM（等人通知被误静音 / headless one-shot 误弹"等待回答"）已修，时间收敛未再派第二轮 |

### 复核轮新发现（基线同样存在，非本轮引入）

| ID | 范围 | 级别 | 问题 | 状态 |
|---|---|---|---|---|
| WG-NEW-1 | write-guard | HIGH | UNC 管理共享路径 `//localhost/D$/...` 可绕过 A 守卫 | **WONTFIX**（用户决策：write-guard 只处理常见操作，不承诺对抗恶意构造/罕见形态；防护边界以此为准，后续不再作为缺陷上报） |
| WG-NEW-2 | write-guard | MEDIUM | `mv -t` 内层目录非末位目标零处置 | **FIXED**（29 scan + 4 hook + 508 new、TC-WG2-01..19；差分 252 输入 / 2370 比对点 0 不一致 + 2 处已登记预期变更；4331 形态矩阵 0 回退、180 新增命中全 approve；两轮 reviewer PASS-WITH-NOTES；顺带修掉复核发现的 O(n²)） |
| WG-NEW-3 | selfcheck | MEDIUM | 交付清单不覆盖 `write_guard_impl/*.py`——重构后的 8 个新模块不在门禁内 | **FIXED**（交付文件 30→41，8 个非根目录模块纳入；独立 AST 枚举对账 0 缺失 / 0 多余） |
| FC-NEW-1 | firecrawl / 内核 | MEDIUM | 整批 SSRF 拦截会触发内核 keyless rescue：rescued 批次不写缓存但仍返回内容——**内核缺口，插件不可修** | OPEN（内核侧） |
| FC-NEW-2 | firecrawl | MEDIUM | 多 URL 顺序 3×60s 仍可能超调度层 120s 总预算（改前既有） | **FIXED**（21/21、selfcheck PASS；根因是预算条件拿"已被单页上限截断的 slice_s"与 3s 地板比较，混淆了单页上限与批次预算；小 cap 下 `budget = cap - min(15, 0.2*cap) ≤ cap` 恒成立；变异测试 20/21、19/21 变红） |
| TN-NEW-1 | toast-notify | — | 修复后未做第二轮独立复核 | **DONE**（二轮复核 PASS；另发现并派修：测试只锁接线不锁行为、空 surface 被当探测成功） |

### write-guard 遗留（pre-existing，本次未修，建议另行登记）

1. `cp` / `install` 分列 `-t` 字面绝对内层目录仍零处置（R17-1f 刻意冻结绝对形）
2. GNU 长选项缩写 `--t` / `--target-dir` 未覆盖
3. `mv/cp -t <home 外> <home 内配置>` 源位被 `-t` 粗判误弹（基线同样存在）
4. `sudo -u root mv …` 因 `_command_word` 把选项实参当命令词而零收集（基线同样）
5. `mv` 的 `-S/--suffix` 实参被当源 → 偶发多弹卡（fail-closed，无漏判）

### 对既有说法的更正

- **firecrawl 超时**：`requests.timeout` 是 per-socket-read 而非总时长，SDK `max_retries=3`，完全挂死时单 worker 约 **196s**。此前"已被 timeout=65 封顶"的说法**不成立**，`provider.py` 已改为如实描述。
- **agent-core-rules 退化路径**：内核符号缺失 / plugin-host 隔离时仍退化到只信 `profile_name`（WARNING 可见），这是显式退化，不是 fail-closed；另 `_session_db=None` 的内部 agent（routed review fork / curator / feishu comment）会收到失效误报，这是 fail-closed 的语义代价，不是误注入。
- **mcp-reload**：`requires_hermes` 仍空缺（`running_hermes_version()` 返回 unknown），由能力探测兜底。

### 复核口径（每轮必须回答）

1. 原始攻击/故障形态是否还能复现？
2. 修复是否引入新的误拦/误判/新绕过？
3. 测试是否真的锁定了该行为，而不是锁定"当前实现"？
4. 是否存在同类位置未排查？

---

## 13. toast-notify 二轮复核结论

**verdict: PASS**（depth-2 独立只读，findings 7 条）。

已确认修好：
- MEDIUM-1：改走 `plugin_session.session_surface()`；内核 hook payload 的 `platform` 是传输层标签（gateway 下为 `local`），而 `LocalSessionPolicy.platform` 才是 `cli`；取不到时 fail-closed + 首错 WARNING
- MEDIUM-2：只接受 `_toast_mode(surface) == "async"`，oneshot/finite 归 `sync` 被挡，无人可答不再弹

复核新发现的问题（已派单修复）：
| 问题 | 级别 | 状态 |
|---|---|---|
| 测试锁的是接线不是行为（塞假 `plugin_session`，无内核真契约用例；词表一变会静默重演 MEDIUM-1 而测试仍绿） | MEDIUM | OPEN（已派修） |
| 空 surface 被当探测成功 → 缺 policy 时静默静音且无 WARNING | MEDIUM | OPEN（已派修） |
| 测试断言了生产不会出现的入参（`kanban`/`tool`/`cron` 当 platform、`payload=='subagent'`） | LOW | OPEN（已派修） |
| `tool` / `cron sudo` 这类"无 source 的 cli 形态"仍可能误判；原注释只声明了"回复完成"一个盲区 | LOW | OPEN（评估后声明或兜底） |

**部署状态**：部署副本仍是 93 行旧版（`deployed handler.py` 仍用 `platform != "cli"`），两条修复上线前不生效。

---

## 14. api-transient-retry（新增插件，已部署）

**状态：已部署到 default profile 并已启用（11-09 网关验证加载）。** 19/19 测试（系统 python + Hermes venv 各一遍）、`selfcheck --tests` 0 诊断、reviewer PASS-WITH-FINDINGS。

**要解决的问题**：内核把 HTTP 401/403 判成凭据问题且 `retryable=False`
（`agent/error_classifier.py`：`_ABORT_FALLBACK = {"retryable": False, ...}`、
`_V_AUTH_FALLBACK = _v(_R.auth, **_ABORT_FALLBACK)`；401 走 `_V_AUTH_ROTATE` 同样不可重试）。
消费点 `agent/turn_api_error.py::settle_unrecovered_error` 对「retryable=False 且 reason 不在
`RETRYABLE_CLIENT_REASONS`」直接走 non-retryable 出口，重试预算一次不用
（日志形态 `attempt 1/N, not retryable`）。实际上游网关（llm-router）与订阅续费间隙会返回
401/403 抖动，重试即可恢复。

**实现**：挂官方 hook `transform_api_error_classification`（`get_plugin_error_classification`
消费），仅当 `status_code in (401, 403)` 时返回
`{"reason": "overloaded", "retryable": True}`；其余状态码一律 `return None`。

**返回值依据**（源码位置）：
- `retryable=True` → `settle_unrecovered_error` 的 `is_client_error` 为假 → 进入
  `compute_error_backoff` 的抖动指数退避（2s 起、封顶 60s、尊重 Retry-After）后重试。
- `overloaded` 属 `RETRYABLE_CLIENT_REASONS`（只读 reason 的路径仍重试）——双保险。
- 不用 `auth`：`turn_recovery.py::route_classified_error` 对 `classified.is_auth` 无条件立即切
  fallback 链，返回 auth 会绕开重试，与目的相反。
- 不设 `should_rotate_credential` / `should_fallback` / `message`：返回值只带 reason+retryable，
  其余提示保持默认（rotate=False、fallback=False），也不改写用户可见正文。
  副作用是内核事实：`recover_with_credential_pool` 按 `classified.reason` 分派，`overloaded`
  落到末尾 `return False` → **401/403 不再触发池内换 key**（旧行为是 auth → `_recover_auth_failure`）；
  provider 级一次性凭据刷新（`_refresh_credentials_after_401`）仍按 `status_code == 401` 判断，
  与 reason 无关，照旧执行。

**防护边界（登记，不再作为缺陷上报）**：
| 边界 | 说明 |
|---|---|
| 状态码范围 | 只改 401/403。402/429/400/4xx 其它值/5xx/超时一律 `return None`，交内核原判 |
| 消息内容 | **不做任何关键词过滤**（不筛 subscription/expired/temporarily，也不看 error_code/error_body）：401/403 全量改写。实测环境 401/403 均来自上游抖动/续费间隙，重试可解 |
| 重试上限 | 两层内核既有配置：① 单轮 `agent.api_max_retries`（默认 3，`agent_init` 钳到 ≥1）；② 耗尽且 fallback 链用尽后，`overloaded` 属 `turn_recovery_autorecover.py::_LADDER_REASONS`，还会跑 `agent.auto_recovery_cycles`（默认 5，0=关闭）个 15/30/60s 停车周期，每周期重入重试循环。插件不新增/不放大预算 |
| 提前切 provider | `overloaded` 属 `_TRANSPORT_FAILURE_REASONS`，`retry_count>=2` 时内核尝试 eager fallback，但前置 `_pool_may_recover_from_rate_limit` 门：多 key 池仍可用时不切，会把单轮预算烧满——内核判定，非插件行为 |
| 关闭方式 | `HERMES_API_TRANSIENT_RETRY=0`（false/no/off/disabled 同义），默认开；逐次读取**进程**环境变量（进程内 export 立刻生效，改 `.env` 需重启进程） |
| 隐私 | 不读不记 `error_message`/`error_body`（内核明示可能未脱敏），日志只写 status/provider/model |
| 加载期探测 | `VALID_HOOKS` 不含该 hook 时**不注册**并留 ERROR（理由：注册未知 hook 只会静默空转，永不触发）；该探测是私有导入，官方校验器会告警 private core imports，已接受 |
| 判定替换 | `_plugin_verdict` 是 `_STAGES` 第一级，命中即短路：内置 auth/billing/WAF 判定与它们携带的 `error_context`（如 Nous welcome-tier refusal）对 401/403 不再参与，终态文案走 "API failed after N retries" 而非 auth 指引 |
| 作用面 | hook 在 `classify_api_error` 内触发，压缩/auxiliary 等上层调用同样看到改写后的 reason；压缩侧 access-error 判定仍按状态码 401/402/403 兜底，行为不变 |

**验证**：`python test_handler.py` 19/19（venv 与系统 python 均全绿，含内核契约用例）；
`python selfcheck.py --tests api-transient-retry` → ty 0 / pyright 0、测试门禁 PASS。
**状态：已部署并启用（见上）。**

---

## 15. Dec 复审轮（部署副本回灌、内核漂移适配、规则源保护、独立 CODE_REVIEW）

背景：11-09 部署后，部署副本又产生两处领先演进，源码与部署不一致；同时新内核（install 环境 `fdefcb8…`）漂移使门禁大面积失效。本轮按「源码唯一源」回灌、修复、独立复核收敛。

| 项 | 内容 | 状态 |
|---|---|---|
| 回灌 | `agent-core-rules/__init__.py`（`_raise_kernel_section_caps` 双模块放宽 section 预算）与 `terminal-path-isolation/handler.py`（PM 多代 roots + PYTHONPATH 剥离）从部署副本回灌源码（先备份 Nov 版 `.nov9`），回灌后以测试对齐新语义 | DONE |
| terminal-path-isolation | 测试对齐新 handler（92→113 条，含 facts/双 TTL/PYTHONPATH 覆盖）+ 三处硬化（facts 非字符串条目不外抛、install 对 PYTHONPATH 安装失败补装、PM 缓存按 homes 键控） | DONE，独立复核 PASS |
| agent-core-rules | 两条环境依赖用例改临时文件隔离（双解释器 35/35）+ `_raise_kernel_section_caps` 新增 3 条覆盖与变异验证 | DONE，独立复核 PASS |
| firecrawl / searchapi | 适配新内核符号：`is_safe_url`（utils/url_safety）、`is_interrupted`（tools/context）、per-capability gateway 选择；SSRF 复检未弱化 | DONE，独立复核 PASS |
| toast-notify | `windows_toasts` 改动态导入消除静态假诊断（19/19）；部署目录已移除、config disabled，保持现状不重新启用 | DONE（源码），独立复核 PASS |
| mcp-reload | 符号迁移到新内核 MCP 架构（manager/runtime/auth/tool_snapshot + MCPRuntimeStore 适配）、contract 测试 SKIP 改 exit 2。仍未部署；真网关运行期证据仍 **BLOCKED**（需部署+重启授权） | 代码层 DONE，独立复核 PASS（代码层）；上线 BLOCKED |
| time-tick | 测试改 unittest 可脚本运行形态（14 条双解释器真跑）、删 handler 未用 ignore，静态 0 诊断 | DONE，独立复核 PASS |
| write-guard 规则源保护 | `workspace\rules\.hermes.md` 纳入受保护配置面：写入 approve（精确匹配 + 目录落位全枚举）、读取放行；独立复核打回 3 处绕过（GNU `--target` 前缀缩写、`shutil.copy` 目录落位、PS `Move-Item`/`Rename-Item`）已修复并新增 TC-RULES-21..42（总数 550），复审见当轮结论 | DONE |
| 独立 CODE_REVIEW | 主线新派只读 reviewer 逐插件审未提交 diff（不复用实现者自派复核），8 插件最终全 PASS 后才进入部署/提交 | DONE |

遗留（本轮不处理）：PATH 源码补丁撤除（待插件稳定运行后按既定顺序）；`hermes update` 未收尾（旧 install `charset_normalizer` 文件占用，待用户决定）；firecrawl FC-NEW-1 内核 keyless rescue 缺口（插件不可修，仅声明边界）。
