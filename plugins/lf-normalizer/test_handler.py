#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# ════════════════════════════════════════════════════════════════════════════
# 【改动须知 · 必读】可编辑源在 hermes-plugins 工程：plugins/lf-normalizer/test_handler.py
#   部署目录（D:\myagent\.hermes\plugins\... 与各 profile）是只读副本，改动请改工程源。
# ════════════════════════════════════════════════════════════════════════════
"""lf-normalizer 单测 —— 直接调回调，不起 Hermes。

运行：``python test_handler.py``（无需 pytest；退出码 0 = 全绿）。

不测符号链接分支：Windows 建符号链接需特权账户，测试不引入特权依赖。
"""

from __future__ import annotations

import importlib.util
import logging
import pathlib
import sys
import tempfile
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


def _install_stub(saved: dict[str, Any]) -> None:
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


def case_write_failure_keeps_content(handler, root: Path) -> None:
    skill = _make_skill(root, "wfail-skill", {"SKILL.md": b"a\r\nb\r\n"})
    target = skill / "SKILL.md"
    before = target.read_bytes()
    original = pathlib.Path.write_bytes

    # 有意越界：测试要注入写失败，只能替换 pathlib.Path 的实例方法；用 setattr
    # 而不是直接赋值压类型错（赋值式写法曾靠 type: ignore 静音，签名漂移会连真错一起压掉）。
    def _boom(self: Any, data: bytes) -> None:
        raise OSError("模拟写失败")

    setattr(pathlib.Path, "write_bytes", _boom)
    try:
        status = handler.normalize_file(target)
    finally:
        setattr(pathlib.Path, "write_bytes", original)
    assert status == "error", f"写失败应报 error，实得 {status}"
    assert target.read_bytes() == before, "写失败不得留下半截内容"


def case_normalize_statuses(handler, root: Path) -> None:
    skill = _make_skill(root, "status-skill", {"a.md": b"x\r\n", "b.md": b"y\n", "c.md": b""})
    assert handler.normalize_file(skill / "a.md") == "normalized"
    assert handler.normalize_file(skill / "b.md") == "clean"
    assert handler.normalize_file(skill / "c.md") == "empty"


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
    assert hits, "归一成功必须以 WARNING 记录（INFO 在 logging.level=WARNING 下不落盘）"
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
    ("空文件不得截断", case_empty_file_not_truncated),
    ("非白名单后缀不碰", case_non_whitelist_untouched),
    (".sh 归一为 LF", case_sh_normalized),
    ("批量 operations 全覆盖", case_multiple_operations),
    ("顶层单操作兼容", case_single_op_form),
    ("skill 解析不到安静跳过", case_unknown_skill),
    ("_find_skill 抛异常不外抛", case_find_skill_raises),
    ("脏入参安全返回", case_bad_args),
    ("隐藏/缓存目录跳过", case_hidden_dirs_skipped),
    ("写失败不留半截", case_write_failure_keeps_content),
    ("normalize_file 状态机", case_normalize_statuses),
    ("归一成功记 WARNING（含 CR 数/字节变化）", case_normalized_logs_warning),
    ("纯 LF 命中不产 WARNING（降噪）", case_clean_hit_logs_no_warning),
    ("解析不到 skill 目录记 WARNING（降级不静默）", case_unresolved_skill_logs_warning),
]


def main() -> int:
    saved: dict[str, Any] = {k: sys.modules.get(k) for k in ("tools", "tools.skill_manager_tool")}
    _install_stub(saved)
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
