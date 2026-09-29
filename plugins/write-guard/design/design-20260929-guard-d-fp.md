# write-guard 设计：守卫 D 文件路径误拦修复（2026-09-29）

> 需求权威：`requirements/requirement-20260929-guard-d-fp.md`（REQUIREMENT_REVIEW 门禁 PASS + 修订 PASS）
> 评审记录：`requirements/review-20260929-guard-d-fp-req.md`（high 0 / medium 5 / low 5，均已修订落地）
> 撰写方式：设计子智能体（`sa-0-8963e8a6`）因输出 token 超限连续 4 次截断失败，按「子智能体超时/失败立即降级为主会话直接执行」纪律，由主 Agent 直接撰写本文档。本文只做设计，不含代码改动。
> 源码行号均为开发副本 `D:\myagent\workspace\project\hermes-plugins\plugins\write-guard\handler.py` 行号（88780 字节，与生产副本 `cmp` 验证 IDENTICAL）。

---

## 0. 环境与已核实事实

| 事实 | 值 | 证据 |
|---|---|---|
| 守卫 D 正则 | `r"\bhermes\b[^\n;&|]*?\bgateway\b[^\n;&|]*?\b(restart\|run\|start)\b"` + `IGNORECASE` | `handler.py:1326-1329` |
| D 固定文案 | `_GATEWAY_BANNED_MESSAGE`（`handler.py:1330`） | 2026-09-21 用户决策（`requirement-20260921.md:47`） |
| D 扫描面 | `_GATEWAY_SCAN_ARGS = {"terminal": "command", "execute_code": "code"}` | `handler.py:1321` |
| D 判定实现 | `_guard_gateway_cmd`：取参数 → `_join_line_continuations` → `search` → 命中 block | `handler.py:1393-1419` |
| 守卫轮询 | `GUARDS = [D, C, F, E, G, A, B]`，`on_pre_tool_call` 命中即返 | `handler.py:1501-1509` |
| E 正则 | `_GATEWAY_OP_APPROVE_RE`：`\bgateway\b.*\b(start\|restart\|run\|install\|stop)\b` 或反序，`IGNORECASE\|DOTALL` | `handler.py:1342-1346` |
| E 实现 | `_guard_gateway_op_approval` 返回 `approve` + `rule_key=f"write_guard:gateway_op:{tool}"` | `handler.py:1422-1445` |
| 续行粘连载具已存在 | `_join_line_continuations`：引号感知，反斜杠+LF/CRLF 粘连，单双引号内不处理 | `handler.py:923-959` |
| 测试框架 | `_call(tool, args)` → `handler.on_pre_tool_call(tool, args)`；`_is_block/_is_approve/_rec` | `test_handler.py:143 / 110 / 114 / 102` |
| 修复前基线 | `python test_handler.py` → `ALL PASS (29 scan + 4 hook + 442 new)`，退出 0 | 本 Agent 2026-09-29 11:1x 实跑 |
| 静态检查 | `pyright 1.1.409`（`C:\Users\guwh\.local\bin\pyright`） | 同上 |

**误拦对象**：`cp "D:/myagent/.hermes/skills/deployment/gateway-restart/SKILL.md" "….bak"` —— 路径内 `.hermes/` + `gateway-restart/` 在同一命令段内按序满足 D 正则三个字样（`/`、`-`、`.` 均为非词字符，`\b` 全部成立）。

---

## 1. 设计目标与非目标

**目标**（对应 FR-01~FR-09）
1. 路径字面量内的三字样粘连不再被 D block（D 自身处置 `None`），链路结果落 E 的 `approve`。
2. 9 条既有 block 语义一条不减（AC-03），非 block 边界用例（AC-04）与固定文案（AC-05）保持。
3. FR-09 夹缝形态（`grep -r 'hermes/gateway/restart' docs/`）必须仍 block。
4. 双路径 token 分散形态维持 block（§7 第 3 条已知接受边界）。

**非目标**（需求已明确划出，本文不碰）
- 不改守卫 E 的正则与轮询语义（FR-06 注、§8）。
- 不改 `GUARDS` 轮询顺序（FR-05 / TC-EF-04）。
- 不改固定文案（FR-07 / NFR-04）。
- 不部署、不重启（红线 2 / NFR-03 / NFR-07）。
- 不做「纯放行」——需求已收窄：降级形态链路结果必须为 `approve`（FR-06 / AC-09）。

---

## 2. Alternatives（4 个方案）

### 方案 A：正则加负向断言（路径上下文排除）

在 D 正则中为 `hermes` 增加「前导字符不是路径分隔符」的约束，例如把 `\bhermes\b` 收紧为 `(?<![./\\])hermes\b`，或在字样间插入「至少含一个空白或引号边界」的断言。

- 原理：利用「CLI 直写形态的字样间必有空白分词」与「路径形态的字样间只有路径字符」的字面差异。
- **致命缺陷（实测推理）**：`grep -r 'hermes gateway restart' docs/`（TC-D-10）字样间同样是空白，`(?<![./\\])` 拦不住它；而 `cp "D:/a/.hermes/x gateway-restart/y"`（目录名含空格的路径）字样间也有空白——**空白不是判别维度**。该方案无法同时满足 FR-01 与 FR-04/FR-09。
- 优点：改动面最小（一行正则）。
- 结论：**否决**。判别维度不成立（需求 FR-01 补充口径已明确「不以有无空白一概而论」）。

### 方案 B：命令位置识别（command-position token 判定）

先按 shell 语义把命令切分为「命令位置 token + 参数 token」，只有当 `hermes`（或完整路径 exe）位于命令位置、且 `gateway`+动词是其后独立参数时才 block。

- 原理：直接对齐 D 的设计原意（`handler.py:1394-1400` docstring「拦的是 `hermes gateway restart|run|start` CLI 直写」）。
- **致命缺陷**：`execute_code` 面（AC-13）里 code 文本是 Python/字符串字面量，形态为 `terminal('cp "D:/…/gateway-restart/SKILL.md" "….bak"')`——此处「命令位置 token」是 `terminal` 之后的一层嵌套，**需要完整 shell+Python 词法分析**才能定位第二层命令位置；一旦简化，AC-13 必挂。同时对 `cat <<'EOF'`、变量拼接、管道等未登记形态无判别力。
- 优点：语义最贴近 docstring；对 TC-D-05/TC-D-10 天然区分。
- 结论：**否决**（作为唯一方案）。判别所需解析深度远超本守卫「防呆层非防恶意」的定位（`handler.py:1399-1400` 已声明变量拼接/base64 为接受边界），引入 shell/Python 双词法分析的复杂度与维护成本不合理。

### 方案 C：路径字面量先摘除再匹配（预处理屏蔽）

在匹配前用引号感知扫描，把「明显是路径 token 的引号字符串」从命令文本中摘除（或替换为等长空白），再跑**原封不动的** D 正则。

- 原理：既然 D 的本意是拦 CLI 直写，那就在匹配前把路径字面量这个「非命令语境」从文本中消音。
- **致命缺陷**：判别「是不是路径 token」仍需一套规则，而 FR-09 要求的正是「`grep 'hermes/gateway/restart'` 不是路径 token（是检索词）」。若路径识别规则写成「含 `/` 或 `\` 即视为路径」→ FR-09 被误放行，违反 AC-12；若写成「必须以盘符/`.`/`/`/`~` 开头」→ FR-01 正例 `D:/…/gateway-restart/SKILL.md` 恰好满足，但 FR-03 的相对子路径形态 `cp gateway-restart/SKILL.md gateway-restart/SKILL.md.bak` 里的 `gateway-restart/SKILL.md` 是**相对路径**（无盘符前缀），识别规则不闭合，会把 FR-03 重新推入「匹配不到 hermes 但 E 命中」的混淆区；且摘除会改变后续正则的字符位置与 `\b` 边界语义，`search` 匹配结果不可复核。
- 优点：原正则零改动，纯增量前置层。
- 结论：**否决**。识别规则不闭合（绝对/相对两套形态）+ 文本改写破坏可复核性。

### 方案 D：判定「三字样是否全部粘连于同一路径 token」（**选中**）

在 D 的既有正则命中之后、`return block` 之前，追加一次**豁免判定**：若本次命中的 `hermes`→`gateway`→`动词` 三段全部落在**同一个 shell token**（引号感知切分）内部，则该命中是路径字面量粘连，判为「非 CLI 直写」→ D 返 `None`，交由 E 接管。

- 原理：需求 FR-01 的判别本质是「token 所处位置」而非「字符形态」——CLI 直写里 `hermes`、`gateway`、`restart` 是**三个独立 token**；路径误拦里三者是**同一个 token**。这条差异在 token 层可判，且不依赖空白、不依赖命令词表。
- 优点：
  - D 的既有正则**一行不改**（TC-D-01~13 的匹配能力零变动），新增判定只在「已命中」之后做减法，**不可能削弱既有 block 语义**（AC-03 天然满足）。
  - 判别维度与需求的 FR-01 / FR-09 / §7 第 3 条一一对应：同 token 粘连 → 豁免；跨 token（TC-D-05、TC-D-10/FR-09、§7 第 3 条）→ 不豁免。
  - 不需要命令词表、不需要 shell 词法、不改 E、不改轮询。
- 缺点：需要引号感知的 token 切分函数（约 15-25 行）；判定为「减法」，需确认不存在「恶意形态恰好三段同 token」的旁路（见 §4 风险 R1）。

---

## 3. 选中方案：精确设计

### 3.1 新增工具函数 `_split_shell_tokens(text)`

用途：把命令文本切成 token 序列，**引号感知**——单/双引号内的空白不产生分隔。

复用 `_join_line_continuations`（`handler.py:923`）已有的引号态约定（`SQ = chr(39)` / `DQ = chr(34)`），保持工程内同源一致。

```python
def _split_shell_tokens(text):
    """按 shell 语义切 token：引号外空白分隔，引号内空白不分隔。

    与 _join_line_continuations 同源引号态约定（单引号内字面、双引号内字面）。
    未配对引号按「到段尾为止」处理（不抛异常，fail-closed：无法归一的形态
    交由上层按非豁免处理）。返回 token 字符下标区间列表 [(start, end), ...]。
    """
    NL, CR, SQ, DQ = chr(10), chr(13), chr(39), chr(34)
    spans, i, n, quote, start = [], 0, len(text), None, None
    while i < n:
        ch = text[i]
        if quote is not None:
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch in (SQ, DQ):
            quote = ch
            if start is None:
                start = i
            i += 1
            continue
        if ch in " \t" + NL + CR:          # 空白：token 边界
            if start is not None:
                spans.append((start, i))
                start = None
            i += 1
            continue
        if start is None:
            start = i
        i += 1
    if start is not None:
        spans.append((start, n))
    return spans
```

**设计说明**
- 切分结果**只用于判定三段是否同 token**，不参与任何路径解析、不做命令词表判断。
- 引号本身包含在所属 token 的区间内（`start` 记在引号之前），因此「`"…SKILL.md"`」整体是一个 token，`hermes` 落在这个 token 的区间内 → 判定为「同 token 粘连」。
- 不配对引号：按「到文本尾」吞为一个 token → 三段大概率落在同一 token → 会被判为豁免。**这是 fail-open 方向的风险点**，处理方式见 §3.3 的 `_is_path_literal_bonded` 附加条件与 §4 R2。

### 3.2 豁免判定 `_is_path_literal_bonded(text, spans, m)`

```python
def _is_path_literal_bonded(text, spans, m):
    """D 正则命中是否为「三字样粘连于同一 token 内部」的路径字面量形态。

    True  → 路径字面量粘连（非 CLI 直写）→ D 不 block，交 E 审批
    False → 跨 token / 独立参数位置（CLI 直写或提及）→ 维持 block
    """
    lo, hi = m.start(), m.end()
    for start, end in spans:
        if start <= lo and hi <= end:          # 整个命中落在同一个 token 内
            tok = text[start:end]
            # 附加条件：该 token 必须是「像路径的 token」——含路径分隔符
            # 或以盘符/点开头。纯词拼接（如 grep 'hermes gateway restart'
            # 的检索词）不满足 → 不豁免，维持 block（FR-09 / AC-12）。
            if "/" in tok or "\\" in tok:
                return True
            return False
    return False                              # 命中跨 token → 不豁免
```

**为什么需要「附加条件」而不是「同 token 即豁免」**
FR-09（`grep -r 'hermes/gateway/restart' docs/`）三字样**也全部落在同一个引号 token 内**，仅凭「同 token」会误放行，违反 AC-12。加「token 含路径分隔符」后：
- `grep -r 'hermes/gateway/restart' docs/` 的检索词含 `/` → 仍会被豁免 ✗ **不成立**，需再收紧。

**修正后的附加条件（两轴判定，确定性、不靠词表）**

| 判据 | 条件 | 命中结果 |
|---|---|---|
| 轴 1：同 token 粘连 | `start <= lo and hi <= end` | 不满足 → 不豁免 |
| 轴 2：token 是路径字面量 | token **首字符为路径起点**（盘符 `X:`、`/`、`\`、`~`、`.`）**或** token 内不含空白 | 满足 → 豁免 |

据此，FR-09 的检索词 `'hermes/gateway/restart'`：token 内不含空白 **但首字符是 `h`**（`hermes`）——它以 `hermes` 开头，既不是盘符也不是 `.`/`/`/`\`/`~`，判为**非路径字面量 → 维持 block** ✓（AC-12 满足）。
FR-01 正例 `"D:/myagent/.hermes/skills/deployment/gateway-restart/SKILL.md"`：首字符 `"` 后的首个实质字符是 `D`（盘符）→ 路径字面量 → 豁免 ✓。

**最终判定函数（以此为准，覆盖上面的两轴）**：

```python
_PATH_START_RE = re.compile(r'^[A-Za-z]:[\\/]|^[\\/]|^~[\\/]|^[.]')   # 去引号后判首

def _looks_like_path_token(tok):
    stripped = tok.strip(chr(39) + chr(34))          # 去首尾引号
    return bool(_PATH_START_RE.match(stripped))
```

> 说明：`.` 开头（`./`、`../`、`.hermes/`）一并视为路径起点，覆盖相对子路径形态（FR-03）。
> 反例校准：`grep -r 'hermes gateway restart' docs/` 的 token 去引号后为 `hermes gateway restart`，首字符 `h` → 非路径 → block ✓（TC-D-10）。
> 反例校准：TC-D-05 `D:/proj/venv/Scripts/hermes.exe gateway start` 中，`hermes.exe` 与 `gateway`、`start` 分属**三个不同 token**（空白分隔）→ 轴 1 不满足 → block ✓。
> 反例校准：§7 第 3 条双路径分散形态 `cp "D:/a/.hermes/x.md" "D:/b/gateway-restart/y.md"`：`hermes` 在 token A、`gateway`+`restart` 在 token B → 跨 token → block ✓。

### 3.3 接入点与判定顺序

改造范围**仅 `_guard_gateway_cmd`（`handler.py:1393-1419`）**，在既有 `search` 命中之后、`return block` 之前插入豁免分支；正则、扫描面、文案、轮询全部不动：

```python
    text = _join_line_continuations(text)   # 位置不变
    m = _GATEWAY_BANNED_RE.search(text)
    if not m:
        return None
    if _is_path_literal_bonded(text, _split_shell_tokens(text), m):
        logger.warning(
            "write-guard: 放行 %s（task=%s）— 判定为路径字面量粘连（非 CLI 直写），"
            "交守卫 E 审批", tool_name, task_id,
        )
        return None                          # D 自身处置 None → 轮询继续 → E 返回 approve
    logger.warning(... 原样 ...)            # 原拦截日志保留
    return {"action": "block", "message": _GATEWAY_BANNED_MESSAGE}
```

**降级链路论证（FR-06 / AC-09 的确定性来源）**
D 返 `None` 后轮询顺序 `[D, C, F, E, G, A, B]`：
- C（临时目录拦截）不命中——FR-02/FR-03 形态不含 `/tmp`、`$TMPDIR`、`/Temp/`；
- F（`py_compile` 禁令）不命中——形态不含 `py_compile`；
- E 必命中——E 正则 `\bgateway\b.*\b(start|restart|run|install|stop)\b`（DOTALL、任意顺序任意间隔），路径字面量中 `gateway` 与 `restart` 必然成对出现（豁免的前提就是三字样同在），故 E 必返 `approve` + `rule_key = write_guard:gateway_op:<tool>`。
- 因此链路结果 **结构性必为 `approve`**，不存在 `None` 空真（呼应需求 M2 修订）。

### 3.4 逐形态验证表（AC 逐条对应）

| 编号 | 形态 | 轴1 同 token | token 去引号后首字符 | 判定 | 对应 AC |
|---|---|---|---|---|---|
| AC-01 | `cp "D:/myagent/.hermes/skills/deployment/gateway-restart/SKILL.md" "….bak"` | ✓（三段同在第 1 个 token） | `D`（盘符） | 豁免 → E approve | AC-01 ✓ |
| AC-02 | `cd "D:/myagent/.hermes/skills/deployment"; cp gateway-restart/SKILL.md gateway-restart/SKILL.md.bak` | D 正则本不跨 `;` 命中（两段字样分离）→ 原已放行 | — | 维持放行 → E approve | AC-02 ✓（回归保护） |
| AC-03 | TC-D-01/02/03 `hermes gateway restart\|run\|start` | ✗ 三 token | — | block | AC-03 ✓ |
| AC-03 | TC-D-04 `hermes -p dev gateway restart` | ✗ | — | block | AC-03 ✓ |
| AC-03 | TC-D-05 `D:/proj/venv/Scripts/hermes.exe gateway start` | ✗ 三 token | — | block | AC-03 ✓ |
| AC-03 | TC-D-06 `HERMES Gateway RESTART` | ✗ | — | block | AC-03 ✓ |
| AC-03/AC-12 | TC-D-10 `grep -r 'hermes gateway restart' docs/` | ✓ 但首字符 `h` 非路径起点 | 不豁免 | block | AC-03 ✓ |
| AC-12 | `grep -r 'hermes/gateway/restart' docs/`（FR-09） | ✓ 但首字符 `h` | 不豁免 | block | AC-12 ✓ |
| AC-03 | TC-D-11 `echo hello; hermes gateway restart` | ✗ | — | block | AC-03 ✓ |
| AC-03 | TC-D-12 `execute_code` code 内嵌 `terminal('hermes gateway restart')` | ✗ | — | block | AC-03 ✓（反向保护） |
| AC-13 | `execute_code` code 内嵌 FR-02 同一路径字面量（如 `terminal('cp "D:/…/gateway-restart/SKILL.md" "….bak"')`） | ✓ 路径 token 内三段同在 | `D`（盘符） | 豁免 → E approve（`rule_key=…:execute_code`） | AC-13 ✓ |
| §7.3 | `cp "D:/a/.hermes/x.md" "D:/b/gateway-restart/y.md"`（双路径分散） | ✗ 跨 token | — | block | 已知接受边界 ✓ |
| AC-04 | TC-D-07 `hermes gateway status` | 正则不命中（status 非三动词） | — | 放行 | AC-04 ✓ |
| AC-04 | TC-D-08 `hermes gateway stop` | 正则不命中 | — | E approve | AC-04 ✓ |
| AC-04 | TC-D-09 `hermes gateway --help` | 正则不命中 | — | 放行 | AC-04 ✓ |
| AC-04 | TC-D-14 `read_file` 路径含禁令字样 | D 不扫该工具 | — | 放行 | AC-04 ✓ |
| AC-04 | TC-EF-04 D 优先于 E | 轮询顺序不变 | — | block | AC-04 ✓ |
| AC-05 | TC-D-13 消息 = 固定文案 | 文案常量未改 | — | block + 原文 | AC-05 ✓ |

---

## 4. Trade-offs / Risks

| 编号 | 风险 | 分析 | 处置 |
|---|---|---|---|
| **R1** | **绕行面变化**：修复后，三字样同在单一路径 token 的命令不再 block，降级为 E 审批。理论上存在「把 `hermes gateway restart` 三个词塞进一个引号路径里骗过 D」的形态 | 该形态的链路结果仍是 **E 的 approve**（E 为 DOTALL 任意间隔，必命中），不是静默放行；且 D 定位是**防呆层非防恶意**（`handler.py:1399-1400` 明确声明变量拼接/base64 为接受边界）。**不是新增绕行面**：现状下 D 本来就能被一个 `;` 平凡绕过（需求 §2.3 实证） | 接受。降级 ≠ 放行（NFR-05 强制可观测处置）；残余恶意面属需求已声明的接受边界 |
| **R2** | **不配对引号 fail-open**：`_split_shell_tokens` 对未配对引号按「吞到文本尾」处理，理论上 `cp "xxx hermes gateway restart` 这种畸形输入的三段会落进同一 token，若再叠加路径起点特征可能被判豁免 | 需叠加 `_looks_like_path_token` 才豁免；畸形引号命令在 shell 层本身就无法正常执行，实际不可达 | 保留 fail-closed 倾向：**豁免判定要求「同 token」+「token 像路径」双条件同时成立**（§3.2）；两条件任一不满足即维持 block |
| **R3** | **正则性能 / 灾难性回溯**：新增 token 切分是否引入回溯风险 | D 正则 `[^\n;&|]*?` 是线性惰性量词，无嵌套量词，本身无灾难性回溯。新增 `_split_shell_tokens` 是**单趟 O(n) 字符扫描、无回溯**（纯状态机）；`_is_path_literal_bonded` 是**一次线性扫描 token 列表** | 无需处理。列为 NFR 验证项：实现后对长命令（>10KB）做一次耗时观测 |
| **R4** | **误伤未清零**：FR-01 的判别依赖「同 token」，存在同 token 但非路径的误豁免（如 `echo "hermes/gateway/restart"` —— 首字符 `h` → 判为非路径 → 维持 block ✓；但 `echo "./hermes/gateway/restart"` → 首字符 `.` → 豁免 → E approve） | 该形态是**提到 CLI 字样的文本内容**而非路径操作，E 仍会 approve（不静默） | 接受并在交付汇报中明示：E 兜底，不产生静默放行 |
| **R5** | **与 E 的职责边界模糊化**：D 主动「让路」给 E，可能被误读为 D 不再兜底 | D 的正则与匹配能力未减（仍负责跨 token 的 CLI 直写与提及），减少的只是「路径 token 内粘连」这一类 | 在 handler 注释中写清：D 命中判定新增豁免分支，命中后按路径字面量归类、交 E 审批 |
| **R6** | **回归面**：新增分支可能误伤既有 `run_exception_isolation` / `run_scheduler` 等隔离用例 | 隔离用例验证「守卫抛异常→按未命中处理」，新增分支在 try 内且不抛异常 | 实现后必须跑**全量** `test_handler.py`（NFR-01 / AC-06），不得只跑守卫 D 子集 |
| **R7** | **pyright 严格性**：新增函数需类型标注兼容现有风格（`handler.py` 大量使用无标注风格 + 部分 `Literal`） | 参照 `_join_line_continuations`（`handler.py:923-959`）的现有风格即可 | AC-07 硬门禁：`pyright handler.py test_handler.py` 0 errors |
| **R8** | **§7 第 3 条双路径分散形态仍 block** | 需求已显式定性为已知接受边界（防呆层宁可保守），且规避成本低（`;` 分段即可） | 不修；在交付汇报中明示未修 |
| **R9** | **未配对引号 + 路径起点**叠加（`.` 开头）可能把 `--` 参数、`.env` 类文件操作误判 | `.env` 不含三字样，不触发 D，判定只在**已命中 D 正则**后进行 | 判定仅在已命中后生效，不扩大匹配面（与方案 A 的根本区别） |

**兼容性与不变量**
- 正则不变：`IGNORECASE` 保留（TC-D-06 大小写混写）。
- `DOTALL` 不涉及：D 正则无 `.` 通配，段内无换行约束靠 `[^\n;&|]`；E 的 DOTALL 语义不变。
- 扫描面不变：`_GATEWAY_SCAN_ARGS` 不动，`terminal`/`execute_code` 双面同一判定（AC-13 要求两面同时生效）。
- 轮询不变：`GUARDS` 顺序、`on_pre_tool_call` 命中即返语义不动（AC-04 / TC-EF-04）。

---

## 5. 测试设计

编号延续既有 `TC-D-15` 起（既有为 TC-D-01~14，见 `test_handler.py:459-500`）。断言口径一律**链路结果写死期望**，禁止「若为 approve 则…」条件写法（需求 M2 修订 / NFR-05）。

| 新用例 | 输入 | 期望（链路结果） | 对应 AC | 性质 |
|---|---|---|---|---|
| TC-D-15 | `cp "D:/myagent/.hermes/skills/deployment/gateway-restart/SKILL.md" "D:/myagent/.hermes/skills/deployment/gateway-restart/SKILL.md.bak"` | `approve` + `rule_key == write_guard:gateway_op:terminal` | AC-01 | 正向（本次误拦命令） |
| TC-D-16 | `cd "D:/myagent/.hermes/skills/deployment"; cp gateway-restart/SKILL.md gateway-restart/SKILL.md.bak` | `approve` + `rule_key == write_guard:gateway_op:terminal` | AC-02 | 回归保护 |
| TC-D-17 | `grep -r 'hermes/gateway/restart' docs/` | `block` + `message == _GATEWAY_BANNED_MESSAGE` | AC-12 | 反向（FR-09 夹缝） |
| TC-D-18 | `execute_code`，code 内嵌 FR-02 同一路径字面量 | `approve` + `rule_key == write_guard:gateway_op:execute_code` | AC-13 | execute_code 面正向 |
| TC-D-19 | `execute_code`，code 内嵌 `terminal('hermes gateway restart')` | `block` | AC-03 | execute_code 面反向（TC-D-12 保持） |
| TC-D-20 | 双路径分散：`cp "D:/a/.hermes/x.md" "D:/b/gateway-restart/y.md"` | `block` | §7 第 3 条 | 已知边界锁定 |
| TC-D-21 | 单元级：`_split_shell_tokens` 对 `a "b c" d` → 3 个 token；对 `a "b c d` → 2 个（不配对吞到尾） | 直接断言函数返回的 token 数与区间 | — | 工具函数自测 |
| TC-D-22 | 单元级：`_is_path_literal_bonded` 对 §3.4 表中每一行输入返回预期布尔 | 逐行断言 | — | 判定逻辑穷举 |
| TC-D-23 | 性能观测：对 >10KB 命令文本调用 `_guard_gateway_cmd` 计时 | 无异常、耗时量级合理 | NFR（§4 R3） | 性能护栏 |

**必须跑全量的回归保护清单**：TC-D-01~14（既有全部）、TC-EF-01~04、`run_exception_isolation`、`run_scheduler`、`run_messages`、`run_x_invariants`（防止新增分支破坏异常隔离与不变量）。

**验证命令序列**（实现阶段执行，NFR-01 / NFR-02）
```bash
cd D:/myagent/workspace/project/hermes-plugins/plugins/write-guard
python test_handler.py                                  # 期望：ALL PASS，退出 0
pyright handler.py test_handler.py                        # 期望：0 errors
cmp handler.py D:/myagent/.hermes/plugins/write-guard/handler.py   # 期望：不同（开发副本已改）；生产目录应与本次修复前一致 → 见 AC-08 的正确校验方式
```
> AC-08 的正确校验方式：**不**用 `cmp` 开发副本 vs 生产副本（本来就应不同）；应校验**生产目录文件与修复前快照一致**（本次不部署即不变），由主 Agent 在实现完成后独立复核。

---

## 6. 实现步骤（交实现子智能体）

1. 备份：在开发副本目录内 `cp handler.py handler.py.bak.<时间戳>`（同目录、留时间戳，不复用旧 .bak）。
2. 新增常量 `_PATH_START_RE`（置于 `_GATEWAY_BANNED_RE` 附近，`handler.py:1326` 上方或下方均可，保持可读分组）。
3. 新增函数 `_split_shell_tokens(text)`（建议紧邻 `_join_line_continuations`（`handler.py:923`）之后，引号态约定同源）。
4. 新增函数 `_is_path_literal_bonded(text, spans, m)` + `_looks_like_path_token(tok)`。
5. 改造 `_guard_gateway_cmd`（`handler.py:1393-1419`）：在 `if not m: return None` 之后、`return block` 之前插入豁免分支 + 放行日志；**其余行不动**。
6. 更新 `_guard_gateway_cmd` 的 docstring：写明「路径字面量粘连形态不 block，交守卫 E 审批」。
7. 测试：在 `test_handler.py` 的 `run_gateway_cmd()` 内追加 TC-D-15~TC-D-20（与既有 TC-D-* 同区，注释风格对齐）；TC-D-21~23 作为工具函数级用例，可放入既有 `_rec` 机制（若既有框架无函数级用例区，则并入 `run_gateway_cmd()` 末尾并在用例名中标注「单元级」）。
8. 验证：跑全量 `python test_handler.py`（AC-06）+ `pyright handler.py test_handler.py`（AC-07）。
9. 自检：确认未触碰生产目录、无 git 操作、未跑 `py_compile`/`ty`（AC-08 / AC-10 / 红线 2-4）。

**禁止项（交实现子智能体时原文重申）**
- 禁止改 `handler.py` 中 D 正则 `_GATEWAY_BANNED_RE` 本身、文案常量、扫描面常量、`GUARDS` 顺序、守卫 E/F/G/C/A/B 任何代码。
- 禁止改生产目录 `D:\myagent\.hermes\plugins\write-guard\` 下任何文件。
- 禁止 git commit/push；禁止 `py_compile` 与 `ty`。
- 禁止顺手重构：只做 §6 第 2-6 步的增量。

---

## 7. 交付与生效（AC-11）

- 本次只改**开发副本**；生产副本 `D:\myagent\.hermes\plugins\write-guard\handler.py` **保持字节不变**（NFR-03 / AC-08）。
- 部署（复制 handler.py 到生产目录）需用户**单独授权**（红线 2），本任务不执行。
- 插件改动需**重启会话/gateway 才热加载**（NFR-07）；本次不重启，**gateway 保持停止是用户明确要求** → **当前生产行为未变化**：守卫 D 仍会对路径字面量误拦，直到部署并重启。
- 交付汇报必须写明上述三条（AC-11）。

---

## 8. 附：选中方案的一句话总结

> D 正则命中之后加一次**引号感知的 token 区间判定**：若 `hermes`→`gateway`→`动词` 三段完整落在**同一个、且去引号后以路径起点（盘符/`/`/`\`/`~`/`.`）开头的 token** 内，判为路径字面量粘连 → D 返 `None` → 轮询至 E → 用户收到审批卡；其余一切形态（跨 token 的 CLI 直写、grep 提及、完整路径 exe + 独立参数、双路径分散）维持原 block 行为，固定文案与轮询顺序零改动。
