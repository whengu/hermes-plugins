"""write-guard · shell 文本词法：引号感知切分、续行粘连、命令词提取、选项引号剥离。"""
from __future__ import annotations

import logging

from .patterns import (
    LOGGER_NAME,
    _COMMAND_WRAPPER_RE,
    _ENV_ASSIGN_RE,
    _PAIR_QUOTE_RE,
    _SEG_HEAD_RE,
)

logger = logging.getLogger(LOGGER_NAME)

_CMD_WORD_CACHE: dict = {}
_CMD_WORD_CACHE_MAX = 16


def _command_word(seg: str) -> str | None:
    """命令段首个实词（命令名）。S-4（round9 fix-009）：循环剔除前导 wrapper 词
    （sudo|time|env|nohup|runas）、环境赋值词（LANG=C）、选项词（/c、-u——首个实词
    之前的连续位），取下一实词；全被剔除→None（按不可判定放行）。零新解析层。

    性能修正（2026-09-29）：本函数是 seg 的纯函数（只读模块级正则 + seg），
    但它有 5 处调用点，其中 3 处在「逐路径 token」的循环体内，
    使 _judge_terminal_segment 复杂度 = token 数 x 段长 = O(n^2)：
    实测 12000 个裸词的 96KB 命令即阻塞 >45s（规模翻倍耗时 x4）。
    此处加有界记忆化，判定结果逐字节不变；缓存有界避免长会话内存无界增长。
    """
    hit = _CMD_WORD_CACHE.get(seg)
    if hit is not None:
        return hit[0]
    toks = [t.strip("'\"") for t in _SEG_HEAD_RE.findall(seg)]
    while toks and (_COMMAND_WRAPPER_RE.match(toks[0]) or _ENV_ASSIGN_RE.match(toks[0])
                    or toks[0][:1] in ("/", "-")):
        toks.pop(0)
    res = toks[0].lower() if toks else None
    if len(_CMD_WORD_CACHE) >= _CMD_WORD_CACHE_MAX:
        _CMD_WORD_CACHE.clear()
    _CMD_WORD_CACHE[seg] = (res,)
    return res


def _pair_unquote(s: str) -> str:
    """F-12-3（round13）建，F-13-S1（round14）接线**粘连入口全族**：剥**成对**
    外层引号一处——仅供匹配视图（_GLUED_O_RE/_GLUED_T_RE/of=/--target-directory=/
    _OUTPUT_FLAG_EQ_RE 各支匹配输入）；token 化与 norm 链不经过此处（F-7-2 通用
    剥离禁令不回潮）。"""
    qm = _PAIR_QUOTE_RE.match(s)
    return qm.group(2) if qm else s


def _strip_wrapper_prefix(seg: str) -> str:
    """F-9-2（round10）：复用 _command_word 剔除链（wrapper 词/环境赋值/前导选项），
    但返回剔除后的**剩余文本**（无剔除则原样）——供载体正则先于原文尝试匹配，
    打通 wrapper×载体组合通道（sudo bash -c "…" / LANG=C pwsh -Command …）。"""
    toks = list(_SEG_HEAD_RE.finditer(seg))
    i = 0
    while i < len(toks):
        w = toks[i].group(1).strip("'\"")
        if (_COMMAND_WRAPPER_RE.match(w) or _ENV_ASSIGN_RE.match(w)
                or w[:1] in ("/", "-")):
            i += 1
        else:
            break
    return seg[toks[i - 1].end():] if i else seg
def _split_shell(text, seps):
    """按引号外的分隔符切分 shell 文本（质量审查 R-1）。
    规则与 shell 语义对齐：单引号内全字面；双引号内 \\ 转义有效；
    引号外 \\x 为转义字面量。seps 按长度降序传入（'||' 先于 '|' 匹配）。
    返回 strip 后的非空片段列表。无法配平引号（奇数引号）时不切分——
    保守返回整体，由下游 token 级判定兜底（引号未闭合的命令本身异常形态）。"""
    quote = None
    out, buf, i, n = [], [], 0, len(text)
    while i < n:
        ch = text[i]
        if quote == "'":
            buf.append(ch)
            if ch == "'":
                quote = None
            i += 1
        elif quote == '"':
            if ch == "\\" and i + 1 < n:
                buf.append(ch); buf.append(text[i + 1]); i += 2
            else:
                buf.append(ch)
                if ch == '"':
                    quote = None
                i += 1
        elif ch == "\\" and i + 1 < n:
            buf.append(ch); buf.append(text[i + 1]); i += 2
        elif ch in ("'", '"'):
            quote = ch
            buf.append(ch)
            i += 1
        else:
            for sep in seps:
                if sep == "|" and text.startswith("||", i):
                    # M-3：单 `|` 分隔符不得吃掉 `||`——`||` 是**命令链**分隔符
                    # （同一个 shell、cwd 延续），必须留给链级分段；在管道级切开
                    # 会让右侧拿到原始 cwd（cd 链断裂 → 相对路径写漏拦）。
                    buf.append("||")
                    i += 2
                    break
                if text.startswith(sep, i):
                    out.append("".join(buf))
                    buf = []
                    i += len(sep)
                    break
            else:
                buf.append(ch)
                i += 1
    if quote is not None:
        return [text]                     # 引号不配平：不切分，整体交下游
    out.append("".join(buf))
    return [s for s in (x.strip() for x in out) if s]


def _join_line_continuations(text):
    """F-7-1（round8）：引号感知续行粘连（取代 _judge_terminal 入口盲 replace——
    盲替换把成对反斜杠后的真换行也误当续行合并、且不认引号态，转义反斜杠形
    `echo a<2bs>LF cp evil <guard>` 两段被误并成一段=旁路）。引号外 反斜杠+LF
    （含反斜杠+CRLF）=shell 续行 → 删两（三）字符、行直接相接；单引号内字面
    不处理；双引号内不处理——按 2026-09-22 范围决策排除第 2 条登记接受边界，
    TC 锁现状。反斜杠逐对消耗，自然满足「成对不粘连、奇数末位单斜杠为字面」。"""
    NL, CR, BS, SQ, DQ = chr(10), chr(13), chr(92), chr(39), chr(34)
    out, i, n, quote = [], 0, len(text), None
    while i < n:
        ch = text[i]
        if quote == SQ:
            if ch == SQ:
                quote = None
            out.append(ch)
            i += 1
        elif quote == DQ:
            if ch == DQ:
                quote = None
            out.append(ch)
            i += 1
        elif ch == BS and i + 1 < n:
            nxt = text[i + 1]
            if nxt == NL:
                i += 2                          # 续行：反斜杠+LF 删两者
            elif nxt == CR and text[i + 2:i + 3] == NL:
                i += 3                          # 反斜杠+CRLF 同删
            else:
                out.append(ch)                  # 转义/成对反斜杠：两字符原样消耗
                out.append(nxt)
                i += 2
        else:
            if ch in (SQ, DQ):
                quote = ch
            out.append(ch)
            i += 1
    return "".join(out)
