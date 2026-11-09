# 需求评审：守卫 D 文件路径误拦修复（requirement-guard-d-fp.md）

- 评审对象：`requirements/requirement-guard-d-fp.md`（215 行）
- 评审角色：REQUIREMENT_REVIEW 门禁，独立只读评审（除本文档外未修改任何文件）
- 评审日期：2026-09-29
- 核对方式：文档逐条对照开发副本 `handler.py` / `test_handler.py` 源码、`D:/myagent/.hermes/logs/errors.log` 与 `agent.log` 原文、`requirement-decision-set.md` 原文，以及主协调者提供的背景事实

---

## 结论：PASS

- high（阻断）级发现：**0 条**
- medium 级发现：5 条
- low 级发现：5 条
- 5 条 medium 均为「表述精度/边界补漏」类，不涉及事实杜撰、不涉及红线缺失、不否定核心需求可行性；design 阶段按建议修订 FR-06/AC-09 表述即可推进。无阻断项。

---

## 逐项评审

### A. 事实忠实度 —— 结论：PASS（逐条核对无杜撰/篡改；2 处引用小瑕疵见 low）

| 文档主张 | 位置 | 独立核对结果 |
|---|---|---|
| 误拦命令原文 `cp "...gateway-restart/SKILL.md" "...SKILL.md.bak"` | §1.1 | ✅ 与背景事实 1 逐字符一致 |
| block 固定文案「你违反了用户的规则, 必须使用skill指定的方式来访问hermes gateway」 | §1.1 | ✅ 与 handler.py L1330 `_GATEWAY_BANNED_MESSAGE` 逐字符一致 |
| 三条日志时间戳 10:29:29 / 10:55:03 / 10:56:24，logger=write_guard_handler，task=20260929_092224_3d6b94 | §1.2 | ✅ errors.log L3949/3956/3957 与 agent.log L9982/9989/9990 均逐行核实，文案一致（背景事实 2 确认） |
| 「日志文案中的 `禁用 hermes gateway restart` 是 m.group(1) 回填」 | §1.2 | ✅ handler.py L1412-1413 `logger.warning("…禁用 hermes gateway %s", …, m.group(1).lower())` |
| 守卫 D 正则在 L1326-1329 | §1.3 | ✅ 行号与正则原文完全一致 |
| `_GATEWAY_SCAN_ARGS` 在 L1321 | §1.3 | ✅ |
| `_guard_gateway_cmd` 在 L1393-1419（取参→归一→search→block+warning） | §1.3 | ✅ L1393-1419 与描述一致，含 `_join_line_continuations` |
| 轮询顺序 L1501-1509 + L1513，[D, C, F, E, G, A, B]、命中即返 | §1.3 | ✅ GUARDS 定义 L1501-1509、入口 docstring L1513，顺序与背景事实 5 一致 |
| 守卫 E `_GATEWAY_OP_APPROVE_RE` L1342-1346、`_guard_gateway_op_approval` L1422-1445、DOTALL 任意组合、注释「含 gateway-restart.ps1 连字符形态」「D 在前 block」 | §2.4 | ✅ L1342-1346、L1422-1445、L1336-1340 注释均一致 |
| 误拦机理解释（`.hermes/` 命中 `\bhermes\b`、`gateway-restart/` 依序命中、中间无 `; & \|`、`\b` 在 `/ - .` 处成立） | §1.3 | ✅ 与正则语义一致，非猜测 |
| TC-D-01~14 位于 test_handler.py 459-500 行，各条语义 | §3 FR-04/FR-05 | ✅ 459-500 行逐条核对：TC-D-05 完整路径 exe、TC-D-10 提及即拦、TC-D-08 stop→approve、TC-D-07/09 放行、TC-D-11 组合段、TC-D-12 execute_code、TC-D-14 read_file 放行，全部与文档表格一致 |
| 「与生产副本内容一致，已 cmp 验证 IDENTICAL」 | §0 | ✅ 本次评审独立复跑 `cmp` 开发副本与 `D:/myagent/.hermes/plugins/write-guard/handler.py` → IDENTICAL |
| `requirement-decision-set.md:47` 固定文案决策、`:48` 提及即拦决策 | §1.3/§2.3/FR-07 | ✅ 47 行原文为固定文案不插值；48 行为「按文本匹配（提及即拦）——嵌套执行面优先于误拦成本」 |
| 「`;` 绕行成功执行」 | §2.3 | ✅ 与背景事实 7 一致（绕行命令原文与成功执行由协调者实证，日志行本身不含命令原文，对应关系依赖该实证——已按背景交叉核对，无矛盾） |
| Python 3.11.16、handler.py 仅标准库 | §0 | ⚠️ 未验证（沿引 requirement-terminal-approve 口径，非本需求关键事实） |

**小瑕疵**：见 L3（requirement-decision-set.md:48 引文归属）、L4（docstring 行号差 1 行）。

### B. FR 质量（8 条）—— 结论：PASS（可验证、主干无矛盾；FR-01 对 TC-D-05 的保护成立；FR-06 表述精度问题见 M1/M2）

- **可验证性**：FR-02/FR-03/FR-04/FR-05 均直接映射到可执行断言（`on_pre_tool_call` 返回值判定）；FR-07 映射常量相等断言；FR-08 映射测试存在性；FR-01 映射「非 block」断言；FR-06 映射返回值枚举断言。逐条无不可测项。
- **相互矛盾检查**：FR-01↔FR-04 一致（豁免条件与 block 保持互斥清晰）；FR-04 表格 9 条与 AC-03 逐条一致（6+3=9，计数正确）；**FR-06「None 或 approve 二选一」与 §7.1「不得静默放行」存在表述张力，且 None 分支在不改 E 的前提下结构性不可达 → M1/M2**。
- **FR-01 是否精确定义到能指导实现**：
  - 强制条件明确：「三字样**全部内嵌于同一路径字面量内部**、字样间仅由 `/ \ . -` 等路径分隔符连接、不构成独立参数位置」→ 可作为豁免的判定骨架；观察特征明确标注「供 design 参考，不锁定实现」，符合需求/设计分层。
  - **TC-D-05 保护成立，双重保险**：① 按 FR-01 强制条件，`D:/proj/venv/Scripts/hermes.exe` 只含 `hermes` 字样，`gateway`/`start` 是路径外的独立参数 token，不满足「三字样同一路径字面量」→ 豁免条件不成立 → 仍 block；② FR-04 末段**显式点名**「TC-D-05 不得借『路径豁免』放行」并给出判别依据（命令位置可执行文件 + 空白接独立参数），且写明「豁免必须限定为字样内嵌于路径字面量，不得放宽为命令中出现任何路径就放行」。
  - 残余弱点：「路径字面量」「独立参数位置」两个术语未定义（引号内字符串、含空格目录名如何归类）→ L1；引号内路径分隔符连写提及形态无预期 → M3。

### C. AC 质量（11 条）—— 结论：PASS（全部客观可判定；AC-09 可测但为条件断言，见 M2）

| AC | 可判定性核对 |
|---|---|
| AC-01 | ✅ 调 `on_pre_tool_call("terminal", {"command": 原文})`，断言非 block；approve 分支断言 `rule_key=="write_guard:gateway_op:terminal"`（与 handler L1443 生成格式一致） |
| AC-02 | ✅ 同上，cd 形态字符串固定 |
| AC-03 | ✅ 9 条 block 断言与既有 TC-D-01~06/10~12 一一对应 |
| AC-04 | ✅ 放行/approve/TC-EF-04 断言均有既有写法可循 |
| AC-05 | ✅ 常量相等断言 |
| AC-06 | ✅ 输出 `ALL PASS` + 退出码 0（test_handler.py L1872 打印、L1871 `sys.exit(1)`，与文档 §0 描述一致） |
| AC-07 | ✅ pyright 0 errors 可执行；禁 ty/py_compile 声明明确 |
| AC-08 | ✅ 生产目录字节比对（修复前基线 hash/cmp 后置比对）可客观判定 |
| AC-09 | ⚠️ **可测**（断言可写成 `res is None or (res["action"]=="approve" and rule_key 正确)`），**但为条件断言**：若返回 None 则断言空真通过，「防静默放行」在 None 分支上不构成约束 → M2。另：结合 E 未改（见 E 项分析），FR-02/FR-03 形态的链路结果实测应为 approve，故实际大概率非空真 |
| AC-10 | ✅ diff 范围三处可枚举核对 |
| AC-11 | ✅ 汇报内容项，可核对 |

### D. 边界完备性 —— 结论：PASS（指定 7 种形态全部覆盖；另发现 2 个文档未声明的边界 → M3/M5、1 个测试面缺口 → M4）

| 指定形态 | 覆盖位置 | 预期是否明确 |
|---|---|---|
| ① cp 原命令 | FR-02 + AC-01 | ✅ 明确：非 block，放行或 E approve |
| ② cd 后相对路径操作 gateway-restart 子路径 | FR-03 + AC-02 | ✅ 明确：现状 D 已放行，修复不得回退为 block；非 block |
| ③ 完整路径 `hermes.exe gateway start` | FR-04 表 TC-D-05 + 末段显式反豁免 + AC-03 | ✅ 明确：必须仍 block，且给出判别依据 |
| ④ `hermes -p dev gateway restart` | FR-04 表 TC-D-04 + AC-03 | ✅ 必须仍 block |
| ⑤ grep 提及形态 | FR-04 表 TC-D-10 + §2.3 明确「提及即拦决策不应外溢为路径误伤」+ AC-03 | ✅ 必须仍 block；**但引号内以 `/` 连写的提及形态未声明 → M3** |
| ⑥ execute_code 内嵌 | FR-04 表 TC-D-12 + AC-03（block 侧保持） | ✅ block 侧覆盖；**豁免侧新增测试未要求 execute_code 面 → M4** |
| ⑦ `;` 绕行形态修复后预期 | FR-03 + AC-02（即该命令本身） | ✅ 明确给出：非 block，放行或 E approve 二选一，由 design 定 |

补充边界（文档未声明，见发现列表）：
- **M5**：同一命令段内、字样分散在两个路径 token 的形态（如 `cp "D:/a/.hermes/x.md" "D:/b/gateway-restart/y.md"`，hermes 在路径 A、gateway/restart 在路径 B，中间无 `; & |`）——按 FR-01 不满足「同一路径字面量」→ 修复后预期**仍 block**，这是纯路径操作的**残留误伤**，文档未承认也未声明为接受边界。
- **M3**：`grep -r 'hermes/gateway/restart' docs/`（引号内、路径分隔符连写）——落在 TC-D-10「提及即拦」与 FR-01「路径字面量豁免」的夹缝，文档无预期。

### E. 与守卫 E 的边界 —— 结论：PASS（FR-06 与 E 现有行为方向自洽；弹窗缺失解释为「部分覆盖+诚实存疑」→ L2、M1）

- **自洽性**：FR-06 前提「含 `gateway` 字样 + 生命周期动词字样」恰好是 E 正则（L1342-1346，DOTALL、双序、任意间隔）的命中条件——凡 FR-06 覆盖的形态 E 必命中 →「落为 E 的 approve」方向与 E 现有语义自洽；`rule_key=write_guard:gateway_op:<tool>` 与 L1443 实际格式一致。
- **推论（文档未点明，构成 M1）**：既然本需求不改 E（§7.2/§8 明示），FR-06 形态的链路结果**必然为 approve、结构性不可达 None**，FR-06「None 或 approve 二选一、由 design 选择」实为不可选的假选项。
- **弹窗缺失解释**：§7.1 记录了「未观察到审批弹窗」并给出两层回应——① 可读出的确定事实：D 排第一、命中即返，D block 时 E 不评估（结构性，✅ 与源码一致）；② 「除此之外的原因未知，不猜测，不在本需求范围」（✅ 诚实，符合不得杜撰红线）。**缺陷**：①只解释被 D block 的三次尝试；今天真正无弹窗的是 `;` 绕行那次（D 未命中、E 本应被评估），其缺弹窗原因恰恰是 ②——文档把两种情形并列陈述、未拆开点明 → L2。对本需求的约束（不得恶化、降级须真实返回 approve、AC-09 断言）已写明 → 满足清单要求。

### F. 红线完整性（8 条）—— 结论：PASS（8/8 全在，且有两处强化）

| # | 背景要求 | 文档位置 | 核对 |
|---|---|---|---|
| 1 | 只改开发副本 handler.py/test_handler.py | §5.1（+AC-10 收敛到三处含本文档） | ✅ |
| 2 | 禁改生产目录，部署需单独授权 | §5.2（+NFR-03 +AC-08） | ✅，且注明部署=CP 覆盖操作 |
| 3 | 禁 git commit/push | §5.3（+AC-08） | ✅ |
| 4 | 禁 py_compile、禁 ty、一律 pyright（与 .hermes.md 冲突以红线为准） | §5.4 + §0 显式写明「优先于历史文档中的 ty check 表述」+ NFR-02/AC-07 | ✅ 冲突裁决明确，优于要求 |
| 5 | block 消息固定原文不加插值 | §5.5（+FR-07 +NFR-04 +AC-05） | ✅ 四处强化 |
| 6 | 不削弱 TC-D-01~13 既有语义 | §5.6（点名 TC-D-05、TC-D-10）+FR-04+AC-03/04 | ✅ |
| 7 | 改完需重启才生效、本次不重启、gateway 保持停止是用户要求 | §5.7（+NFR-07 +AC-11「生产行为当前未变化」） | ✅ |
| 8 | 中文文档 | §5.8 +NFR-06 | ✅（本文档自身亦为中文） |

### G. 范围控制（有无偷渡）—— 结论：PASS

- §3 开头声明分类原则只界定「必须解决什么、必须保持什么」；文档首行即声明「实现方案（Alternatives）留给 design 阶段，本文不涉及」。
- FR-01 的观察特征明确标注「供 design 参考，不锁定实现」——属于判定特征描述，不构成实现锁定。
- §8 明确列出 4 项交 design/独立需求：正则改写 vs 词法 token vs 命令位置识别等实现方案、FR-06 二选一的最终选择、守卫 E 是否收敛、部署与重启。
- §1.3/§2 为事实与问题定性（含源码引用），无具体改法泄漏；未发现把 design 决策（如正则怎么改、豁免算法）偷渡进 FR/AC。

---

## 发现列表

| # | severity | detail | suggestion |
|---|---|---|---|
| M1 | medium | **FR-06 的「None 或 approve 二选一」中 None 分支结构性不可达**：FR-06 前提（文本含 gateway 字样+生命周期动词字样）恰是不改的守卫 E 正则的命中条件，链路结果必为 approve；且 FR-02/FR-03/AC-01/AC-02 中「处置/放行(None)」的主语未定义——是 D 自身返回还是 `on_pre_tool_call` 链路结果（AC-01 用的是后者）。design 若按字面选 None，将与 §7.1 冲突 | 明确「处置=on_pre_tool_call 链路结果」；点明「在不改 E 的前提下，FR-02/FR-03 形态预期链路结果为 approve，None 不可达」；若仍想保留「纯放行」选项，须写明那需要连带改 E（属独立需求） |
| M2 | medium | **§7.1 约束与 FR-06/AC-01 表述张力 + AC-09 空真风险**：§7.1 称「不允许把 block 改成静默放行、必须真实返回 approve（AC-09 断言）」，但 FR-06/AC-01/AC-02 允许 None；AC-09 是条件断言（「命中 approve 的分支」），结果为 None 时空真通过，防不住静默放行 | 二选一：① 按 M1 把 FR-06 收窄为「链路结果必须 approve」，AC-09 改为对 FR-02/FR-03 形态的确定性断言（期望值写死）；② 保留 None 选项，则删改 §7.1 中「必须真实返回 approve」的绝对表述，避免引用一个不强制它的 AC |
| M3 | medium | **提及与豁免的夹缝形态无预期**：`grep -r 'hermes/gateway/restart' docs/`（引号内以路径分隔符连写）介于 TC-D-10「提及即拦（有意收紧）」与 FR-01「路径字面量豁免」之间；按 FR-01 字面会被豁免，削弱 TC-D-10 精神，但既有测试（空格形态）仍通过、不触发红线 | 在 FR-01 或 §8 补一条：引号内非路径参数文本的字样连写属「提及」→ 仍 block（或明确声明放行为接受边界），交 design 落实 |
| M4 | medium | **execute_code 豁免面无新增测试要求**：豁免改的是 `_GATEWAY_SCAN_ARGS`（terminal+execute_code）共用的同一正则，但 FR-08/AC-01/AC-02 新增用例只要求 terminal 面；execute_code.code 内嵌路径形态的豁免行为无断言（block 侧 TC-D-12 已有） | FR-08 增补：execute_code 面路径形态用例（非 block）+ 保住 TC-D-12（内嵌 CLI 直写仍 block） |
| M5 | medium | **双路径 token 分散形态的残留误伤未声明**：`cp "…/.hermes/a.md" "…/gateway-restart/b.md"`（hermes 与 gateway/restart 分处两个路径 token、同一命令段）不满足 FR-01「同一路径字面量」→ 修复后预期仍 block，属纯路径操作误伤残留，文档既未覆盖也未声明为接受边界 | 在 §7 或 §8 增列：该形态修复后预期（仍 block / 也应豁免），若为前者须明示为已知接受边界 |
| L1 | low | FR-01 关键术语「同一路径字面量」「不构成独立参数位置」未定义：引号内字符串算不算路径字面量？目录名含空格的路径（字样间出现空白）如何归类？ | 在 FR-01 附 2-3 组正反例（cp 路径=豁免 / TC-D-05 / grep 提及=不豁免），以例代定义 |
| L2 | low | §7.1 把两种情形并列：「D 先 block → E 不评估」只解释被 block 的三次尝试；`;` 绕行那次 D 未命中、E 本应被评估，其「无弹窗」才是真正原因未知者。现文易被读成结构性解释覆盖全部 | §7.1 拆成两段：被 block 尝试（无弹窗系结构性正常）与绕行执行（E 应评估而未见弹窗，原因未知、范围外） |
| L3 | low | §2.3 将「用户改写法即可」的前提归属 `requirement-decision-set.md:48`；该行原文是「按文本匹配（提及即拦）——嵌套执行面优先于误拦成本」，「宁可多拦/用户改写法即可」实出自 test_handler.py L484-485 注释 | 归属改为「requirement-decision-set.md:48 + test_handler.py 注释」，结论不变 |
| L4 | low | §1.3 引 docstring 行号「1395-1400」，实际 docstring 起于 L1394（L1393 为 def 行）；其余行号全部核对无误 | 改为 1394-1400 |
| L5 | low | §1.2「三条日志对应助手的三次 cp 尝试」——日志行本身不含命令原文，对应关系依赖协调者实证（与背景事实一致，无矛盾，但文档未标注该归因来源） | 可加半句「对应关系由当日会话执行记录实证」；或保持现状（影响极小） |

---

## 评审声明

- 本文档为只读评审产出：仅新建本 review 文件，未修改 `handler.py` / `test_handler.py` / 需求文档 / 生产目录，无 git 操作，未运行 py_compile/ty。
- 测试基线「ALL PASS (29 scan + 4 hook + 442)」引自主协调者 11:1x 实跑（背景事实 8），本次评审**未复跑**测试（与文档事实主张无交集，test_handler.py 文件头自述「只读测试（无磁盘写入）」）——标注：未验证。
- Python 3.11.16 环境口径：未验证（沿引既有需求文档）。
