# 设计评审：守卫 D 文件路径误拦修复（design-20260929-guard-d-fp.md）

- 评审对象：`design/design-20260929-guard-d-fp.md`（323 行 / 27705 字节）
- 评审角色：DESIGN_REVIEW 门禁，独立只读评审（除本文档外未修改任何文件）
- 评审日期：2026-09-29
- 核对方式：**独立用 Python 实跑**。按设计 §3.1 / §3.2 / §3.3 伪码逐字复现方案 D，在内存中替换 `handler.GUARDS[0]` 后调用真实 `handler.on_pre_tool_call()`，逐条取得**链路结果**；并以 `runpy` 方式把方案 D 注入真实 `test_handler.py` 跑全量回归。
- 验证脚本：全部落在 Hermes scratch（`D:\myagent\.hermes\cache\scratch\guard_d_verify\`），**未落在工程目录**，未修改 `handler.py` / `test_handler.py`，未碰生产目录，无 git 操作，未跑 `py_compile` / `ty`。

---

## 结论：**FAIL**

- **high（阻断）级发现：4 条**
- medium 级发现：6 条
- low 级发现：8 条

**阻断理由（一句话）**：设计 §3.4 验证表中 AC-13 一行的结论经实测为假（execute_code 嵌套形态实测 `block` 而非声称的 `approve`）；同时设计的豁免条件可被「加一对引号 + 路径起点前缀」平凡绕过，实测把 `bash -c '/usr/bin/hermes gateway restart'` 从 `block` 降为 `approve`，直接违反 FR-04 明文「TC-D-05 不得借路径豁免放行」「不得放宽为命令中出现任何路径就放行」；叠加 §3.2 伪码自相矛盾（照抄即违反 AC-12）与 `search` 只查最左命中的漏放，**方案 D 当前形态不可交付**。

> 判定依据：任务门禁规定 high 任意一条即 FAIL。

---

## 逐项评审

### A. 需求符合性 —— 结论：**FAIL**

| 需求 | 结论 | 证据（实测） |
|---|---|---|
| **FR-01** 路径字面量不得 block | ❌ | AC-13 形态实测 `block`（设计声称 approve）；反斜杠转义空格路径 `cp D:/my\ agent/.hermes/gateway-restart/SKILL.md o.bak` 实测 `block`（见 M5）；`grep -r './hermes/gateway/restart' docs/` 实测由 `block` 降为 `approve`（见 H2） |
| **FR-02** cp 原命令 | ✅ | 实测链路 `approve / write_guard:gateway_op:terminal`，D 自身处置 `None` |
| **FR-03** cd 形态回归 | ✅ | 实测链路 `approve / write_guard:gateway_op:terminal`；D 正则**根本不命中**（`;` 分段后第 1 段有 `hermes` 无 `gateway+动词`，第 2 段反之）→ 结论成立 |
| **FR-04** 9 条 block 语义不减 | ❌ | 9 条枚举用例（TC-D-01/02/03/04/05/06/10/11/12）实测**全部仍 block 且文案 = 常量**（AC-03/AC-05 通过）；但 FR-04 末段两条硬约束被破：① `bash -c '/usr/bin/hermes gateway restart'` 实测 `block → approve`（TC-D-05 语义加引号即绕过）；② `bash -c './hermes gateway restart'` 实测 `block → approve` |
| **FR-05** 扫描面/边界不变 | ✅ | TC-D-07 放行、TC-D-08 approve、TC-D-09 放行、TC-D-14 放行、TC-EF-04 仍 block，全部实测一致 |
| **FR-06** 降级为 approve | ⚠️ | 对 AC-01 / AC-02 / AC-13 三个目标形态**成立**；但设计 §3.3「因此链路结果**结构性必为 approve**」的普适断言被实测证伪：`cp "D:/tmp/.hermes/gateway-restart/SKILL.md" x.bak` → D 豁免后被守卫 **C 抢先 block**（见 M4） |
| **FR-07** 文案固定 | ✅ | 实测 9 条 block 的 `message` 全部 `== handler._GATEWAY_BANNED_MESSAGE` |
| **FR-08** 新增测试覆盖 | ⚠️ | 4 条要求都对应到了 TC-D-15~18，但 **TC-D-18 的期望值本身不可达**（AC-13 实测为 block），照此写测试必 FAIL |
| **FR-09** 引号内连写提及仍 block | ✅（字面）/ ❌（同族） | 字面用例 `grep -r 'hermes/gateway/restart' docs/` 实测仍 `block` ✓；但同为「检索词」的 `./hermes/gateway/restart` 变体实测被豁免为 `approve` |
| **NFR-01** 测试全绿 | ❌ | AC-06 不可达：TC-D-18 断言 `approve` 但实测 `block` → 套件必 FAIL |
| **NFR-02** pyright 0 errors | **未验证** | 本次不改代码，跑 pyright 无判定意义；且红线未禁止但亦无必要。标未验证 |
| **NFR-03** 不触生产 | ✅ | 实测 `cmp` 开发副本 vs 生产副本 IDENTICAL、md5 同为 `dad0e83b…`、88780 字节（顺带确认设计 §0 的「IDENTICAL」属实） |
| **NFR-04** 文案固定 | ✅ | 同 FR-07 |
| **NFR-05** 无第三态 | ⚠️ | 链路结果本身无静默放行（P4 探针：豁免形态中 E 漏判 0 条）；但 TC-D-23「耗时量级合理」是软断言，非可判定的写死期望 |
| **NFR-06** 文档目录 | ⚠️ | 需求要求落 `requirements/`、`reviews/`，实际设计/评审落 `design/`（见 L8） |
| **NFR-07** 生效方式说明 | ✅ | §7 三条表述准确 |

**有无偷改 design 之外的决策**：无。设计 §1 非目标与 §3.3 明确只动 `_guard_gateway_cmd`，正则/文案/扫描面/`GUARDS` 顺序/守卫 E 全部不动，实测确认（`_GATEWAY_BANNED_RE` 未被触碰，9 条 block 文案一致，TC-EF-04 仍 D 优先）。

**有无遗漏需求的硬约束**：漏了 FR-04 末段的两条硬约束（「TC-D-05 不得借路径豁免放行」「不得放宽为命令中出现任何路径就放行」）。根因是设计把需求的**概念判据**「路径位置」偷换成了**词法近似**「token 首字符是路径起点」——这个近似不成立，`/usr/bin/hermes gateway restart` 整体加引号后既是「一个 token」又是「`/` 开头」，两个轴同时通过，但它是 TC-D-05 的直接变体。

---

### B. 方案正确性 —— 结论：**FAIL**（本项为重点，全部结论均为我方实跑）

#### B.1 §3.4 逐形态验证表逐行复核（20 行，设计声称 19 行 + 拆分）

我把设计 §3.4 的每一行都跑成真实链路结果：

| 行 | 形态 | 设计结论 | **我的实测** | 一致？ |
|---|---|---|---|---|
| AC-01 | cp 原命令 | 豁免 → E approve | `approve / gateway_op:terminal`，D 自身 None | ✅ |
| AC-02 | `cd …; cp gateway-restart/…` | 维持放行 → E approve | `approve / gateway_op:terminal`，**D 正则不命中** | ✅（措辞见 L1） |
| AC-03 | TC-D-01/02/03 | block | 3 条全 block | ✅ |
| AC-03 | TC-D-04 全局 flag | block | block | ✅ |
| AC-03 | TC-D-05 完整路径 exe | block | block | ✅（**但见 H2：加引号即绕过**） |
| AC-03 | TC-D-06 大小写 | block | block | ✅ |
| AC-03/12 | TC-D-10 grep 空格提及 | block | block | ✅ |
| AC-12 | FR-09 grep 斜杠连写 | block | block | ✅ |
| AC-03 | TC-D-11 组合段 | block | block | ✅ |
| AC-03 | TC-D-12 execute_code 直写 | block | block | ✅ |
| **AC-13** | **execute_code 内嵌 cp 路径字面量** | **豁免 → E approve（`D` 盘符）** | **`block`（D 自身 block）** | ❌ **HIGH-1** |
| §7.3 | 双路径分散 | block | block | ✅ |
| AC-04 | TC-D-07 / 08 / 09 / 14 / EF-04 | 放行/approve/放行/放行/block | 全部一致 | ✅ |
| AC-05 | TC-D-13 文案 | block + 原文 | block + `== _GATEWAY_BANNED_MESSAGE` | ✅ |

**§3.4 表 19 行中 18 行成立、1 行（AC-13）为假。**

#### B.2 任务点名的四条重点核查

| 核查项 | 结论 | 实测证据 |
|---|---|---|
| TC-D-05 `D:/proj/venv/Scripts/hermes.exe gateway start` 是否仍 block | ✅ 是 | `block`，D 自身 block，命中跨 3 token |
| FR-09 `grep -r 'hermes/gateway/restart' docs/` 是否仍 block | ✅ 是 | `block`，token `'hermes/gateway/restart'` 去引号后首字符 `h` → 非路径起点 → 不豁免 |
| AC-01 的 cp 原命令是否真的豁免 | ✅ 是 | `approve / write_guard:gateway_op:terminal` |
| **AC-13 的 execute_code 嵌套形态是否真的豁免** | ❌ **否** | **实测 `block`** |

#### B.3 AC-13 失败根因（实测溯源）

代码文本：`terminal('cp "D:/myagent/.hermes/skills/deployment/gateway-restart/SKILL.md" "…/SKILL.md.bak"')`

```
_split_shell_tokens 实测输出：
  span=(0,146) token = "terminal('cp \"D:/myagent/.hermes/skills/deployment/gateway-restart/SKILL.md\" \"…bak\"')"
  （只有一个 token —— 单引号从 terminal(' 一直吞到末尾的 '）
正则命中区间 = [26,66)  片段 = 'hermes/skills/deployment/gateway-restart'
命中所在 token 去首尾引号后首 12 字符 = "terminal('cp"
_PATH_START_RE 匹配 = False
```

即：**轴 1 成立**（三段确实落在同一 token 内），**轴 2 失败**（该 token 首字符是 `t`（`terminal(`）而不是路径起点）→ 不豁免 → `block`。

设计 §3.4 该行写的「`D`（盘符）」是**未实际执行伪码得出的推断**——它假定了 token 是 `"D:/…"`，忽略了 `_split_shell_tokens` 是**引号状态机**：`terminal('` 的单引号会把整个 `cp "…" "…"` 一起吞进同一个 token。

#### B.4 §3.2 伪码的两种读法在同一批输入上的分歧（实测）

设计 §3.2 先后给了**两个互相矛盾**的 `_is_path_literal_bonded`：先给代码块版（`if "/" in tok or "\\" in tok: return True`），随后用散文说「✗ 不成立，需再收紧」，再给「最终判定函数」`_looks_like_path_token` + `_PATH_START_RE`。但 §3.3 接入点与 §5 步骤 4 只说「新增 `_is_path_literal_bonded` + `_looks_like_path_token`」，**从未说明前者必须调用后者**。端到端实测：

| 输入 | 读法 1（§3.2 代码块，`"/" in tok`） | 读法 2（§3.2 最终判定函数） | 设计声称 |
|---|---|---|---|
| AC-01 cp 路径 | approve | approve | approve ✓ |
| **AC-12 FR-09 grep 斜杠连写** | **approve** ❌ | block ✓ | block |
| TC-D-10 grep 空格提及 | block | block | block ✓ |
| AC-13 execute_code 嵌套 | approve | block | approve |

**照抄 §3.2 的代码块 + §3.3 的调用点 → AC-12 直接挂。** 这是可被忠实实现出来的红线违反，属交付性缺陷。

#### B.5 隐藏用例（设计 §3.4 表中未出现的形态）—— 我自建 20 条实测

| # | 命令 / code | 设计预期 | **我的实测** | 判定 |
|---|---|---|---|---|
| H-01 | `cp "D:\myagent\.hermes\skills\gateway-restart\SKILL.md" "D:\x.bak"` | 应豁免 | `approve`（`D:\` 命中盘符分支） | ✅ 符合 |
| H-02 | `cp D:/myagent/.hermes/…/SKILL.md /backup/x.bak`（unquoted） | 应豁免 | `approve` | ✅ 符合 |
| H-03 | `cp "D:/my agent/.hermes/gateway-restart/SKILL.md" "D:/my agent/x.bak"` | FR-01 含空格口径：应豁免 | `approve` | ✅ 符合 |
| H-04 | `echo "hermes gateway restart"` | 应 block | `block` | ✅ 符合 |
| H-05 | `hermes gateway install` | 应 approve(E) | `approve`（D 正则不含 install） | ✅ 符合 |
| H-06 | `cat 'hermes/gateway/restart'` | 应 block | `block` | ✅ 符合 |
| H-07 | `powershell -File D:/scripts/gateway-restart.ps1` | 应 approve(E) | `approve` | ✅ 符合 |
| H-08 | `CMD=hermes; $CMD gateway restart` | 应 approve(E) | `approve`（D 正则不命中） | ✅ 符合 |
| H-09 | `cat /opt/.hermes/gateway-restart/SKILL.md` | 应豁免 | `approve` | ✅ 符合 |
| **H-10** | `cp D:/my\ agent/.hermes/gateway-restart/SKILL.md out.bak`（反斜杠转义空格） | 预期豁免 | **`block`** | ❌ **M5** |
| **H-11** | `cp "D:/a hermes gateway restart`（未配对引号 + 盘符） | 设计 §3.1 声称 fail-closed → 不豁免 | **`approve`（fail-open）** | ❌ **M1** |
| H-12 | `cp "xxx hermes gateway restart`（未配对引号 + 非路径） | 不豁免 | `block` | ✅ 符合（对照组） |
| **H-13** | `grep -r './hermes/gateway/restart' docs/` | FR-09 同族，应 block | **`approve`**（`^[.]` 命中） | ❌ **H2** |
| **H-14** | `bash -c './hermes gateway restart'` | CLI 直写，应 block | **`approve`** | ❌ **H2** |
| **H-14b** | `bash -c '/usr/bin/hermes gateway restart'` | TC-D-05 语义，应 block | **`approve`** | ❌ **H2** |
| **H-14c** | `sh -c '~/hermes gateway restart'` | CLI 直写，应 block | **`approve`** | ❌ **H2** |
| **H-15** | `echo '...hermes gateway restart'` | 文本提及，应 block | **`approve`**（`^[.]` 匹配 `...`） | ❌ **H2** |
| **H-16** | `execute_code`, `terminal("cp \"D:/a/.hermes/gateway-restart/SKILL.md\" x")` | AC-13 变体，应豁免 | **`block`** | ❌ **H1** |
| H-17 | `execute_code`, 裸 cp 路径串（无 `terminal()` 包裹） | AC-13 变体，应豁免 | `approve / gateway_op:execute_code` | ✅ 符合 |
| H-18 | `cp ~/.hermes/gateway-restart/SKILL.md x.bak` | 应豁免 | `approve` | ✅ 符合 |
| H-19 | `cp "D:/a/.hermes/gateway-\<换行>restart/SKILL.md" x.bak` | 应豁免 | `approve`（续行归一后同 token） | ✅ 符合 |
| H-20 | `cmd --hermes/gateway/start` | 应 block | `block`（首字符 `-` 非路径起点） | ✅ 符合 |

**隐藏用例统计：20 条中 13 条符合设计预期、7 条不符**（H-10 / H-11 / H-13 / H-14 / H-14b / H-14c / H-15 / H-16）。

#### B.6 修复前 → 修复后 行为变化全集（干净基线，每次调用前重置 `GUARDS`）

| 形态 | 修复前 | 修复后 | 变化 |
|---|---|---|---|
| AC-01 cp 路径 | block | approve | ✅ 目标修复 |
| AC-02 cd 形态 | approve | approve | — |
| AC-03 九条 | block | block | — |
| AC-12 / §7.3 | block | block | — |
| **AC-13** | block | **block** | ❌ 目标未达成 |
| `bash -c './hermes gateway restart'` | block | **approve** | ❌ 新绕过 |
| `bash -c "/usr/bin/hermes gateway restart"` | block | **approve** | ❌ 新绕过 |
| `sh -c '~/hermes gateway restart'` | block | **approve** | ❌ 新绕过 |
| `grep -r './hermes/gateway/restart' docs/` | block | **approve** | ❌ 新绕过 |
| `echo '...hermes gateway restart'` | block | **approve** | ❌ 新绕过 |
| `cp "D:/a hermes gateway restart`（未配对引号） | block | **approve** | ❌ 新绕过 |
| `cp 'D:/a/.hermes/gateway-restart/SKILL.md`（未配对引号） | block | **approve** | ⚠️ 方向可接受但属 fail-open |
| 反斜杠盘符路径 / unquoted 路径 | block | approve | ✅ 目标修复 |
| `cp "D:/tmp/.hermes/gateway-restart/SKILL.md" x.bak` | block | block | 被 C 抢先（M4） |

**净变化：1 项达成目标（AC-01）+ 3 项附带正确豁免；6 项新增 block→approve 降级。**设计 §8 声称「其余一切形态维持原 block 行为」——**实测为假**。

#### B.7 降级链路「结构性必为 approve」验证

- E 漏判探针（P4）：**0 条**。凡 D 豁免者，`_GATEWAY_OP_APPROVE_RE` 必命中 → E 返 approve 的论证在**不含 C/F 抢先**时成立 ✅
- C/F 抢先探针（D）：**3/3 被抢先**，链路结果为 `block` 而非 `approve`：
  - `cp "D:/tmp/.hermes/gateway-restart/SKILL.md" x.bak` → **C block**
  - `cp "C:/Users/x/AppData/Local/Temp/.hermes/gateway-restart/a.md" y` → **C block**
  - `cp "D:/a/py_compile/.hermes/gateway-restart/x.md" y` → **F block**

#### B.8 全量回归（把方案 D 注入真实 `test_handler.py`）

```
基线（未注入）：ALL PASS (29 scan cases + 4 hook cases + 442 new cases)，exit=0，FAIL 行数=0
注入方案 D 后：ALL PASS (29 scan cases + 4 hook cases + 442 new cases)，exit=0，FAIL 行数=0
```

✅ 方案 D 对既有 475 条用例**零回归**，设计 §0 的基线数字（29/4/442）与 R6 的担心均可解除。

#### B.9 Alternatives 否决理由的独立复核

| 方案 | 设计否决理由 | 我的实测复核 | 结论 |
|---|---|---|---|
| **A** 正则负向断言 | 「空白不是判别维度，无法同时满足 FR-01 与 FR-04/FR-09」 | `(?<![./\\])hermes\b` 实测：FR-01 正例 ✓拦住、**TC-D-05 反而也拦不住（不命中）**、FR-09/TC-D-10 仍命中。**结论对（否决正确），但理由不完整**——真正致命点是它连 AC-03 的 TC-D-05 一起放过，比设计说的更严重 | 见 L2 |
| **B** 命令位置识别 | 「需 shell+Python 双词法，超出防呆层定位」 | 「首 token 简化版」实测：AC-01 ✓、AC-13 ✓、TC-D-05 ✓，但 **FR-09 判为不豁免 ✗**（`grep` 是首 token）→ 简化版同样不成立。**否决结论正确，但设计的『无判别力』论证未经实测** | 见 L3 |
| **C** 路径摘除预处理 | 「含 / 即视为路径 → FR-09 被误放行，违反 AC-12」 | 引号无关的「含 / 或 \ 摘除」实测：FR-09 摘除后**不命中**（误放行）→ **理由完全成立** ✅ | ✅ |
| **D** 选中 | — | 见上，**不成立** | ❌ |

---

### C. 实现可交付性 —— 结论：**FAIL**（伪码存在会直接导致 AC-12 失败的矛盾版本）

1. **`_split_shell_tokens`（§3.1）**：算法本身清晰、单趟 O(n)、可实现 ✅。但：
   - **不识别反斜杠转义**（`D:/my\ agent/...` 的 `\ ` 被当空白切分）→ 与 `_join_line_continuations` 的「反斜杠逐对消耗」约定**不同源**，而设计 §3.1 明确声称「复用 `_join_line_continuations` 已有引号态约定，保持工程内同源一致」——**该声称不成立**（M5）。
   - `" \t" + NL + CR` 把 4 个字符拼串做成员判断，可读性差但语义正确（low）。
2. **`_is_path_literal_bonded` + `_looks_like_path_token`（§3.2）**：**不可直接实现**——给了两个互斥版本且未规定调用关系（B.4 / H3）。
3. **异常路径**：`_split_shell_tokens` 对 `text` 为非 str 不会发生（调用点已 `isinstance` 守卫）✅；未配对引号不抛异常 ✅（但方向是 fail-open，M1）。
4. **放置位置**：§6 步骤 2/3 建议 `_PATH_START_RE` 置 `_GATEWAY_BANNED_RE` 附近、`_split_shell_tokens` 紧邻 `_join_line_continuations`（L923）——位置合理 ✅。
5. **过度实现化**：§3.1/§3.2 是完整可执行函数体、§3.3 给出了 `_guard_gateway_cmd` 的**改造后全文**（含 logger 文案）、§6 步骤 1~9 锁死了常量位置/函数位置/日志措辞。这已越过「伪码」进入「实现稿」，会让实现子智能体退化为抄写、失去独立设计空间——而 §3.2 的矛盾恰恰证明**写得过细反而制造歧义**（F 项 / M6）。

---

### D. 风险与 Trade-offs —— 结论：**FAIL**（R1 的核心结论被实测证伪，R2/R3/R9 的处置不成立）

| 编号 | 设计声称 | 独立核验 | 结论 |
|---|---|---|---|
| **R1** | 「**不是新增绕行面**：现状下 D 本来就能被一个 `;` 平凡绕过」；「该形态的链路结果仍是 E 的 approve，不是静默放行」 | **后半句对、前半句错**。实测 6 条形态由 `block` 降为 `approve`，其中 `bash -c '/usr/bin/hermes gateway restart'`、`bash -c './hermes gateway restart'` 是**新造的**绕过面（修复前它们是 block），且它们不在需求 §7.3 的已知接受边界清单内。设计 R1 只讨论了「把三个词塞进一个引号路径」，**没意识到 TC-D-05 / CLI 直写加引号同样落入该形态** | ❌ **H2 / H3 的根源** |
| **R2** | 「保留 fail-closed 倾向：双条件同时成立，任一不满足即维持 block」；「畸形引号命令在 shell 层无法正常执行，实际不可达」 | 「双条件」确实同时成立，但**双条件本身就是 fail-open 的充分条件**。实测 `cp "D:/a hermes gateway restart` → **豁免**（`[D:/a hermes gateway restart` 去引号后 `D:` 命中盘符）→ `approve`。「实际不可达」不成立：agent 生成的命令文本中出现未配对引号是常见形态（如 JSON/多行拼接被截断） | ❌ **M1** |
| **R3** | 正则无灾难性回溯；新增切分是单趟 O(n)；「无需处理」 | 复杂度结论 ✅ 正确。实测（18 803 B 输入，单次均值）：`_GATEWAY_BANNED_RE.search` = **0.001 ms**、`_split_shell_tokens` = **3.023 ms**、全链 `on_pre_tool_call` = **9.386 ms**；94 015 B 时全链 47.34 ms（线性，无爆炸）。即**新增扫描是 D 守卫耗时的全部来源（原正则近乎零成本）**。绝对值可接受，但「无需处理」是基于复杂度推理而非实测，R3 未给出这组数字 | ⚠️ M3 |
| **R4** | `echo "./hermes/gateway/restart"` → 豁免 → E approve，「接受并在交付汇报中明示」 | 实测确认该条确实 `approve`。但设计**只举了这一例**，未发现同族的 `grep -r './hermes/gateway/restart' docs/`（FR-09 的直接类比，检索词）同样被豁免 → R4 的「可接受」论证覆盖面不足 | ⚠️ H2 |
| **R5** | 与 E 职责边界模糊化 | 真实存在：6 条形态从 D 的 block 落进 E 的 approve。设计的缓解只是「注释写清」 | ⚠️ |
| **R6** | 回归面：新增分支可能影响隔离用例 | **实测排除**：注入后全量 475 条 ALL PASS、exit=0、零 FAIL | ✅ |
| **R7** | pyright 严格性 | 未验证（不改代码不跑） | 未验证 |
| **R8** | §7.3 双路径分散仍 block | 实测确认仍 block ✅ | ✅ |
| **R9** | 「`.env` 不含三字样，不触发 D，判定只在已命中后生效」 | 前半句 ✅；但 R9 的处置论证**回避了真正的问题**：`^[.]` 匹配的不只是 `./ ../ .hermes/`，还包括 `...`（省略号）与任意点开头串。实测 `echo '...hermes gateway restart'` → `approve`。R9 用「`.env` 不含三字样」来为 `^[.]` 辩护，属**举例式论证不成立** | ❌ **H2** |

**未识别的风险（设计 R1~R9 之外）**：
- **R10（新增）**：`search` 只取最左命中 → 路径字面量在前、真实直写在后的复合命令整体漏放（见 H3）。
- **R11（新增）**：`.` / `~` / `/` 三个起点分支把「任意加引号的 CLI 直写」全部纳入豁免面（H2 的量化：6 条）。
- **R12（新增）**：C/F 抢先使「结构性必为 approve」不成立（M4）。

---

### E. 测试设计 —— 结论：**FAIL**（TC-D-18 期望不可达；覆盖面不足以拦截 3 条 high）

| 新用例 | 设计期望 | 独立核验 |
|---|---|---|
| TC-D-15 | `approve` + `rule_key == …:terminal` | ✅ 可达（实测一致） |
| TC-D-16 | `approve` + `rule_key == …:terminal` | ✅ 可达 |
| TC-D-17 | `block` + 文案 | ✅ 可达（读法 2 下） |
| **TC-D-18** | `approve` + `rule_key == …:execute_code` | ❌ **不可达**：实测 `block`。照此写测试必 FAIL → AC-06 不可达 |
| TC-D-19 | `block` | ✅ 可达 |
| TC-D-20 | `block` | ✅ 可达 |
| TC-D-21 | `_split_shell_tokens('a "b c" d')` → 3 token；`'a "b c d'` → 2 token | ✅ **实测完全一致**（`(0,1)(2,7)(8,9)` / `(0,1)(2,8)`），这条设计是对的 |
| TC-D-22 | 对 §3.4 表逐行断言 | ⚠️ 逻辑可行，但**表里 AC-13 行是错的**，逐行断言会把错误期望固化 |
| TC-D-23 | 性能观测「无异常、耗时量级合理」 | ❌ **不是可判定断言**（「量级合理」无阈值） |

**断言口径 vs NFR-05**：TC-D-15/16/18 用的是**写死的期望值**（`action` + `rule_key` 精确相等），未使用「若为 approve 则…」条件写法 ✅ 符合 NFR-05 与评审 M2 的修订口径。**唯一违反项是 TC-D-23**。

**遗漏的反向保护用例（缺口清单）**：
1. execute_code 嵌套 + **双引号外层**变体（实测 block）
2. execute_code 裸路径串变体（实测 approve——应作为正向锁定）
3. **加引号的完整路径 exe**：`bash -c '/usr/bin/hermes gateway restart'`（当前 `block → approve`）
4. **同命令内「路径字面量 + 真实直写」复合形态**（`;` / `&&` / 换行 / `|` 四种分隔符，当前全部 `block → approve`）
5. **点前缀检索词**：`grep -r './hermes/gateway/restart' docs/`
6. **未配对引号**：`cp "D:/a hermes gateway restart`（当前 fail-open）
7. **反斜杠盘符路径 / unquoted 路径**（当前已正确豁免，但**无测试锁定**——一旦后续重构改坏无人发现）
8. **目录名含空格的引号路径**（当前已正确豁免，同样无锁定）
9. **C/F 抢先**：`cp "D:/tmp/.hermes/gateway-restart/SKILL.md" x.bak`

**TC-D-23 可执行性**：可以执行（我已跑出数字），但**断言不可判定**。建议改为：给定 18 KB 输入，断言 `_split_shell_tokens` 耗时 < 50 ms 且**规模线性**（10 KB 与 100 KB 耗时比 < 20×）——这样才是可回归的护栏。

---

### F. 范围控制 —— 结论：**PARTIAL**

- **NFR-10 / AC-10 范围收敛**：设计 §6 只触及 `handler.py` / `test_handler.py` ✅。但 §6 步骤 1 指示在开发副本目录内生成 `handler.py.bak.<时间戳>` —— 该 `.bak` 是**新增文件**，与 AC-10「diff 仅触及 handler.py、test_handler.py、requirements/ 三处」的字面清单冲突（`.hermes.md` 要求备份与 AC-10 三处清单之间的矛盾，设计未指出）。见 M7。
- **是否越界写实现**：是（见 C.5 / M6）。设计给出了可直接运行的完整函数体与改造后全文。
- **是否偷渡需求层决策**：设计**没有**改 E / 轮询 / 文案 / 部署 ✅。但它把需求的**概念判据**（「路径位置」）替换为**词法近似**（「token 首字符是路径起点」），并据此自行扩张了两处需求未授权的行为面：① 未配对引号 → 豁免；② `^[.]` 覆盖 `...` 等任意点开头串。这两处是 design 层的自主决策，方向均可辩，但**未在文档中声明为设计决策**。

---

### G. 生效与部署表述 —— 结论：**PASS**

- §7 第 1 条「只改开发副本，生产副本保持字节不变」：✅ 准确（实测 md5 一致、88780 B）。
- §7 第 2 条「部署需用户单独授权，本任务不执行」：✅ 准确。
- §7 第 3 条「需重启才热加载；本次不重启，gateway 保持停止是用户明确要求 → 当前生产行为未变化」：✅ 准确，与 NFR-07 / AC-11 一致。
- §5 脚注对 AC-08 校验方式的自我纠正（不用 `cmp` 开发 vs 生产，而应校验生产 vs 修复前快照）：✅ **正确且重要**。
- 唯一瑕疵：§5 验证命令块中仍保留 `cmp handler.py 生产` 期望「不同」这一行，与紧邻脚注矛盾（L4，low）。

---

## 发现列表

| # | severity | detail | suggestion |
|---|---|---|---|
| **H1** | **high** | **AC-13 不成立**：`execute_code` 嵌套形态实测 `block`（设计 §3.4 该行声称豁免 → E approve）。根因：`_split_shell_tokens` 是引号状态机，`terminal('` 的单引号把整个 `cp "…" "…"` 吞成**一个** token，该 token 首字符是 `t` → 轴 2 判非路径。连带后果：TC-D-18 期望不可达 → **AC-06 / NFR-01 不可达** | 命中判定不应只看「最外层 token」，而应在 token 内再取**最内层配对引号段**做轴 2。我实测过该方向（§附录 A）：能救回 AC-13 且不破坏 AC-12/TC-D-05/TC-D-10/TC-D-12/§7.3。同时 §3.4 表该行必须按实测重写 |
| **H2** | **high** | **豁免条件可被「加一对引号 + 路径起点前缀」平凡绕过**，实测 5 条由 `block` 降为 `approve`：`bash -c '/usr/bin/hermes gateway restart'`、`bash -c './hermes gateway restart'`、`sh -c '~/hermes gateway restart'`、`grep -r './hermes/gateway/restart' docs/`、`echo '...hermes gateway restart'`。**直接违反 FR-04 末段**「TC-D-05 不得借路径豁免放行」「豁免必须限定为字样内嵌于路径字面量，不得放宽为命令中出现任何路径就放行」；`^[.]` 还匹配 `...` 等任意点开头串，R9 用「`.env` 不含三字样」为 `^[.]` 辩护不成立。设计 §8「其余一切形态维持原 block 行为」实测为假 | 轴 2 不能只看「首字符」。需增加约束：命中的三字样之间**不得含空白**（FR-01 原话「字样之间仅由路径分隔符 `/ \ . -` 等连接」）+ 收紧起点集合（`.` 必须后接 `/` 或 `\`；`~` 必须后接 `/`；并显式排除 `...`）。加引号的 `hermes gateway restart`（含空白）应因此留在 block 侧 |
| **H3** | **high** | **`search` 只查最左命中 → 复合命令整体漏放**。设计 §3.3 用 `_GATEWAY_BANNED_RE.search(text)`，命中即判断并 `return None`。实测 `cp "D:/a/.hermes/gateway-restart/S.md" x.bak; hermes gateway restart`：`finditer` 有 2 个命中，`search` 只看第 1 个（路径字面量，被豁免）→ D 返 None → **第 2 个真实 CLI 直写永不被检查**，链路 `block → approve`。`;` / `&&` / 换行 / `|` 四种分隔符下**全部复现**。这使设计 R1「不是新增绕行面」被实测证伪，且该形态**不在**需求 §7.3 的已知接受边界清单内 | 改为 `finditer` 遍历：**任一**命中为非豁免即 block；**全部**命中均豁免才返 None。我实测该修法可让 4 条复合用例恢复 block，同时不影响 AC-01/AC-02/AC-12/TC-D-05/§7.3 |
| **H4** | **high** | **§3.2 伪码自相矛盾，照抄即违反 AC-12**。§3.2 先给 `_is_path_literal_bonded` 代码块（`if "/" in tok or "\\" in tok: return True`），随后用散文否定它（「✗ 不成立，需再收紧」），再给 `_looks_like_path_token`；但 §3.3 接入点与 §5 步骤 4 **从未规定二者调用关系**。实测：按代码块实现 → `grep -r 'hermes/gateway/restart' docs/` = **`approve`**，AC-12 直接挂；按「最终判定函数」实现 → `block` ✅。§5 步骤 7/§6 步骤 4 的表述使两种读法都「合规」 | 删除 §3.2 的旧代码块，只保留唯一权威实现；§5/§6 明确写「`_is_path_literal_bonded` 内部必须调用 `_looks_like_path_token`，不得内联 `"/" in tok` 判断」。建议同时指定唯一权威节号 |
| M1 | medium | **§3.1 docstring 声称未配对引号「fail-closed」实测为 fail-open**。docstring 写「未配对引号按『到段尾为止』处理（不抛异常，**fail-closed**：无法归一的形态交由上层按非豁免处理）」，但 R2 又自承「这是 fail-open 方向的风险点」，两处自相矛盾。实测 `cp "D:/a hermes gateway restart` → 豁免 → `approve`；`cp 'D:/a/.hermes/gateway-restart/SKILL.md` → 豁免 → `approve`。R2 的「实际不可达」不成立（agent 生成未配对引号是常见形态） | 二选一并**在 docstring 与 R2 之间统一口径**：① 改 docstring 为 fail-open 诚实表述 + 在 R2 明确登记为接受边界；② 更稳妥：未配对引号时**直接不豁免**（`_split_shell_tokens` 返回配平标志，未配平则 `_is_path_literal_bonded` 一律 False）。推荐 ② |
| M2 | medium | **测试设计拦截不住任何一条 high**：无 execute_code 嵌套 token 切分用例、无加引号 exe 用例、无 `finditer` 复合命令用例、无点前缀检索词用例 | 按 E 项缺口清单补 9 条反向/正向保护用例，尤其：① execute_code 嵌套（设计写法 + 双引号变体）；② `bash -c '/usr/bin/hermes gateway restart'` 必须 block；③ 四种分隔符的复合命令必须 block；④ 反斜杠盘符路径 / unquoted 路径 / 含空格引号路径必须 approve（正向锁定当前已正确的行为） |
| M3 | medium | **R3「无需处理」缺实测支撑，且新增扫描是全部耗时来源**：实测 18 803 B 输入下 `_GATEWAY_BANNED_RE.search` = 0.001 ms、`_split_shell_tokens` = 3.023 ms、全链 = 9.386 ms。R3 仅凭复杂度推理下结论，未给数字 | R3 补入实测数字与结论（绝对值可接受、线性无爆炸）；TC-D-23 改为可判定断言：`>10KB` 输入下单次耗时 < 50 ms **且** 10× 规模下耗时比 < 20× |
| M4 | medium | **「结构性必为 approve」的普适断言被实测证伪**。设计 §3.3 只论证了「FR-02/FR-03 形态不含 `/tmp`」，却把结论推广为「因此链路结果**结构性必为 approve**，不存在 None 空真」。实测 3 条含 `/tmp` / `AppData/Local/Temp` / `py_compile` 的路径字面量在 D 豁免后被 **C（2 条）/ F（1 条）抢先 block** | 收窄表述为「对 AC-01 / AC-02 / AC-13 三个目标形态，C/F 不命中 → 链路必为 approve（此三形态实测确认）」，并把「C/F 抢先」作为已知边界登记（实测数据见 B.7） |
| M5 | medium | **`_split_shell_tokens` 不识别反斜杠转义，与「同源」声称不符**。设计 §3.1 声称「复用 `_join_line_continuations` 已有引号态约定，保持工程内同源一致」，但 `_join_line_continuations` 明确「反斜杠逐对消耗」（`L951`），本函数完全忽略 `\ `。实测 `cp D:/my\ agent/.hermes/gateway-restart/SKILL.md out.bak` → **block**（残留误拦），而 FR-01 补充口径要求「目录名含空格导致字样间出现空白…不以有无空白一概而论」 | 二选一：① 在 `_split_shell_tokens` 中实现反斜杠转义（引号外 `\X` 两字符消耗且不产生分隔符），与 `_join_line_continuations` 真正同源；② 或在文档中显式登记「反斜杠转义空格路径仍 block」为已知接受边界。推荐 ① |
| M6 | medium | **过度实现化，制造了本可避免的歧义**：§3.1/§3.2 给出完整可执行函数体，§3.3 给出 `_guard_gateway_cmd` 改造后**全文**（含 logger 措辞），§6 步骤 1~9 锁死常量位置/函数位置/日志文案。H4 的矛盾正源于此 | 收敛为：给出判定**契约**（输入/输出/两轴语义/边界行为）与验收用例，实现细节（函数体、日志措辞、常量位置）交实现阶段决定 |
| M7 | medium | **§6 步骤 1 的 `.bak` 与 AC-10 范围清单冲突**（且设计未指出该冲突）：步骤 1 指示在开发副本目录生成 `handler.py.bak.<时间戳>`，而 AC-10 字面要求「diff 仅触及 handler.py、test_handler.py、requirements/ 三处」 | 在设计（或需求）中显式声明「`.bak` 备份为流程性文件，不计入 AC-10 的 diff 范围」，避免实现完成后 AC-10 判定歧义 |
| L1 | low | §3.4 表 AC-02 行措辞不准：「D 正则本不跨 `;` 命中 → 原已放行」，实测确为**正则不命中**（而非命中后放行），链路是 `approve` 而非「维持放行」 | 改为「D 正则不命中（第 1 段有 `hermes` 无 `gateway+动词`，第 2 段反之）→ D 自身 None → E approve」 |
| L2 | low | §2 方案 A 的否决理由不完整：实测 `(?<![./\\])hermes\b` 不仅满足不了 FR-01，还把 **TC-D-05 一起放过**（不命中）→ 比设计所述更严重 | 补上「该变体连 AC-03 的 TC-D-05 一并放过」这一更强的反驳 |
| L3 | low | §2 方案 B 的「对未登记形态无判别力」属未实测断言。实测「首 token 简化版」能正确处理 AC-01/AC-13/TC-D-05，但在 FR-09 上判为不豁免（`grep` 是首 token）→ 简化版同样不成立 | 把论证落到可实测的一点：「即便只做首 token 识别，`grep -r 'hermes/gateway/restart'` 的首 token 是 `grep` → 无法与真正的 `hermes` 直写区分」 |
| L4 | low | §5 验证命令块保留 `cmp handler.py 生产` 期望「不同」，与紧邻脚注（该方式不可用）矛盾 | 删除该行命令，只保留脚注中的正确校验方式 |
| L5 | low | §3.1 空白判定写作 `if ch in " \t" + NL + CR`，把 4 字符拼串做成员判断 | 改为 `if ch in (SQ2, TAB, NL, CR)` 之类显式元组，可读性更好（语义等价） |
| L6 | low | R3 未给出实测数字（本评审已补：0.001 / 3.023 / 9.386 ms @18.8KB；47.34 ms @94KB） | 补入（与 M3 同项） |
| L7 | low | NFR-06 要求文档落 `requirements/`、`reviews/`，实际设计/评审落 `design/` | 或修订 NFR-06 明确 `design/` 为设计文档目录，或调整落点（需求侧问题，非设计缺陷） |
| L8 | low | TC-D-22「对 §3.4 表中每一行输入返回预期布尔」在表含错误行（AC-13）时会固化错误期望 | 修 H1 后重写表，再据此写 TC-D-22 |

---

## 附录 A：修订方向的可行性实测（供实现阶段参考，非评审结论）

在**不改动设计两轴框架**的前提下，我实测了三个修法的组合效果：

| 用例 | 期望 | 设计原样（v2） | 仅加「最内层引号段」+「遍历全部命中」 |
|---|---|---|---|
| AC-01 cp 路径 | approve | approve ✅ | approve ✅ |
| AC-02 cd 形态 | approve | approve ✅ | approve ✅ |
| **AC-13 设计写法** | approve | **block ❌** | **approve ✅** |
| AC-13 裸串变体 | approve | approve ✅ | approve ✅ |
| AC-13 双引号变体 | approve | block ❌ | block ❌（需再补转义处理） |
| AC-12 FR-09 | block | block ✅ | block ✅ |
| TC-D-10 | block | block ✅ | block ✅ |
| TC-D-05 | block | block ✅ | block ✅ |
| TC-D-01 / 04 / 11 / 12 | block | block ✅ | block ✅ |
| §7.3 双路径分散 | block | block ✅ | block ✅ |
| **复合命令（`;` / `&&`）** | block | **approve ❌** | **block ✅** |
| **点前缀检索词 / 省略号** | block | **approve ❌** | **approve ❌**（需 H2 的起点收紧） |

即：`最内层引号段 + finditer` 两项可解决 H1 与 H3；**H2 必须另行收紧轴 2 判据**（三字样间不得含空白 + 起点集合收紧），三项缺一不可。此表仅证明「设计框架可救」，不构成对具体实现的推荐。

---

## 评审声明

- 本文档为**只读评审**产出：仅新建本文件；未修改 `handler.py` / `test_handler.py` / 需求文档 / 生产目录，无 git 操作，未运行 `py_compile` / `ty`。
- 全部验证脚本位于 Hermes scratch（`D:\myagent\.hermes\cache\scratch\guard_d_verify\`，7 个 `verify_*.py`），**未落在工程目录**。
- 验证中确实执行了：`cmp` / `md5sum` / `wc -c`（只读，核对开发副本与生产副本一致性）、`python test_handler.py`（只读测试，基线复现）、以及在内存中 patch `GUARDS[0]` 后的全链路调用。**磁盘上的 `handler.py` / `test_handler.py` 未被写入**（两文件均无 `.bak` 产生）。
- NFR-02（pyright 0 errors）、R7 未验证：本次不改代码，跑 pyright 无判定意义。
- 需求文档中的 Python 3.11.16 环境口径沿引既有文档，未独立验证。

---

## 最终裁定

**不允许进入实现阶段。**

阻断原因（4 条 high，任一即阻断）：

1. **H1** — AC-13 经实测为 `block` 而非设计声称的 `approve`；连带使 FR-08、TC-D-18、AC-06 / NFR-01 全部不可达。
2. **H2** — 豁免条件可被「加一对引号 + 路径起点前缀」平凡绕过（实测 5 条 `block → approve`），直接违反 FR-04 末段两条明文硬约束。
3. **H3** — `search` 只查最左命中，导致「路径字面量 + 真实 CLI 直写」复合命令整体漏放（4 种分隔符全部复现），且使 R1「不是新增绕行面」被证伪。
4. **H4** — §3.2 伪码存在两个互斥版本且未规定调用关系，照代码块实现即违反 AC-12。

**返工要求**：设计须（a）修正 AC-13 的 token 判定（最内层引号段）；（b）收紧轴 2（三字样间不得含空白 + 起点集合收紧，排除 `...`）；（c）改 `search` 为「遍历全部命中」；（d）删除 §3.2 矛盾代码块并指定唯一权威实现；（e）按实测重写 §3.4 表（尤其 AC-13 行）与 §4 R1/R2/R9；（f）补齐 E 项 9 条缺口用例；（g）修正 §3.3 的「结构性必为 approve」普适断言。修订后需重新提交 DESIGN_REVIEW。
