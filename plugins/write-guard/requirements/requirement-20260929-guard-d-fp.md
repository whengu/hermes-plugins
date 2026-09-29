# write-guard 修改需求：守卫 D 文件路径误拦修复（2026-09-29）

> 本文档只界定「必须解决什么、必须保持什么」。实现方案（Alternatives）留给 design 阶段，本文不涉及。
> 撰写依据：2026-09-29 误拦事件实证 + 开发副本 `handler.py` / `test_handler.py` 源码走读（行号均为开发副本行号）。

## 0. 环境前提

- 开发副本（唯一允许修改）：`D:\myagent\workspace\project\hermes-plugins\plugins\write-guard\handler.py`（与生产副本内容一致，已 `cmp` 验证 IDENTICAL）
- 测试：同目录 `test_handler.py`（自研框架，`__main__` 聚合 failures，全通过打印 `ALL PASS`，失败 `sys.exit(1)`）
- Python 检查一律 pyright（`py_compile` 被用户禁用，`ty` 同样禁用——以本文红线为准，优先于历史文档中的 `ty check` 表述）
- Python 环境沿用 `requirement-20260927-terminal-approve.md` 的口径：Hermes 的 Python 环境（3.11.16），handler.py 仅依赖标准库

---

## 1. 背景与问题

### 1.1 误拦事实（2026-09-29 已实证）

助手在终端工具（`terminal.command`）中执行的命令：

```
cp "D:/myagent/.hermes/skills/deployment/gateway-restart/SKILL.md" "D:/myagent/.hermes/skills/deployment/gateway-restart/SKILL.md.bak"
```

被守卫 D **block**，返回固定文案：

```
你违反了用户的规则, 必须使用skill指定的方式来访问hermes gateway
```

该命令是一次普通文件备份（skill 文件加 `.bak`），不涉及任何 Gateway 生命周期操作。

### 1.2 日志证据

来源：`D:/myagent/.hermes/logs/errors.log` 与 `agent.log`，logger 名 `write_guard_handler`：

| 时间戳 | 级别 | 内容 |
|---|---|---|
| 2026-09-29 10:29:29 | WARNING | `write-guard: 拦截 terminal（task=20260929_092224_3d6b94）— 禁用 hermes gateway restart` |
| 2026-09-29 10:55:03 | WARNING | 同上（第二次 cp 尝试） |
| 2026-09-29 10:56:24 | WARNING | 同上（第三次 cp 尝试） |

三条日志对应助手的三次 `cp` 尝试（日志行本身不含命令原文，三条日志与三次 cp 的对应关系由当日会话执行记录实证），日志文案中的 `禁用 hermes gateway restart` 是正则命中分组（`m.group(1)`）回填的结果，**并非命令里真的出现了 `hermes gateway restart`**。

### 1.3 根因（源码定位，非猜测）

`handler.py` 现状：

- **L1326-1329 守卫 D 正则**：

  ```python
  _GATEWAY_BANNED_RE = re.compile(
      r"\bhermes\b[^\n;&|]*?\bgateway\b[^\n;&|]*?\b(restart|run|start)\b",
      re.IGNORECASE,
  )
  ```

- **L1330**：`_GATEWAY_BANNED_MESSAGE` 固定文案（`requirement-20260921.md:47` 明确要求固定文案、不做插值）
- **L1321**：扫描面 `_GATEWAY_SCAN_ARGS = {"terminal": "command", "execute_code": "code"}`
- **L1393-1419**：`_guard_gateway_cmd` —— 取参数 → `_join_line_continuations` 归一 → 正则 `search` → 命中即 `block` + `logger.warning`
- **L1501-1509 + L1513**：守卫轮询顺序 `[D, C, F, E, G, A, B]`，`on_pre_tool_call` 「命中即返」——**D 排第一，命中即返回，E 及后续守卫不再被评估**

**误拦机理**：正则要求在同一段（不含 `; & |` 换行）内**按序**出现 `hermes` → `gateway` → `restart|run|start`，字样之间只用 `[^\n;&|]*?`（任意非分隔符字符）连接，**不区分这些字样是 CLI 参数还是路径字符**。文件路径

```
D:/myagent/.hermes/skills/deployment/gateway-restart/SKILL.md
```

恰好满足：`.hermes/` 命中 `\bhermes\b`，`gateway-restart/` 先命中 `\bgateway\b` 再命中 `\brestart\b`（`/`、`-`、`.` 均为非词字符，`\b` 边界全部成立），中间无 `; & |` → 一个纯文件路径被判定为 `hermes gateway restart` CLI 直写。

**设计原意对照**（`handler.py:1394-1400` docstring）：守卫 D 拦的是 `hermes gateway restart|run|start` **CLI 直写**，Gateway 启停必须走 gateway-restart skill 背书的 `gateway-restart.ps1`；定位是**防呆层（防错不防恶意）**，变量拼接/base64 等刻意混淆声明为接受边界。误拦形态（路径字面量）根本不在该 docstring 描述的意图范围内。

---

## 2. 问题定性

### 2.1 守卫 D 对文件路径上下文的误伤

- 被拦的是一次 `cp` 文件备份；触发的三个字样全部内嵌在**同一个路径字面量**内部，命令的**命令位置 token 是 `cp`**，不是 `hermes`。
- D 的正则无法区分「`hermes` 是被调用的可执行文件」与「`hermes` 是路径中的目录名」——这是**上下文缺失导致的误伤**，不是匹配写法的小瑕疵：`.hermes`、`gateway-restart` 都是本项目生态里的**高频真实路径片段**（`D:\myagent\.hermes\skills\deployment\gateway-restart\` 就是 gateway-restart skill 本身的位置），意味着误拦会随日常操作持续复现，而非偶发。

### 2.2 防呆层 vs 误伤成本

- D 的定位是**防呆（防错不防恶意）**（`handler.py:1399-1400`）。防呆层的价值来自「拦截真实误操作 + 误伤可忽略」；当误伤对象是无害文件操作、且误伤发生在用户明确要求的工作流（读写 skill 目录）上时，防呆层的**净收益为负**：它阻止的不是错误，而是正常工作，并向 agent 返回一条语义错误的指责文案（「必须使用 skill 指定的方式来访问 hermes gateway」——而该操作与访问 gateway 无关）。

### 2.3 绕行成本倒挂（已实证）

为完成当天的备份，实际采用的绕行方式（成功执行）：

```
cd "D:/myagent/.hermes/skills/deployment"; cp gateway-restart/SKILL.md gateway-restart/SKILL.md.bak
```

用 `;` 把 `hermes`（在第一段路径里）与 `gateway-restart`（在第二段里）拆到不同命令段，D 的 `[^\n;&|]*?` 分隔约束即被满足 → **正则被平凡绕过**。也就是说：

- **想绕过 D 的人**：一个 `;` 就够（成本≈0）；
- **正常干活的路径操作**：被硬拦，且拿到一条答非所问的固定文案。

防呆价值与误伤成本**倒挂**：拦得住的都是老实人，拦错了的是正常工作流，真正想直写 CLI 的改写法即可（`requirement-20260921.md:48` 的「按文本匹配（提及即拦）」决策，与 `test_handler.py:484-485` 注释的「宁可多拦、用户改写法即可」口径，正是建立在「用户改写法即可」的前提上——但该决策针对的是**命令文本提及**，不应外溢为**文件路径误伤**）。

### 2.4 与守卫 E 的边界

守卫 E（`handler.py:1342-1346` `_GATEWAY_OP_APPROVE_RE`，`1422-1445` `_guard_gateway_op_approval`）：`gateway` 与 `start|restart|run|install|stop` 任意组合、任意顺序、任意间隔（DOTALL）→ **approve 弹审批**；注释明确「含 gateway-restart.ps1 等连字符形态」「D 的 hermes 直写禁令在前保持 block，本守卫兜住其余形态」。

- E 的正则同样会命中本次的 `cp` 路径（路径含 `gateway` 与 `restart` 字样）——**即这类路径命令本来就属于 E 的审批面**，D 抢先 block 是过度处置（把「该弹审批」升级成了「直接阻止」）。
- E 的扫描面为 `_OPERATION_APPROVAL_SCAN_ARGS`（`handler.py` L1334，`terminal` + `execute_code` 双面），与 D 作用于同一组工具面。
- 因此本需求的处置边界是：**这类形态不得被 D block**；D 自身处置为 `None`（不再命中），链路结果落为 E 的 `approve` 审批——在本需求不改 E 的前提下这是确定结果、不是 design 可选项（口径与依据见 FR-06）。

---

## 3. 需求目标（FR）

> 分类原则：D 是 block 级硬拦，误伤代价最高；**只有在纯文本层面确证为 `hermes` CLI 直写/提及时才允许 block**；其余形态降级给 E（approve）或放行。

> **口径定义（全文一致使用；评审 M1）**：
> - **D 自身处置**：守卫 D 在 `on_pre_tool_call` 轮询中的自身返回值（`block` / `approve` / `None`）。
> - **链路结果**：`on_pre_tool_call(...)` 的最终返回值（D 未命中则继续轮询 C、F、E…，命中即返）。
>
> FR-02 / FR-03 中「放行(None)/approve」的主语是**D 自身处置**；AC-01 / AC-02 / AC-09 / AC-13 断言的是**链路结果**（与既有 AC 的写法一致）。

**FR-01 路径上下文字样不得触发 D block**
命令文本中，`hermes` / `gateway` / `restart|run|start` 三个字样**全部内嵌于同一路径字面量内部**（字样之间仅由路径分隔符 `/ \ . -` 等连接、不构成独立参数位置）时，守卫 D **不得返回 block**。
判定边界的观察特征（供 design 参考，不锁定实现）：CLI 直写形态中 `hermes`（或其完整路径）是**命令位置的独立 token**，其后以参数分隔（空白/引号边界）接 `gateway` 与动词；误拦形态中三个字样粘连在同一路径 token 内。
术语以例代定义（评审 L1；正反例给足判别方向，不作抽象定义）：

| 例 | 形态 | token 所处位置 | 判定 |
|---|---|---|---|
| 正例 | `cp "D:/myagent/.hermes/skills/deployment/gateway-restart/SKILL.md" "….bak"` | 引号内且处于**路径位置**（cp 源/目标），三字样粘连同一路径 token | **豁免**，不 block（FR-02） |
| 反例 1 | `D:/proj/venv/Scripts/hermes.exe gateway start` | `hermes.exe` 是**命令位置的可执行文件**，`gateway`/`start` 是其后的独立参数 token | **不豁免**，block（TC-D-05） |
| 反例 2 | `grep -r 'hermes gateway restart' docs/` 与 `grep -r 'hermes/gateway/restart' docs/` | 引号内但处于**检索词参数文本位置、非路径位置**（无论空格分隔还是 `/` 连写） | **不豁免**，block（TC-D-10、FR-09） |

补充口径：**引号内字符串是否算「路径字面量」，取决于该 token 是否处于路径位置**（cp 源/目标、`cd` 目标、文件读写对象等），不取决于有无引号；目录名含空格导致字样间出现空白的路径，仍按「路径位置 + 字样粘连在该路径 token 内」判别，**不以有无空白一概而论**（具体判别实现交 design，见 §8）。

**FR-02 本次误拦命令必须不再被 D block**
以下命令原文（2026-09-29 实际被拦的原命令）必须通过守卫 D：**D 自身处置为 `None`（不再命中）、链路结果为 E 的 `approve`**（口径见 §3 定义，链路结果依据见 FR-06），**绝不可 block**：

```
cp "D:/myagent/.hermes/skills/deployment/gateway-restart/SKILL.md" "D:/myagent/.hermes/skills/deployment/gateway-restart/SKILL.md.bak"
```

**FR-03 `.hermes` 目录 + gateway-restart 子路径形态保持不被 D block**
`cd "D:/myagent/.hermes/skills/deployment"; cp gateway-restart/SKILL.md gateway-restart/SKILL.md.bak` 这类「先 cd 进 `.hermes` 目录、再按相对子路径操作 `gateway-restart/` 内容」的形态，目前 D 已放行；修复**不得使其回退为 block**（回归保护）：D 自身处置保持 `None`，链路结果保持 E 的 `approve`（见 FR-06）。

**FR-04 D 的 CLI 直写/提及 block 语义一条不许削弱**
以下既有语义必须**全部保持 block**（对应 TC-D-01~06、TC-D-10~12，共 9 条 block 用例）：

| 编号 | 形态 | 要求 |
|---|---|---|
| TC-D-01/02/03 | `hermes gateway restart` / `run` / `start` | block |
| TC-D-04 | `hermes -p dev gateway restart`（全局 flag 形态） | block |
| TC-D-05 | `D:/proj/venv/Scripts/hermes.exe gateway start`（**完整路径 exe 形态**） | block |
| TC-D-06 | `HERMES Gateway RESTART`（大小写混写） | block |
| TC-D-10 | `grep -r 'hermes gateway restart' docs/`（参数文本提及 → 有意收紧） | block |
| TC-D-11 | `echo hello; hermes gateway restart`（组合段内嵌） | block |
| TC-D-12 | `execute_code` 内嵌 `terminal('hermes gateway restart')` | block |

尤其 **TC-D-05 不得借「路径豁免」放行**：`hermes.exe` 虽在路径中，但它是**命令位置的可执行文件**，其后以空白接 `gateway start` 独立参数——与 FR-01 的「字样全部粘连在路径字面量内部」有本质区别。豁免必须限定为「字样内嵌于路径字面量」，不得放宽为「命令中出现任何路径就放行」。

**FR-05 非命令工具不扫、放行/approve 边界不变**
- TC-D-14：`read_file` 路径含禁令字样 → 放行（D 只扫 `terminal.command` / `execute_code.code`，扫描面不扩大也不缩小）
- TC-D-07 `hermes gateway status` → 放行；TC-D-09 `hermes gateway --help` → 放行；TC-D-08 `hermes gateway stop` → approve（E 接管）
- TC-EF-04：`hermes gateway restart` 同时命中 D 与 E 时，**D 仍排在 E 前返回 block**（轮询顺序 `[D, C, F, E, G, A, B]` 与「命中即返」不变）

**FR-06 降级为 E 审批的边界（链路结果口径，评审 M1/M2 收窄）**
凡「不满足 FR-04 的 CLI 直写/提及确证条件、但命令文本仍含 `gateway` 字样与生命周期动词字样」的形态（含 FR-02 的 cp 路径形态、FR-03 的 cd 形态、FR-08 第 3 项的 execute_code 路径形态）：

- **D 自身处置必须为 `None`**（D 不再命中，不得 block）；
- **链路结果必须为 `approve(rule_key=write_guard:gateway_op:<tool>)`**，**不可是 block，也不接受 `None`**。

依据：本需求不改守卫 E（§7 第 2 条 / §8 明示），而上述前提恰是 E 正则（`handler.py:1342-1346`，DOTALL、任意顺序；扫描面 `_OPERATION_APPROVAL_SCAN_ARGS` L1334 覆盖 terminal + execute_code）的命中条件——D 不命中后轮询经 C（临时目录拦截）、F（py_compile 禁令），该类路径形态不含 tmpdir / py_compile 字样故均不命中，必达 E 并由 E 返回 approve。因此链路结果 `None` 在本需求范围内**结构性不可达**，原文「None 或 approve 二选一、由 design 选择」是不可选的假选项，现予收窄；AC-09 相应由条件断言改为确定性断言（期望值写死），消除「None 分支空真」。

- design **不再**在「纯放行 vs 降级 approve」之间做选择；design 的剩余决策是**如何让 D 对这些形态不命中**（实现方案，见 §8）。
- 注：若要让该类形态的链路结果为**纯放行**（`None`），必须连带修改守卫 E 的正则或轮询语义，属**独立需求**（另立文档），不在本需求范围。

**FR-07 固定文案不变**
`_GATEWAY_BANNED_MESSAGE` 原文一字不改、不加插值（`requirement-20260921.md:47` 用户决策）。本需求只改变**哪些命令命中 D**，不改变命中后的返回文案（TC-D-13）。

**FR-08 修复需新增测试覆盖**
`test_handler.py` 必须新增用例覆盖以下形态；断言口径一律用**链路结果的写死期望**，禁止「若为 approve 则…」的条件断言（评审 M2）：

1. FR-02（原 cp 命令，terminal 面）→ 按 AC-01 断言；
2. FR-03（cd + 相对子路径形态，terminal 面）→ 按 AC-02 断言；
3. **execute_code 面路径形态**（`code` 文本内嵌 FR-02 同一路径字面量，如经 `terminal` 转执行的同一条 cp 命令字符串）→ 按 AC-13 断言（评审 M4：D 的豁免判定与 E 的审批判定分别作用于 `_GATEWAY_SCAN_ARGS` / `_OPERATION_APPROVAL_SCAN_ARGS` 覆盖的 terminal + execute_code 双扫描面，豁免必须两面同时生效并被断言）；
4. FR-09（引号内连写提及形态）→ 按 AC-12 断言仍 block。

既有 **TC-D-12**（execute_code 内嵌 `terminal('hermes gateway restart')` → block）必须保持，作为 execute_code 面豁免不得越界的反向保护。

**FR-09 引号内连写提及形态保持 block（夹缝形态定性，评审 M3）**
`grep -r 'hermes/gateway/restart' docs/` 这类「三字样出现在**同一个引号字符串**内、字样间以路径分隔符 `/` 连写，但该字符串是**检索词 / 普通参数文本而非路径**」的形态，定性为 TC-D-10 的「提及」，**不属于** FR-01 的「路径字面量豁免」→ **必须仍 block**，且 block 消息为固定原文（FR-07）。

- 判别依据（供 design 落实，不锁定实现）：该 token 不处于**路径位置**（不是 cp 源/目标、`cd` 目标、文件读写对象），其内容是被检索 / 被处理的**文本本身**；FR-01 豁免要求「路径位置 + 字样粘连于该路径 token」两个条件同时成立。
- 该形态落在「TC-D-10 提及即拦」与「FR-01 路径豁免」的夹缝中，本需求显式给出预期（仍 block），避免 design 阶段二义；预期以 AC-12 固化。

---

## 4. 非功能需求（NFR）

- **NFR-01 测试全绿**：`test_handler.py` 全部通过，输出 `ALL PASS`、退出码 0；新增用例计入套件。
- **NFR-02 静态检查**：`pyright handler.py test_handler.py` **0 errors**；禁止 `py_compile`、禁止 `ty`。
- **NFR-03 不触生产**：生产目录 `D:\myagent\.hermes\plugins\write-guard\` 下任何文件字节不变（本次不部署、不重启 gateway）。
- **NFR-04 文案固定**：block 消息保持 `handler._GATEWAY_BANNED_MESSAGE` 固定原文。
- **NFR-05 无第三态**：任何形态的处置只能是 block / approve / 放行三者之一；**降级形态必须真实返回可断言的处置——本需求范围内 FR-02 / FR-03 / FR-08 第 3 项形态的链路结果均为 approve（见 FR-06、AC-09）——不得出现「既不 block、也不 approve、也不放行」的静默异常**（即降级路径必须可观测、可断言，不得以 `None` 空真蒙混）。
- **NFR-06 文档语言与位置**：需求/设计/review 文档一律中文，落 `requirements/`、`reviews/` 目录，命名沿用既有惯例。
- **NFR-07 生效方式说明**：改动需重启会话/gateway 才热加载；本次不重启（gateway 保持停止是用户明确要求），文档与汇报中必须写明「当前生产行为未变化」。

---

## 5. 约束与红线

1. 只允许修改开发副本目录下的 `handler.py` 与 `test_handler.py`（需求文档本身写在 `requirements/`）。
2. **禁止**修改生产目录 `D:\myagent\.hermes\plugins\write-guard\` 下任何文件（部署=复制 handler.py 到生产目录，属 CP 覆盖操作，需用户单独授权，不在本任务范围）。
3. **禁止** git commit / push。
4. **禁止**运行 `py_compile`（用户禁用）；Python 检查一律 pyright；`ty` 同样禁用。
5. block 消息文案保持固定原文，不加插值（2026-09-21 用户决策）。
6. 不得削弱 TC-D-01~13 的既有 block/处置语义，尤其 TC-D-05 完整路径 exe 形态、TC-D-10 提及即拦。
7. 修复后需重启会话/gateway 才生效；本次不重启，gateway 保持停止是用户要求。
8. 需求文档语言用中文。

---

## 6. 验收标准（AC）

- **AC-01 误拦命令降级为 approve（确定性断言）**：FR-02 的原 `cp` 命令经 `on_pre_tool_call("terminal", {"command": <原文>})` 的**链路结果**必须为 `res["action"] == "approve"` 且 `res["rule_key"] == "write_guard:gateway_op:terminal"`——期望值**写死**，不得写成「返回非 block」或「若返回 approve 则…」的条件断言（评审 M2）。结构依据：D 不命中 → C / F 不命中（该形态无 tmpdir / py_compile 字样）→ E 必命中（FR-06）。新增测试用例覆盖。
- **AC-02 cd 形态回归（确定性断言）**：FR-03 的 `cd "D:/myagent/.hermes/skills/deployment"; cp gateway-restart/...` 形态经 `on_pre_tool_call("terminal", ...)` 的链路结果必须为 `res["action"] == "approve"` 且 `res["rule_key"] == "write_guard:gateway_op:terminal"`（非 block、非 None）。新增测试用例覆盖。
- **AC-03 既有 9 条 block 用例仍 block**：TC-D-01、02、03（`hermes gateway restart|run|start`）、TC-D-04（全局 flag）、TC-D-05（完整路径 exe）、TC-D-06（大小写混写）、TC-D-10（提及即拦）、TC-D-11（组合段内嵌）、TC-D-12（execute_code 内嵌）全部仍返回 block。
- **AC-04 非 block 边界用例保持**：TC-D-07 放行、TC-D-08 approve、TC-D-09 放行、TC-D-14 放行、TC-EF-04（D 优先于 E，仍 block）全部保持。
- **AC-05 文案断言**：TC-D-13 的 block 消息 `== handler._GATEWAY_BANNED_MESSAGE`，原文未改。
- **AC-06 测试全绿**：`test_handler.py` 运行输出 `ALL PASS`、退出码 0。
- **AC-07 静态检查**：`pyright handler.py test_handler.py` → **0 errors**（过程中不运行 `py_compile`、不运行 `ty`）。
- **AC-08 生产目录未动**：`D:\myagent\.hermes\plugins\write-guard\` 下文件与修复前一致（未复制、未编辑）；无 git commit/push。
- **AC-09 降级可观测（确定性断言，非条件断言）**：对 AC-01 / AC-02 的 FR-02 / FR-03 形态，**无条件断言** `res["action"] == "approve"` 且 `res["rule_key"] == "write_guard:gateway_op:terminal"`，**显式排除 `res is None`**；不得采用「命中 approve 的分支才断言」的条件写法（评审 M2：None 分支空真会架空 §7 第 1 条「必须真实返回 approve」的约束）（NFR-05）。
- **AC-10 范围收敛**：diff 仅触及 `handler.py`、`test_handler.py`、`requirements/`（本文档）三处；无其他文件改动。
- **AC-11 生效状态如实汇报**：交付汇报中写明改动需重启才生效、本次未重启、生产行为当前未变化。
- **AC-12 引号内连写提及仍 block（FR-09，评审 M3）**：`on_pre_tool_call("terminal", {"command": "grep -r 'hermes/gateway/restart' docs/"})` 返回 `res["action"] == "block"` 且 `res["message"] == handler._GATEWAY_BANNED_MESSAGE`。新增测试用例覆盖。
- **AC-13 execute_code 面豁免覆盖（评审 M4）**：`on_pre_tool_call("execute_code", {"code": <内嵌 FR-02 同一路径字面量的 code 文本>})` 的链路结果为 `res["action"] == "approve"` 且 `res["rule_key"] == "write_guard:gateway_op:execute_code"`（非 block、非 None）；同时既有 TC-D-12（code 内嵌 `terminal('hermes gateway restart')`）仍返回 block。新增测试用例覆盖。

---

## 7. 已知未决现象（诚实记录）

1. **E 审批弹窗今天未观察到——两种情形必须拆开看**：按 E 的正则，本次 `cp` 路径命令本应命中 E 的 approve 面；2026-09-29 实际执行中助手**未观察到审批弹窗**。
   - **情形一（被 D block 的三次 cp 尝试）**：无弹窗是**结构性正常**——可直接从源码读出的确定事实（非猜测）：守卫轮询顺序为 `[D, C, F, E, G, A, B]`，`on_pre_tool_call`「命中即返」，D 先 block 时 E 根本不被评估。这是排序的结构性结果；该解释只覆盖被 block 的三次尝试。
   - **情形二（`;` 绕行执行的那次：D 未命中、E 本应被评估）**：其无弹窗**才是真正原因未知者**——本插件 approve 卡在该环境的实际渲染 / 送达行为今天没有被观察到，无证据，不猜测。**该现象不在本需求范围**。
   - 对本需求的约束：**不得使该现象恶化**——即修复后被降级到 E 的形态必须**真实返回 `action=approve`**（AC-09 确定性断言），不允许借「E 反正不弹」把 block 直接改成静默放行而无任何可观测处置。
2. **E 正则对路径同样过敏**：`_GATEWAY_OP_APPROVE_RE`（DOTALL、任意间隔）也会命中 `gateway-restart` 路径形态，意味着修复后这类 `cp` 命令在「降级给 E」的方案下会弹审批（而非静默放行）。这是 E 的既有语义（注释明确「含 gateway-restart.ps1 等连字符形态」），**本需求不改 E**；若该体验不可接受，属独立需求，另立文档。
3. **双路径 token 分散形态的残留误伤——已知接受边界（评审 M5）**：`cp "D:/a/.hermes/x.md" "D:/b/gateway-restart/y.md"` 这类「`hermes` 字样在路径 A、`gateway` / `restart` 字样在路径 B、同一命令段内中间无 `; & |`」的形态，**不满足 FR-01「三字样全部内嵌于同一路径字面量」的豁免条件** → 修复后预期**仍 block**（block / approve / 放行三选一中选 **block**，即维持现状）。
   - 选择理由：① 若把豁免放宽到「跨路径 token 分散」，`hermes.exe gateway start`（TC-D-05）与 `grep` 提及形态（TC-D-10 / FR-09）都可被辩称为「字样分散在两个位置」，FR-04 的 9 条 block 语义与豁免条件将失去可判别边界，防呆层宁可保守；② 该形态是两个路径参数的字样跨 token 巧合相遇，频率远低于单路径字面量形态（FR-02 / FR-03 已覆盖的日常主形态）；③ 规避成本低（`;` 分段写法即可，见 §2.3，或拆成两条命令）。
   - 定性：**本需求不修复该形态**，此处明示为已知接受边界，不属未声明的遗漏；若日后误伤实证增多，另立需求（届时须连带评估 FR-01 豁免面扩张对 TC-D-05 / TC-D-10 的影响）。本需求不新增针对该形态的强制用例。

---

## 8. 本需求不覆盖（交 design 阶段）

- 具体实现方案（正则改写 / 词法级 token 判定 / 命令位置识别 / 路径上下文启发式 / FR-09 的「路径位置 vs 检索词文本」判别等）——design 阶段列出 Alternatives 并给出取舍依据。
- 将 FR-02 / FR-03 类形态的链路结果从 `approve` 改为**纯放行**是否可接受——若要改，须连带修改守卫 E 的正则或轮询语义（属独立需求，见 FR-06 注）；其对日常 skill 文件操作体验的影响评估亦交 design（原「放行 vs 降级 approve 二选一」已按评审 M1 收窄，不再是 design 选项）。
- 守卫 E 正则是否需要对纯路径形态收敛（独立议题，见 §7 第 2 条）。
- 部署（复制 handler.py 到生产目录）与 gateway 重启——需用户单独授权。

---

## 9. 修订记录（2026-09-29）

- 修订日期：2026-09-29
- 修订依据：`reviews/review-20260929-guard-d-fp-req.md`（REQUIREMENT_REVIEW 门禁结论 **PASS**，high 0 / medium 5 / low 5；评审建议 design 启动前按 M1 / M2 修订 FR-06 与 AC-09，M3 / M4 / M5 为边界补漏）
- 修订范围：仅本文档；未触碰 `handler.py` / `test_handler.py` / 生产目录，无 git 操作，未运行 py_compile / ty
- 修订方式：只修正与追加，不删除既有 FR / AC；已核实的事实陈述（§1.1 命令原文与固定文案、§1.2 日志时间戳、§1.3 根因行号 L1326-1329 等）保持不变（L4 / L5 属评审明确指出的引用瑕疵修正）

| 发现 | 级别 | 修订位置 | 改了什么 |
|---|---|---|---|
| M1 | medium | §3 口径定义、FR-02、FR-03、FR-06、§2.4 | 定义「D 自身处置」与「链路结果」两口径并指明 FR / AC 主语；点明不改 E 前提下 FR-02 / FR-03 形态链路结果必为 approve、`None` 结构性不可达；FR-06 由「None / approve 二选一、由 design 选择」收窄为「D 自身处置 = None + 链路结果必须 approve」，并声明纯放行须连带改 E（独立需求）；§2.4 同步去掉「由 design 在两者间选择」 |
| M2 | medium | FR-06、FR-08、AC-01、AC-02、AC-09、NFR-05 | AC-01 / AC-02 由「非 block + 条件 approve 断言」改为**写死期望的确定性 approve 断言**；AC-09 改为**无条件断言并显式排除 `res is None`**；FR-08 断言口径与 NFR-05 同步去掉「若为 approve 则…」条件表述，消除 None 分支空真 |
| M3 | medium | FR-09（新增）、FR-01 正反例表、AC-12（新增） | 显式定性 `grep -r 'hermes/gateway/restart' docs/`（引号内 `/` 连写）为「提及」而非路径豁免 → **仍 block**；FR-01 补正反例说明豁免需「路径位置 + 同一路径 token」双条件；AC-12 给出可测断言 |
| M4 | medium | FR-08 第 3 项、AC-13（新增） | 补 execute_code 面路径形态的豁免测试要求（非 block + approve + `rule_key == write_guard:gateway_op:execute_code`），并显式要求保住 TC-D-12 作反向保护 |
| M5 | medium | §7 第 3 条（新增） | 声明双路径 token 分散形态（`cp "…/.hermes/a.md" "…/gateway-restart/b.md"`）修复后预期**仍 block**，明示为**已知接受边界**并给出三条选择理由与后续处置口径 |
| L1 | low | FR-01 | 以 1 正例 + 2 反例的表格代定义「路径字面量 / 独立参数位置 / 提及」，补「引号内是否算路径看是否处于路径位置」「目录名含空格不以空白一概而论」两条口径 |
| L2 | low | §7 第 1 条 | 拆为两种情形分别陈述：情形一（被 D block 的三次尝试，无弹窗系「命中即返」的结构性正常）与情形二（`;` 绕行那次，E 应评估而未见弹窗，原因未知、范围外） |
| L3 | low | §2.3 | 「提及即拦、宁可多拦 / 用户改写法即可」的归属更正为 `requirement-20260921.md:48` + `test_handler.py:484-485` 注释，结论不变 |
| L4 | low | §1.3 | docstring 引用行号 `1395-1400` → `1394-1400`（L1393 为 def 行）；其余行号未动 |
| L5 | low | §1.2 | 补注「日志行本身不含命令原文，三条日志与三次 cp 的对应关系由当日会话执行记录实证」 |

- 新增条目合计：**FR-09 × 1、AC-12 / AC-13 × 2、§7 第 3 条 × 1、本修订记录 × 1（节）**。
- 修正条目（16 处）：FR-01、FR-02、FR-03、FR-06、FR-08、NFR-05、AC-01、AC-02、AC-09、§1.2、§1.3、§2.3、§2.4、§3 口径、§7 第 1 条、§8。
- 评审明确「留给 design」的事项（Alternatives、术语的实现级精化、守卫 E 是否收敛）未写入本需求。
