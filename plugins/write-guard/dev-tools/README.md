# dev-tools：非交付面

本目录**不参与插件运行**，是开发期工具、历史证据与一次性脚本的存放区。
部署 write-guard 时拷贝插件目录不会影响功能，但这些文件不属于交付面
（`plugin.yaml` / `__init__.py` / `handler.py` / `write_guard_impl/` 才是）。

## 目录

| 路径 | 内容 | 为什么在这里 |
|---|---|---|
| `baseline/handler_pre_refactor.py` | 拆模块前的单文件基线（sha256 与拆分前 `handler.py` 一致） | 差分验证的对照物；`diff_refactor.py` 依赖它 |
| `baseline/init_pre_refactor.py` | 拆分前 `__init__.py` 快照 | 同上 |
| `diff_refactor.py` | 重构差分验证：基线 vs 当前实现，252 条输入 / 2370 个比对点 | 证明拆分零行为变化 |
| `verify/_verify_r*.py` | 历史轮次的临时探针脚本 | 排障证据，路径多为当时的绝对路径，不再保证可跑 |
| `legacy/test_guardA_diff.py` | 旧的守卫 A 差分脚本（基线备份已不在，运行即以 2 退出） | 历史工件；现行差分由 `diff_refactor.py` 承担 |
| `legacy/design-initial-draft.md` | 初版设计快照 | 历史文档，非现行规格 |
| `reviews/` | 18 轮审计/修复的记录与探针（原 `reviews/`，整体迁移） | 审计口述史，不随插件部署 |

## 引用口径

历史文档（`design/`、`requirements/` 下的旧条目）中写的 `reviews/...` 一律指
本目录的 `reviews/...`——原路径已整体迁移到这里，文档正文未逐条回改。

## 差分怎么跑

```bash
cd plugins/write-guard
python dev-tools/diff_refactor.py          # 0=逐条一致；1=有差异；2=加载失败
python dev-tools/diff_refactor.py --show-high   # 额外打印三个 HIGH 原形态的当前判定
```

差分口径：同一输入下，`on_pre_tool_call`、七个守卫各自直调、路径归一 /
受保护判定 / shell 切分 / 命令词 / V4A 提取 / 临时目录扫描的返回值与异常
必须逐字节一致。差异零容忍。
