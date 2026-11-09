#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# ════════════════════════════════════════════════════════════════════════════
# 【改动须知 · 必读】可编辑源在 hermes-plugins 工程：plugins/lf-normalizer/test_handler.py
#   部署目录（D:\myagent\.hermes\plugins\... 与各 profile）是只读副本，改动请改工程源。
# ════════════════════════════════════════════════════════════════════════════
"""lf-normalizer 单测 —— 直接调回调，不起 Hermes。

运行：``python test_handler.py``（无需 pytest；退出码 0 = 全绿）。

不测符号链接分支：Windows 建符号链接需特权账户，测试不引入特权依赖。
目录 junction 有独立用例（``mklink /J`` 不需要特权），锁的是"junction 不许被递归进去"。
"""

from __future__ import annotations

import codecs
import importlib.util
import inspect
import logging
import os
import re
import subprocess
import sys
import tempfile
import threading
import types
from pathlib import Path
from typing import Any, Callable, Literal

HERE = Path(__file__).resolve().parent

REGISTRY: dict[str, Path] = {}
FIND_SKILL_RAISES = {"on": False}


def _fake_find_skill(name: str) -> dict[str, Any] | None:
    """替身：行为对齐 tools.skill_manager_tool._find_skill 的 ``{"path": Path}`` 约定。"""
    if FIND_SKILL_RAISES["on"]:
        raise RuntimeError("模拟解析故障")
    path = REGISTRY.get(name)
    return {"path": path} if path is not None else None


def _install_stub() -> None:
    pkg = types.ModuleType("tools")
    mod = types.ModuleType("tools.skill_manager_tool")
    setattr(mod, "_find_skill", _fake_find_skill)
    setattr(pkg, "skill_manager_tool", mod)
    sys.modules["tools"] = pkg
    sys.modules["tools.skill_manager_tool"] = mod


def _load_handler():
    spec = importlib.util.spec_from_file_location("lf_normalizer_handler_test", str(HERE / "handler.py"))
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _load_plugin_entry():
    """把 ``__init__.py`` 当包加载（与内核 hermes_plugins.<slug> 的加载形态一致）。"""
    spec = importlib.util.spec_from_file_location(
        "lf_normalizer_entry_test", str(HERE / "__init__.py"), submodule_search_locations=[str(HERE)]
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _FakeCtx:
    """register() 的接线探针：只记录注册调用。"""

    def __init__(self) -> None:
        self.hooks: list[tuple[str, Any]] = []

    def register_hook(self, name: str, fn: Any) -> None:
        self.hooks.append((name, fn))


def _make_skill(root: Path, name: str, files: dict[str, bytes]) -> Path:
    skill_dir = root / name
    for rel, data in files.items():
        target = skill_dir / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    skill_dir.mkdir(parents=True, exist_ok=True)
    REGISTRY[name] = skill_dir
    return skill_dir


def _cr_count(p: Path) -> int:
    return p.read_bytes().count(b"\r")


def _manifest_hooks() -> list[str]:
    """解析 `plugin.yaml` 的 `provides_hooks` 列表。

    不能用 ``"post_tool_call" in manifest_text``：description 里也提到这个 hook 名，
    删掉整个 ``provides_hooks`` 段后该断言仍然通过（名实不符的空断言）。
    """
    text = (HERE / "plugin.yaml").read_text(encoding="utf-8")
    block = re.search(r"(?ms)^provides_hooks:\s*\n((?:[ \t]+-[^\n]*\n)+)", text)
    if block is None:
        return []
    return [item.strip().strip("\"'") for item in re.findall(r"^[ \t]*-[ \t]*(\S+)", block.group(1), re.M)]


class _LogCapture(logging.Handler):
    """捕获 handler 模块 logger 的记录（标准库手段，不依赖 pytest）。

    用法：``with _LogCapture(handler_module) as cap: ...`` —— 进入时把该 logger 临时
    降到 DEBUG（否则高级别记录虽发得出、低级别记录会被 root 级别挡掉，捕不全），
    退出时恢复原级别并摘除 handler，不污染其他用例。
    """

    def __init__(self, module: Any) -> None:
        super().__init__(level=logging.DEBUG)
        self._module = module
        self._saved_level: int = logging.NOTSET
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)

    def __enter__(self) -> "_LogCapture":
        lg = self._module.logger
        self._saved_level = lg.level
        lg.addHandler(self)
        lg.setLevel(logging.DEBUG)
        return self

    def __exit__(self, *exc: Any) -> Literal[False]:  # 永不吞异常，with 后的断言必定执行
        lg = self._module.logger
        lg.removeHandler(self)
        lg.setLevel(self._saved_level)
        return False

    def at_or_above(self, level: int) -> list[logging.LogRecord]:
        return [r for r in self.records if r.levelno >= level]

    def messages(self, needle: str) -> list[str]:
        return [r.getMessage() for r in self.records if needle in r.getMessage()]


# --------------------------------------------------------------------------- #
# 用例（每个函数一个场景，签名 fn(root) ；抛 AssertionError 即失败）
# --------------------------------------------------------------------------- #

def case_other_tool_untouched(handler, root: Path) -> None:
    skill = _make_skill(root, "other-tool", {"SKILL.md": b"# a\r\nb\r\n"})
    before = (skill / "SKILL.md").read_bytes()
    assert handler.on_post_tool_call("terminal", {"command": "ls"}) is None
    assert (skill / "SKILL.md").read_bytes() == before, "非 skill_manage 工具不得触碰文件"


def case_crlf_to_lf(handler, root: Path) -> None:
    skill = _make_skill(root, "crlf-skill", {"SKILL.md": b"# t\r\nline2\r\n"})
    ret = handler.on_post_tool_call("skill_manage", {"operations": [{"name": "crlf-skill", "action": "patch"}]})
    assert ret is None, "观察者必须返回 None"
    data = (skill / "SKILL.md").read_bytes()
    assert data == b"# t\nline2\n", f"应归一为 LF，实得 {data!r}"


def case_clean_file_untouched(handler, root: Path) -> None:
    skill = _make_skill(root, "clean-skill", {"SKILL.md": b"# lf\nalready\n"})
    target = skill / "SKILL.md"
    before_bytes, before_mtime = target.read_bytes(), target.stat().st_mtime_ns
    handler.on_post_tool_call("skill_manage", {"operations": [{"name": "clean-skill", "action": "patch"}]})
    assert target.read_bytes() == before_bytes
    assert target.stat().st_mtime_ns == before_mtime, "已 LF 的文件不得被重写（幂等）"


def case_mixed_endings(handler, root: Path) -> None:
    skill = _make_skill(root, "mixed-skill", {"SKILL.md": b"a\r\nb\rc\n"})
    handler.on_post_tool_call("skill_manage", {"operations": [{"name": "mixed-skill", "action": "patch"}]})
    assert (skill / "SKILL.md").read_bytes() == b"a\nb\nc\n", "CRLF 与孤立 CR 都应归一"


def case_empty_file_not_truncated(handler, root: Path) -> None:
    skill = _make_skill(root, "empty-skill", {"SKILL.md": b""})
    target = skill / "SKILL.md"
    handler.on_post_tool_call("skill_manage", {"operations": [{"name": "empty-skill", "action": "write_file",
                                                              "file_path": "references/x.md"}]})
    assert target.stat().st_size == 0, "空文件必须保持 0 字节（防截断回归）"


def case_non_whitelist_untouched(handler, root: Path) -> None:
    skill = _make_skill(root, "bin-skill", {"SKILL.md": b"a\r\n", "assets/blob.bin": b"x\r\ny\r\n"})
    before = (skill / "assets" / "blob.bin").read_bytes()
    handler.on_post_tool_call("skill_manage", {"operations": [{"name": "bin-skill", "action": "patch"}]})
    assert (skill / "assets" / "blob.bin").read_bytes() == before, "非白名单后缀不得改写"
    assert _cr_count(skill / "SKILL.md") == 0


def case_sh_normalized(handler, root: Path) -> None:
    skill = _make_skill(root, "sh-skill", {"scripts/run.sh": b"echo hi\r\necho bye\r\n"})
    handler.on_post_tool_call("skill_manage", {"operations": [{"name": "sh-skill", "action": "write_file"}]})
    assert (skill / "scripts" / "run.sh").read_bytes() == b"echo hi\necho bye\n", ".sh 必须是 LF"


def case_multiple_operations(handler, root: Path) -> None:
    a = _make_skill(root, "multi-a", {"SKILL.md": b"a\r\n"})
    b = _make_skill(root, "multi-b", {"references/r.md": b"b\r\n"})
    handler.on_post_tool_call("skill_manage", {"operations": [
        {"name": "multi-a", "action": "patch"}, {"name": "multi-b", "action": "patch"}]})
    assert _cr_count(a / "SKILL.md") == 0 and _cr_count(b / "references" / "r.md") == 0, "批量应全部覆盖"


def case_single_op_form(handler, root: Path) -> None:
    skill = _make_skill(root, "single-op", {"SKILL.md": b"a\r\n"})
    handler.on_post_tool_call("skill_manage", {"name": "single-op", "action": "patch"})
    assert _cr_count(skill / "SKILL.md") == 0, "兼容顶层单操作形态"


def case_unknown_skill(handler, root: Path) -> None:
    ret = handler.on_post_tool_call("skill_manage", {"operations": [{"name": "no-such-skill", "action": "patch"}]})
    assert ret is None, "解析不到时必须跳过且不上抛（降级留痕的可见性由 WARNING 用例单独断言）"


def case_find_skill_raises(handler, root: Path) -> None:
    FIND_SKILL_RAISES["on"] = True
    try:
        assert handler.on_post_tool_call("skill_manage", {"operations": [{"name": "x", "action": "patch"}]}) is None
    finally:
        FIND_SKILL_RAISES["on"] = False


def case_bad_args(handler, root: Path) -> None:
    for bad in (None, "not-a-dict", 123, [], {"operations": "nope"}, {"operations": [None, {"name": ""}]}):
        assert handler.on_post_tool_call("skill_manage", bad) is None, f"脏入参必须安全返回：{bad!r}"


def case_hidden_dirs_skipped(handler, root: Path) -> None:
    skill = _make_skill(root, "hidden-skill", {
        ".locks/x.md": b"keep\r\n", "SKILL.md": b"fix\r\n", "references/deep.md": b"fix\r\n"})
    handler.on_post_tool_call("skill_manage", {"operations": [{"name": "hidden-skill", "action": "patch"}]})
    assert _cr_count(skill / ".locks" / "x.md") == 1, "隐藏/缓存目录不得触碰"
    assert _cr_count(skill / "SKILL.md") == 0 and _cr_count(skill / "references" / "deep.md") == 0


def case_cr_run_collapse(handler, root: Path) -> None:
    r"""``\r\r\n`` 只能变成**一个** ``\n``（内核文本写盘会把 ``\r\n`` 变 ``\r\r\n``）。"""
    skill = _make_skill(root, "crcollapse-skill", {
        "a.md": b"a\r\r\nb", "b.md": b"a\r\nb", "c.md": b"a\rb", "d.md": b"a\r\r\r\nb"})
    for rel in ("a.md", "b.md", "c.md", "d.md"):
        assert handler.normalize_file(skill / rel) == "normalized", f"{rel} 应被归一"
        data = (skill / rel).read_bytes()
        assert data == b"a\nb", f"{rel} 应归一为 a\\nb，实得 {data!r}"


def case_utf16_content_skipped(handler, root: Path) -> None:
    """白名单后缀 + UTF-16 内容：必须 skipped_binary，一个字节都不许改。"""
    raw = "a\r\nb\r\n".encode("utf-16-le")          # 61 00 0D 00 0A 00 62 00 0D 00 0A 00
    skill = _make_skill(root, "utf16-skill", {"SKILL.md": raw})
    target = skill / "SKILL.md"
    status = handler.normalize_file(target)
    assert status == "skipped_binary", f"UTF-16 内容应 skipped_binary，实得 {status}"
    assert target.read_bytes() == raw, "UTF-16 内容不得被按字节改坏"
    handler.on_post_tool_call("skill_manage", {"operations": [{"name": "utf16-skill", "action": "patch"}]})
    assert target.read_bytes() == raw, "整目录归一也不得碰 UTF-16 文件"


def case_utf16_bom_skipped(handler, root: Path) -> None:
    raw = codecs.BOM_UTF16_LE + "a\r\nb\r\n".encode("utf-16-le")
    skill = _make_skill(root, "utf16bom-skill", {"notes.txt": raw})
    target = skill / "notes.txt"
    with _LogCapture(handler) as cap:
        status = handler.normalize_file(target)
    assert status == "skipped_binary", f"带 BOM 的 UTF-16 应 skipped_binary，实得 {status}"
    assert target.read_bytes() == raw
    assert cap.messages("非 UTF-8 文本"), "跳过非文本文件必须 WARNING 留痕（不许静默不动）"


def case_binary_bytes_in_md_skipped(handler, root: Path) -> None:
    raw = b"PK\x03\x04\x00\x00\r\nbinary\r\n\x00"
    skill = _make_skill(root, "binary-md-skill", {"SKILL.md": raw})
    target = skill / "SKILL.md"
    with _LogCapture(handler) as cap:
        status = handler.normalize_file(target)
    assert status == "skipped_binary", f"含 NUL 的二进制内容应 skipped_binary，实得 {status}"
    assert target.read_bytes() == raw, "二进制内容不得被改写"
    assert any("含 NUL" in msg for msg in cap.messages("非 UTF-8 文本")), "日志应说明具体原因"


def case_non_utf8_text_skipped(handler, root: Path) -> None:
    raw = "caf\xe9\r\n".encode("latin-1")            # 0xE9 不是合法 UTF-8
    skill = _make_skill(root, "latin1-skill", {"SKILL.md": raw})
    target = skill / "SKILL.md"
    assert handler.normalize_file(target) == "skipped_binary"
    assert target.read_bytes() == raw


def case_batch_default_name(handler, root: Path) -> None:
    """``{"name": x, "operations": [{... 无 name ...}]}``：内核按 default_name 解析，
    插件不同步这个语义就会整批静默不归一（`skill_manager_batch.py` 的 default_name）。"""
    skill = _make_skill(root, "default-name-skill", {"SKILL.md": b"a\r\n"})
    ret = handler.on_post_tool_call("skill_manage", {
        "name": "default-name-skill", "operations": [{"action": "patch"}]})
    assert ret is None
    assert _cr_count(skill / "SKILL.md") == 0, "op 缺 name 时必须回退顶层 default_name"


def case_junction_not_followed(handler, root: Path) -> None:
    """目录 junction 上 `is_symlink()` 返回 False：不单独判就会被递归进 skill 目录之外。"""
    if os.name != "nt":
        print("      (跳过：junction 用例仅 Windows)")
        return
    skill = _make_skill(root, "junction-skill", {"SKILL.md": b"a\r\n"})
    outside = root / "outside-target"
    outside.mkdir(parents=True, exist_ok=True)
    victim = outside / "victim.md"
    victim.write_bytes(b"x\r\ny\r\n")

    link = skill / "linked"
    proc = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(outside)],
                          capture_output=True, text=True)
    assert proc.returncode == 0, f"创建 junction 失败：{proc.stdout}{proc.stderr}"

    handler.on_post_tool_call("skill_manage", {"operations": [{"name": "junction-skill", "action": "patch"}]})
    assert _cr_count(victim) == 2, "junction 指向的目录在 skill 目录之外，绝不能被归一"
    assert _cr_count(skill / "SKILL.md") == 0, "skill 目录自身的文件仍要归一"


def case_write_failure_keeps_content(handler, root: Path) -> None:
    """写异常被捕获且内容不变（原名"不留半截"名不副实：抛异常时根本没写）。"""
    skill = _make_skill(root, "wfail-skill", {"SKILL.md": b"a\r\nb\r\n"})
    target = skill / "SKILL.md"
    before = target.read_bytes()
    real_write = handler._atomic_write_bytes

    def _boom(path: Path, data: bytes, *, expected_version: Any = None) -> Any:
        raise OSError("模拟写失败")

    setattr(handler, "_atomic_write_bytes", _boom)
    try:
        status = handler.normalize_file(target)
    finally:
        setattr(handler, "_atomic_write_bytes", real_write)
    assert status == "error", f"写失败应报 error，实得 {status}"
    assert target.read_bytes() == before, "写失败不得留下半截内容"


def case_atomic_replace_failure_keeps_target(handler, root: Path) -> None:
    """落位失败（os.replace 抛错）→ 目标保持原内容、临时文件被清理（原子写不变式）。"""
    skill = _make_skill(root, "atomic-fail-skill", {"SKILL.md": b"a\r\nb\r\n"})
    target = skill / "SKILL.md"
    before = target.read_bytes()
    real_replace = os.replace

    def _boom(src: Any, dst: Any) -> None:
        raise OSError("模拟 replace 失败")

    setattr(os, "replace", _boom)
    try:
        try:
            handler._atomic_write_bytes(target, b"a\nb\n")
        except OSError:
            pass
        else:
            raise AssertionError("os.replace 失败必须向上抛出 OSError")
    finally:
        setattr(os, "replace", real_replace)
    assert target.read_bytes() == before, "落位失败时目标文件必须保持原内容（不得被截断）"
    leftovers = [p.name for p in skill.iterdir() if p.name.endswith(".tmp")]
    assert not leftovers, f"临时文件必须被清理，实得残留：{leftovers}"


def case_rollback_when_write_corrupted(handler, root: Path) -> None:
    """写后校验失败且确认盘上是自己那份 → 原子回滚原字节（rollback 分支此前零覆盖）。"""
    skill = _make_skill(root, "rollback-skill", {"SKILL.md": b"a\r\nb\r\n"})
    target = skill / "SKILL.md"
    before = target.read_bytes()
    real_write = handler._atomic_write_bytes
    calls = {"n": 0}

    def corrupt_write(path: Path, data: bytes, *, expected_version: Any = None) -> Any:
        calls["n"] += 1
        if calls["n"] == 1:                    # 只破坏第一次（归一写），回滚写正常
            return real_write(path, data[:-1] + b"X", expected_version=expected_version)
        return real_write(path, data, expected_version=expected_version)

    setattr(handler, "_atomic_write_bytes", corrupt_write)
    try:
        status = handler.normalize_file(target)
    finally:
        setattr(handler, "_atomic_write_bytes", real_write)
    assert status == "rolled_back", f"写后内容不符且盘上仍是自己那份应回滚，实得 {status}"
    assert target.read_bytes() == before, "回滚必须恢复原始字节"


def case_external_write_after_ours_not_clobbered(handler, root: Path) -> None:
    """写完被并发写者覆盖 → 绝不回滚（回滚=用更旧内容覆盖对方），返回 changed。"""
    skill = _make_skill(root, "concurrent-skill", {"SKILL.md": b"a\r\nb\r\n"})
    target = skill / "SKILL.md"
    real_write = handler._atomic_write_bytes
    third_party = b"third-party-write"

    def write_then_external(path: Path, data: bytes, *, expected_version: Any = None) -> Any:
        sig = real_write(path, data, expected_version=expected_version)
        path.write_bytes(third_party)          # 外部写者在我们的落位之后写入（长度不同）
        return sig

    setattr(handler, "_atomic_write_bytes", write_then_external)
    try:
        status = handler.normalize_file(target)
    finally:
        setattr(handler, "_atomic_write_bytes", real_write)
    assert status == "changed", f"检测到并发写者应返回 changed，实得 {status}"
    assert target.read_bytes() == third_party, "并发写者的内容必须保留，绝不能被回滚覆盖"


def case_read_phase_stale_skipped(handler, root: Path) -> None:
    """读到写之间文件版本变了（mtime/size 漂移）→ 放弃，不覆盖。"""
    skill = _make_skill(root, "stale-skill", {"SKILL.md": b"a\r\nb\r\n"})
    target = skill / "SKILL.md"
    before = target.read_bytes()
    real_version = handler._version
    calls = {"n": 0}

    def version_drift(path: Path) -> Any:
        sig = real_version(path)
        calls["n"] += 1
        if calls["n"] == 2 and sig is not None:      # 第二次 = 读完后的新鲜度校验
            return (sig[0], sig[1], sig[2] + 1, sig[3])
        return sig

    setattr(handler, "_version", version_drift)
    try:
        status = handler.normalize_file(target)
    finally:
        setattr(handler, "_version", real_version)
    assert status == "changed", f"读取期间被改动应返回 changed，实得 {status}"
    assert target.read_bytes() == before, "检测到并发改动后不得写入"


def case_too_large_skipped(handler, root: Path) -> None:
    skill = _make_skill(root, "big-skill", {"SKILL.md": b"a" * 64 + b"\r\n"})
    target = skill / "SKILL.md"
    real_limit = handler.MAX_FILE_BYTES
    setattr(handler, "MAX_FILE_BYTES", 16)
    try:
        with _LogCapture(handler) as cap:
            status = handler.normalize_file(target)
    finally:
        setattr(handler, "MAX_FILE_BYTES", real_limit)
    assert status == "too_large", f"超上限应 too_large，实得 {status}"
    assert _cr_count(target) == 1, "超上限文件不得被改写"
    assert cap.at_or_above(logging.WARNING), "超上限跳过必须 WARNING 留痕"


def case_read_phase_stat_lost(handler, root: Path) -> None:
    """读后 stat 失败（文件被删/不可访问）→ 放弃，且日志不把它伪装成并发改动。"""
    skill = _make_skill(root, "lost-skill", {"SKILL.md": b"a\r\nb\r\n"})
    target = skill / "SKILL.md"
    before = target.read_bytes()
    real_version = handler._version
    calls = {"n": 0}

    def version_lost(path: Path) -> Any:
        calls["n"] += 1
        if calls["n"] == 2:                     # 第二次 = 读完后的新鲜度校验
            return None
        return real_version(path)

    setattr(handler, "_version", version_lost)
    try:
        with _LogCapture(handler) as cap:
            status = handler.normalize_file(target)
    finally:
        setattr(handler, "_version", real_version)
    assert status == "changed", f"读后 stat 失败应放弃，实得 {status}"
    assert target.read_bytes() == before, "读后 stat 失败不得写入"
    assert cap.messages("无法 stat"), "日志必须区分『文件消失/不可访问』与『被并发改动』"


def case_too_large_pre_read_gate(handler, root: Path) -> None:
    """超上限必须在 read_bytes 之前拦截：把 read_bytes 打成抛错，仍应返回 too_large。"""
    skill = _make_skill(root, "big-preread-skill", {"SKILL.md": b"a" * 64 + b"\r\n"})
    target = skill / "SKILL.md"
    real_limit = handler.MAX_FILE_BYTES
    real_read = Path.read_bytes

    def _no_read(self: Path) -> bytes:
        raise AssertionError("超限文件不得被读入内存")

    setattr(handler, "MAX_FILE_BYTES", 16)
    setattr(Path, "read_bytes", _no_read)
    try:
        status = handler.normalize_file(target)
    finally:
        setattr(Path, "read_bytes", real_read)
        setattr(handler, "MAX_FILE_BYTES", real_limit)
    assert status == "too_large", f"超上限应在读入前拦截，实得 {status}"
    assert _cr_count(target) == 1, "超上限文件不得被改写"


def case_file_limit_logs_warning(handler, root: Path) -> None:
    skill = _make_skill(root, "limit-skill", {"a.md": b"x\r\n", "b.md": b"y\r\n"})
    real_limit = handler.MAX_FILES_PER_SKILL
    setattr(handler, "MAX_FILES_PER_SKILL", 1)
    try:
        with _LogCapture(handler) as cap:
            handler.on_post_tool_call("skill_manage", {"operations": [{"name": "limit-skill", "action": "patch"}]})
    finally:
        setattr(handler, "MAX_FILES_PER_SKILL", real_limit)
    assert cap.messages("达到上限"), "候选文件截断必须有 WARNING 留痕（不许静默丢文件）"


def case_skill_name_limit_warns(handler, root: Path) -> None:
    """名字数达到 MAX_SKILLS_PER_CALL 时必须留痕，不得静默截断。"""
    ops = [{"name": f"skill-{i}", "action": "patch"} for i in range(handler.MAX_SKILLS_PER_CALL + 1)]
    with _LogCapture(handler) as cap:
        names = handler._skill_names_from_args({"operations": ops})
    assert len(names) == handler.MAX_SKILLS_PER_CALL
    assert cap.messages("达到上限"), "skill 名截断必须 WARNING 留痕"


def case_normalize_statuses(handler, root: Path) -> None:
    skill = _make_skill(root, "status-skill", {"a.md": b"x\r\n", "b.md": b"y\n", "c.md": b""})
    assert handler.normalize_file(skill / "a.md") == "normalized"
    assert handler.normalize_file(skill / "b.md") == "clean"
    assert handler.normalize_file(skill / "c.md") == "empty"
    assert handler.normalize_file(skill / "missing.md") == "error"


def case_lock_held_during_normalize(handler, root: Path) -> None:
    """断言归一确实发生在写锁临界区内（不只是文件里"有把锁"）。"""
    skill = _make_skill(root, "locked-skill", {"SKILL.md": b"a\r\nb\r\n"})
    real_normalize = handler.normalize_file
    observed: dict[str, Any] = {"locked": None}

    def spy(path: Path) -> str:
        observed["locked"] = handler._WRITE_LOCK.locked()
        return real_normalize(path)

    setattr(handler, "normalize_file", spy)
    try:
        handler.on_post_tool_call("skill_manage", {"operations": [{"name": "locked-skill", "action": "patch"}]})
    finally:
        setattr(handler, "normalize_file", real_normalize)
    assert observed["locked"] is True, "逐文件归一必须在 _WRITE_LOCK 临界区内执行"
    assert _cr_count(skill / "SKILL.md") == 0


def case_concurrent_hooks_serialized(handler, root: Path) -> None:
    """两个 post_tool_call 线程同时归一同一 skill 目录：必须被 _WRITE_LOCK 串行化。

    含灵敏度对照：把锁换成 no-op 后同一探针必须观测到 peak>=2，否则本用例只是
    "主线程里 locked() 为真" 的自证，证明不了互斥。
    """
    _make_skill(root, "thread-skill", {f"f{i}.md": b"a\r\n" for i in range(4)})
    real_normalize = handler.normalize_file
    real_lock = handler._WRITE_LOCK
    state_lock = threading.Lock()
    overlap = threading.Event()
    state: dict[str, Any] = {"active": 0, "peak": 0, "first": True}

    def reset() -> None:
        with state_lock:
            state.update({"active": 0, "peak": 0, "first": True})
        overlap.clear()

    def spy(path: Path) -> str:
        with state_lock:
            state["active"] += 1
            state["peak"] = max(state["peak"], state["active"])
            if state["active"] >= 2:
                overlap.set()
            wait_here = state["first"]
            state["first"] = False
        if wait_here:
            overlap.wait(1.0)                    # 有锁时这里超时；无锁时第二线程会立刻放行
        try:
            return real_normalize(path)
        finally:
            with state_lock:
                state["active"] -= 1

    def run_two_hooks() -> list[BaseException]:
        errors: list[BaseException] = []

        def worker() -> None:
            try:
                handler.on_post_tool_call(
                    "skill_manage", {"operations": [{"name": "thread-skill", "action": "patch"}]})
            except BaseException as exc:  # noqa: BLE001 - 测试要把任何异常算失败
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        return errors

    class _NoopLock:
        def acquire(self, timeout: float | None = None) -> bool:
            return True

        def release(self) -> None:
            return None

    setattr(handler, "normalize_file", spy)
    try:
        with _LogCapture(handler) as cap:
            # 对照组：无锁必须能测到重叠（证明探针有灵敏度）
            reset()
            setattr(handler, "_WRITE_LOCK", _NoopLock())
            control_errors = run_two_hooks()
            control_peak = state["peak"]

            # 实验组：真锁必须 peak == 1
            reset()
            setattr(handler, "_WRITE_LOCK", real_lock)
            errors = run_two_hooks()
            peak = state["peak"]
    finally:
        setattr(handler, "_WRITE_LOCK", real_lock)
        setattr(handler, "normalize_file", real_normalize)

    assert not control_errors, f"对照组的异常应被回调吞掉，实得 {control_errors}"
    assert control_peak >= 2, f"无锁对照组必须观测到并发（peak>=2），实得 {control_peak}"
    assert not errors, f"真锁组不得有异常，实得 {errors}"
    assert not [r for r in cap.records if r.levelno >= logging.ERROR], \
        "真锁组不得出现 ERROR（无锁对照组的 WARNING 是预期竞态）"
    assert peak == 1, f"同一 skill 目录的归一必须串行（peak==1），实得 {peak}"
    skill = REGISTRY["thread-skill"]
    assert all(_cr_count(skill / f"f{i}.md") == 0 for i in range(4)), "所有文件仍应归一"


# ---- 接线（register） ------------------------------------------------------------
# 曾经的最大盲区：用例全绿而插件根本没被注册。register() 与 plugin.yaml 必须一起断言。

def case_register_wires_hook(handler, root: Path) -> None:
    entry = _load_plugin_entry()
    ctx = _FakeCtx()
    entry.register(ctx)
    assert len(ctx.hooks) == 1, f"register 必须且只能注册一个 hook，实得 {ctx.hooks}"
    name, fn = ctx.hooks[0]
    assert name == "post_tool_call", f"hook 名必须是 post_tool_call，实得 {name}"
    assert getattr(fn, "__name__", "") == "on_post_tool_call", "注册的必须是回调本体"
    assert Path(inspect.getsourcefile(fn) or "").resolve() == (HERE / "handler.py").resolve(), \
        "注册的回调必须来自本插件的 handler.py"
    manifest = _manifest_hooks()
    assert manifest == ["post_tool_call"], \
        f"plugin.yaml 的 provides_hooks 必须恰好声明 post_tool_call，实得 {manifest}（防两处漂移）"


def case_register_skips_without_resolver(handler, root: Path) -> None:
    """内核私有 `_find_skill` 所在模块不可用时：加载期 ERROR + 不注册（而不是每次调用刷 WARNING）。"""
    entry = _load_plugin_entry()
    saved = sys.modules.pop("tools.skill_manager_tool")
    # register() 的日志走的是 __init__.py 自己的 logger（模块名 "lf_normalizer_entry_test"），
    # 不是 handler.logger —— 用同名 logger 包一个 shim 才能收到那条 ERROR。
    entry_logger = types.SimpleNamespace(logger=logging.getLogger("lf_normalizer_entry_test"))
    try:
        ctx = _FakeCtx()
        with _LogCapture(entry_logger) as cap:
            entry.register(ctx)
    finally:
        sys.modules["tools.skill_manager_tool"] = saved
    assert ctx.hooks == [], "解析器不可用时不得注册 hook（注册了也不干活）"
    assert any(r.levelno >= logging.ERROR for r in cap.records), "必须留一条 ERROR（启动期显式失效）"


def case_register_skips_without_find_skill(handler, root: Path) -> None:
    """模块还在但 `_find_skill` 被改名/删除：加载期必须 ERROR + 不注册。

    这是 MEDIUM-6 点名的主失效路径；只判模块存在会假阳性，运行期才每次调用 WARNING。
    """
    entry = _load_plugin_entry()
    saved = sys.modules["tools.skill_manager_tool"]
    sys.modules["tools.skill_manager_tool"] = types.ModuleType("tools.skill_manager_tool")
    entry_logger = types.SimpleNamespace(logger=logging.getLogger("lf_normalizer_entry_test"))
    try:
        ctx = _FakeCtx()
        with _LogCapture(entry_logger) as cap:
            entry.register(ctx)
    finally:
        sys.modules["tools.skill_manager_tool"] = saved
    assert ctx.hooks == [], "`_find_skill` 缺失时不得注册 hook"
    assert any(r.levelno >= logging.ERROR for r in cap.records), "必须留一条 ERROR（启动期显式失效）"


# ---- 日志级别用例 ----------------------------------------------------------------
# 依据：Hermes `hermes_logging.setup_logging()` 把 config.yaml `logging.level` 同时用作
# root logger 与 agent.log handler 级别；部署环境该值为 WARNING 且不允许改配置。
# 因此关键事件若记 INFO 就永不落盘——"没日志"不能证明"没运行"，fail-open 静默失效
# 无从验收（本项目实际踩过的可验收性缺陷）。以下用例把级别钉死为规格。

def case_normalized_logs_warning(handler, root: Path) -> None:
    _make_skill(root, "log-warn", {"SKILL.md": b"# t\r\nline2\r\n"})
    with _LogCapture(handler) as cap:
        handler.on_post_tool_call("skill_manage", {"operations": [{"name": "log-warn", "action": "patch"}]})
    hits = [r for r in cap.records if r.levelno == logging.WARNING and "归一" in r.getMessage()]
    assert len(hits) == 1, f"动一次盘只记一条 WARNING，实得 {len(hits)} 条：{[r.getMessage() for r in hits]}"
    msg = hits[0].getMessage()
    assert "CRLF=2" in msg and "字节 12→10" in msg, f"日志须含 CR 计数与前后字节数，实得：{msg}"
    assert "SKILL.md" in msg, f"日志须含目标文件路径，实得：{msg}"


def case_clean_hit_logs_no_warning(handler, root: Path) -> None:
    _make_skill(root, "log-clean", {"SKILL.md": b"# lf\nalready\n"})
    with _LogCapture(handler) as cap:
        handler.on_post_tool_call("skill_manage", {"operations": [{"name": "log-clean", "action": "patch"}]})
    loud = cap.at_or_above(logging.WARNING)
    assert not loud, f"纯 LF 命中不得产生 WARNING 及以上日志（防刷屏）：{[r.getMessage() for r in loud]}"


def case_unresolved_skill_logs_warning(handler, root: Path) -> None:
    with _LogCapture(handler) as cap:
        ret = handler.on_post_tool_call("skill_manage", {"operations": [{"name": "ghost-skill", "action": "patch"}]})
    assert ret is None
    hits = [r for r in cap.at_or_above(logging.WARNING) if "ghost-skill" in r.getMessage()]
    assert hits, "解析不到 skill 目录属降级分支，必须 WARNING 可见，不许静默跳过"


CASES: list[tuple[str, Callable[[Any, Path], None]]] = [
    ("非 skill_manage 工具零副作用", case_other_tool_untouched),
    ("CRLF → LF", case_crlf_to_lf),
    ("已 LF 不重写（幂等）", case_clean_file_untouched),
    ("CRLF/CR 混合归一", case_mixed_endings),
    ("\\r\\r\\n 折叠为单个 LF", case_cr_run_collapse),
    ("空文件不得截断", case_empty_file_not_truncated),
    ("非白名单后缀不碰", case_non_whitelist_untouched),
    ("UTF-16 内容 skipped_binary", case_utf16_content_skipped),
    ("UTF-16 BOM 内容 skipped_binary", case_utf16_bom_skipped),
    ("含 NUL 的 .md skipped_binary", case_binary_bytes_in_md_skipped),
    ("非 UTF-8 文本 skipped_binary", case_non_utf8_text_skipped),
    (".sh 归一为 LF", case_sh_normalized),
    ("批量 operations 全覆盖", case_multiple_operations),
    ("顶层单操作兼容", case_single_op_form),
    ("batch default_name 回退", case_batch_default_name),
    ("skill 解析不到安静跳过", case_unknown_skill),
    ("_find_skill 抛异常不外抛", case_find_skill_raises),
    ("脏入参安全返回", case_bad_args),
    ("隐藏/缓存目录跳过", case_hidden_dirs_skipped),
    ("junction 不被递归", case_junction_not_followed),
    ("写异常被捕获且内容不变", case_write_failure_keeps_content),
    ("落位失败目标不变且临时文件清理", case_atomic_replace_failure_keeps_target),
    ("写后校验失败原子回滚", case_rollback_when_write_corrupted),
    ("写完被并发覆盖不回滚", case_external_write_after_ours_not_clobbered),
    ("读取期间被改动则放弃", case_read_phase_stale_skipped),
    ("读后 stat 丢失则放弃", case_read_phase_stat_lost),
    ("超字节上限跳过", case_too_large_skipped),
    ("超字节上限在读前拦截", case_too_large_pre_read_gate),
    ("候选文件截断留痕", case_file_limit_logs_warning),
    ("skill 名截断留痕", case_skill_name_limit_warns),
    ("normalize_file 状态机", case_normalize_statuses),
    ("写锁临界区内归一", case_lock_held_during_normalize),
    ("两个回调并发被串行化", case_concurrent_hooks_serialized),
    ("register 接线与 manifest 一致", case_register_wires_hook),
    ("解析器缺失不注册", case_register_skips_without_resolver),
    ("解析器符号缺失不注册", case_register_skips_without_find_skill),
    ("归一成功记 WARNING（含 CR 数/字节变化）", case_normalized_logs_warning),
    ("纯 LF 命中不产 WARNING（降噪）", case_clean_hit_logs_no_warning),
    ("解析不到 skill 目录记 WARNING（降级不静默）", case_unresolved_skill_logs_warning),
]


def main() -> int:
    saved: dict[str, Any] = {k: sys.modules.get(k) for k in ("tools", "tools.skill_manager_tool")}
    _install_stub()
    handler = _load_handler()

    failures = 0
    try:
        with tempfile.TemporaryDirectory(prefix="lfnorm-") as tmp:
            for index, (title, fn) in enumerate(CASES):
                REGISTRY.clear()
                root = Path(tmp) / f"case{index}"
                root.mkdir(parents=True, exist_ok=True)
                try:
                    fn(handler, root)
                except AssertionError as exc:
                    failures += 1
                    print(f"[FAIL] {title}: {exc}")
                except Exception as exc:  # noqa: BLE001 - 测试脚本需把任何异常算失败
                    failures += 1
                    print(f"[FAIL] {title}: 意外异常 {type(exc).__name__}: {exc}")
                else:
                    print(f"[PASS] {title}")
    finally:
        for key, value in saved.items():
            if value is None:
                sys.modules.pop(key, None)
            else:
                sys.modules[key] = value

    print(f"\n结论: {len(CASES) - failures}/{len(CASES)} 通过")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
