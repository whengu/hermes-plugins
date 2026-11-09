#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# ════════════════════════════════════════════════════════════════════════════
# 【改动须知 · 必读】本文件的可编辑源在这里：
#     <工程根>/plugins/lf-normalizer/handler.py
#   （hermes-plugins git 仓库，用 git diff 审查、git 回滚）
#
# 绝对不要在部署目录改这个文件：
#     D:\myagent\.hermes\plugins\lf-normalizer\handler.py        ← 部署目标，只读
#     D:\myagent\.hermes\profiles\<p>\plugins\lf-normalizer\...  ← 部署目标，只读
#   部署目录的副本由部署流程从上面的源复制生成。在部署目录手改 = 下次部署被
#   静默覆盖，且线上与源不一致没人看得出来（本项目已因此丢过一次修复）。
#
# 正确流程：改源 → ty check + pyright 0 error → python test_handler.py 全绿
#           → 复制到各 profile → 逐文件 md5 校验 → 重启进程生效（不热加载）
# 详见本目录 design/design.md 与工程根 README.md。
# ════════════════════════════════════════════════════════════════════════════
"""lf-normalizer · post_tool_call 观察者：把 skill_manage 落盘的文本文件归一为 LF。

背景：`skill_manage` 经 `atomic_write_text()` 写盘，其文本分支未传 `newline`，
Python 按 `os.linesep` 翻译换行 —— Windows 上落 CRLF，与本工程 `.gitattributes`
的 `* text=auto eol=lf` 标准背离，且 `.sh` 被转 CRLF 后在 bash 下直接不可用。

本插件只做一件事：`skill_manage` 调用返回后，把它**刚解析到的那一个 skill 目录**内
白名单文本文件里的 CRLF/CR 归一为 LF。观察者语义，返回值恒 None，任何异常都不外抛。

三条防毁文件的不变式（改代码前先读）：
1. **内容级文本判定先于写入**：后缀白名单只是候选集，UTF-16/二进制内容一律不改
   （见 `_non_text_reason`）。写成坏内容再回滚不是可选方案——回滚本身也可能失败。
2. **原子落位**：目标文件永不被截断重写，走同目录临时文件 + fsync + `os.replace`。
3. **并发安全**：本进程内用模块级锁串行化；跨进程/外部编辑器用版本签名
   （dev/ino/mtime_ns/size）做 CAS，读到写之间目标变过就放弃，绝不覆盖对方的更新。
"""

from __future__ import annotations

import codecs
import importlib
import logging
import os
import re
import stat
import sys
import tempfile
import threading
from contextlib import suppress
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

TARGET_TOOL = "skill_manage"

#: 只归一这些后缀的文本文件；`.sh` 尤其重要（CRLF 会让 bash 报 `$'\r': command not found`）
TEXT_SUFFIXES = frozenset({".md", ".py", ".sh", ".json", ".yaml", ".yml", ".txt"})

#: 目录遍历跳过这些名字（缓存/锁/版本库，均不属于 skill 内容）
SKIP_DIR_NAMES = frozenset(
    {".git", ".locks", ".pytest_cache", "__pycache__", ".venv", "node_modules", ".mypy_cache", ".ruff_cache"}
)

#: 单文件字节上限（skill_manage 自身限制 1 MiB，这里留余量；超限跳过而非冒险）
MAX_FILE_BYTES = 4 * 1024 * 1024

#: 单次调用最多处理的 skill 数 / 文件数，给 hook 线程里的工作量一个硬上界。
#: MAX_SKILLS_PER_CALL 实际不可达：内核 `skill_manager_batch._BATCH_MAX_OPS = 20`，
#: 一批 operations 最多 20 个，去重后的 skill 名必然 ≤20。保留此值只作上界冗余。
MAX_SKILLS_PER_CALL = 32
MAX_FILES_PER_SKILL = 200

#: 本进程内的归一写入串行化。`post_tool_call` 的每个回调跑在独立 daemon 线程里
#: （内核 plugins_dispatch 起线程、调用方最多等 30s，超时被放弃但线程继续跑），同轮
#: 多个 `skill_manage` 会并发进入本模块 —— 没有这把锁就是无锁 read-modify-write，
#: 后写者会静默覆盖先写者的编辑。
_WRITE_LOCK = threading.Lock()

#: 等锁上限。回调线程有 30s 硬上限，等锁不能无限期：拿不到就放弃本轮（fail-open），
#: 文件在下一轮归一里仍会收敛；拿不到锁只意味着"这次没轮到"，不该拖住工具调用。
LOCK_TIMEOUT_SECONDS = 10.0

#: `\r+\n` 一律折叠成单个 `\n`。内核文本模式写盘会把模型给的 `\r\n` 变成 `\r\r\n`
#: （`\r` 原样保留、`\n` 被翻译成 `\r\n`），旧写法"先 `\r\n`→`\n` 再 `\r`→`\n`"会把它
#: 变成 `\n\n`，每行多出一个空行。
_CR_RUN_LF = re.compile(rb"\r+\n")

#: UTF-16/UTF-32 BOM。UTF-32-LE 的 BOM 以 UTF-16-LE 的 BOM 开头，**必须先判 32**。
_NON_UTF8_BOMS = (
    codecs.BOM_UTF32_LE,
    codecs.BOM_UTF32_BE,
    codecs.BOM_UTF16_LE,
    codecs.BOM_UTF16_BE,
)

#: 文件版本签名（st_dev, st_ino, st_mtime_ns, st_size）—— 用来回答"盘上这一份还是我刚
#: 读/写的那一份"。原子替换会换 inode，就地改写会改 mtime/size，两类外部写者都覆盖得到。
FileVersion = tuple[int, int, int, int]


class _StaleFile(Exception):
    """落位前发现目标已被并发写者改动 —— 必须放弃，不得覆盖。"""


def _version(path: Path) -> FileVersion | None:
    """读文件版本签名；stat 失败返回 None（调用方按"不可信"处理）。"""
    try:
        st = path.stat()
    except OSError:
        return None
    return (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size)


def _to_lf(data: bytes) -> bytes:
    """CRLF/CR → LF 的**唯一**变换实现（写入与校验共用，禁止两处各写一遍公式）。"""
    return _CR_RUN_LF.sub(b"\n", data).replace(b"\r", b"\n")


def _cr_stats(data: bytes) -> tuple[int, int]:
    """返回 (CRLF 组数, 孤立 CR 数)，仅用于日志。"""
    groups = _CR_RUN_LF.findall(data)
    return len(groups), data.count(b"\r") - sum(len(group) - 1 for group in groups)


def _non_text_reason(data: bytes) -> str | None:
    r"""内容级判定：不是 UTF-8 文本时返回原因，是文本返回 None。

    后缀白名单只决定"这个文件值不值得看"，**不能**当作"这是文本"的判据：UTF-16LE 的
    CRLF 是 ``0D 00 0A 00``（字节对 ``\r\n`` 根本不出现），二进制文件里也照样有 0x0D。
    只按后缀 + ``b"\r" in before`` 判定，就会按字节把这类文件改坏（UTF-16 每行变两行、
    二进制结构破坏），而写后校验用的是同一个错误变换，必然"校验通过"、不会回滚。
    """
    if data.startswith(_NON_UTF8_BOMS):
        return "UTF-16/UTF-32 BOM"
    if b"\x00" in data:
        return "含 NUL 字节"
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return "非 UTF-8 编码"
    return None


def _atomic_write_bytes(path: Path, data: bytes, *, expected_version: FileVersion | None = None) -> FileVersion:
    """同目录临时文件 + fsync + `os.replace` 原子落位，返回**刚落位那一份**的版本签名。

    绝不用 ``Path.write_bytes``：它是 ``open("wb")`` 先截断再写，进程在中间被杀就把
    SKILL.md / .sh 留成空文件或半截内容——等于把内核 `atomic_write_text` 的原子保证
    原地降级掉。临时文件与目标同目录，保证 ``os.replace`` 是同一卷上的原子重命名。

    *expected_version* 给定时先做一次 CAS：目标当前版本必须仍等于它，否则抛
    :class:`_StaleFile`，一个字节都不写。这把"读到写"的竞争窗口压到 stat→replace 之间。
    """
    try:
        mode: int | None = stat.S_IMODE(path.stat().st_mode)
    except OSError:
        mode = None

    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
            # 在关闭/替换前取签名：这个 fd 指向的一定是"我准备落位的那一份"。
            published = os.fstat(handle.fileno())
        if mode is not None:
            # 先 chmod 临时文件再替换：目标不会经历 mkstemp 的 0600 中间态。
            with suppress(OSError):
                os.chmod(tmp_path, mode)
        if expected_version is not None and _version(path) != expected_version:
            raise _StaleFile(str(path))
        os.replace(tmp_path, path)
    except BaseException:
        with suppress(OSError):
            os.unlink(tmp_path)
        raise
    return (published.st_dev, published.st_ino, published.st_mtime_ns, published.st_size)


def _is_link_like(entry: Path) -> bool:
    """符号链接 / 目录 junction 一律视为"链接"（不跟随）。

    Windows 上 ``Path.is_symlink()`` 对目录 junction（``mklink /J``）返回 **False**，而
    ``is_dir()`` 返回 True —— 只看 is_symlink 就会递归进 junction，跑到 skill 目录之外
    去改文件。Python ≥3.12 用 ``is_junction()``；更老的解释器退回 lstat 的 reparse-point
    属性位（该降级分支会顺带拒绝其他 reparse point）。
    """
    try:
        if entry.is_symlink():
            return True
    except OSError:
        return True

    is_junction = getattr(entry, "is_junction", None)
    if is_junction is not None:
        try:
            if is_junction():
                return True
        except OSError:
            return True
        return False

    try:  # Python < 3.12 的降级分支
        attrs = getattr(entry.lstat(), "st_file_attributes", 0)
    except OSError:
        return True
    return bool(attrs & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0))


def _skill_names_from_args(args: Any) -> list[str]:
    """从 skill_manage 入参里取被操作的 skill 名（保序去重）。

    三种形态都要兼容（与内核 `skill_manager_batch` 的 `default_name` 语义对齐）：
    - 正常形态：``{"operations": [{"name": ..., "action": ...}, ...]}``
    - 顶层 default_name：``{"name": "x", "operations": [{"action": ...}]}``
      （内核 op 缺 ``name`` 时回退顶层 ``name``；忽略它会导致整批静默不归一）
    - 单操作形态：``{"name": ..., "action": ...}``（顶层直接给字段）
    """
    if not isinstance(args, dict):
        return []

    default_name = args.get("name")
    if isinstance(default_name, str) and default_name.strip():
        default_name = default_name.strip()
    else:
        default_name = None

    raw_ops: list[Any]
    operations = args.get("operations")
    if isinstance(operations, list):
        raw_ops = operations
    elif default_name is not None:
        raw_ops = [args]
    else:
        return []

    names: list[str] = []
    seen: set[str] = set()
    for op in raw_ops:
        if not isinstance(op, dict):
            continue
        name = op.get("name") or default_name
        if not isinstance(name, str) or not name.strip():
            continue
        name = name.strip()
        if name not in seen:
            seen.add(name)
            names.append(name)
        if len(names) >= MAX_SKILLS_PER_CALL:
            logger.warning(
                "lf-normalizer: skill 名数量达到上限 %d，其余未处理", MAX_SKILLS_PER_CALL
            )
            break
    return names


def resolver_available() -> bool:
    """加载期探测：`tools.skill_manager_tool._find_skill` 是否真的可用。

    只判模块存在不够：上游把 `_find_skill` 改名/删除时模块仍在，探测会假阳性，插件
    照样注册、直到运行期每次调用才 WARNING —— 这正是 MEDIUM-6 要消除的失效形态。
    这里 import 模块并 ``getattr(..., "_find_skill")`` 一次（与审查建议一致）；导入失败
    或属性缺失都返回 False，由 ``register()`` 留一条 ERROR 并拒绝注册。导入发生在插件
    加载阶段，模块属于内核工具面；环境里根本导入不了时，插件本来也无法工作。
    """
    module = sys.modules.get("tools.skill_manager_tool")
    if module is None:
        try:
            module = importlib.import_module("tools.skill_manager_tool")
        except Exception:  # ImportError / 内核模块初始化失败
            return False
    try:
        return callable(getattr(module, "_find_skill", None))
    except Exception:  # 模块级 __getattr__ 抛错等异常形态
        return False


def _resolve_skill_dir(name: str) -> Path | None:
    """复用 skill_manage 自己的解析（`_find_skill`），保证与工具真实落点一致。

    `_find_skill` 遍历 `get_all_skills_dirs()`，**含 `skills.external_dirs`**，所以
    外部 skill 目录、多 profile、`skills.create_dir` 都能跟随，不会出现"工具能写到、
    插件归一不到"的死角。解析不到（含 delete 之后目录已消失）返回 None。

    这是本插件对内核唯一一处强耦合（`_find_skill` 是下划线私有，内核插件准入 lint 会
    报 private core imports）。因此**每个失败分支都必须 WARNING 留痕**：静默返回 None
    会让"上游签名变了"和"插件没运行"在日志上完全一样。
    """
    try:
        # 动态导入：本插件运行在 Hermes 进程内，`tools` 包对静态检查器不可见；
        # 同时延迟到调用期，避免插件加载期依赖工具模块。
        module = importlib.import_module("tools.skill_manager_tool")
        find_skill = getattr(module, "_find_skill")
    except Exception as exc:  # ImportError / 属性缺失
        logger.warning("lf-normalizer: 无法获取 _find_skill，跳过归一：%s", exc)
        return None

    try:
        found = find_skill(name)
    except Exception as exc:
        logger.warning("lf-normalizer: 解析 skill '%s' 失败，跳过：%s", name, exc)
        return None

    if not isinstance(found, dict):
        logger.warning("lf-normalizer: _find_skill('%s') 返回 %s，非预期结构，跳过", name, type(found).__name__)
        return None
    path = found.get("path")
    if path is None:
        logger.warning("lf-normalizer: _find_skill('%s') 结果缺 path 字段，跳过", name)
        return None
    try:
        resolved = Path(path)
    except TypeError as exc:
        logger.warning("lf-normalizer: _find_skill('%s') 的 path 无法转 Path（%r）：%s", name, path, exc)
        return None
    if not resolved.is_dir():
        logger.warning("lf-normalizer: _find_skill('%s') 解析出的目录不存在：%s", name, resolved)
        return None
    return resolved


def _iter_candidate_files(skill_dir: Path) -> list[Path]:
    """skill 目录内的白名单文本文件（不跟随符号链接/junction，跳过缓存目录，硬上限）。"""
    out: list[Path] = []
    stack: list[Path] = [skill_dir]
    while stack:
        current = stack.pop()
        try:
            entries = sorted(current.iterdir())
        except OSError:
            continue
        for entry in entries:
            try:
                if _is_link_like(entry):
                    continue
                if entry.is_dir():
                    if entry.name in SKIP_DIR_NAMES or entry.name.startswith("."):
                        continue
                    stack.append(entry)
                elif entry.is_file() and entry.suffix.lower() in TEXT_SUFFIXES:
                    out.append(entry)
                    if len(out) >= MAX_FILES_PER_SKILL:
                        # 截断不许静默：超大 skill 目录里本次真正被改的那个文件可能正好
                        # 落在截断之外，不记一条就事后无痕。
                        logger.warning(
                            "lf-normalizer: %s 候选文件达到上限 %d，其余未处理（截断位置由遍历顺序决定）",
                            skill_dir, MAX_FILES_PER_SKILL,
                        )
                        return out
            except OSError:
                continue
    return out


def normalize_file(path: Path) -> str:
    """把单个文件归一为 LF。

    返回状态：
    - ``normalized``：已归一并落位
    - ``clean``：本来就无 CR，不打开写句柄（幂等，不动 mtime）
    - ``empty``：0 字节，拒绝写回
    - ``too_large``：超过 `MAX_FILE_BYTES`（读之前先按 stat 挡，不把大文件读进内存）
    - ``skipped_binary``：内容不是 UTF-8 文本（UTF-16/32 BOM、含 NUL、严格 UTF-8 解码失败）
    - ``changed``：读到写期间检测到并发写者，本轮放弃（绝不覆盖对方内容）
    - ``rolled_back``：落位后重读与写入不一致、且确认盘上就是自己那一份，已原子回滚原字节
    - ``error``：读/写/校验读失败（含回滚失败，需人工处理）

    硬性顺序（顺序错了会毁文件，勿改）：先 stat 挡超限 → 一次读满 → 断言非空 →
    判"无需改动" → 内容级文本判定 → 版本签名 CAS → 原子写 → 重读校验。
    文本模式写回会再次触发 `os.linesep` 翻译，等于白干；先开写句柄再读会把文件截断成 0 字节。
    """
    version_before = _version(path)
    if version_before is None:
        logger.warning("lf-normalizer: 读取失败（stat），跳过 %s", path)
        return "error"
    if version_before[3] > MAX_FILE_BYTES:
        logger.warning("lf-normalizer: 文件超过上限，跳过 %s（%d 字节）", path, version_before[3])
        return "too_large"

    try:
        before = path.read_bytes()
    except OSError as exc:
        logger.warning("lf-normalizer: 读取失败，跳过 %s：%s", path, exc)
        return "error"

    if not before:
        return "empty"                       # 断言非空：拒绝为"归一"写回任何空内容
    if len(before) > MAX_FILE_BYTES:
        logger.warning("lf-normalizer: 文件在读入期间超过上限，跳过 %s（%d 字节）", path, len(before))
        return "too_large"
    if b"\r" not in before:
        return "clean"                       # 已是纯 LF：不开写句柄，幂等

    reason = _non_text_reason(before)
    if reason is not None:
        # 与 too_large 同口径的 WARNING：白名单后缀却没归一，操作员要知道"为什么没动它"。
        logger.warning("lf-normalizer: 内容非 UTF-8 文本（%s），跳过 %s", reason, path)
        return "skipped_binary"

    # 读到写之间目标被换过（dev/ino/mtime/size 任一变化）就放弃：手里的 before 已过期，
    # 继续写会把对方的更新静默覆盖。
    version_read = _version(path)
    if version_read is None:
        logger.warning("lf-normalizer: 读取后无法 stat（文件被删除或不可访问），本轮跳过 %s", path)
        return "changed"
    if version_read != version_before:
        logger.warning("lf-normalizer: 读取期间文件被并发改动，本轮跳过 %s", path)
        return "changed"

    crlf, lone_cr = _cr_stats(before)
    after = _to_lf(before)

    try:
        published = _atomic_write_bytes(path, after, expected_version=version_before)
    except _StaleFile:
        logger.warning("lf-normalizer: 落位前文件被并发改动，已放弃写入 %s", path)
        return "changed"
    except OSError as exc:
        logger.warning("lf-normalizer: 写回失败 %s：%s", path, exc)
        return "error"

    try:
        check = path.read_bytes()
    except OSError as exc:  # pragma: no cover - 极端IO
        logger.warning("lf-normalizer: 校验读取失败 %s：%s", path, exc)
        return "error"

    # 校验不变式：重读内容必须与写入字节精确相等。`after` 由 `_to_lf` 产出、天然不含 CR，
    # 故无需再单独断言 CR 计数；"把结果换回 CRLF 是否等于原文"那种写法在混合行尾输入下
    # 必然误判（会把正确的归一回滚掉）。
    if check != after:
        # 盘上不是我刚写的那一份：先分清"我写坏了"还是"别人后来写了"。分不清就回滚，
        # 等于拿比当前磁盘更旧的内容覆盖并发写者（HIGH-1 的第二条丢更新路径）。
        if _version(path) == published:
            try:
                _atomic_write_bytes(path, before, expected_version=published)
            except _StaleFile:
                logger.error("lf-normalizer: 回滚前内容又被改动，放弃回滚以免覆盖对方内容 %s", path)
                return "changed"
            except OSError as exc:  # pragma: no cover - 极端IO
                logger.error("lf-normalizer: 校验失败且回滚失败 %s：%s —— 需人工处理", path, exc)
                return "error"
            logger.error("lf-normalizer: 归一后校验不通过（盘上仍是我写入的那一份），已原子回滚原内容 %s", path)
            return "rolled_back"
        logger.error("lf-normalizer: 归一后内容已被并发写者替换，放弃回滚以保留对方内容 %s", path)
        return "changed"

    # 关键事件必须 WARNING 级：Hermes 侧 `hermes_logging.setup_logging()` 把 config.yaml
    # 的 `logging.level` 同时用作 root logger 与 agent.log handler 的级别，当前配置为
    # WARNING 时 INFO 在 root 处就被过滤、永不落盘——归一成功若记 INFO 等于零留痕，
    # "fail-open 静默失效"将无从验收。级别选择是验收前提，不是风格偏好。
    logger.warning(
        "lf-normalizer: 归一 %s（CRLF=%d 孤立CR=%d，字节 %d→%d）",
        path, crlf, lone_cr, len(before), len(check),
    )
    return "normalized"


def on_post_tool_call(tool_name: str | None = None, args: Any = None, **_kwargs: Any) -> None:
    """`post_tool_call` 观察者：仅对 `skill_manage` 生效，其余工具零副作用。

    返回值恒 None（观察者不得改写工具结果）。任何异常都在此吞掉并告警 —— 框架侧对
    hook 异常只做 debug 级兜底，插件绝不能干扰被观察的工具调用本身。

    已知边界：只覆盖**即时写盘**的 `skill_manage`。若 `skills.write_approval: true`，
    写入被暂存、真正落盘发生在用户 `/skills approve` 的回放路径里（不经 `model_tools`，
    没有 `post_tool_call`），本插件在那条路径上不生效（见 plugin.yaml description）。
    """
    if tool_name != TARGET_TOOL:
        return None

    try:
        names = _skill_names_from_args(args)
        if not names:
            return None

        counts: dict[str, int] = {}
        for name in names:
            skill_dir = _resolve_skill_dir(name)
            if skill_dir is None:
                # 降级分支必须 WARNING：目录解析不到意味着"工具写了盘、插件却没核对过"，
                # 静默跳过与"插件根本没运行"无法区分（delete 操作后目录消失也会到这里，
                # 属预期内降级，频率与 delete 同阶，不构成刷屏）。
                logger.warning("lf-normalizer: 未解析到 skill 目录，跳过：%s", name)
                continue
            # 收集 + 逐文件归一必须在同一临界区：hook 回调各跑在自己的 daemon 线程，
            # 无锁时两个线程会对同一目录同时做 read-modify-write（后写者覆盖先写者）。
            if not _WRITE_LOCK.acquire(timeout=LOCK_TIMEOUT_SECONDS):
                logger.warning(
                    "lf-normalizer: 等待写锁超过 %.0fs，本轮跳过 %s（下一轮仍会收敛）",
                    LOCK_TIMEOUT_SECONDS, name,
                )
                continue
            try:
                for target in _iter_candidate_files(skill_dir):
                    status = normalize_file(target)
                    counts[status] = counts.get(status, 0) + 1
            finally:
                _WRITE_LOCK.release()

        # 汇总只走 DEBUG：留痕与可见性已由 normalize_file 的逐文件 WARNING/ERROR 承担
        # （normalized→WARNING，rolled_back→ERROR，error/too_large/skipped_binary→WARNING），
        # 汇总行纯属重复且违反"动一次盘只记一条"的降噪要求；当前日志级别下 INFO 本就不落盘，
        # 保留 INFO 分支只会制造"看起来有日志"的假象。
        logger.debug("lf-normalizer: skill=%s 明细=%s", ",".join(names), counts)
        return None
    except Exception as exc:
        logger.warning("lf-normalizer: 处理异常，已忽略（不影响 skill_manage 结果）：%s", exc)
        return None
