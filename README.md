# hermes-plugins

Hermes 自建插件统一项目（单一 git 仓库）。

## 插件清单

| 插件 | 目录 | 说明 |
|---|---|---|
| write-guard | plugins/write-guard/ | 工具调用前置守卫（终端命令/配置/记忆审批） |
| toast-notify | plugins/toast-notify/ | 桌面通知 |
| firecrawl-selfhosted | plugins/firecrawl-selfhosted/ | 本地 Firecrawl 搜索/提取 |
| searchapi | plugins/searchapi/ | SearchAPI 搜索 |
| agent-core-rules | plugins/agent-core-rules/ | 把规则文件完整注入 system prompt；按 session 的 profile 决定注入哪份规则，未登记的 profile 不注入（部署到任何 profile 都安全） |
| lf-normalizer | plugins/lf-normalizer/ | post_tool_call 观察者：skill_manage 落盘后把该 skill 目录内文本文件行尾归一为 LF |
| mcp-reload | plugins/mcp-reload/ | **WIP，未部署、勿启用**（设计/评审文档见其 `design/`、`reviews/`） |

## 目录结构

```
hermes-plugins/
├── .git/              # 主仓库（原 write-guard 历史）
├── README.md
└── plugins/
    ├── write-guard/
    ├── toast-notify/
    ├── firecrawl-selfhosted/
    ├── searchapi/
    ├── agent-core-rules/
    └── lf-normalizer/
```

## 部署

> **只改工程源，禁止改部署目录（必读）**
>
> 本工程 `plugins/<插件名>/` 是**唯一可编辑源**（git 管理，可 diff 可回滚）。
> `D:\myagent\.hermes\plugins\<插件名>\` 与各 `profiles\<name>\plugins\<插件名>\`
> 都是**部署产生的只读副本**：在部署目录手改，下次按本页流程部署就会被静默覆盖，
> 且线上与源不一致从外表完全看不出来（本项目已因此丢过一次修复）。
> 每个插件的 `handler.py` / `__init__.py` 顶部都写了同样的告示。
> 若发现线上与源不一致：先取差异、把该改动补进工程源并自检，再重新部署，不要就地编辑。

直接复制 plugins/<插件名>/ 到 D:\myagent\.hermes\plugins\<插件名>\（每个插件含 __init__.py、handler.py、plugin.yaml）。
部署位置必须在 `plugins\` **顶层**：放进子目录会被当成带名字空间的另一个插件
（实测 `plugins\web\searchapi\` 被识别为 `web-searchapi`）。

### 多 profile 同步（用复制，不用目录联接）

**口径（2026-09-29 用户决策）：worker profile 的插件目录一律用「复制」同步，禁止使用 Windows 目录联接（junction / mklink / 软链）。**

同步目标（按需，每个 profile 的 plugins\<插件名>\）：

| 目标路径 | profile |
|---|---|
| `D:\myagent\.hermes\plugins\<插件名>\` | default（主 profile） |
| `D:\myagent\.hermes\profiles\developer\plugins\<插件名>\` | developer |
| `D:\myagent\.hermes\profiles\<name>\plugins\<插件名>\` | 其余 worker profile |

步骤：

1. 改 `plugins/<插件名>/` 下的源码
2. 跑该插件自检（write-guard：`ty check` + `pyright` + `python test_handler.py`）
3. 复制到 default profile，再复制到各 worker profile
4. 逐文件 `md5sum` 校验各副本一致
5. 重启对应 profile 的 Hermes 进程使新代码生效

同步的最小文件集：`__init__.py`、`handler.py`、`plugin.yaml`。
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

改插件后按此顺序自检，全绿才允许部署：

1. `ty check <交付文件>` + `pyright <交付文件>` —— **交付文件指最小同步集**
   （`__init__.py`、`handler.py`），不含 `_*.py` 一次性验证脚本与 `_archive/`。
2. `python test_handler.py` 或该插件的 `test_*.py`（无 pytest 依赖，退出码即结论）。
3. 有真实内核集成验证的插件（agent-core-rules：`python _integration_test.py`）必须跑它，
   它走内核真实渲染路径，能发现单元层看不见的语义差。
4. 行尾必须是 LF（本仓库 `.gitattributes` 已定 `* text=auto eol=lf`）。

**不要按目录整体扫描来判定插件好坏**：`_*.py` 与 `_archive/` 是历史排障脚本，
静态检查基线远高于交付文件，目录级报错数会把交付文件的真实状态埋掉。
需要看基线时分开统计：`pyright $(ls plugins/<插件名>/*.py | grep -vE '/_|/test_')`。

已知遗留：`toast-notify`、`searchapi`、`firecrawl-selfhosted` 的**交付文件**仍有静态检查
报错（属改造前既有，非本次引入；数量请现查，不要引用本文档里的旧数字）。
修它们会动到在用的搜索/通知代码，需逐插件带测试处理，不要顺手改。

## 已移除

- review_guard、review_guard_v2（2026-09-27 移除，备份在 D:\myagent\workspace\plugins-removed-20260927\）
- 各插件的 deploy.py（不再需要）