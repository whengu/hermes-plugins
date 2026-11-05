#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# ════════════════════════════════════════════════════════════════════════════
# 【改动须知 · 必读】可编辑源在 hermes-plugins 工程：plugins/agent-core-rules/
#   部署目录（D:\myagent\.hermes\plugins\... 与各 profile）是只读副本，改动请改工程源。
# ════════════════════════════════════════════════════════════════════════════
"""agent-core-rules 的 profile gate 锁形测试。

运行：``python test_profile_gate.py``（退出码 0 = 全绿）。只读真实规则文件，不写任何文件。

锁的是这次改造的核心语义：注入与否由运行时 profile 决定，
未列入映射表的 profile 必须返回空串（内核据此干净跳过），
profile 判不出必须报失效（绝不静默注入 default 规则）。
"""

from __future__ import annotations

import importlib.util
import sys
import tempfile
import types
from pathlib import Path
from typing import Any, Callable

HERE = Path(__file__).resolve().parent


def _load_plugin() -> Any:
    """按路径加载包（目录名含连字符，不能 import）。"""
    spec = importlib.util.spec_from_file_location(
        "agent_core_rules_under_test", str(HERE / "__init__.py"),
        submodule_search_locations=[str(HERE)])
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _frozen(session_info: dict[str, Any]) -> types.MappingProxyType:
    """内核传的是 types.MappingProxyType(dict(...))，测试必须用同一类型。"""
    return types.MappingProxyType(dict(session_info))


CASES: list[tuple[str, Callable[[Any], None]]] = []


def case(fn: Callable[[Any], None]) -> Callable[[Any], None]:
    # __doc__ 的类型是 str | None，必须给出回退，否则静态检查拒绝 splitlines。
    title = (fn.__doc__ or getattr(fn, "__name__", "未命名用例")).strip().splitlines()[0].strip()
    CASES.append((title, fn))
    return fn


@case
def _(mod) -> None:
    """default profile 注入真实规则，且来源头指向 default 的规则文件"""
    out = mod._load_rules(_frozen({"profile_name": "default"}))
    assert out.strip(), "default 必须注入内容"
    assert "以下规则来自项目规则文件" in out
    assert str(mod.RULES_BY_PROFILE["default"]) in out, "来源头必须指向实际读取的文件"


@case
def _(mod) -> None:
    """未列入映射表的 profile 返回空串（内核干净跳过）"""
    for profile in ("developer", "reviewer", "worker-2"):
        out = mod._load_rules(_frozen({"profile_name": profile}))
        assert out == "", f"profile={profile} 应返回空串，实得 {len(out)} 字符"


@case
def _(mod) -> None:
    """profile_name 带空格也能命中（内核值可能未规范）"""
    out = mod._load_rules(_frozen({"profile_name": "  default  "}))
    assert out.strip(), "应去除首尾空格后命中映射表"


@case
def _(mod) -> None:
    """profile_name 缺失 → 失效通知，不注入任何规则"""
    out = mod._load_rules(_frozen({"platform": "cli"}))
    assert "注入失败" in out and "profile 无法识别" in out, out[:200]
    assert "未确定" in out, "不得印出任何默认路径误导用户"


@case
def _(mod) -> None:
    """空串 / 非字符串 / 非 Mapping 的 session_info 一律按 unknown 报失效"""
    for bad in ({"profile_name": ""}, {"profile_name": "   "}, {"profile_name": None},
                {"profile_name": 123}, None, "not-a-mapping", []):
        out = mod._load_rules(bad if isinstance(bad, dict) else bad)
        assert "profile 无法识别" in out, f"输入 {bad!r} 未走失效通知：{out[:120]}"


@case
def _(mod) -> None:
    """gate 的三种判定必须互斥且完整"""
    good = mod._profile_gate(_frozen({"profile_name": "default"}))
    assert good[0] == "inject" and good[1] == mod.RULES_BY_PROFILE["default"]
    skip = mod._profile_gate(_frozen({"profile_name": "developer"}))
    assert skip == ("skip", None, "profile 'developer' 不在规则映射表中"), skip
    unknown = mod._profile_gate(_frozen({}))
    assert unknown[0] == "unknown" and unknown[1] is None, unknown


@case
def _(mod) -> None:
    """映射表里有 profile 但文件不可用 → 失效通知且写明实际路径"""
    with tempfile.TemporaryDirectory() as tmp:
        missing = Path(tmp) / "nope" / ".hermes.md"
        mod.RULES_BY_PROFILE["ghost"] = missing
        try:
            out = mod._load_rules(_frozen({"profile_name": "ghost"}))
            assert "规则文件不可用" in out, out[:200]
            assert str(missing) in out, "失效通知必须给出实际尝试的路径"
        finally:
            mod.RULES_BY_PROFILE.pop("ghost", None)


@case
def _(mod) -> None:
    """映射表只有 default（用户口径：其余 profile 一律不注入）"""
    assert list(mod.RULES_BY_PROFILE) == ["default"], mod.RULES_BY_PROFILE


def main() -> int:
    mod = _load_plugin()
    failures = 0
    for title, fn in CASES:
        try:
            fn(mod)
        except AssertionError as exc:
            failures += 1
            print(f"[FAIL] {title}: {exc}")
        except Exception as exc:  # noqa: BLE001
            failures += 1
            print(f"[FAIL] {title}: 意外异常 {type(exc).__name__}: {exc}")
        else:
            print(f"[PASS] {title}")
    print(f"\n结论: {len(CASES) - failures}/{len(CASES)} 通过")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
