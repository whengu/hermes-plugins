"""write-guard · 判定链：terminal 分段与 cd 跟踪、execute_code 写形态启发式、写处置分流。"""
from __future__ import annotations

import logging
import os
import re

from .paths import (
    _CONFIG_APPROVE_TEMPLATE,
    _RULES_HERMES_MD_NORM,
    _SEP,
    _WIDEBLOCK_APPROVE_TEMPLATE,
    _approve_result,
    _config_block_result,
    _expand_env,
    _hermes_home,
    _is_guard_dir_target,
    _is_protected_config,
    _normalize_path,
    _protect_view_norm,
)
from .patterns import (
    LOGGER_NAME,
    _BARE_CARRIER_RE,
    _CD_PREFIX_RE,
    _COPY_CMDS,
    _COPY_T_QUOTED_RE,
    _COPY_T_TAIL_RE,
    _EMBED_SHELL_RE,
    _ENV_REF_RE,
    _GLUED_O_RE,
    _GLUED_T_RE,
    _MOVE_CMDS,
    _NEST_DEPTH_LIMIT,
    _OPEN_WAX_RE,
    _OPEN_WRITE_RE,
    _OS_OPEN_RE,
    _OS_SYSTEM_RE,
    _OS_WRITE_FLAGS,
    _OUTPUT_FLAG_EQ_RE,
    _PATH_OPEN_RE,
    _PATH_TOKEN_RE,
    _PATH_WRITE_RE,
    _PS_GLUED_NAMED_RES,
    _PS_TAIL_ANCHOR_RES,
    _SHUTIL_COPY_RE,
    _STR_LIT_RE,
    _SUBPROC_CALL_RE,
    _SUBPROC_FUNCS,
    _SUBPROC_IMPORTED_RE,
    _TARGET_DIR_EQ_RE,
    _TOOL_CALL_PATH_RE,
)
from .shellsyntax import (
    _command_word,
    _join_line_continuations,
    _pair_unquote,
    _split_shell,
    _strip_wrapper_prefix,
)
from .write_matrix import (
    _move_landing_candidate,
    _move_t_landing_candidates,
    _move_t_target_starts,
    _terminal_position_is_write,
)

logger = logging.getLogger(LOGGER_NAME)

def _judge_terminal(command, tool_name, depth=0, base_cwd=None):
    """terminal 写命令判定（DR-09 / 3.2.2）：先按管道分段（LOW-1）、段内再按
    （&& / ;）分段 + cd 链静态跟踪。管道两侧环境独立（设计 3.2.2：管道左侧
    cd 运行在子进程，不跨管道传播），cd 只在其所在管道段内生效；cd 目标无法
    静态解析（残留环境变量引用等）→ 整条命令立即放行（Q-03，LOW-2）。"""
    if not isinstance(command, str) or not command.strip():
        return None
    cwd = base_cwd or os.getcwd()
    # R-1：引号感知分段（取代裸 re.split——引号内的 ; 与 | 不是分隔符）；
    # LOW-1 语义保持：先管道级、cd 不跨管道传播
    # M-3：管道级只切单 `|`——`||` 是链分隔符（同 shell、cwd 延续），交给下面的
    # 链级分段；旧实现把 `||` 也在管道级切开，`cd X || true; echo > config.yaml`
    # 的右侧会拿到原始 cwd（cd 链断裂=确定性漏拦）。_split_shell 对单 `|` 的
    # `||` 保护在字符级完成，无需改分段集。
    # NL（round6 sa-0 D 卷实锤）：换行=shell 命令分隔符，此前分段集不含换行，
    # ls+换行+cp evil <guard> 整段不命中=反缴械旁路。修法（复审侧 r6_d 仿真
    # 验证）：反斜杠+换行=续行，引号感知状态机删字符直接相接（round8 F-7-1 重写，禁盲 replace）；再按换行分段（引号内换行由
    # _split_shell 引号感知保持不切——heredoc/引号负例/既有链零回潮）。
    command = _join_line_continuations(command)  # F-7-1（round8）引号感知粘连
    for pipe_seg in _split_shell(command, ("|",)):
        pipe_seg = pipe_seg.strip()
        if not pipe_seg:
            continue
        pipe_cwd = cwd                       # 管道两侧独立：cd 不跨管道传播
        # S-3（round9 fix-009）：追加单 &（cmd 链式分隔；&&/|| 已按长度降序先行消费，
        # _split_shell 引号感知——URL 内 & 不误切）
        for seg in _split_shell(pipe_seg, ("&&", "||", ";", "\n", "\r", "&")):
            seg = seg.strip()
            if not seg:
                continue
            m = _CD_PREFIX_RE.match(seg)
            if m:
                target = m.group(1).strip().strip('"').strip("'")
                # LOW-2：cd 目标展开后仍残留环境变量引用形态（如 $VAR 未定义）
                # → 无法静态解析 → 按设计语义（DR-09 / Q-03）整条命令立即放行，
                # 不污染后续段判定（不得拼接进 cwd 继续判定）
                if _ENV_REF_RE.search(_expand_env(target)):
                    return None
                new_cwd = _normalize_path(target, base=pipe_cwd)
                if new_cwd is None:
                    return None              # cd 目标无法静态解析 → 放行（Q-03）
                pipe_cwd = new_cwd
                continue
            hit = _judge_terminal_segment(seg, pipe_cwd, tool_name, depth)
            if hit is not None:
                return hit
    return None
def _config_write_disposition(tool_name, cmd_word, raw, norm, wide_landing=False):
    """A 项配置写处置（用户决策 2026-09-21）：
    - 复制类命令（cp/copy/install 目标 / shutil.copy 目标）写配置 → approve（弹卡）
      —— 用户明确：cp 是改配置文件的方法，保留审批通道；
    - 其他一切写配置方法（echo >/tee/sed -i/curl -o/execute_code open('w')
      等）→ block（直接截断，必须走 safe-config-modify skill 流程）。
    R16：词表并 _MOVE_CMDS——别名形 `mv x ~/.hermes/config.yaml` 目标覆写=内容替换
    语义（等同 cp）走 approve；绝对形 mv 收集/判定维持既有（改名红线零触碰）。
    R17（纯文案分流，行为零变化）：wide_landing=落位为目录/宽拦收集形（is_dir_target
    信号，判定链既有值）→ 审批消息用落位模板；清单内配置文件维持配置模板。
    规则源例外（用户需求）：norm 精确等于规则源（_RULES_HERMES_MD_NORM）时一切
    写形态（echo >/tee/sed -i 等非复制类在内）统一 approve，不走下方 block——
    授权修订必须能经审批放行；cp/mv 落点原本即 approve，本例外仅把非复制类
    写形态对齐到同一处置，模板沿用配置审批模板、rule_key 沿用 config 体系。
    """
    if norm == _RULES_HERMES_MD_NORM \
            or norm + _SEP + ".hermes.md" == _RULES_HERMES_MD_NORM:
        # 后者=规则源目录落位形（norm 为 rules 目录）：前端已门控候选精确等于
        # 规则源才进本分流；此处沿用配置模板（宽拦落位模板的「.hermes 内」表述
        # 对 rules 目录不适用），rule_key 仍以落位目标 norm 为粒度（既有 WG2 口径）。
        logger.warning("write-guard: 拦截 %s — 写入规则源 %s（转人工审批）",
                       tool_name, norm)
        return _approve_result(tool_name, raw, norm)
    if cmd_word in _COPY_CMDS + _MOVE_CMDS:
        logger.warning("write-guard: 拦截 %s — 写受保护配置 %s（复制/移动目标，转人工审批）",
                       tool_name, norm)
        return _approve_result(
            tool_name, raw, norm,
            _WIDEBLOCK_APPROVE_TEMPLATE if wide_landing else _CONFIG_APPROVE_TEMPLATE)
    # L-4：非复制类写配置（echo >/tee/sed -i/curl -o/open('w') 等）→ block，同样留痕
    logger.warning("write-guard: 拦截 %s — 写受保护配置 %s（非复制类写形态，直接阻止）",
                   tool_name, norm)
    return _config_block_result(tool_name, raw, norm)
def _judge_terminal_segment(seg: str, cwd: str, tool_name: str, depth=0):
    """对单个命令段判定：先按内嵌脚本写调用（3.2.2 矩阵末行）扫描，
    再枚举受保护路径 token 按写语义矩阵判定。"""
    hit = _judge_execute_code(seg, tool_name, base=cwd, depth=depth)
    if hit is not None:
        return hit
    # M-1：内嵌 shell 载体段（bash -c "…" / pwsh -Command "…" / cmd /c "…"）——
    # 引号体是完整 shell 命令，递归按 terminal 链判定（深度上限防互爆）。
    # F-9-2（round10）：匹配对象改用 wrapper 剔除链输出的剩余文本（单点改在
    # 载体识别入口；无 wrapper 前导时 _strip_wrapper_prefix 原样返回，零行为差）。
    if depth < _NEST_DEPTH_LIMIT:
        carrier_seg = _strip_wrapper_prefix(seg)
        em = _EMBED_SHELL_RE.search(carrier_seg)
        if em is not None:
            hit = _judge_terminal(em.group("body"), tool_name,
                                  depth=depth + 1, base_cwd=cwd)
            if hit is not None:
                return hit
        # S-5（round9 fix-009）：载体裸形剥词递归——cmd /c copy … 无引号体时，
        # 剥载体词与开关位，剩余文本 depth+1 复用同一 terminal 链判定。
        bm = _BARE_CARRIER_RE.match(carrier_seg)
        if bm is not None and bm.group("rest").strip() and _EMBED_SHELL_RE.search(carrier_seg) is None:
            hit = _judge_terminal(bm.group("rest"), tool_name,
                                  depth=depth + 1, base_cwd=cwd)
            if hit is not None:
                return hit
    protected = []
    # H-2 补点：move 族的"末位目标 token 起点"每段只算一次（旧接法在逐 token 循环里
    # 重扫 _PATH_TOKEN_RE 会退化成 O(n^2)——与 finding-guardA-quadratic 同根）。
    _move_last_start = None
    # WG-NEW-2：`mv -t <dir> src…` 的 -t 绑定目标 token 起点集合（同一段只扫一次）。
    # 只有**生效目标**才进收集支：GNU coreutils 对重复 -t 直接报错（multiple target
    # directories specified，零写入），本实现按**最后一个** -t 保守判定——只可能多弹
    # 卡，不会漏判；同时避免「多 -t 段 × 全量重扫」退化成 O(n^2)（finding-guardA-quadratic 同根）。
    _move_t_starts = set()
    _move_t_last = None
    _ptoks_all = []
    if _command_word(seg) in _MOVE_CMDS:
        _ptoks_all = list(_PATH_TOKEN_RE.finditer(seg))
        if _ptoks_all:
            _move_last_start = _ptoks_all[-1].start()
        _move_t_starts = _move_t_target_starts(_ptoks_all)
        if _move_t_starts:
            _move_t_last = max(_move_t_starts)
    for m in _PATH_TOKEN_RE.finditer(seg):
        raw = m.group(0)
        # MED-2：= 粘连的输出标志形态（curl --output=路径 等）提取真实路径。
        # F-13-S1（round14）：仅**前缀提取支**（eq/of=/--target-directory=/=粘连形）
        # 的匹配输入改剥对引号视图 _raw_ou——剥后内容本身不再带外层引号，norm 的
        # 剥壳结果逐字节不变（token 化仍走 raw，F-7-2 禁令不回潮）。
        _raw_ou = _pair_unquote(raw)
        eq_m = _OUTPUT_FLAG_EQ_RE.match(_raw_ou)
        if eq_m:
            norm_raw = eq_m.group(1)
        elif _raw_ou.lower().startswith("of="):
            norm_raw = _raw_ou[3:]
        elif (_tgt_eq_m := _TARGET_DIR_EQ_RE.match(_raw_ou)):
            norm_raw = _tgt_eq_m.group(1)   # C3：cp --target-directory=<dir> 粘连（含 HIGH-1 缩写形）
        elif _raw_ou.startswith("=") and _COPY_T_QUOTED_RE.search(seg[:m.start()]):
            # F-7-2（round8 灰区判=两行可修则做）：引号选项词后紧跟 = 粘连形
            # cp "--target-directory"=<dir>——本 token 值即 = 后路径（选项词在
            # 前一 token；判定仍由 -t 分支 _COPY_T_QUOTED_RE 门把关，保守收集）。
            norm_raw = _raw_ou[1:]
        else:
            # F-12-3（round13）：_GLUED_O_RE 匹配输入剥**成对**外层引号一处（比照
            # _GLUED_T_RE 引号先例语义）——引号吞选项粘连值形 `curl "-so<CFG>"` 与
            # 裸形同义（shell 剥引号实证）；token 化与 norm 链不经过此（F-7-2 禁令）。
            # 复制族 cmd 不启用：-o 非其选项语义，零扰动。
            # F-13-S1-A1（round14）：_GLUED_T_RE 匹配输入同步接 _pair_unquote——
            # 粘连入口全族同法（-o 族 r13 已接、-t 族本轮补齐，覆盖不对称教训固化句
            # 见 CHANGELOG round14）；复制族门后，token 化/norm 链不经过。
            cmdw = _command_word(seg)
            _ou = raw if cmdw in _COPY_CMDS else _pair_unquote(raw)
            gm = _GLUED_T_RE.match(_pair_unquote(raw)) or _GLUED_O_RE.match(_ou)   # Q-6-1：-t<dir> / S-1：-o<file> 粘连短形
            # F-11-1（round12）建支，round13 per-cmd 化：冒号粘连值段按本 cmd 目标
            # 词表匹配（引号优先于 t/o 误提取）——非本 cmd 目标族标志不提取。
            gn = _PS_GLUED_NAMED_RES.get(cmdw) if cmdw is not None else None
            gn = gn.match(raw) if gn else None
            norm_raw = gn.group(2) if gn else (gm.group(1) if gm else raw)
        norm = _normalize_path(norm_raw, base=cwd)
        if norm is None:
            continue
        # terminal 面额外收集 HERMES_HOME 目录本身：`cp x <home>/` 的目标是
        # 目录（写入落为目录内同名文件）——写矩阵各分支只对真写形态返回
        # True，读命令（cat/grep/ls <home>/）经矩阵判定仍放行（F-A7）。
        _v = _protect_view_norm(norm)   # R17（F-16-S1）：宽拦族比较点判定视图；token 化/分发 norm 链不动（F-7-2）
        is_dir_target = (raw.rstrip("\"'").endswith(("/", chr(92)))
                         and norm is not None
                         and (_v == _hermes_home() or _v.startswith(_hermes_home() + _SEP)))
        # F-1：收集面同步放宽——守卫目录 token（无尾分隔符）也进写矩阵判定，
        # 读命令（cat/ls 该目录）由矩阵按读语义放行，不受收集面影响。
        if not is_dir_target and _is_guard_dir_target(norm):
            is_dir_target = True
        if not is_dir_target \
                and _v.startswith(_hermes_home() + _SEP) \
                and norm != _hermes_home() \
                and _command_word(seg) in _COPY_CMDS:
            # C4（round5 sa-0）：cp x <home>/profiles/developer（无尾分隔符，
            # Windows/GNU 目标为目录时可省）落盘=目录内同名覆写。收集进矩阵，
            # 由既有"末位路径参数=复制目标"分支按 approve 处置（读命令与
            # 末位非本 token 形态矩阵自会放行）。
            # Q-6-3 名实补记：静态无法辨目录/文件属性，实收 home 内任意末位
            # token（含普通文件）——文件末位=覆写该文件本就应审批，保守方向。
            ptoks = list(_PATH_TOKEN_RE.finditer(seg))
            _c4 = bool(ptoks and ptoks[-1].start() == m.start())
            if not _c4 and _v != norm and _command_word(seg) in ("cp", "install"):
                # R17-1f（F-16-S1 补点，pm017 T6/T8）：-t 目标位非末位 token → C4
                # 末位约束拒收、矩阵 -t 支（判写语义所在）不可达。仅**别名形**
                # （norm≠视图；绝对形维持既有双代 PASS 零漂移——r16 mv 支同构门控）
                # 且本 token 正处 cp/install 的 -t 目标位（粘连 -t<dir>/引号形
                # = _GLUED_T_RE 提取值；分列形=**紧邻前一 token** 为 -t 标志即
                # R18 F-17-S1 收紧，段内他处 -t 不绑定本 token——源位读红线）时
                # 入收集面；判写仍由矩阵 -t 支既有语义决定（rsync -t 分叉不入门）。
                _c4 = bool(_GLUED_T_RE.match(_pair_unquote(raw))
                           or _COPY_T_TAIL_RE.search(seg[:m.start()].rstrip()))
            if _c4:
                is_dir_target = True
        if not is_dir_target and _move_last_start == m.start():
            # H-2 同族补点：move 末位目标为 home 内"目录形"（`mv config.yaml
            # <home>/profiles/developer`）时，落位文件是 `<目标>/<源 basename>`；
            # 该候选受保护才收集（普通改名候选非配置 → 不收集，OOS-09 改名放行）。
            # TC-RULES 复核补强：多源末位形须枚举**全部**源（任一落位受保护即写，
            # 非仅最近源）；候选 basename 按 norm 口径小写化后再比（Windows 大小写
            # 不敏感，与 _normalize_path 输出口径一致）。
            _cand = _move_landing_candidate(seg, m, norm)
            _cands_last = _move_t_landing_candidates(
                _ptoks_all, m, norm, _command_word(seg), set())
            if (_cand is not None and _is_protected_config(_cand.lower())) \
                    or any(_is_protected_config(c.lower()) for c in _cands_last):
                is_dir_target = True
        if not is_dir_target and _command_word(seg) in _COPY_CMDS:
            # 规则源目录落位（cp 末位形）：`cp x/.hermes.md <rules 目录>` 的落盘
            # 文件即规则源（候选精确相等才收集；同目录落其它 basename 不收集，
            # 不宽保 rules/ 目录）。mv 末位形已由上方候选支覆盖（候选受保护）。
            # 多源须枚举全部源、basename 小写化后比对（同上方 TC-RULES 复核补强）。
            _cand = _move_landing_candidate(seg, m, norm)
            _ctoks_last = list(_PATH_TOKEN_RE.finditer(seg))
            _ccands_last = _move_t_landing_candidates(
                _ctoks_last, m, norm, _command_word(seg), set())
            if (_cand is not None and _cand.lower() == _RULES_HERMES_MD_NORM) \
                    or any(c.lower() == _RULES_HERMES_MD_NORM for c in _ccands_last):
                is_dir_target = True
        if not is_dir_target and _command_word(seg) in ("cp", "install") \
                and norm == _RULES_HERMES_MD_NORM.rsplit(_SEP, 1)[0]:
            # 规则源目录落位（cp/install -t 形）：-t 绑定目标为规则目录且任一源
            # 落位候选精确等于规则源才收集（生效目标=最后一个 -t；判写仍由矩阵
            # -t 支决定）。仅当 norm 为规则目录时才扫 token，他路径零扰动。
            _ctoks = list(_PATH_TOKEN_RE.finditer(seg))
            _cstarts = _move_t_target_starts(_ctoks)
            if _cstarts and m.start() == max(_cstarts):
                _ccands = _move_t_landing_candidates(
                    _ctoks, m, norm, _command_word(seg), _cstarts)
                if any(c.lower() == _RULES_HERMES_MD_NORM for c in _ccands):
                    is_dir_target = True
        _pscmd = _command_word(seg)
        if not is_dir_target and _pscmd in ("move-item", "rename-item"):
            # HIGH-3：PS 命名目标为目录时的落位收集（`-Destination <rules目录>`
            # 在源位之前时，末位候选支不可达）。仅本 token 正处本 cmd 目标标志
            # 绑定位（尾锚分列形/冒号粘连形）才枚举源落位候选，任一候选受保护
            # （含精确等于规则源）才收集；判写仍由矩阵 move 支命名句决定。
            _anch_ps = _PS_TAIL_ANCHOR_RES.get(_pscmd)
            _gl_ps = _PS_GLUED_NAMED_RES.get(_pscmd)
            if (_anch_ps is not None and _anch_ps.search(seg[:m.start()].rstrip())) \
                    or (_gl_ps is not None and _gl_ps.match(raw)):
                _ccands_ps = _move_t_landing_candidates(
                    list(_PATH_TOKEN_RE.finditer(seg)), m, norm, _pscmd, set())
                if any(c.lower() == _RULES_HERMES_MD_NORM
                       or _is_protected_config(c.lower()) for c in _ccands_ps):
                    is_dir_target = True
        if not is_dir_target and _move_t_last is not None and m.start() == _move_t_last:
            # WG-NEW-2：`mv -t <内层目录> src…` 的 -t 目标目录**非末位**时，上面的
            # 末位落位候选链不可达，而 C4 收集门只认 cp/install → 内层目录目标整条
            # 零处置（同目标的末位形 `mv x.yaml <dir>` 却弹卡）。修法=按同一落位语义
            # 给每个源算候选，任一候选为受保护配置即按写目标收集（判写仍由矩阵 -t
            # 支决定）；候选非配置（如 skills/ 下落 notes.md）与末位形一样不收集。
            # 只对生效目标（最后一个 -t）触发：每段至多一次全量扫描，O(n) 不退化。
            _cands = _move_t_landing_candidates(
                _ptoks_all, m, norm, _command_word(seg), _move_t_starts)
            if any(_is_protected_config(c.lower()) for c in _cands):
                is_dir_target = True
        _prot_hit = _is_protected_config(norm)
        if _prot_hit or _v == _hermes_home() or is_dir_target:
            # R17 分流（6cd8874 登记缺陷）：清单真配置=受保护 ∧ 带扩展名文件形
            # （config.yaml/.env/plugins 代码）→ 配置模板；其余 HOME 内落位
            # （skills 目录名/无扩展/目录本身/x.dat 类非清单）→ 落位模板。
            # 仅文案信号，判定行为零变化；谓词在收集处一次算，不重算。
            _fn = norm.rsplit(_SEP, 1)[-1]
            protected.append((m, raw, norm,
                              not (_prot_hit and "." in _fn)))
    if not protected:
        return None
    for m, raw, norm, wide_landing in protected:
        if _terminal_position_is_write(seg, m, raw, norm, cwd):
            cmd_word = _command_word(seg)
            return _config_write_disposition(tool_name, cmd_word, raw, norm, wide_landing)
    return None
def _call_content(text: str, start: int) -> str:
    """从 '(' 开始括号配对，返回括号内内容（os.open 标志判定用）。"""
    depth = 0
    for i in range(start, len(text)):
        c = text[i]
        if c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth == 0:
                return text[start + 1:i]
    return text[start:]
def _judge_execute_code(code, tool_name, base=None, depth=0):
    """execute_code 写形态启发式（DR-10 / 3.2.3）：写模式打开 / 路径对象写方法 /
    复制至目标 / 底层写标志 / 代码内工具调用为写；读模式、路径级操作、动态变量、
    r+ 混合模式放行（Q-03）。提取出的转义字面量实参先解义再归一化（DR-22）。

    用户决策（2026-09-21）：shutil.copy 目标（等效 cp）→
    approve；其余写配置形态 → block（直接截断）。"""
    if not isinstance(code, str) or not code.strip():
        return None
    # N-3：三引号字面量折叠为单引号后再判定（open(三引号x三引号) 与 open('x')
    # 判定语义相同；一处归一替代 6 条正则各自支持三引号的复杂度）。仅影响
    # 判定视图（本函数纯判定无副作用，不回写执行内容）。
    _tri_dq = chr(34) * 3
    if chr(39) * 3 in code or _tri_dq in code:
        code = code.replace(chr(39) * 3, chr(39)).replace(_tri_dq, chr(34))
    # 内嵌 shell 面（安全走查 F-A2）：execute_code 里 os.system/popen、
    # subprocess.* 携带的 shell 命令文本，复用 terminal 判定链（含写矩阵与
    # 处置分流）——execute_code 不得成为 terminal 防线之外的旁路写入口。
    # depth 防 terminal↔execute_code 互递归爆栈（_NEST_DEPTH_LIMIT）。
    if depth < _NEST_DEPTH_LIMIT:
        for m in _OS_SYSTEM_RE.finditer(code):
            hit = _judge_terminal(m.group("cmd"), tool_name,
                                  depth=depth + 1, base_cwd=base)
            if hit is not None:
                return hit
        # 执行点集合：subprocess.xxx(...) 限定形 + （存在 from-import 时）裸词形
        call_sites = [(m.start(), m.end()) for m in _SUBPROC_CALL_RE.finditer(code)]
        # F-3 模块别名形：`import subprocess as sp` → sp.run(...) 等限定调用
        for im in _SUBPROC_IMPORTED_RE.finditer(code):
            alias = im.group(3)
            if alias:
                alias_re = re.compile(
                    r"\b" + re.escape(alias) + r"\.\w+\s*\(")
                call_sites += [(x.start(), x.end()) for x in alias_re.finditer(code)]
        # N-1 from-import 门：仅当代码确实把 subprocess 函数导入成裸名时才扫裸词
        # （防误拦业务 run()）。F-3 扩展门条件：别名 as r、star import *、多行括号。
        bare_names, star = [], False
        for im in _SUBPROC_IMPORTED_RE.finditer(code):
            body = im.group(1) if im.group(1) is not None else (im.group(2) or "")
            if "*" in body:
                star = True
            toks = body.replace(",", " ").split()
            i = 0
            while i < len(toks):
                name, alias = toks[i], None
                if i + 2 < len(toks) and toks[i + 1] == "as":
                    alias = toks[i + 2]        # `run as r`：生效名是别名 r
                    i += 3
                else:
                    i += 1
                if name in _SUBPROC_FUNCS:
                    bare_names.append(alias or name)
        if star:
            bare_names = list(_SUBPROC_FUNCS)
        for fn in bare_names:
            bare = re.compile(r"\b" + re.escape(fn) + r"\s*\(")
            for bm in bare.finditer(code):
                pre = code[:bm.start()].rstrip()
                if pre.endswith(".") or pre.endswith("as"):
                    continue          # 限定形已收集 / `import x as run` 声明本身
                call_sites.append((bm.start(), bm.end()))
        for cstart, cend in call_sites:
            call_open = code.find("(", cstart)
            if call_open == -1:
                continue
            content = _call_content(code, call_open)
            # 字符串字面量（单串命令或 list 逐项）拼为命令文本；参数结构近似
            # 空格连接，cp 目标位等语义得以保留（安全走查 t2 A-B2b 教训）。
            cmd_text = " ".join(mm.group(2) for mm in _STR_LIT_RE.finditer(content))
            if cmd_text:
                hit = _judge_terminal(cmd_text, tool_name,
                                      depth=depth + 1, base_cwd=base)
                if hit is not None:
                    return hit
    hits = []

    def record(pos, raw, norm, kind):
        if norm is not None and _is_protected_config(norm):
            hits.append((pos, raw, norm, kind))

    for m in _OPEN_WRITE_RE.finditer(code):
        if _OPEN_WAX_RE.search(m.group("mode")):       # 写/追加/排他创建模式
            record(m.start(), m.group("path"), _normalize_path(m.group("path"), base=base), "open")
    for m in _PATH_WRITE_RE.finditer(code):
        record(m.start(), m.group(2), _normalize_path(m.group(2), base=base), "path_write")
    for m in _PATH_OPEN_RE.finditer(code):
        if _OPEN_WAX_RE.search(m.group(4)):
            record(m.start(), m.group(2), _normalize_path(m.group(2), base=base), "path_open")
    for m in _SHUTIL_COPY_RE.finditer(code):           # 目标参数为写方向；源为读
        record(m.start(), m.group(5), _normalize_path(m.group(5), base=base), "copy")
        # HIGH-2：copy/copy2 目标为目录时真实落盘=<目标目录>/<源 basename>，
        # 与 terminal cp 末位落位同候选口径（basename 小写归一后比对；候选为
        # 受保护配置或精确等于规则源才记命中，norm=落位候选文件、kind=copy
        # 走下方 approve 分流）。copyfile 目标为目录真实抛错、无落位，不展开
        # （其精确文件目标已由上方 record 覆盖）；shutil.move/os.rename 是
        # 已登记 L4 放行边界，本正则不含、不顺手改。本正则只捕获单字符串源参
        # ——shutil.copy 的 list 入参真实抛 TypeError，多源枚举无适用面，故
        # 无 list 结构枚举；terminal python -c 内嵌同形经段首 execute_code
        # 扫描在本循环同口径命中。
        if m.group("func") != "copyfile":
            _dst_norm = _normalize_path(m.group(5), base=base)
            _src_norm = _normalize_path(m.group(3), base=base)
            if _dst_norm is not None and _src_norm is not None:
                _src_base = _src_norm.rsplit(_SEP, 1)[-1].lower()
                if _src_base:
                    _cand = _dst_norm + _SEP + _src_base
                    if _cand == _RULES_HERMES_MD_NORM or _is_protected_config(_cand):
                        hits.append((m.start(), m.group(5), _cand, "copy"))
    for m in _OS_OPEN_RE.finditer(code):
        # _OS_OPEN_RE 的匹配止于路径右引号，故写标志需自行配对括号提取
        # （DR-10 / 3.2.3「底层打开写标志」形态）；定位失败即跳过该命中。
        open_paren = code.find("(", m.start())
        if open_paren == -1:
            continue
        content = _call_content(code, open_paren)
        if any(flag in content for flag in _OS_WRITE_FLAGS):
            record(m.start(), m.group(2), _normalize_path(m.group(2), base=base), "os_open")
    for m in _TOOL_CALL_PATH_RE.finditer(code):
        p = m.group("p1") if m.group("p1") is not None else m.group("p2")
        record(m.start(), p, _normalize_path(p, base=base), "tool_call")
    if not hits:
        return None
    hits.sort(key=lambda t: t[0])                      # 代码顺序第一个命中
    _, raw, norm, kind = hits[0]
    if kind == "copy" or norm == _RULES_HERMES_MD_NORM:  # shutil.copy 目标 = cp 等效 → approve（目录落位时 norm=落位候选，HIGH-2）；规则源一切写形态同口径 approve（见 _config_write_disposition 例外）
        return _approve_result(tool_name, raw, norm)
    return _config_block_result(tool_name, raw, norm)   # 其余写配置形态 → block
