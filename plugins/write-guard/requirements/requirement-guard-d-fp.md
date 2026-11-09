# write-guard 修改需求：守卫 D 处置口径（文档版本 2.0）

> 文档版本：**2.0**（本版替换 1.0）
> 现行实现：`plugins/write-guard/write_guard_impl/guards_cmd.py::_guard_gateway_cmd`
> 现行设计：`design/design-guard-d-fp.md` 2.0
> 关联事实源：`handler.py` 模块头 / `plugin.yaml` [D] / 本文 / 设计文档——四处必须一致，机器校验见 §6 AC-08
>
> 本文件只界定「必须解决什么、必须保持什么」。实现方案（Alternatives）留给 design 阶段。

> **规范标记（机器校验，勿删）**：`D 处置 = approve`

---

## 0. 规格变更记录

### 0.1 改了什么

| 条目 | 1.0（历史） | 2.0（现行） |
|---|---|---|
| D 命中后的处置 | **block**（硬拦，工具不执行、不弹卡） | **approve**（转人工审批，工具在批准后才执行） |
| 路径字面量 token 豁免 | 必须实现（FR-01 / FR-09 / AC-12；design 选中「三字样同 token 且 token 像路径 → 返 None」） | **废止，不实现**——approve 已不需要区分「路径 vs CLI」 |
| 命中后的文案 | `_GATEWAY_BANNED_MESSAGE` 原文一字不改、不加插值 | D 专属**审批**文案：含 gateway-restart skill 指引、如实描述触发条件（检索/日志提及同样命中）、给出 agent 侧出口 |
| `rule_key` | 无（block 结果不带 rule_key） | `write_guard:gateway_cmd:<tool>:<内容 sha256 前 12 位>`；一次 always 只对同一条命令生效 |
| 保护的强度 | 硬阻止 | 依赖审批门的用户判断；`approvals.mode=off` / YOLO / 该 key 已被 always 放行时内核直接批准（插件不可控，见 §5.1） |
| 9 条 CLI 直写/提及用例的期望 | block | **approve**（同一批输入，处置整体降级一档） |

判据：2026-09-29 用户明确决策「把判断权交还用户」，D 由 block 重构为 approve。本版只是把需求文档追认到该实现，不改变代码行为。

### 0.2 双环节根因

**需求环节**：1.0 把「路径误拦」定义成「正则匹配过宽」，FR-01 的口径是「收窄匹配、其余维持 block」。2026-09-29 处置口径改成 approve 后，「误拦」的代价从「正常工作被阻止」降为「多一次确认」，问题定义随之变化——但需求没有重开，也没有人拿着实现回头核对 FR。于是 1.0 的 FR/AC 长期停留在「必须 block」的旧结论上。

**设计环节**：design 1.0 的四个 Alternatives 全部在「D 必须 block」的前提下评估，选中「同 token 路径字面量豁免」；实现改为 approve 后，这套豁免既没有必要、也从未落地，但设计文档没有回写。设计评审门禁只做「requirement ↔ design」一致性检查，**没有 design ↔ code 一致性检查**，因此两份文档可以长期共同偏离实现而不报警。

**结构根因**：同一个事实（D 的处置）在四处各写一遍——代码 docstring、`plugin.yaml`、design、requirement——没有单一事实源，也没有机器校验；18 轮审计全部按代码审，规格侧从未进入检查清单。

### 0.3 影响面

1. **保护面**：D 从「硬阻止」降为「审批门」。命中后工具不执行，直到用户明确批准；在 YOLO / `approvals.mode=off` / 该 `rule_key` 已 always 放行时等价放行（内核 `_run_approval_gate` 行为，插件无法覆盖）。
2. **交互面**：任何命令文本按序出现 `hermes` + `gateway` + `restart|run|start`（含 grep / 日志检索 / 路径字面量）都会弹卡；文案已改为如实描述并给 agent 出口，不再谎称「将执行」。
3. **复杂度**：原计划的 `_split_shell_tokens` / `_is_path_literal_bonded` / TC-D-15~23 全部不实现；少一套词法判定面，也少一套它自身的绕过面。
4. **覆盖面不变**：D 仍只扫 `terminal.command` 与 `execute_code.code`；正则、扫描面、轮询顺序 `[D, C, F, E, G, A, B]` 均不变。
5. **生效方式**：本仓库是工程源；已部署副本未同步。行为变化在「整目录部署 + 重启」后生效（本次不部署、不重启）。

### 0.4 防复发措施

1. **机器校验四处一致**：`test_handler.py` 的 TC-AU-54 锁「模块头 + manifest 声明 approve」；另设 **TC-AU-55** 读取 requirement / design 两份文档，断言存在 `D 处置 = approve` 标记、且不存在与之相反的 block 标记——任何一处回退，测试立即红。
2. **规格变更必须留痕**：凡改 D 的处置口径，必须同时更新代码、manifest、本文件、设计文档四处，递增文档版本，并在本节按「改了什么 / 双环节根因 / 影响面 / 防复发」四要素记录。本版即模板。
3. **评审门禁补项**：REQUIREMENT_REVIEW 与 DESIGN_REVIEW 增加一条硬检查——文档中出现的 `action` 字面量（block / approve / None）必须与实现返回值逐字一致，不一致即阻断。
4. **不在文档里写「代码现状快照」**：正文只写规范性要求（MUST/SHALL 语义）与实现位置指针；行号、常量值、函数长度一律不写死，改为「以 `guards_cmd.py::_guard_gateway_cmd` 为准」。

---

## 1. 背景（历史事实，保留）

### 1.1 误拦事件

助手在 `terminal.command` 中执行文件备份：

```
cp "D:/myagent/.hermes/skills/deployment/gateway-restart/SKILL.md" "D:/myagent/.hermes/skills/deployment/gateway-restart/SKILL.md.bak"
```

被守卫 D 拦截。该命令不涉及任何 Gateway 生命周期操作。

### 1.2 误拦机理（源码事实）

D 的正则在同一个命令段（不含 `; & |` 与换行）内按序匹配 `hermes` → `gateway` → `restart|run|start`，字样之间用非分隔符字符连接，不区分 CLI 参数与路径字符。路径

```
D:/myagent/.hermes/skills/deployment/gateway-restart/SKILL.md
```

恰好满足：`.hermes/` 命中 `hermes`，`gateway-restart/` 先命中 `gateway` 再命中 `restart`（`/`、`-`、`.` 都是非词字符，词边界成立）。一个纯文件路径被判定成 CLI 直写。

### 1.3 当时的处置与今天的差别

1.0 的处置是 **block**：命令被直接阻止，agent 只能改写（实测用一个 `;` 分段即绕过）。2.0 的处置是 **approve**：同一条命令会弹审批卡，用户看到命令原文后自行决定。误拦的代价由「被阻止」变为「多一次确认」，这是本版废止 token 豁免方案的根本原因。

---

## 2. 现行需求（FR）

### FR-01 D 的处置是 approve

`terminal.command` 或 `execute_code.code` 的文本按序出现 `hermes` → `gateway` → `restart|run|start`（同一命令段内，不跨换行与 `; & |`）时，守卫 D **必须**返回：

```json
{"action": "approve", "message": "<D 专属审批文案>", "rule_key": "write_guard:gateway_cmd:<tool>:<12 位内容指纹>"}
```

**不得**返回 block，**不得**静默放行（返回 None）。

### FR-02 本次误拦命令必须落到 approve

§1.1 的原命令必须得到 `action == "approve"`，`rule_key` 形如
`write_guard:gateway_cmd:terminal:<指纹>`（D 排在 E 之前，D 先命中）。实际指纹由命令文本决定，测试断言前缀与结构，不写死哈希值。

### FR-03 `cd` + 相对子路径形态保持可解释处置

`cd "<HERMES_HOME>/skills/deployment"; cp gateway-restart/SKILL.md gateway-restart/SKILL.md.bak` 这类形态：`;` 两侧分属不同命令段，D 的正则不跨段命中，链路结果由守卫 E 给出 `approve`（`write_guard:gateway_op:terminal:<指纹>`）。这是现行确定性结果，测试写死断言。

### FR-04 CLI 直写/提及形态的处置一律为 approve

以下形态（1.0 期望 block 的同一批输入）现行全部为 **approve**，且 `rule_key` 以 `write_guard:gateway_cmd:` 开头：

| 编号 | 形态 |
|---|---|
| TC-D-01/02/03 | `hermes gateway restart` / `run` / `start` |
| TC-D-04 | `hermes -p dev gateway restart`（全局 flag） |
| TC-D-05 | `D:/proj/venv/Scripts/hermes.exe gateway start`（完整路径 exe） |
| TC-D-06 | `HERMES Gateway RESTART`（大小写混写） |
| TC-D-10 | `grep -r 'hermes gateway restart' docs/`（检索提及） |
| TC-D-11 | `echo hello; hermes gateway restart`（组合段内嵌） |
| TC-D-12 | `execute_code` 内嵌 `terminal('hermes gateway restart')` |

「提及即命中」是刻意保留的行为：D 按命令文本匹配，纯检索也会弹卡——因此文案必须如实说明这一点，并给 agent 侧出口（改用 read_file / search_files）。

### FR-05 非命令工具不扫

D 只扫 `terminal.command` 与 `execute_code.code`。`read_file` 的路径、`search_files` 的 pattern、其他工具的任意参数都不进入 D 的判定面。扫描面扩大或缩小都属规格变更。

### FR-06 轮询顺序不变

`GUARDS = [D, C, F, E, G, A, B]`，命中即返。F（block 类）排在 E（approve 类）之前，保证同时命中时直接阻止、不弹审批。D 与 E 同时可命中时 D 先返回（当前两者都是 approve，文案不同：D 是生命周期文案，E 是操作文案）。

### FR-07 不做「路径 / CLI」自动判别（明确非目标）

不得引入命令位置识别、路径 token 豁免、shell/Python 双词法分析等「自动区分」判定。理由：2026-09-29 的三轮对抗测试（v3/v5/v6）证明这类判据可被词内引号、反斜杠转义、IFS、base64、ANSI-C、命令替换、变量间接等形态逐个绕过；approve 把判断权交给用户后，判别面本身不再产生收益，只增加维护成本与自身绕过面。

### FR-08 文案必须可解释

D 的 `message` 必须同时满足：

1. 说明触发条件是「命令文本中出现 hermes gateway restart/run/start 字样」，并注明检索/日志里的提及同样命中、不代表本次一定会执行；
2. 给出正确做法（重启 Gateway 走 gateway-restart skill 流程）；
3. 给出 agent 侧出口（只是检索/阅读 → 改用 read_file / search_files）；
4. 明确本次已转人工审批。

### FR-09 测试覆盖

必须有用例锁住：FR-02、FR-03、FR-04 的 9 条形态、FR-05 的非扫描面负例、FR-06 的优先级、FR-08 的文案要素、§6 的四处一致性。

---

## 3. 非功能需求（NFR）

- **NFR-01 测试全绿**：`python test_handler.py` 输出 `ALL PASS`、退出码 0。
- **NFR-02 静态检查**：`python selfcheck.py write-guard` 退出码 0（ty 与 pyright 均无诊断）。Python 代码检查只用具备类型检查能力的工具（pyright / ty），不使用只查语法的编译检查。
- **NFR-03 不触生产**：不复制到部署目录、不重启；生产行为在部署前保持旧版。
- **NFR-04 三态封闭**：任何形态只能是 block / approve / None 三者之一；D 命中后必须是 approve，不允许「异常吞掉后静默放行」成为常态（项级异常隔离的既有语义另见 `handler.py::on_pre_tool_call`，其日志必须可见）。
- **NFR-05 纯内存判定**：D 的判定不得引入 IO、子进程或网络。
- **NFR-06 单一事实源**：D 的处置只在 `_guard_gateway_cmd` 的返回值中定义一次；文档只引用，不复述实现细节。

---

## 4. 约束与红线

1. 只改工程源 `plugins/write-guard/`；部署目录 `D:\myagent\.hermes\plugins\write-guard\` 与各 profile 副本不得手改。
2. 不碰 `approvals.mode` 与任何内核审批配置——approve 通道的实际强度由用户环境决定，插件只负责把请求送到审批门。
3. 不部署、不重启、不 git commit。
4. 正则 `_GATEWAY_BANNED_RE`、扫描面、轮询顺序：除非另立规格变更，不得改动。
5. 文档与实现必须四处一致（代码模块头 / manifest / 本文件 / 设计文档），由 TC-AU-54 / TC-AU-55 机器校验。

---

## 5. 已知边界（不属缺陷）

1. **approve 不是强制阻止**：YOLO / `approvals.mode=off` / 已 always 放行时内核直接批准。这是内核契约，不是插件缺陷；manifest 已声明「→ 人工审批」，未声明「强制阻止」。
2. **无交互环境**：无 CLI、无 gateway 的会话里，审批门按 `fail_closed_when_no_human` 直接 BLOCKED（内核行为）。
3. **文本提及即命中**：grep / 日志检索 / 文件路径里的字样同样弹卡；这是「按命令文本匹配」的既定取舍，出口是文案里的 read_file / search_files 指引。
4. **E 的误报面仍在**：`gateway` + 生命周期动词的任意组合都会命中 E（DOTALL、任意顺序）；本规格不改 E。
5. **双路径分散形态**（`cp "…/.hermes/x.md" "…/gateway-restart/y.md"`）：D 现行会 approve（1.0 曾计划 block）。approve 面下不再需要为它设计豁免或保留 block。

---

## 6. 验收标准（AC）

- **AC-01** §1.1 原命令 → `action == "approve"`，`rule_key` 以 `write_guard:gateway_cmd:terminal:` 开头。
- **AC-02** FR-03 的 `cd` + 相对子路径形态 → `action == "approve"`，`rule_key` 以 `write_guard:gateway_op:terminal:` 开头。
- **AC-03** FR-04 的 9 条形态全部 `action == "approve"`，且 `rule_key` 以 `write_guard:gateway_cmd:` 开头。
- **AC-04** `hermes gateway status` → None；`hermes gateway --help` → None；`hermes gateway stop` → approve（E 命中，`gateway_op`）。
- **AC-05** `read_file` 的路径含全部三字样 → None（D 不扫非命令工具）。
- **AC-06** `test_handler.py` 全绿、退出码 0；`selfcheck.py write-guard` 退出码 0。
- **AC-07** 生产目录字节不变（本次不部署）。
- **AC-08** 代码模块头、`plugin.yaml`、本文件、设计文档四处对 D 的处置声明一致（`approve`），TC-AU-54 / TC-AU-55 通过。
- **AC-09** D 的 `message` 含 FR-08 的四个要素。

---

## 7. 修订记录

### 7.1 本版（2.0）

- 变更性质：**规格追认**（实现已于 2026-09-29 重构为 approve，本版把需求追认到实现），非行为变更。
- 变更范围：D 的处置口径、文案、`rule_key`、token 豁免方案的存废、全部 FR / AC / 边界条目。
- 未变更：D 的正则、扫描面、轮询顺序；A/B/C/E/F/G 七项中其余六项的规格。
- 留痕：§0.1 改了什么、§0.2 双环节根因、§0.3 影响面、§0.4 防复发措施。

### 7.2 1.0 的处置（历史，仅供考古）

1.0 要求 D 对 CLI 直写/提及 **block**，并实现「三字样同 token 且 token 像路径 → 返 None，交 E 审批」的豁免判定（FR-01/FR-09/AC-12，design 选中方案 D）。该方案从未实现（`handler.py` 中不存在 `_split_shell_tokens` / `_is_path_literal_bonded`），1.0 的评审记录（`requirements/review-guard-d-fp-req.md`）与设计评审记录描述的是已被取代的旧口径，引用时须以本文件 2.0 为准。
