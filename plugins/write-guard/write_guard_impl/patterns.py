"""write-guard · 共用的正则与常量：shell / 写矩阵 / execute_code 三类模式与工具参数表。

本模块只声明模式，不含判定逻辑。
"""
from __future__ import annotations

import logging
import re

# 日志器名是既有验收口径的一部分（运维/测试按 write-guard 的 logger 名抓日志）
LOGGER_NAME = "write_guard_handler"

logger = logging.getLogger(LOGGER_NAME)

# 工具名 → (检查的参数名, 模式组)
# 注：`patch` 另有 V4A 正文参数（`patch`，形态为"无 path + mode=patch"），其
# header 路径由 _v4a_patch_paths 单独补面（A/C 两守卫共用）——本表语义是
# "单参数 + 模式组"，多参数形态在守卫内显式处理，不进本表。
_TOOL_ARG_MAP = {
    "terminal": ("command", "shell"),
    "execute_code": ("code", "code"),
    "write_file": ("path", "shell"),
    "patch": ("path", "shell"),
}
_ENV_VAR_NAME = r"[A-Za-z_][A-Za-z0-9_]*"
_ENV_REF_RE = re.compile(
    r"%(" + _ENV_VAR_NAME + r")%"
    r"|\$env:(" + _ENV_VAR_NAME + r")"
    r"|\$\{(" + _ENV_VAR_NAME + r")\}"
    r"|\$(" + _ENV_VAR_NAME + r")(?![A-Za-z0-9_])"
)

# 环境变量展开轮数（LOW-6 防御纵深：展开值内部可能再嵌套引用）
_ENV_EXPAND_ROUNDS = 2
_VERBATIM_PREFIX_RE = re.compile(r"^(?:\\\\\?\\|//\?/|//\./)")
_MULTI_SLASH_RE = re.compile(r"/+/")
_MSYS_FULL_RE = re.compile(r"^/(?:cygdrive/|mnt/)?([a-zA-Z])/(.*)$")
_MSYS_DRIVE_RE = re.compile(r"^/[a-zA-Z]/")
_ABS_PATH_RE = re.compile(r"^[A-Za-z]:/")
_SLASH_DRIVE_RE = re.compile(r"^/[A-Za-z]:/")
_WIN_ABS_RE = re.compile(r"^[A-Za-z]:[/\\]")
_DOT_SEGMENT_RE = re.compile(r"(?:^|[/\\])\.\.?(?:[/\\]|$)")
# H-3：盘符段（d:）是路径根地板——`..` 不得把它弹出去（Windows 语义：`D:/../x`
# 落在 `D:\x`，根之上的 `..` 被夹在根）。
_DRIVE_SEG_RE = re.compile(r"^[A-Za-z]:$")

# V4A patch 头路径（H-1）：`patch` 工具的 V4A 形态**没有 path 参数**，受保护路径写在
# 正文的 `*** Update/Add/Delete File:` 与 `*** Move File: <src> -> <dst>` 头里
# （与内核 tools/file_tools.py::_V4A_SINGLE_HEADER_RE/_V4A_MOVE_HEADER_RE 同款语法）。
# 只取 header 路径、不解析正文——判定面补齐，不实现补丁应用。
_V4A_SINGLE_HEADER_RE = re.compile(
    r"^(\*\*\*\s*(?:Update|Add|Delete)\s+File:\s*)(.+)$", re.MULTILINE)
_V4A_MOVE_HEADER_RE = re.compile(
    r"^(\*\*\*\s*Move\s+File:\s*)(.+?)\s*->\s*(.+)$", re.MULTILINE)
# V4A 正文参数名（A / C 两守卫共用单一来源）
_V4A_BODY_ARG = "patch"

_SEG_HEAD_RE = re.compile(r"\s*([^\s;&|<>()]+)")
# S-4（round9 fix-009）：前导 wrapper 词与其后选项/环境赋值（仅剔除链中消费）
_COMMAND_WRAPPER_RE = re.compile(r"^(?:sudo|time|env|nohup|runas)$", re.IGNORECASE)
_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_]\w*=")
_DD_RE = re.compile(r"\bdd\b", re.IGNORECASE)          # F-5（round4）：DD 大写同拦
_SED_PERL_RE = re.compile(r"\b(?:sed|perl)\b", re.IGNORECASE)   # F-5：SED/PERL 大写同拦
# PowerShell 写 cmdlet（安全走查 F-A6）：受保护路径出现在其之后即写目标。
# 注意分支两组（F-9-1，round10）：仅 Set-Content/Add-Content/Out-File 走
# 「出现即写」支；Copy-Item/Tee-Object 是复制语义，摘出并入 _COPY_CMDS
# 末位/命名目标判定（源位=读不拦，与 cp 同语义不分叉；命名目标前置支系
# round11 fix-011 F-10-1 补建 _PS_NAMED_* 双正则，见 _terminal_position_is_write）。
_PS_WRITE_RE = re.compile(r"\b(?:Set-Content|Add-Content|Out-File)\b", re.IGNORECASE)
# cp/install -t <dir> 目标标志（F-A7）：-t 后紧跟受保护目录
# HIGH-1：GNU getopt_long 唯一前缀缩写——cp/mv/install 三命令各自的长选项表里
# 以 t 开头的仅 `--target-directory` 一个（`--no-target-directory` 以 n 开头；
# 三命令 --help 列表实测核对），故其任一非空前缀（--t/--ta/--tar/--target/
# --target-director…含全形）都是无歧义缩写、无歧义前缀可言；不再是前缀的写法
# （--tarp/--test/--target-foo/--target-directoryy）不匹配本片段，按未知选项的
# 不确定形态放行（Q-03 既有策略）。片段只列前缀交替（长→短），值终止符由各
# 使用点决定（分列=空白/行尾、粘连==）。
_TARGET_DIRECTORY_NAME = "target-directory"
_TARGET_DIR_ABBR_FRAG = r"--(?:" + "|".join(
    re.escape(_TARGET_DIRECTORY_NAME[:_i])
    for _i in range(len(_TARGET_DIRECTORY_NAME), 0, -1)) + r")"
# 粘连形 `--target-directory=<dir>`（含缩写形）的整 token 提取：group(1)=值段。
_TARGET_DIR_EQ_RE = re.compile(r"^" + _TARGET_DIR_ABBR_FRAG + r"=(.*)$", re.IGNORECASE)
_COPY_T_RE = re.compile(          # C3（round5 sa-0）：补长形 --target-directory
    r"(?:\s|^)-[a-zA-Z]*t(?![a-zA-Z])(?:\s|$)"   # 独立短形/词尾；短形簇 -rt/-at
    r"|(?:\s|^)" + _TARGET_DIR_ABBR_FRAG + r"(?:\s|=|$)")   # 大写 -T 语义不同（GNU），不扩
# R18（F-17-S1）：_COPY_T_RE 的**紧邻前 token 尾锚**形——仅供「-t 绑定本 token」
# 判定（1f 分列支 + 矩阵 -t 支）；「段内出现过 -t」的宽 search 保留给引号选项形。
_COPY_T_TAIL_RE = re.compile(r"(?:\s|^)-[a-zA-Z]*t(?![a-zA-Z])$|(?:\s|^)" + _TARGET_DIR_ABBR_FRAG + r"$")
# F-10-1（round11）：PS 复制族命名目标标志（比照 _COPY_T_RE 前置判据同款）。
# _PS_NAMED_ANY_RE=段内出现过该族标志（末位启发否决依据，`-Destination 非保护 CFG`
# 源位不再误弹）；五词表不动（规格 A4：named 前置条件保持全局在场检测）。
# F-11-3/Q-11-1（round12）：TARGET 词表收窄为目标词两词。
# F-12-1/F-12-2（round13）：全局 TARGET 词表压平了 per-cmd 语义（pwsh 活证：
# Tee-Object 的 -LiteralPath 是 -FilePath 指定集成员=输出目标，与 Copy-Item 的
# -LiteralPath=源参语义相反）——目标词表改按 cmd 分表，禁全局并集。
_PS_NAMED_ANY_RE = re.compile(
    r"-(?:Destination|FilePath|Path|Container|LiteralPath)\b", re.IGNORECASE)
_PS_TARGET_FLAGS = {"copy-item": r"Destination",
                    # HIGH-3：PS move 族与 copy-item 对称——Move-Item 目标参
                    # 同为 -Destination；Rename-Item 无 -Destination，其目标参
                    # 是 -NewName（PS 参数集仅 Path/LiteralPath+NewName），按
                    # 本 cmd 目标词分表纳入（禁全局并集纪律不变）。move 支的
                    # named 判定直接用本表三正则（不经五词表 ANY 门——ANY 表
                    # 无 NewName，加词会扰动 copy 支既有门控面）。
                    "move-item": r"Destination",
                    "rename-item": r"NewName",
                    "tee-object": r"FilePath|LiteralPath"}
# 尾锚=本 token 紧随本 cmd 目标标志即其绑定值；bind 形=段内该标志已绑定值（含
# 冒号/=形，等号形 pwsh 活证拒绝→仅作"已绑另一值"否决信号，不当绑定命中）。
_PS_TAIL_ANCHOR_RES = {c: re.compile(r"-(?:%s)\s*$" % w, re.IGNORECASE)
                       for c, w in _PS_TARGET_FLAGS.items()}
_PS_TGT_BIND_RES = {c: re.compile(r"-(?:%s)(?:\s|[:=])" % w, re.IGNORECASE)
                    for c, w in _PS_TARGET_FLAGS.items()}
# F-11-1（round12）冒号粘连按 cmd 分表（round13 参数化，实名 _PS_GLUED_NAMED_RES，
# Q13-E 注释实名修正——旧全局 _GLUED_NAMED_RE 已删）：
# `-Destination:<值>`/`-LiteralPath:<值>`（含引号值）；等号形活证拒绝=附录不修。
_PS_GLUED_NAMED_RES = {c: re.compile(r"^-(?:%s):(['\"]?)(\S+?)\1$" % w, re.IGNORECASE)
                       for c, w in _PS_TARGET_FLAGS.items()}
# F-12-3（round13）：成对外层引号（匹配输入剥一处专用，禁入 token 化——F-7-2）
_PAIR_QUOTE_RE = re.compile(r"^(['\"])(.*)\1$")
# Q-6-1（round7）：GNU 合法粘连短形 -t<dir> / -t=<dir>（cluster 在前、t 收尾，
# 余部即目标值，与 getopt 语义一致）；另收引号选项形 cp"-t" 等
# （shell 剥引号后与裸 -t 同义；字符类用 x27/x22 十六进制形避开 raw 串引号）。
_GLUED_T_RE = re.compile(r"^-[a-zA-Z]*t=?(\S+)$")
# F-11-1（round12）：PS 冒号粘连 `-Destination:<值>`/`-FilePath:<值>`（含引号值；
# 等号形/全词粘连 pwsh 活证拒绝=附录不修）。提取值段进 norm，判定走命名支语义。
# F-12-1/2（round13）：全局两词表压平 per-cmd 语义（Tee 目标含 LiteralPath），
# 由 _PS_GLUED_NAMED_RES 按 cmd 分表接管，旧全局形删除。
# S-1（round9 fix-009）：-o<file>/-O<file> 粘连提取（=形已有 _OUTPUT_FLAG_EQ_RE；--output 长形双 dash 开头不匹配本形）
# F-9-3（round10）：字符类 ^- → ^[-/]，收 cmd 原生 sort /O<file> 粘连方言
_GLUED_O_RE = re.compile(r"^[-/][a-zA-Z]*[oO](?!=)(\S+)$")
_COPY_T_QUOTED_RE = re.compile(r"[\x27\x22](?:-t|" + _TARGET_DIR_ABBR_FRAG + r")[\x27\x22]")
_INPLACE_I_RE = re.compile(r"(?:\s|^)-p?i(?![\w-])")   # -i / -pi / -i.bak / -pi.bak
_INPLACE_LONG_RE = re.compile(r"--in-place(?![\w-])")    # --in-place / --in-place=.bak
_OPEN_WAX_RE = re.compile(r"[wax]")

# execute_code 写形态正则（DR-10 / 3.2.3）
_OPEN_WRITE_RE = re.compile(          # open(路径, 模式)；容忍 r/b/f 字符串前缀
    # （M-2：位置第二参后允许追加参数如 encoding=；第二参亦可 mode= 命名形态）
    r"\bopen\s*\(\s*(?:[rbfuRBFU]{0,2})(?P<q1>['\"])(?P<path>.*?)(?P=q1)"
    r"\s*,\s*(?:mode\s*=\s*)?(?:[rbfuRBFU]{0,2})(?P<q2>['\"])(?P<mode>[^'\"]*)(?P=q2)"
    r"\s*[,\)]", re.DOTALL)
_PATH_WRITE_RE = re.compile(          # Path(路径).write_text/write_bytes/touch
    r"\bPath\s*\(\s*(?:[rbfuRBFU]{0,2})(['\"])(.*?)\1\s*\)\s*\.\s*"
    r"(?:write_text|write_bytes|touch)\s*\(", re.DOTALL)
_PATH_OPEN_RE = re.compile(           # Path(路径).open(模式)
    r"\bPath\s*\(\s*(?:[rbfuRBFU]{0,2})(['\"])(.*?)\1\s*\)\s*\.\s*open\s*\(\s*"
    r"(?:[rbfuRBFU]{0,2})(['\"])([^'\"]*)\3\s*\)", re.DOTALL)
_SHUTIL_COPY_RE = re.compile(         # shutil.copy/copyfile/copy2(源, 目标)
    # HIGH-2：func 命名组供调用方分流——copy/copy2 的目录目标有落位语义，
    # copyfile 目标为目录时真实抛错（无落位），只认其精确文件目标。
    r"\bshutil\.(?P<func>copy|copyfile|copy2)\s*\(\s*(?:[rbfuRBFU]{0,2})(['\"])(.*?)\2"
    r"\s*,\s*(?:[rbfuRBFU]{0,2})(['\"])(.*?)\4\s*\)", re.DOTALL)
_OS_OPEN_RE = re.compile(             # os.open(路径, 标志)
    r"\bos\.open\s*\(\s*(?:[rbfuRBFU]{0,2})(['\"])(.*?)\1\s*", re.DOTALL)
_TOOL_CALL_PATH_RE = re.compile(      # 代码内工具调用（N-5 三形态）：
    # write_file(path='x') / write_file('x',…) 位置参 / "path":'x' dict 形
    r"\b(?:hermes_tools\.)?(?:write_file|patch)\s*\(\s*(?:path\s*=\s*)?"
    r"(?:[rbfuRBFU]{0,2})(?P<q1>['\"])(?P<p1>.*?)(?P=q1)"
    r"|(?:'|\")path(?:'|\")\s*:\s*(?:[rbfuRBFU]{0,2})(?P<q2>['\"])(?P<p2>.*?)(?P=q2)",
    re.DOTALL)
_OS_WRITE_FLAGS = ("O_WRONLY", "O_RDWR", "O_CREAT", "O_APPEND", "O_TRUNC")
# 内嵌 shell 面（安全走查 F-A2）：execute_code 里 os.system / os.popen /
# subprocess.* 携带的 shell 命令字符串，复用 terminal 写矩阵判定。
# 命令行单参形态（cmd=整条 shell 命令行，可直接进 terminal 判定链）：
_OS_SYSTEM_RE = re.compile(
    r"\bos\.(?:system|popen|getstatusoutput)\s*\(\s*"
    r"(?:[rbfuRBFU]{0,2})(?P<q>['\"])(?P<cmd>.*?)(?P=q)", re.DOTALL)
# os.spawn*/os.exec* argv 族（N-1 评估后不做）：第一参是程序路径、写目标散在
# argv 后部，单参捕获只会半匹配（把程序名当命令行）形成假覆盖；正确判定需
# argv 语义解析，违背"不加复杂度"。降为声明边界（CHANGELOG）。
_SUBPROC_CALL_RE = re.compile(       # round3 N-1：subprocess. 限定形 + 裸词形两段
    r"\b(?:subprocess\.){1}(?:run|call|check_call|check_output"
    r"|Popen|getoutput|getstatusoutput)\s*\(")
# `from subprocess import run` 后的裸 run(...)：仅当代码含该 from-import 时才扫（防误拦）
# round4 F-3：门覆盖 from-import 的别名（run as r）/ 多行括号 / star（import *）
# 三形态，另收 `import subprocess as sp` 模块别名（组3→限定形按别名重建）。
_SUBPROC_IMPORTED_RE = re.compile(
    r"\bfrom\s+subprocess\s+import\s+(?:\(([^)]*)\)|([^\n#]*))"   # 括号形跨行
    r"|\bimport\s+subprocess\s+as\s+(\w+)", re.DOTALL)
_SUBPROC_FUNCS = ("run", "call", "check_call", "check_output", "Popen",
                  "getoutput", "getstatusoutput")
# M-1：terminal 段的内嵌 shell 载体——命令词为 shell 解释器且带 -c/-lc/-Command
# /-command-with-args，其引号内字符串是完整 shell 命令，递归复用 terminal 判定链。
_EMBED_SHELL_RE = re.compile(
    r"^\s*(?:pwsh|powershell(?:\.exe)?|cmd(?:\.exe)?|bash|sh|zsh|ksh|dash)"
    r"(?:\s+/[a-zA-Z]+)*"                       # cmd /c /k 等前导开关
    r"(?:\s+-NoProfile|\s+-NonInteractive|\s+[/-][a-zA-Z]+)*"
    r"\s+(?:-[lc]?c|-Command|-commandwithargs|/c|/k)\b"
    r"\s*(?P<q>['\"])(?P<body>.*?)(?P=q)\s*$", re.IGNORECASE | re.DOTALL)
# S-5（round9 fix-009）：载体裸形（引号体不成立时的 cmd /c copy… / pwsh -Command …）
_BARE_CARRIER_RE = re.compile(
    r"^\s*(?:pwsh|powershell(?:\.exe)?|cmd(?:\.exe)?|bash|sh|zsh|ksh|dash)"
    r"(?:\s+[/-][A-Za-z]\w*)*\s+(?:-[lc]?c|-Command|-commandwithargs|/c|/k)\b"
    r"(?P<rest>.*)$", re.IGNORECASE | re.DOTALL)
# 字符串字面量（subprocess 参数内容提取；list 形态逐项捕获后拼为命令文本）
_STR_LIT_RE = re.compile(r"(?:[rbfuRBFU]{0,2})(['\"])(.*?)\1", re.DOTALL)
# 互递归深度上限（terminal 内嵌 python ↔ execute_code 内嵌 shell）
_NEST_DEPTH_LIMIT = 3
# terminal 段内路径候选 token（引号整体或空白/符号分隔单词）
_PATH_TOKEN_RE = re.compile(r'"[^"]*"|\'[^\']*\'|[^\s;&|<>()]+')
# cd 目标捕获不跨越管道符（[^|]）：管道左侧的 cd 运行在子进程、不跨管道传播
# （设计 3.2.2），贪婪匹配会把管道后的写形态错误归因到 cd 目标。与
# _judge_terminal 的管道先行分段构成双保险（引号内管道等残余形态亦不外溢）。
_CD_PREFIX_RE = re.compile(r"^(?:cd|pushd)\s+(?:/d\s+)?([^|]+)$", re.IGNORECASE)
# tar -C/unzip -d/patch/ln/find -delete 需目标位语义解析或属
# 链接/改名族，按"不加复杂度"降为声明边界（CHANGELOG round3 记录）。
# 不含 robocopy（round4 F-4/R4-5）：robocopy 参数序是 src <dir> <file>——目标在
# 第 2 参、末位是文件名，cp 式"末位=目标"判定套不上，并入只会形成半匹配假覆盖
# （实测三参定向覆写漏拦）。正确处理需 robocopy 专属位参解析，违背"不加复杂度"
# → 降为声明边界（CHANGELOG）。注意：robocopy 写配置当前零兜底（不在复制族、
# 末位是文件名非目录，其余矩阵分支均不命中，round5 sa-1 F-Q1 实测），与其说
# "有兜底"不如如实登记为零覆盖边界。
_COPY_CMDS = ("cp", "copy", "install", "rsync",
              "copy-item", "tee-object")   # F-9-1（round10）：PS 复制族 cmdlet 并入同款判定
# H-2：`move`（cmd.exe 内建，目标位同为末位）与 mv/ren 同族——只加 `mv` 不加 `move`
# 会让"同一效果换命令名"仍零拦截（L-6.4 登记的 Windows 覆盖面缺口在 H-2 面上补）。
# HIGH-3：PS move 族 move-item/rename-item 同步纳入（与 copy-item 已在 _COPY_CMDS
# 对称）；本元组是 move 家族全链路单点门控（收集预扫/落位候选/矩阵 move 支/
# disposition 的 approve 分流共用），一次纳入即全链生效。此扩面同时惠及 config
# 面存量缺口（Move-Item/Rename-Item 写受保护配置此前 PASS，随 mv 同处置
# approve）——属预期内扩面，非附带漂移。静态口径注：Rename-Item 的 -NewName
# 真实 PS 语义不接受路径值，但守卫按 mv 落位同款静态候选近似（approve 过拦
# 无害：无效命令批准后由 PS 自身报错，零写入），不做 cmdlet 专属语义分叉。
_MOVE_CMDS = ("mv", "ren", "move", "move-item", "rename-item")
# 输出参数形态（FR-02③「等」字范围）：已知带输出文件参数的下载/输出命令
# （curl -o/-O、wget -O、sort -o 等）其输出参数语义明确为写目标 → 判写；
# 未知命令带 -o/-O 无法确定语义 → 放行（Q-03 低误拦优先，不为未知工具猜意图）。
_OUTPUT_FLAG_CMDS_RE = re.compile(r"\b(?:curl|wget|sort)\b", re.IGNORECASE)
_OUTPUT_FLAG_RE = re.compile(
    # F-10-2（round11）：短形组加 token 独立约束（(?:^|(?<=\s)) 前随空白/段首，
    # [-/]o 大小写双收由 IGNORECASE 承担）——路径/URL token 以 /o、/O、-o 收尾
    # 不再误命中（r10 放宽回归）；长形与 = 粘连链语义不变。
    # F-11-4（round12）：并 dash 专属 cluster 尾 o 支 `-{1,2}[a-zA-Z]*o`（getopt
    # `-so <file>` 与 `-o <file>` 同义，S-1 家族第三写法）；斜杠方言不参与——cmd
    # 无 cluster 语义，F-10-2 的 `ws/o` 归正不回潮；`[a-zA-Z]*` 不吃数字。
    r"(?:--output-document|--output|(?:^|(?<=\s))[-/]o|(?:^|(?<=\s))-{1,2}[a-zA-Z]*o)"
    r"\s*(?:=\s*)?$", re.IGNORECASE)
# F-11-2（round12）：引号包输出选项词 `curl "-o" <file>`（shell 剥引号后与裸 -o
# 同义，curl 活证真写；比照 _COPY_T_QUOTED_RE 先例，整词成对、内容不可选、不做
# 通用引号剥离——F-7-2 禁令不回潮）。
# Q13-A（round14）：并引号包 cluster 尾 o 支 `["'][-][a-zA-Z]*[oO]["']`——引号内
# = cluster 字母串且尾字母 o/O（`curl "-so" <CFG>` 与裸 -so 同义，活证真写）；
# 字符类比照 _OUTPUT_FLAG_RE dash cluster 支同款，单 dash 专属（双 dash 红线不扩），
# 值走既有后随 token 判定；整支在 _OUTPUT_FLAG_CMDS_RE 门后，门外 grep "-so" 零扰动。
_OUTPUT_QUOTED_RE = re.compile(
    r"[\x27\x22](?:-[oO]|--output(?:-document)?|-[a-zA-Z]*[oO])[\x27\x22]\s*$")
_OUTPUT_FLAG_EQ_RE = re.compile(
    r"(?:--output-document|--output|-o|-O)=(.*)$", re.IGNORECASE)
