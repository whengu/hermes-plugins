# hermes-plugins

Hermes 自建插件统一项目（单一 git 仓库）。

## 插件清单

| 插件 | 目录 | 说明 |
|---|---|---|
| write-guard | plugins/write-guard/ | 工具调用前置守卫（终端命令/配置/记忆审批） |
| toast-notify | plugins/toast-notify/ | 桌面通知 |
| firecrawl-selfhosted | plugins/firecrawl-selfhosted/ | 本地 Firecrawl 搜索/提取 |
| searchapi | plugins/searchapi/ | SearchAPI 搜索 |
| agent-core-rules | plugins/agent-core-rules/ | 把 rules/.hermes.md 完整注入 system prompt，主/子 Agent 通用、与 cwd 无关 |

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
    └── agent-core-rules/
```

## 部署

直接复制 plugins/<插件名>/ 到 D:\myagent\.hermes\plugins\<插件名>\（每个插件含 __init__.py、handler.py、plugin.yaml）。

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

## 已移除

- review_guard、review_guard_v2（2026-09-27 移除，备份在 D:\myagent\workspace\plugins-removed-20260927\）
- 各插件的 deploy.py（不再需要）