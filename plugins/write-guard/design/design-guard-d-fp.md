# write-guard 设计：守卫 D 处置口径（文档版本 2.0）

> 文档版本：**2.0**（本版替换 1.0）
> 需求权威：`requirements/requirement-guard-d-fp.md` 2.0（本文的设计目标逐条对应其 FR / AC）
> 现行实现：`plugins/write-guard/write_guard_impl/guards_cmd.py::_guard_gateway_cmd`
> 评审记录（1.0 时点）：`design/review-guard-d-fp-design.md`、`requirements/review-guard-d-fp-req.md`——描述的是已被取代的旧口径

> **规范标记（机器校验，勿删）**：`D 处置 = approve`

---

## 0. 本版变更记录

完整留痕见需求文档 §0（改了什么 / 双环节根因 / 影响面 / 防复发）。本文只记设计侧结论：

| 设计项 | 1.0 | 2.0 |
|---|---|---|
| 选中方案 | 方案 D：命中后做「三字样同 token 且 token 像路径」豁免，其余维持 block | 方案 E：命中即 approve，判断权交还用户 |
| 新增判定面 | `_split_shell_tokens` / `_is_path_literal_bonded` / `_looks_like_path_token` | **无**（不新增任何词法判定） |
| D 的返回 | `{"action":"block","message":<固定文案>}` | `{"action":"approve","message":<D 专属审批文案>,"rule_key":<含指纹>}` |
| 测试 | TC-D-15~23（豁免形态 + 性能） | 不实现；改锁 approve 处置、文案要素、四处一致 |

设计侧根因：1.0 的 Alternatives 全部在「D 必须 block」前提下评估，选中项是一个**以自动判别为前提**的方案；实现被用户决策改成 approve 后，判别前提消失，方案自然失效，但设计文档没有回写。本版把「为什么不再需要判别」写进设计，避免下一位维护者重新发明它。

---

## 1. 设计目标与非目标

**目标**

1. D 命中后返回 approve，且 `rule_key` 带内容指纹（一次 always 只对一条命令生效）。
2. 文案可解释：如实描述触发条件、给出正确做法、给 agent 侧出口。
3. 正则、扫描面、轮询顺序零改动（把变更面压到「返回值构造」一处）。
4. 不为「路径 vs CLI」引入任何自动判别。

**非目标**

- 不追求「强制阻止」——approve 的实际强度由用户环境的审批配置决定（§4 R1）。
- 不消除「文本提及即命中」的误报面（§4 R2）；只保证文案不撒谎、有出口。
- 不改守卫 E 的正则与轮询位置。
- 不部署、不重启（部署是独立动作）。

---

## 2. Alternatives

### 方案 A：正则加负向断言（路径上下文排除）

把 `\bhermes\b` 收紧为 `(?<![./\\])hermes\b`，或在三字样之间要求「至少一个空白」。

- 否决理由：判别维度不成立。`grep -r 'hermes gateway restart' docs/`（提及）与 `cp "…x gateway-restart/y"`（目录名含空格的路径）在「有无空白」上同形；`(?<![./\\])` 也拦不住前者。无法同时满足「路径不误拦」与「提及仍要处理」。

### 方案 B：命令位置识别（command-position token）

按 shell 语义切出「命令位置 token + 参数 token」，只有 `hermes`（或其完整路径 exe）位于命令位置、`gateway` + 动词是其后独立参数时才命中。

- 否决理由：`execute_code` 面的命令是嵌在 Python 字符串里的第二层 shell，需要 shell + Python 双词法；`cat <<'EOF'`、变量拼接、管道等形态仍无判别力。复杂度远超「防呆层」定位。

### 方案 C：路径字面量先摘除再匹配

匹配前把「明显是路径的引号 token」从文本中消音，再跑原正则。

- 否决理由：「是不是路径」仍需一套规则，且规则不闭合（绝对 / 相对 / 检索词三种形态互相冲突）；文本改写还会破坏匹配位置与词边界的可复核性。

### 方案 D：三字样同 token 豁免 + 其余 block（1.0 选中，未实现）

命中后判断 `hermes`→`gateway`→`动词` 是否完整落在同一个「去引号后以盘符 / `/` / `\` / `~` / `.` 开头」的 token 内；是则返 None 交 E 审批，否则 block。

- 否决理由（2.0）：① 该方案的前提是「必须自动区分路径与 CLI」，而 approve 已把这个前提取消——用户看到命令原文就能判断，插件不需要猜；② 它自身引入新的绕过面（词内引号、转义、IFS、base64、变量间接等，1.0 已论证无法穷尽）；③ 它从未实现，源码中不存在对应函数，保留在文档里只会误导读者以为保护面更大。

### 方案 E：命中即 approve（**2.0 选中**）

正则命中后直接返回 `approve`，把「这条命令是不是真的在操作 gateway」交还用户；文案负责解释与给出口。

- 优点：零词法判定面、零新增绕过面；正则与扫描面一行不改；行为完全可预测（同一输入永远同一处置）；`rule_key` 加内容指纹后，一次 always 的作用域被收窄到单条命令。
- 代价：D 不再是硬阻止；文本提及会弹卡（§4 R1/R2）。

---

## 3. 选中方案：精确设计

### 3.1 判定流程

```
text = args[command|code]                     # 只取一个参数面
if 非字符串或空            → None（放行，交后续守卫）
text = _join_line_continuations(text)         # 反斜杠续行先归一（既有行为）
if _GATEWAY_BANNED_RE.search(text) 命中:
    return {"action": "approve",
            "message": _GATEWAY_BANNED_MESSAGE.format(tool_name=...),
            "rule_key": f"write_guard:gateway_cmd:{tool_name}:{_rule_digest(text)}"}
return None
```

- 正则不变：`\bhermes\b[^\n;&|]*?\bgateway\b[^\n;&|]*?\b(restart|run|start)\b`，`IGNORECASE`。
- 扫描面不变：`terminal.command` / `execute_code.code`。
- `_rule_digest` = `sha256(text)[:12]`（与内核在 rule_key 为空时的做法一致）。
- 日志：命中打 WARNING（`命中 <tool>（task=…）— Gateway 生命周期操作需人工审批`）。

### 3.2 为什么不需要 token 豁免

1. **问题已被重新定义**：豁免是为了让「误拦的路径命令」不被 block。现在路径命令会 approve——用户看一眼就知道是 `cp` 备份，批准即可；插件不必判断它「是不是路径」。
2. **判别不可穷尽**：命令文本是图灵完备的（变量、替换、编码、别名），任何「自动区分」判据都能被绕；approve 把这个不可穷尽的判定面整体删掉。
3. **误判的代价对称了**：block 时代，误判 = 正常工作被阻止（代价高），所以值得投入判别；approve 时代，误判 = 多一次确认（代价低），投入判别不再划算。

### 3.3 审批门的真实语义（写给运维）

| 环境 | approve 的实际结果 | 依据 |
|---|---|---|
| 交互式 CLI / gateway，`approvals.mode=manual` | 真弹卡，用户批准后执行 | 内核审批门 |
| 无交互、无 gateway | `fail_closed_when_no_human=True` → BLOCKED | 内核审批门 |
| YOLO / `approvals.mode=off` | 自动批准 | 内核审批门 |
| 该 `rule_key` 已被 always 放行 | 自动批准 | 内核 allowlist |

插件只负责「把请求送到审批门」；后三种情况说明 **approve ≠ 强制阻止**，manifest 与文档都不得这样宣称。

### 3.4 文案设计（四个必备要素）

1. 触发条件：命令文本中出现 `hermes gateway restart/run/start` 字样；
2. 如实声明：按文本匹配，检索/日志里的提及同样命中，不代表本次一定会执行；
3. 正确做法：重启 Gateway 按 gateway-restart skill 流程；
4. agent 出口：只是检索/阅读 → 改用 read_file / search_files。

文案由单一常量 `_GATEWAY_BANNED_MESSAGE` 承载，禁止在别处复制一份。

---

## 4. Trade-offs / Risks

| 编号 | 风险 | 分析 | 处置 |
|---|---|---|---|
| **R1** | approve 不是强制阻止 | YOLO / off / always 三种情况内核直接批准；这是内核契约，不是插件缺陷 | 在 manifest 与文档中如实写「人工审批」，不写「强制阻止」；不尝试绕过内核审批配置 |
| **R2** | 文本提及即弹卡（grep、日志检索、路径） | 按文本匹配的固有误报面；block 时代这是硬拦，现在降为一次确认 | 文案如实说明 + 给 agent 出口（read_file / search_files）；不为此引入判别面（方案 D 已否决） |
| **R3** | 一次 always 关掉整层 | `rule_key` 只含工具名时，一次 always 会对该工具的所有同类命令永久生效 | `rule_key` 并入内容指纹：同内容同 key（去重仍生效），不同内容不同 key |
| **R4** | 无交互环境变成 BLOCKED | 内核 `fail_closed_when_no_human` 行为 | 接受：宁可阻断也不静默放行；文档声明 |
| **R5** | 与 E 重叠 | D 与 E 可能同时命中；D 在前，返回生命周期文案 | 明确 D 文案与 E 文案的分工；两者都是 approve，不存在「谁压谁」的强度差 |
| **R6** | 回归面 | 只改返回值构造，正则/扫描面/顺序不动 | 全量 `test_handler.py` + 重构差分（`dev-tools/diff_refactor.py`）双门禁 |
| **R7** | 文档再次漂移 | 四处声明（代码头 / manifest / requirement / design）无单一事实源 | TC-AU-54 + TC-AU-55 机器校验；规格变更四要素留痕（需求 §0） |

---

## 5. 测试设计

| 用例 | 输入 | 期望 |
|---|---|---|
| TC-D-01/02/03 | `hermes gateway restart` / `run` / `start` | approve + `write_guard:gateway_cmd:` 前缀 |
| TC-D-04 | `hermes -p dev gateway restart` | approve（同上） |
| TC-D-05 | `D:/proj/venv/Scripts/hermes.exe gateway start` | approve（同上） |
| TC-D-06 | `HERMES Gateway RESTART` | approve（同上） |
| TC-D-07 / 09 | `hermes gateway status` / `--help` | None |
| TC-D-08 | `hermes gateway stop` | approve（E 命中，`gateway_op`） |
| TC-D-10 | `grep -r 'hermes gateway restart' docs/` | approve（提及也命中，文案如实说明） |
| TC-D-11 | `echo hello; hermes gateway restart` | approve |
| TC-D-12 | `execute_code` 内嵌 `terminal('hermes gateway restart')` | approve（`execute_code` 面） |
| TC-D-13 | 文案断言 | 含 §3.4 四要素 |
| TC-D-14 | `read_file` 路径含三字样 | None |
| TC-AU-50/51 | D 专属文案 + 如实描述 | 通过 |
| TC-AU-54 | 模块头 / manifest 声明 approve | 通过 |
| TC-AU-55 | requirement / design 的 `D 处置 = approve` 标记 | 通过（本版新增） |

回归保护：`test_handler.py` 全量（含异常隔离、调度器、消息、不变量）+ `dev-tools/diff_refactor.py`（252 输入 / 2370 比对点，差异零容忍）。

---

## 6. 实现位置与部署

- 常量与守卫：`write_guard_impl/guards_cmd.py`（`_GATEWAY_BANNED_RE` / `_GATEWAY_BANNED_MESSAGE` / `_rule_digest` / `_guard_gateway_cmd`）。
- 调度：`handler.py::GUARDS`（顺序 `[D, C, F, E, G, A, B]`）。
- 部署单元：**插件整目录**（含 `write_guard_impl/`）。只复制 `__init__.py` / `handler.py` / `plugin.yaml` 会因缺少实现包而导入失败——`plugin.yaml` 已声明。
- 生效：部署 + 重启后。本次不部署。

---

## 7. 防复发

1. 本文件与需求文档的 `D 处置` 标记由 TC-AU-55 机器校验；代码模块头与 manifest 由 TC-AU-54 校验。
2. 设计评审门禁增加「action 字面量与实现返回值逐字比对」一项（需求 §0.4）。
3. 设计文档不写行号、常量值、函数长度；只写实现位置指针与行为契约。

---

## 8. 附：1.0 方案 D 的历史设计（未实现，仅供考古）

1.0 设想的流程：D 正则命中后，用引号感知的 token 切分取命中区间所在的 token；若整个命中落在同一个 token 内，且该 token 去引号后以盘符 / `/` / `\` / `~` / `.` 开头，则判为「路径字面量粘连」→ 返 None，交 E 审批；否则维持 block。

不实现的原因：① 前提（D 必须 block）已被 approve 取代；② 判别面本身不可穷尽，且有 fail-open 风险（未配对引号、`.` 开头的非路径 token 等）；③ 源码中从未出现对应函数，保留代码级细节只会让后续维护者误以为它存在。
