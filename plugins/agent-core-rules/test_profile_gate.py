#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# ════════════════════════════════════════════════════════════════════════════
# 【改动须知 · 必读】可编辑源在 hermes-plugins 工程：plugins/agent-core-rules/
#   部署目录（D:\myagent\.hermes\plugins\... 与各 profile）是只读副本，改动请改工程源。
# ════════════════════════════════════════════════════════════════════════════
"""agent-core-rules 的锁形测试（profile gate / 编码故障 / 目录卫生守卫）。

运行：``python test_profile_gate.py``（退出码 0 = 全绿）。

只读真实规则文件；所有夹具落 ``tempfile.TemporaryDirectory()``，**不往用户 workspace
或 rules 目录写任何文件**——测试残留会被内核当项目指令加载（审查报告 MEDIUM-3）。

锁的是这几条核心语义：
  - 注入与否由运行时 profile 决定，未列入映射表的 profile 返回空串（内核干净跳过）；
  - session_info 里拿不到 profile_name 必须报失效（不静默注入 default 规则）；
  - 规则文件不是 UTF-8 / 读取出任何未预期异常 → 必须给出可见失效通知，绝不把异常抛给
    内核（内核会把抛异常的回调整段丢弃，规则与通知一起消失——审查报告 HIGH-1）；
  - 目录卫生守卫的名单与目录必须覆盖内核实际会加载的文件（MEDIUM-2）。
"""

from __future__ import annotations

import importlib.util
import logging
import os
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


def _reset_patch_state(mod: Any) -> None:
    """每个用例开始前恢复"尚未 register"的初始状态，避免用例互相污染。"""
    mod._PROFILE_PATCH_ATTEMPTED = False
    mod._PROFILE_PATCH_ACTIVE = False
    mod._PROFILE_PATCH_DETAIL = "未尝试接管（插件尚未 register）"


class _ListHandler(logging.Handler):
    """收集日志记录，供"退化必须 WARNING"类断言使用。"""

    def __init__(self) -> None:
        super().__init__()
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


def _capture_warnings(mod: Any) -> tuple[_ListHandler, list[logging.LogRecord]]:
    handler = _ListHandler()
    mod.logger.addHandler(handler)
    return handler, handler.records


CASES: list[tuple[str, Callable[[Any], None]]] = []


def case(fn: Callable[[Any], None]) -> Callable[[Any], None]:
    # __doc__ 的类型是 str | None，必须给出回退，否则静态检查拒绝 splitlines。
    title = (fn.__doc__ or getattr(fn, "__name__", "未命名用例")).strip().splitlines()[0].strip()
    CASES.append((title, fn))
    return fn


@case
def _(mod) -> None:
    """default profile 注入真实规则，且来源头指向 default 的规则文件"""
    with tempfile.TemporaryDirectory() as tmp:
        # 显式给 cwd：避免真实 workspace 里若有残留文件就把冲突告警混进来（断言仍会过，
        # 但用例就不再只锁"注入"这一件事）。
        out = mod._load_rules(_frozen({"profile_name": "default", "profile_resolved": True, "cwd": tmp}))
    assert out.strip(), "default 必须注入内容"
    assert "以下规则来自项目规则文件" in out
    assert str(mod.RULES_BY_PROFILE["default"]) in out, "来源头必须指向实际读取的文件"


@case
def _(mod) -> None:
    """未列入映射表的 profile 返回空串（内核干净跳过）"""
    for profile in ("developer", "reviewer", "worker-2"):
        out = mod._load_rules(_frozen({"profile_name": profile, "profile_resolved": True}))
        assert out == "", f"profile={profile} 应返回空串，实得 {len(out)} 字符"


@case
def _(mod) -> None:
    """profile_name 带空格也能命中（内核值可能未规范）"""
    out = mod._load_rules(_frozen({"profile_name": "  default  ", "profile_resolved": True}))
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
        out = mod._load_rules(bad)
        assert "profile 无法识别" in out, f"输入 {bad!r} 未走失效通知：{out[:120]}"


@case
def _(mod) -> None:
    """gate 的三种判定必须互斥且完整"""
    good = mod._profile_gate(_frozen({"profile_name": "default", "profile_resolved": True}))
    assert good[0] == "inject" and good[1] == mod.RULES_BY_PROFILE["default"]
    skip = mod._profile_gate(_frozen({"profile_name": "developer", "profile_resolved": True}))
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
            out = mod._load_rules(_frozen({"profile_name": "ghost", "profile_resolved": True}))
            assert "规则文件不可用" in out, out[:200]
            assert str(missing) in out, "失效通知必须给出实际尝试的路径"
        finally:
            mod.RULES_BY_PROFILE.pop("ghost", None)


@case
def _(mod) -> None:
    """映射表只有 default（用户口径：其余 profile 一律不注入）"""
    assert list(mod.RULES_BY_PROFILE) == ["default"], mod.RULES_BY_PROFILE


# ── profile 名归一（MEDIUM-1 第 3 项） ──────────────────────────────────────────

@case
def _(mod) -> None:
    """profile 名大小写不敏感：profiles/Default 与 profiles/default 是同一份 profile"""
    for name in ("Default", "DEFAULT", "  DeFaUlT  "):
        decision, path, detail = mod._profile_gate(_frozen({"profile_name": name, "profile_resolved": True}))
        assert decision == "inject", f"{name!r} 被当成未登记 profile：{decision}"
        assert path == mod.RULES_BY_PROFILE["default"], f"{name!r} 命中了错误的规则文件"
        assert detail == "default", f"detail 应是映射表里的规范键，实得 {detail!r}"


# ── 编码故障与异常兜底（HIGH-1） ───────────────────────────────────────────────

@case
def _(mod) -> None:
    """规则文件是 UTF-16（PowerShell `>` / 记事本"Unicode"）→ 可见失效通知，不抛异常"""
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / ".hermes.md"
        path.write_bytes("# 规则\n".encode("utf-16"))
        mod.RULES_BY_PROFILE["utf16"] = path
        try:
            out = mod._load_rules(_frozen({"profile_name": "utf16", "profile_resolved": True, "cwd": tmp}))
            assert "规则文件不可用" in out, out[:200]
            assert "当前没有任何项目规则生效" in out, "必须明确告知无规则生效"
            assert "UTF-8" in out and "UTF-16" in out, "通知必须点名编码问题与常见成因"
            assert str(path) in out, "通知必须给出实际尝试的路径"
        finally:
            mod.RULES_BY_PROFILE.pop("utf16", None)


@case
def _(mod) -> None:
    """规则文件含非法 UTF-8 字节（GBK）→ 同样走可见失效，异常不穿给内核"""
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / ".hermes.md"
        path.write_bytes("# 规则：中文\n".encode("gbk"))
        mod.RULES_BY_PROFILE["gbk"] = path
        try:
            out = mod._load_rules(_frozen({"profile_name": "gbk", "profile_resolved": True, "cwd": tmp}))
            assert "UnicodeDecodeError" in out, out[:200]
            assert "规则文件不可用" in out
        finally:
            mod.RULES_BY_PROFILE.pop("gbk", None)


@case
def _(mod) -> None:
    """组装过程中任何未预期异常都必须转成失效通知（内核会整段丢弃抛异常的回调）"""
    original = mod._build_rules_text

    def _boom(_session_info=None):
        raise RuntimeError("模拟未预期异常")

    mod._build_rules_text = _boom
    try:
        out = mod._load_rules(_frozen({"profile_name": "default", "profile_resolved": True}))
    finally:
        mod._build_rules_text = original
    assert "规则文件不可用" in out, out[:200]
    assert "RuntimeError" in out and "模拟未预期异常" in out, "通知必须带原始异常类型与消息"
    assert str(mod.RULES_BY_PROFILE["default"]) in out, "兜底仍应给出本次本想读的路径"


# ── profile 身份校验（SPEC-1：真 fail-closed） ───────────────────────────────────


@case
def _(mod) -> None:
    """home 推导：只有默认根目录或 profiles/<name> 才可信，其余必须 None"""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "hermes"
        root.mkdir()
        assert mod._profile_from_agent_home(root, root) == "default"
        worker = root / "profiles" / "worker"
        worker.mkdir(parents=True)
        assert mod._profile_from_agent_home(worker, root) == "worker"
        stray = root / "stray"
        stray.mkdir()
        assert mod._profile_from_agent_home(stray, root) is None, \
            "内核会把 stray 回落成 default；插件必须判不可信"
        assert mod._profile_from_agent_home(root / "profiles", root) is None
        assert mod._profile_from_agent_home(None, root) is None


@case
def _(mod) -> None:
    """包装：真 default home → profile_resolved=True，原字段原样保留"""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "hermes"
        root.mkdir()
        original_info = {
            "session_id": "s1", "model": "m", "provider": "p",
            "platform": "cli", "profile_name": "default", "cwd": "C:/work",
        }
        wrapper = mod._make_profile_session_info_wrapper(
            lambda agent: dict(original_info),
            lambda agent: root,
            lambda home: "default",
            default_root=root)
        info = wrapper(object())
    assert info["profile_resolved"] is True, info
    assert set(info) == set(original_info) | {"profile_resolved"}, \
        f"包装只能新增 profile_resolved，实得 {sorted(info)}"
    for key, value in original_info.items():
        assert info[key] == value, f"包装改动了原字段 {key}: {info[key]!r} != {value!r}"


@case
def _(mod) -> None:
    """包装：home 既非默认根也非 profiles/<name>（内核回落 default）→ False + 失效通知"""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "hermes"
        stray = root / "stray"
        stray.mkdir(parents=True)
        wrapper = mod._make_profile_session_info_wrapper(
            lambda agent: {"session_id": "s1", "profile_name": "default", "cwd": ""},
            lambda agent: stray,
            lambda home: "default",  # 内核 _profile_name_for_home 的回落值
            default_root=root)
        info = wrapper(object())
        out = mod._load_rules(_frozen(dict(info)))
    assert info["profile_resolved"] is False, info
    assert "核心规则注入失败" in out, out[:200]
    assert "profile 无法识别" in out, out[:200]
    assert "以下规则来自项目规则文件" not in out, "不可信时绝不能注入任何规则"
    assert "未确定" in out, "不得印出默认路径误导用户"


@case
def _(mod) -> None:
    """包装：profiles/worker + 内核报告 worker → True（非 default profile 不受影响）"""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "hermes"
        worker = root / "profiles" / "worker"
        worker.mkdir(parents=True)
        wrapper = mod._make_profile_session_info_wrapper(
            lambda agent: {"profile_name": "worker"},
            lambda agent: worker,
            lambda home: "worker",
            default_root=root)
        info = wrapper(object())
    assert info["profile_resolved"] is True, info


@case
def _(mod) -> None:
    """包装：home 在 profiles/worker 但内核报告 default（回落泄漏）→ False"""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "hermes"
        worker = root / "profiles" / "worker"
        worker.mkdir(parents=True)
        wrapper = mod._make_profile_session_info_wrapper(
            lambda agent: {"profile_name": "default"},
            lambda agent: worker,
            lambda home: "worker",
            default_root=root)
        info = wrapper(object())
    assert info["profile_resolved"] is False, info


@case
def _(mod) -> None:
    """包装：_agent_home 为 None（内核只能回落 ambient）→ False"""
    wrapper = mod._make_profile_session_info_wrapper(
        lambda agent: {"profile_name": "default"},
        lambda agent: None,
        lambda home: "default")
    assert wrapper(object())["profile_resolved"] is False


@case
def _(mod) -> None:
    """包装：原函数抛异常 / 返回非 Mapping → False 且不把异常抛给内核"""
    def _boom(_agent):
        raise RuntimeError("模拟内核构造失败")

    wrapper = mod._make_profile_session_info_wrapper(
        _boom, lambda agent: None, lambda home: "default")
    info = wrapper(object())
    assert info["profile_resolved"] is False, info
    assert info["profile_name"] == "", info

    wrapper2 = mod._make_profile_session_info_wrapper(
        lambda agent: ["not", "a", "mapping"],
        lambda agent: None, lambda home: "default")
    info2 = wrapper2(object())
    assert info2["profile_resolved"] is False, info2


@case
def _(mod) -> None:
    """包装：推导过程抛异常（home/profile_for_home）→ False，包装本身不抛"""
    def _home_boom(_agent):
        raise OSError("home 解析失败")

    info = mod._make_profile_session_info_wrapper(
        lambda agent: {"profile_name": "default"},
        _home_boom, lambda home: "default")(object())
    assert info["profile_resolved"] is False, info

    def _profile_boom(_home):
        raise RuntimeError("profile 推导失败")

    info2 = mod._make_profile_session_info_wrapper(
        lambda agent: {"profile_name": "default"},
        lambda agent: Path("C:/somewhere"),
        _profile_boom,
        default_root=Path("C:/somewhere"))(object())
    assert info2["profile_resolved"] is False, info2


@case
def _(mod) -> None:
    """gate：profile_resolved=False 一律 unknown，绝不降级成 skip（空串会静默跳过）"""
    for profile in ("default", "developer", "worker-2"):
        decision, path, detail = mod._profile_gate(
            _frozen({"profile_name": profile, "profile_resolved": False}))
        assert decision == "unknown" and path is None, (profile, decision, path)
        assert "无法被独立验证" in detail, detail
    out = mod._load_rules(_frozen({"profile_name": "developer", "profile_resolved": False}))
    assert "核心规则注入失败" in out, "False 不能当成\"该 profile 不参与\"而返回空串"


@case
def _(mod) -> None:
    """gate：包装已安装却缺 profile_resolved → fail-closed；接管失败时才退化旧行为"""
    mod._PROFILE_PATCH_ACTIVE = True
    try:
        decision, path, detail = mod._profile_gate(_frozen({"profile_name": "default"}))
        assert decision == "unknown" and path is None, (decision, path)
        assert "缺少 profile_resolved" in detail, detail
    finally:
        _reset_patch_state(mod)
    decision = mod._profile_gate(_frozen({"profile_name": "default"}))
    assert decision[0] == "inject", "退化模式必须保留旧行为，否则接管失败会让所有会话停摆"


@case
def _(mod) -> None:
    """接管：内核符号缺失 → 返回 False + WARNING，gate 退化为只信 profile_name"""
    saved = {name: sys.modules.get(name) for name in ("agent", "agent.system_prompt")}
    fake_agent = types.ModuleType("agent")
    fake_agent.__path__ = []  # 让 importlib 把它当包
    fake_sp = types.ModuleType("agent.system_prompt")
    # ModuleType 不允许静态已知的任意属性赋值；这里有意越界构造内核替身。
    setattr(fake_sp, "_plugin_session_info", lambda agent: {"profile_name": "default"})
    # 故意不提供 _agent_home / _profile_name_for_home
    sys.modules["agent"] = fake_agent
    sys.modules["agent.system_prompt"] = fake_sp
    _reset_patch_state(mod)
    handler, records = _capture_warnings(mod)
    try:
        ok, detail = mod._install_profile_resolution_patch()
    finally:
        mod.logger.removeHandler(handler)
        for name, module in saved.items():
            if module is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = module
        _reset_patch_state(mod)
    assert ok is False, detail
    assert mod._PROFILE_PATCH_ACTIVE is False
    assert "_agent_home" in detail and "_profile_name_for_home" in detail, detail
    assert any(r.levelno >= logging.WARNING and "退化" in r.getMessage() for r in records), \
        [r.getMessage() for r in records]
    assert mod._profile_gate(_frozen({"profile_name": "default"}))[0] == "inject"


@case
def _(mod) -> None:
    """接管：成功安装、可重复 register、包装端到端产出 True"""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "hermes"
        root.mkdir()
        saved = {name: sys.modules.get(name) for name in
                 ("agent", "agent.system_prompt", "hermes_constants")}
        fake_agent = types.ModuleType("agent")
        fake_agent.__path__ = []
        original = lambda agent: {"session_id": "s1", "profile_name": "default", "cwd": ""}
        fake_sp = types.ModuleType("agent.system_prompt")
        setattr(fake_sp, "_plugin_session_info", original)
        setattr(fake_sp, "_agent_home", lambda agent: root)
        setattr(fake_sp, "_profile_name_for_home", lambda home: "default")
        fake_hc = types.ModuleType("hermes_constants")
        setattr(fake_hc, "get_default_hermes_root", lambda: root)
        sys.modules["agent"] = fake_agent
        sys.modules["agent.system_prompt"] = fake_sp
        sys.modules["hermes_constants"] = fake_hc
        _reset_patch_state(mod)
        try:
            ok, detail = mod._install_profile_resolution_patch()
            assert ok is True, detail
            installed = fake_sp._plugin_session_info
            assert installed is not original, "模块属性没有被替换"
            assert getattr(installed, mod._WRAPPER_MARKER, False) is True
            info = installed(object())
            assert info["profile_resolved"] is True, info
            assert info["session_id"] == "s1", info
            ok2, detail2 = mod._install_profile_resolution_patch()
            assert ok2 is True and "已接管" in detail2, detail2
            assert fake_sp._plugin_session_info is installed, "重复 register 不得层层套娃"
        finally:
            for name, module in saved.items():
                if module is None:
                    sys.modules.pop(name, None)
                else:
                    sys.modules[name] = module
            _reset_patch_state(mod)


@case
def _(mod) -> None:
    """接管：plugin host 子进程 → 不包装（包装主进程无效）+ WARNING"""
    saved_env = os.environ.get(mod._PATCH_HOST_ENV)
    os.environ[mod._PATCH_HOST_ENV] = "1"
    _reset_patch_state(mod)
    handler, records = _capture_warnings(mod)
    try:
        ok, detail = mod._install_profile_resolution_patch()
    finally:
        mod.logger.removeHandler(handler)
        if saved_env is None:
            os.environ.pop(mod._PATCH_HOST_ENV, None)
        else:
            os.environ[mod._PATCH_HOST_ENV] = saved_env
        _reset_patch_state(mod)
    assert ok is False, detail
    assert "plugin host" in detail, detail
    assert any(r.levelno >= logging.WARNING and "退化" in r.getMessage() for r in records), \
        [r.getMessage() for r in records]


@case
def _(mod) -> None:
    """register：接管阶段抛未预期异常也不阻断 section 注册（转 ERROR）"""
    original = mod._install_profile_resolution_patch

    def _boom():
        raise RuntimeError("模拟接管异常")

    registered: list[tuple] = []

    class _Ctx:
        def register_system_prompt_section(self, sid, content, *, position, max_chars):
            registered.append((sid, position, max_chars))

        def register_hook(self, name, cb):
            registered.append((name,))

    setattr(mod, "_install_profile_resolution_patch", _boom)
    try:
        mod.register(_Ctx())
    finally:
        setattr(mod, "_install_profile_resolution_patch", original)
    assert registered and registered[0][0] == mod.SECTION_ID, registered


# ── 目录卫生守卫（MEDIUM-2） ───────────────────────────────────────────────────

def _conflict_fixture(base: Path) -> Path:
    """在 base 下铺一份 cwd 自动发现文件样本，返回本插件的规则文件路径。"""
    (base / "AGENTS.override.md").write_text("# stale\n", encoding="utf-8")
    (base / ".cursorrules").write_text("# stale\n", encoding="utf-8")
    (base / "CLAUDE.md").write_text("# stale\n", encoding="utf-8")
    cursor = base / ".cursor" / "rules"
    cursor.mkdir(parents=True, exist_ok=True)
    (cursor / "a.mdc").write_text("# stale\n", encoding="utf-8")
    rules = base / "rules" / ".hermes.md"
    rules.parent.mkdir(parents=True, exist_ok=True)
    rules.write_text("# 规则\n", encoding="utf-8")
    return rules


@case
def _(mod) -> None:
    """冲突名单覆盖内核实际会加载的 4 类文件（AGENTS.override / agents / claude / cursor rules）"""
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp)
        warn = mod._conflict_warning(_conflict_fixture(base), base)
        lowered = warn.lower()
        for expect in ("agents.override.md", ".cursorrules", "claude.md", "a.mdc"):
            assert expect in lowered, f"漏报 {expect}：{warn[:300]}"


@case
def _(mod) -> None:
    """cwd 就是规则目录 → 必须点名"规则会被注入两遍"（唯一会造成规则双份的组合）"""
    with tempfile.TemporaryDirectory() as tmp:
        rules = _conflict_fixture(Path(tmp))
        warn = mod._conflict_warning(rules, rules.parent)
        assert "注入两遍" in warn, f"未点名双份注入：{warn[:300]}"


@case
def _(mod) -> None:
    """cwd 在 git 仓库子目录 → 祖先链上的 .hermes.md / 本层 AGENTS.md 都要报出"""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "repo"
        (root / ".git").mkdir(parents=True)
        sub = root / "pkg" / "sub"
        sub.mkdir(parents=True)
        (root / ".hermes.md").write_text("# global\n", encoding="utf-8")
        (sub / "AGENTS.md").write_text("# local\n", encoding="utf-8")
        rules = root / "rules" / ".hermes.md"
        rules.parent.mkdir()
        rules.write_text("# 规则\n", encoding="utf-8")
        warn = mod._conflict_warning(rules, sub)
        assert ".hermes.md" in warn, f"祖先链上的 .hermes.md 漏报：{warn[:300]}"
        assert "AGENTS.md" in warn, f"本层 AGENTS.md 漏报：{warn[:300]}"


@case
def _(mod) -> None:
    """无 git root 时只看 cwd 一层（不向上捡野文件）；干净目录必须返回空串"""
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp) / "plain"
        base.mkdir()
        rules = base / "rules" / ".hermes.md"
        rules.parent.mkdir()
        rules.write_text("# 规则\n", encoding="utf-8")
        assert mod._conflict_warning(rules, base) == "", "干净目录不该有告警"


@case
def _(mod) -> None:
    """缺 cwd 时回落 GUARD_DIR（旧行为保留，_verify_verbatim 等脚本按单参调用）"""
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp)
        rules = _conflict_fixture(base)
        original = mod.GUARD_DIR
        mod.GUARD_DIR = base
        try:
            assert "AGENTS.override.md" in mod._conflict_warning(rules)
        finally:
            mod.GUARD_DIR = original


@case
def _(mod) -> None:
    """session_info 的 cwd 真的驱动守卫（端到端走 _load_rules）"""
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp)
        _conflict_fixture(base)
        out = mod._load_rules(_frozen({"profile_name": "default", "profile_resolved": True, "cwd": str(base)}))
        assert "规则文件冲突" in out, "cwd 下的自动发现文件未被报出"
        assert str(base / "AGENTS.override.md") in out, "告警必须给出具体文件路径"


def main() -> int:
    mod = _load_plugin()
    failures = 0
    for title, fn in CASES:
        # 每个用例从"未 register"的干净状态开始：接管状态是模块级全局，
        # 不重置会让后续用例误走 fail-closed/退化分支。
        _reset_patch_state(mod)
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
