"""write-guard · terminal 写语义矩阵：判定受保护路径 token 处于写目标位还是读源位。"""
from __future__ import annotations

import logging

from .paths import (
    _RULES_HERMES_MD_NORM,
    _SEP,
    _hermes_home,
    _is_guard_dir_target,
    _protect_view_norm,
)
from .patterns import (
    LOGGER_NAME,
    _COPY_CMDS,
    _COPY_T_QUOTED_RE,
    _COPY_T_RE,
    _COPY_T_TAIL_RE,
    _DD_RE,
    _GLUED_O_RE,
    _GLUED_T_RE,
    _INPLACE_I_RE,
    _INPLACE_LONG_RE,
    _MOVE_CMDS,
    _OUTPUT_FLAG_CMDS_RE,
    _OUTPUT_FLAG_EQ_RE,
    _OUTPUT_FLAG_RE,
    _OUTPUT_QUOTED_RE,
    _PATH_TOKEN_RE,
    _PS_GLUED_NAMED_RES,
    _PS_NAMED_ANY_RE,
    _PS_TAIL_ANCHOR_RES,
    _PS_TGT_BIND_RES,
    _PS_WRITE_RE,
    _SED_PERL_RE,
    _TARGET_DIR_EQ_RE,
)
from .shellsyntax import (
    _command_word,
    _pair_unquote,
)

logger = logging.getLogger(LOGGER_NAME)

def _is_dir_target_binding(seg: str, m, raw: str, norm: str) -> bool:
    """本 token 是否为 `-t` / `--target-directory`（含 HIGH-1 唯一前缀缩写）绑定的目标目录。

    cp/install（GNU 同义）与 mv（GNU 同义，H-2 补点）共用；rsync 的 `-t` 是
    preserve-times（R4-1），调用方不得传 rsync。别名形（norm≠判定视图）只认
    **紧邻前 token 尾锚**（R18/F-17-S1 收紧：`cp -t D:/other ~/.hermes/x` 的源位
    不得被段内他处 -t 误绑），绝对形维持既有 search 面（f8465c3 零漂移）。
    """
    if norm is None:
        return False
    tv = _protect_view_norm(norm)
    home = _hermes_home()
    # 规则源目录（tv + /.hermes.md == 规则源常量）：仅放行 -t 绑定本身进矩阵，
    # 收集面已按「落位候选精确等于规则源」门控（judging 的 move/-t 候选支），
    # 本支不单独宽保 rules/ 目录（其它 basename 落位仍走放行）。
    if not (tv == home or tv.startswith(home + _SEP) or _is_guard_dir_target(norm)
            or tv + _SEP + ".hermes.md" == _RULES_HERMES_MD_NORM):
        return False
    before = seg[:m.start()].rstrip()
    t_hit = _COPY_T_TAIL_RE.search(before) if tv != norm else _COPY_T_RE.search(before)
    if t_hit:
        return True
    return bool(_TARGET_DIR_EQ_RE.match(_pair_unquote(raw))
                or _GLUED_T_RE.match(_pair_unquote(raw))
                or _COPY_T_QUOTED_RE.search(before))
def _move_landing_candidate(seg: str, m, norm: str):
    """`mv`/`ren` 末位目标 token 的"落位候选"（H-2 同族补点）。

    静态无法区分「改名到新名」与「移入同名目录」，两种语义都取：候选 =
    `<目标目录>/<源 basename>`。该候选为受保护配置时按写目标收集——覆盖
    `mv config.yaml D:/myagent/.hermes/profiles/developer`（落盘覆写
    `profiles/developer/config.yaml`）这类只改目录的旁路。源 basename 取自本
    token 之前最近的**非选项**路径 token（`mv -f src dst` 的 `-f` 不算源）。
    非末位 token（源位）返回 None：源位是改名语义，不收集（OOS-09）。
    """
    if norm is None:
        return None
    ptoks = list(_PATH_TOKEN_RE.finditer(seg))
    if not ptoks or ptoks[-1].start() != m.start():
        return None
    src = None
    for t in reversed(ptoks[:-1]):
        tok = t.group(0).strip("\"'")
        if tok and not tok.startswith("-"):
            src = tok
            break
    if not src:
        return None
    base = src.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]
    if not base:
        return None
    return norm + _SEP + base
def _move_t_target_starts(toks) -> set:
    """`mv -t <dir> src…` 中 -t/--target-directory **绑定值** token 的起点集合。

    WG-NEW-2：-t 的目标目录不是末位 token 时，末位落位候选链
    （_move_landing_candidate 要求目标在末位）不可达，内层目录目标整条零处置。
    本函数只做「哪个 token 是 -t 的值」这一步位置解析，判写仍走矩阵既有 -t 支。
    覆盖：分列形 `-t <dir>` / `--target-directory <dir>`（含缩写形 `--t <dir>`，
    HIGH-1，片段口径见 patterns）/ 引号选项词与簇形
    `-vt`）、粘连形 `-t<dir>` / `-t=<dir>` / `--target-directory=<dir>`
    （含缩写粘连 `--target=<dir>` / `--tar=<dir>`）、
    `--` 之后的操作数，以及 GNU getopt 允许的「选项在操作数之后」（`mv src -t dir`）。
    入参 toks 是 _PATH_TOKEN_RE 的匹配列表（调用方每段只扫一次，避免 O(n^2)）。
    """
    starts = set()
    end_of_opts = False
    i = 0
    while i < len(toks):
        raw = _pair_unquote(toks[i].group(0))
        if not end_of_opts and raw == "--":
            end_of_opts = True
            i += 1
            continue
        if not end_of_opts:
            if _COPY_T_TAIL_RE.search(raw):
                # 独立标志 / 簇尾标志（`-t`、`-vt`、`--target-directory`）：
                # 值在下一个 token（GNU getopt）。
                if i + 1 < len(toks):
                    starts.add(toks[i + 1].start())
                    i += 2
                    continue
            elif _GLUED_T_RE.match(raw) or _TARGET_DIR_EQ_RE.match(raw):
                # 粘连形（`-t<dir>` / `-t=<dir>` / `--target-directory=<dir>`）：
                # 本 token 自身即值载体。
                starts.add(toks[i].start())
        i += 1
    return starts
def _move_t_landing_candidates(toks, m, norm: str, cmd, skip_starts) -> list:
    """`mv -t <dir> src…` 的落位候选：`<dir>/<每个源 basename>`。

    与末位形 _move_landing_candidate 同语义（静态无法区分改名与移入目录，
    一律取候选；候选为受保护配置才收集）。差别只在源可有多个、且可位于目标位
    之后（GNU getopt 选项置换）。选项 token 与 `--` 之后的同形名不作源；
    命令词本身不算源；skip_starts（全部 -t 绑定值 token）同样不作源——选项实参
    不是操作数（`mv -t A -t B x` 的 A 是前一个 -t 的实参）。
    """
    if norm is None:
        return []
    cands = []
    end_of_opts = False
    for t in toks:
        if t.start() == m.start() or t.start() in skip_starts:
            continue
        tok = t.group(0).strip("\"'")
        if not end_of_opts and tok == "--":
            end_of_opts = True
            continue
        if not end_of_opts and tok.startswith("-"):
            continue
        if tok == cmd:
            continue
        base = tok.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]
        if not base or base in (".", ".."):
            continue
        cands.append(norm + _SEP + base)
    return cands
def _terminal_position_is_write(seg: str, m, raw: str, norm: str, cwd: str) -> bool:
    """terminal 写语义判定矩阵（DR-09 / 3.2.2）。返回 True=写（拦）；False=读/无法判定（放行）。"""
    start = m.start()
    before = seg[:start].rstrip()
    # 输出重定向 > / >>（含 1> 2> &>）→ 写
    if before.endswith(">"):
        return True
    # 输入重定向 < → 读
    if before.endswith("<"):
        return False
    # dd of=路径 → 写
    # F-13-S1-A3（round14）：匹配输入接 _pair_unquote（仅判定视图，引号整包
    # `dd "of=<CFG>"` 与裸形同义；norm 链不经过——F-7-2 禁令）
    if _pair_unquote(raw).lower().startswith("of=") and _DD_RE.search(before):
        return True
    # tee 目标 → 写（全部位参皆目标，POSIX tee 语义；F-9-4 round10：判据由
    # "前一词==tee"改为"段命令词==tee"，非末位多目标形不再漏拦）
    if _command_word(seg) == "tee":
        return True
    # 输出参数（curl/wget/sort 的 -o/-O/--output，含 = 粘连形态）→ 写目标；
    # 未知命令的 -o/-O → 放行（语义不可判定，Q-03）。
    if _OUTPUT_FLAG_CMDS_RE.search(before):
        # F-11-2（round12）：or 支=引号包选项词（curl "-o" <CFG>，shell 剥引号
        # 后与裸 -o 同义；比照 _COPY_T_QUOTED_RE 先例，不做通用引号剥离）
        _raw_ou = _pair_unquote(raw)   # F-13-S1-A4：--output= 长形引号整包（curl 端
        # 死选项 `=` 并入文件名活证，block=无害多防，比照 r13 -o= 附录句）
        if (_OUTPUT_FLAG_RE.search(before)
                or _OUTPUT_FLAG_EQ_RE.match(_raw_ou)
                # F-12-3（round13）：匹配输入剥成对引号一处（`curl "-o<CFG>"` 与
                # 裸形同义；整支有 _OUTPUT_FLAG_CMDS_RE 门=仅 curl/wget/sort，零
                # 扰动复制族；token 化/norm 链不经过此——F-7-2 禁令）
                or _GLUED_O_RE.match(_raw_ou)   # S-1：-o<file> 粘连形
                or _OUTPUT_QUOTED_RE.search(before)):  # F-11-2：引号选项词形（r14 并 cluster 尾 o）
            return True
    # 原位编辑 sed -i / perl -pi → 写
    if _SED_PERL_RE.search(before) and (
            _INPLACE_I_RE.search(before) or _INPLACE_LONG_RE.search(before)):
        return True
    # 复制类：受保护路径为命令中最后一个路径参数 → 目标写；为源 → 读
    cmd = _command_word(seg)
    if cmd in _COPY_CMDS:
        # F-10-1（round11 建支，F-12-1/2 round13 三分句重构）：PS 复制族命名目标
        # 判定，全部按**本 cmd 目标标志绑定**（_PS_TARGET_FLAGS 分表，禁全局并集）：
        # 句1 本 token 判写 = before 尾锚本 cmd 目标标志 或 raw=冒号绑定本 token 为
        #   目标值，且段内该族标志未绑定**另一个**值（前随/后随段无第二次绑定）；
        # 句2 本 token 判读 = 段内本 cmd 目标标志已绑另一值 → PASS 且否决末位启发
        #   （X1~4 的 -Path/-Container/-LiteralPath 源参不接管目标；Z1/Z3 双绑必败
        #   形 pwsh 活证零写，规则天然导出，无特判——r10 B 锁形 K2 同此）。
        # 句3 段内本 cmd 无目标标志绑定 = 走末位启发（POSIX 位置参形，子句 3 同步
        #   per-cmd 目标尾锚语义——规格 A3：标志绑定的是别人时 before 非本尾锚）。
        # _PS_NAMED_ANY_RE 五词表仅作"命名标志在场"前置（规格 A4，不动）。
        named = cmd in ("copy-item", "tee-object") and _PS_NAMED_ANY_RE.search(seg)
        anch = _PS_TAIL_ANCHOR_RES.get(cmd)
        bind = _PS_TGT_BIND_RES.get(cmd)
        gl = _PS_GLUED_NAMED_RES.get(cmd)
        own = anch.search(before) if anch else None
        own_gl = bool(gl.match(raw)) if gl else False
        if named and (own or own_gl) and bind is not None \
                and not bind.search(seg[:own.start()] if own else seg[:m.start()]) \
                and not bind.search(seg[m.end():]):
            return True
        path_tokens = [t for t in _PATH_TOKEN_RE.finditer(seg)]
        # R18（F-17-S1 靶心 G7 封堵链末点）：cp/install 的 -t 已绑定**另一**目标
        # token（before 含 -t 且非紧邻本 token 尾部）→ 本 token 即便末位也是位置
        # 参=源位读，否决末位启发（与 PS 句2 bind 否决 r11 F-10-1 同构先例）。
        _t_other = (cmd in ("cp", "install")
                    and _COPY_T_RE.search(before) and not _COPY_T_TAIL_RE.search(before))
        if path_tokens and path_tokens[-1].start() == m.start() \
                and not _t_other \
                and (not named or (own and bind is not None
                        and not bind.search(seg[:own.start()])
                        and not bind.search(seg[m.end():]))):
            # H-1：末位参数为 home 内**目录**形态（原始 token 以分隔符结尾）→ 写目标。
            # `cp evil.py <home>/plugins/write-guard/` 归一化后不等于任何受保护文件，
            # 但落盘语义=目录内同名覆写（守卫源码经 terminal 单命令可缴械）。
            if raw.rstrip("\"'").endswith(("/", chr(92))) \
                    and norm is not None and _protect_view_norm(norm).startswith(_hermes_home() + _SEP):
                return True
            # F-1：目标是守卫插件目录（无尾分隔符的 Windows 同义形态）→ 写
            if _is_guard_dir_target(norm):
                return True
            return True                   # 末位路径参数 = 复制目标
        # cp -t <dir> src…：当前路径参数是受保护目录本身（home）或其内目录，
        # 且带 -t 目标标志 → 写面（安全走查 F-A7）。
        # H-1：-t 目标可为 home 本身或 home 内任意目录（原仅 == home 太窄）
        # F-1：-t 目标同样接受守卫目录无分隔符形态
        # R4-1/H-2：cp/install/mv 的 -t 同义（rsync 的 -t 是 preserve-times，分叉
        # 在 helper 内被排除）；绑定语义（别名形尾锚/绝对形 search）集中在
        # _is_dir_target_binding。
        if cmd in ("cp", "install") and _is_dir_target_binding(seg, m, raw, norm):
            return True
        return False
    if cmd in _MOVE_CMDS:
        # HIGH-3：PS move 族命名目标与 copy-item 支同构（句子语义同 copy 支
        # F-10-1/12-1/2，但按本 cmd 目标词分表、直接用三正则不经 ANY 门）：
        # 本 token 由本 cmd 目标标志绑定（尾锚分列形或冒号粘连形）且段内该
        # 标志未绑另一值 → 写；标志已绑另一值而本 token 非其绑定值 → 读
        # （源位否决末位启发，如 `Move-Item -Destination <WS> <CFG源>`）。
        # 无命名绑定在场（PS 位置参形）则落下方末位语义，与 mv 同口径。
        if cmd in ("move-item", "rename-item"):
            anch_m = _PS_TAIL_ANCHOR_RES.get(cmd)
            bind_m = _PS_TGT_BIND_RES.get(cmd)
            gl_m = _PS_GLUED_NAMED_RES.get(cmd)
            if bind_m is not None and bind_m.search(seg):
                own_m = anch_m.search(before) if anch_m else None
                own_gl_m = bool(gl_m.match(raw)) if gl_m else False
                if (own_m or own_gl_m) \
                        and not bind_m.search(seg[:own_m.start()] if own_m else seg[:m.start()]) \
                        and not bind_m.search(seg[m.end():]):
                    return True
                return False
        # H-2：move 族用**位置**语义，不按"是否别名形"判——受保护路径处于末位路径
        # 参数即"内容替换的目标"（与 cp 目标同处置：approve）；处于源位才是改名
        # （OOS-09/L4 用户决策：改名不拦）。旧实现拿 `_protect_view_norm(norm) != norm`
        # （只有 ~/$HOME 别名形成立）当"是否写目标"的判据 → 字面绝对路径恒不成立，
        # `mv evil.txt <守卫源码>` 零拦截，而同目标 `cp` 弹卡、`echo >` 硬拦。
        # -t/--target-directory 绑定的目标位（GNU mv 同义）不是末位，单独判定。
        if _is_dir_target_binding(seg, m, raw, norm):
            return True
        ptoks = list(_PATH_TOKEN_RE.finditer(seg))
        if ptoks and ptoks[-1].start() == m.start():
            return True
        return False                       # 源位改名（OOS-09）不拦
    # truncate 置零目标文件 → 写（安全走查 F-A5）
    if cmd == "truncate":
        return True
    # pwsh/cmd 包裹下的 Set-Content/Add-Content/Out-File → 写（F-A6）
    if _PS_WRITE_RE.search(before):
        return True
    return False
