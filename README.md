# hermes-plugins

Hermes 自建插件统一项目（单一 git 仓库）。

## 插件清单

| 插件 | 目录 | 说明 |
|---|---|---|
| write-guard | plugins/write-guard/ | 工具调用前置守卫（终端命令/配置/记忆审批；含规则源文件 `workspace\rules\.hermes.md` 写入保护） |
| toast-notify | plugins/toast-notify/ | 桌面通知（源码保留；**当前未部署**，config `disabled`，重新启用需另行部署） |
| time-tick | plugins/time-tick/ | `pre_llm_call` 注入时钟行（默认 15 分钟刷新会话时间上下文） |
| firecrawl-selfhosted | plugins/firecrawl-selfhosted/ | Firecrawl 搜索/提取 web provider；部署到 `plugins/web/firecrawl-selfhosted/`（manifest `web-firecrawl-selfhosted`） |
| searchapi | plugins/searchapi/ | 元搜索 web search provider；部署到 `plugins/web/searchapi/`（manifest `web-searchapi`） |
| agent-core-rules | plugins/agent-core-rules/ | 把规则文件完整注入 system prompt；按 session 的 profile 决定注入哪份规则，未登记的 profile 不注入（部署到任何 profile 都安全）；并放宽内核 section 预算，防止长规则被整段丢弃 |
| lf-normalizer | plugins/lf-normalizer/ | post_tool_call 观察者：skill_manage 落盘后把该 skill 目录内文本文件行尾归一为 LF |
| root-output-guard | plugins/root-output-guard/ | 工作区根目录产物守卫：工具调用若会直接在工作区根创建/覆盖文件或目录 → approve 请用户确认；写入任何子目录放行（判定 fail-open） |
| terminal-path-isolation | plugins/terminal-path-isolation/ | 终端子进程 PATH 零注入（运行时替换内核函数，剔除 Hermes store/venv 目录）；另剥离 Hermes 自有条目的 PYTHONPATH 污染并识别 PM 多代 environments 根。已部署到 default profile 并在网关验证接管；含 `pre_llm_call` 会话内自检（TPI-3：非本插件接管时每会话提示一次，异常内部吞掉不外抛） |
| api-transient-retry | plugins/api-transient-retry/ | `transform_api_error_classification`：HTTP 401/403 改写成 `overloaded` + `retryable`，走内核既有退避重试（其余状态码一律不干预；不改凭据轮换；`HERMES_API_TRANSIENT_RETRY=0` 可关闭）。已部署 |
| mcp-reload | plugins/mcp-reload/ | **WIP，未部署、勿启用**（设计/评审文档见其 `design/`、`reviews/`） |

## 目录结构

```
hermes-plugins/
├── .git/              # 主仓库（原 write-guard 历史）
├── README.md          # 本文件（插件清单 / 部署 / 自检 / 文档规范）
├── open-items.md      # 问题登记与状态（含文档改名对照）
├── selfcheck.py       # 统一静态检查门禁
├── scripts/           # 仓库级辅助脚本
└── plugins/
    ├── write-guard/
    ├── toast-notify/
    ├── root-output-guard/
    ├── terminal-path-isolation/
    ├── time-tick/
    ├── firecrawl-selfhosted/   # 源码平铺；部署到 plugins\web\firecrawl-selfhosted\
    ├── searchapi/              # 源码平铺；部署到 plugins\web\searchapi\
    ├── agent-core-rules/
    ├── lf-normalizer/
    ├── api-transient-retry/
    └── mcp-reload/             # WIP，未部署
```

## 文档规范

- **文件名只用主题命名，不写日期/版本号**：`requirement-guard-d-fp.md` ✅，`requirement-20260921.md` ❌。
  文档正文与标题里的历史时点属于「事件事实」，可保留。
- 骨架：`design/`（设计与发现记录）、`requirements/`（需求与决策记录）、`reviews/`（评审与修复记录）。
  **没有文档的插件不建空目录**，不要为凑骨架造空壳。
- write-guard 的评审史（多轮审计/修复）在 `dev-tools/reviews/`，不随插件部署。历史文档正文里写的
  `reviews/...` 一律指该目录，口径见 `plugins/write-guard/dev-tools/README.md`。
- 代码注释里的旧文件名不随文档改名同步修改（不改业务代码）；换算见 `open-items.md` 的「文档改名对照」。

## 部署

> **只改工程源，禁止改部署目录（必读）**
>
> 本工程 `plugins/<插件名>/` 是**唯一可编辑源**（git 管理，可 diff 可回滚）。
> `D:\myagent\.hermes\plugins\<插件名>\`（web provider 为 `plugins\web\<name>\`）与各
> `profiles\<name>\plugins\<插件名>\` 都是**部署产生的只读副本**：在部署目录手改，下次按本页流程部署就会被静默覆盖，
> 且线上与源不一致从外表完全看不出来（本项目已因此丢过一次修复）。
> 每个插件的入口文件（hook 类 `handler.py` / web provider `provider.py`）与 `__init__.py` 顶部
> 大多写了同样的告示；没写的以本页口径为准。
> 若发现线上与源不一致：先取差异、把该改动补进工程源并自检，再重新部署，不要就地编辑。

复制 `plugins/<插件名>/` 到部署目录。**部署位置按插件类型分两种，不要混用，也不要两份都放**：

| 插件类型 | 部署路径 | plugin key | `plugin.yaml` 的 `name` |
|---|---|---|---|
| web provider（`kind: backend` 且声明 `provides_web_providers`） | `D:\myagent\.hermes\plugins\web\<name>\` | `web/<name>` | `web-<name>` |
| 其余 hook 类插件 | `D:\myagent\.hermes\plugins\<插件名>\` | `<插件名>` | 以 manifest 为准 |

- web provider 与内核自带的 `plugins/web/*`（`web-searxng`、`web-firecrawl` 等）同一布局：`web` 是**类别目录**，key 自带 `web/` 前缀，manifest name 才是 `web-<name>`。源码在本仓库里仍是平铺的 `plugins/<插件名>/`，**不要**因为部署路径带 `web\` 就在仓库里也建一层。
- `plugins.enabled` 写 **manifest name**（本仓库两个 web provider：`web-searchapi`、`web-firecrawl-selfhosted`）。写 key `web/<name>` 也能命中，但统一写 manifest name 便于与 `hermes plugins list` 对照。
- **禁止同时部署顶层同名副本**：两份的 key 不同、manifest name 相同、`provider.name` 也相同；`agent/provider_registry.py` 对同名 provider 直接覆盖（只记 DEBUG），最终哪份生效取决于加载顺序，外部完全看不出来。
- 部署后自查：`hermes plugins list` 里 `web-<name>` 只出现一次。

### 多 profile 同步（用复制，不用目录联接）

**口径（2026-09-29 用户决策）：worker profile 的插件目录一律用「复制」同步，禁止使用 Windows 目录联接（junction / mklink / 软链）。**

同步目标（按需，每个 profile 的 plugins\<插件名>\）：

| 目标路径 | profile |
|---|---|
| `D:\myagent\.hermes\plugins\<插件名>\` | default（主 profile） |
| `D:\myagent\.hermes\profiles\developer\plugins\<插件名>\` | developer |
| `D:\myagent\.hermes\profiles\<name>\plugins\<插件名>\` | 其余 worker profile |

web provider 把上表的 `plugins\<插件名>\` 换成 `plugins\web\<name>\`（三个 profile 同理，
例如 `D:\myagent\.hermes\profiles\developer\plugins\web\searchapi\`）。

步骤：

1. 改 `plugins/<插件名>/` 下的源码
2. 跑该插件自检（write-guard：`ty check` + `pyright` + `python test_handler.py`）
3. 复制到 default profile，再复制到各 worker profile
4. 逐文件 `md5sum` 校验各副本一致
5. 重启对应 profile 的 Hermes 进程使新代码生效

同步的最小文件集：hook 类是 `__init__.py`、`handler.py`、`plugin.yaml`；
web provider 是 `__init__.py`、`provider.py`、`plugin.yaml`（没有 handler.py）。
`plugin.yaml` 必须一并同步——它声明插件版本号与守卫清单，
只同步 handler.py 会让 yaml 描述与实际能力不符（例如 1.2.0 的
"四项拦截" 对上 1.4.3 的七守卫实现）。

**为什么不用目录联接**：联接会让各 profile 共享同一份文件，
插件升级/回滚将同时影响全部 profile，失去隔离；且联接在
profile 被单独打包、迁移或删除目录时容易产生悬空链接。
复制方式虽然需要手工同步，但每次同步都是显式、可校验、
可按 profile 单独回退的动作。

> 变更日志：早前曾讨论把 worker profile 的插件目录改为主 profile
> 目录的联接，该方案已被否决，改为按上述口径复制。

## 规则注入与 profile（agent-core-rules）

规则是 **per-profile** 的：主 profile 与 worker profile 的规则内容不同，**不可复用**。
插件在运行时读内核给的 `session_info["profile_name"]` 查 `RULES_BY_PROFILE` 决定注入哪份：
登记的 profile 注入自己的规则；未登记的返回空串（内核干净跳过）；profile 判不出则注入
失效通知并**拒绝猜测**。映射表写在代码里，各部署副本逐字节相同，因此**部署错 profile
也不会注入错规则**——不要再依赖"这个插件只准部署到主 profile"这类人工纪律。
给新 profile 上规则 = 在 `RULES_BY_PROFILE` 加一行 + 写那份规则文件。

## 自检口径（跑什么、看什么）

一条命令跑完（**不要**再手敲 `ty check` / `pyright` 裸参数）：

```bash
cd <本仓库>
python selfcheck.py                # 全部插件的交付文件（静态检查）
python selfcheck.py write-guard    # 只看某个插件
python selfcheck.py --tests        # 再跑一遍交付测试（统一口径，见下）
python selfcheck.py --list-files   # 只打印纳入检查的文件，核对收集有没有漏
```

`selfcheck.py` 做四件事：① 从 `$HERMES_HOME/installs/*/facts.json` **运行时**解析 hermes
源码 workspace 与 venv，把检查器配置写到 `.selfcheck/run-<pid>/`（进程隔离，已 gitignore）；
② 统计**交付文件**——最小同步集 `__init__.py`/`handler.py`/`provider.py` + 根目录 `test_*.py` +
长期维护的 `_integration_test.py`/`_env.py`，**外加它们递归 import 到的插件内本地模块**（按 AST
走 import 图，不硬编码插件名：write-guard 的 `write_guard_impl/` 就是这样纳入的。只扫根目录
`*.py` 会让重构后的实现包整体漏检——门禁绿而真正的判定逻辑一行没查）；③ 汇总 ty 与 pyright
诊断，**每条都打文件:行:列**，已知盲区单列（见下）；④ 按统一口径给退出码。

- 为什么配置不落进仓库：install 目录名是内容哈希，Hermes 升级即变。提交一份写死路径的
  `pyrightconfig.json`/`ty.toml`，升级后检查器就指向废弃环境并给出**假绿灯**。
- 为什么不做目录级扫描：`_*.py` 与 `_archive/` 是历史排障脚本，基线远高于交付文件，
  目录级报错数会把交付文件的真实状态埋掉。需要看历史脚本基线时自行分开统计。
- 环境解析失败时脚本**直接失败退出**（多份 `facts.json` 不猜、不挑 mtime 最新的）。
  宁可不出结果，也不给假绿灯。
- `_archive/`、`dev-tools/`、`__pycache__/` 永不纳入。插件子目录里的测试文件
  （`root-output-guard/tests/`、`time-tick/tests/`）已由 `--tests` 纳入收集；最小同步集仍只含交付文件，
  子目录测试只在源码仓跑、不随插件部署。

**测试门禁口径**（`--tests`，与 `selfcheck.py` 头部注释是同一份约定）：

| 退出码 | 含义 | selfcheck 计为 |
|---|---|---|
| 0 | 真的跑过且没有失败（允许**已计入统计**的单用例 SKIP，输出里必须有 SKIP 行） | PASS |
| 1 | 有失败 | FAIL |
| 2 | 环境不适用（一个用例都没跑） | SKIP（不能算绿） |
| 其它 | 口径违规 | 按失败处理（gate 不过） |

- 不适用必须**显式 SKIP 并计入统计**，且不能用 0：打印 `[SKIP]` 后 `return 0` 就是假绿灯，
  `--tests` 会把它判成"口径违规"。
- 也不许把"环境不适用"当 FAIL（假红）：整份测试文件跑不了环境时用退出码 2。
- 静态检查干净 ≠ 行为正确。`--tests` 只统一口径，不代替逐条看用例输出。

**静态检查之外还要做的一件事**：行尾必须是 LF（`.gitattributes` 已定 `* text=auto eol=lf`）。
现查方式：`python -c "import sys;print(open(sys.argv[1],'rb').read().count(b'\r'))" <文件>`，应为 0。
有真实内核集成验证的插件（agent-core-rules）还要跑 `_integration_test.py`，它走内核真实渲染
路径，能发现单元层看不见的语义差。

**残余诊断的定性口径**（看到报错先分类，不要直接改代码迁就检查器）：

| 类别 | 特征 | 正确处置 |
|------|------|----------|
| 真缺陷 | 模块解析得到、**成员解析不到**（`has no member` / `not a known attribute`），或多处 Optional 收窄失效 | 必须修。这类正是"上游重构后插件静默损坏"的形状 |
| 检查器盲区 | 同级/运行时注入的模块解析不到；或包内相对导入（`from .x import Y`）报 `Cannot resolve imported module '.x'` 而 `x.py` 就在旁边 | 修 `selfcheck.py` 的搜索路径，不改业务代码。搜索根给**目标目录 + 其父目录**两层（相对导入要求把目标目录当包解析，包名取自目录名），且**不能把仓库根当搜索根**（实测：加上它，本来能解析的相对导入反而报错）。**目录名含连字符**（如 `firecrawl-selfhosted`，`ty #839`）这一类已由 `selfcheck.py` 显式标记为已知盲区：诊断照常打印、单独计数、不计入失败。标记条件写死且有证据校验（ty 的 unresolved-import + 相对导入 + 包目录含非法标识符 + 目标模块确实存在），其它任何错误都不放行 |
| 测试替身越界 | 测试给内核私有属性赋值被判不匹配 | 按内核真实契约定型，或 `setattr` + 注释写明有意越界；禁止 `type: ignore`/`cast` |
| 环境缺依赖 | `Cannot resolve imported module 'X'` 且 X 是未装进该 venv 的第三方包 | 属环境事实，装包需另批；不要靠放行清单静音 |

**不要预先写放行清单**（ty 的 `allowed-unresolved-imports`）：真缺陷恰恰是靠"模块解析得到、
成员解析不到"暴露的，放行清单会把"上游模块被删"这类未来漂移一并静音掉。

残余诊断数量与涉及插件**一律现查**（`python selfcheck.py` 的输出即结论），不要引用本文档
里的历史数字。修某个在用插件（搜索/通知类）前务必带测试处理，不要顺手改。

## 已移除

- review_guard、review_guard_v2（2026-09-27 移除，备份在 D:\myagent\workspace\plugins-removed-20260927\）
- 各插件的 deploy.py（不再需要）