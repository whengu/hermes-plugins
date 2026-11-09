"""agent-core-rules 插件的真实内核集成验证。

不用 mock：直接调用 hermes_cli.plugins_dispatch 的 PluginSystemPromptSection、
format_system_prompt_section 和 PluginDispatchMixin._render_prompt_section_text，
确保插件行为与内核真实语义一致。

夹具纪律（审查报告 MEDIUM-3）：本文件从前在 D:/myagent/workspace 与 rules/ 下写
夹具、再用 unlink 收尾且没有 try/finally——断言失败或 Ctrl-C 就会留下 AGENTS.md，
之后每个会话都被内核当项目指令加载、并被本插件报"规则冲突"（假故障）。现在：
  - 所有写入都落 tempfile.TemporaryDirectory()（进程退出时整棵树删除）；
  - mod.GUARD_DIR 指向临时目录，"检查真实 workspace"只剩只读断言；
  - 改动模块状态的用例一律 try/finally 还原。
"""
from __future__ import annotations

import importlib.util
import logging
import os
import sys
import tempfile
import types
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from _env import active_import_check, active_workspace

sys.path.insert(0, str(active_workspace()))

logging.basicConfig(level=logging.ERROR, format="  [%(levelname)s] %(message)s")

from hermes_cli.plugins_dispatch import (  # noqa: E402
    MAX_SYSTEM_PROMPT_SECTION_CHARS,
    MAX_SYSTEM_PROMPT_SECTIONS_TOTAL_CHARS,
    PLUGIN_SECTIONS_START,
    PLUGIN_SECTIONS_END,
    PluginDispatchMixin,
    PluginSystemPromptSection,
)

active_import_check()

PLUGIN = Path(__file__).parent / "__init__.py"
RULES = Path(r"D:/myagent/workspace/rules/.hermes.md")

spec = importlib.util.spec_from_file_location("acr", PLUGIN)
assert spec is not None and spec.loader is not None, f"无法加载插件模块：{PLUGIN}"
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)

failures: list[str] = []

# 全部夹具的根：进程退出 / GC 时整棵树删除，无需任何 unlink。
FIXTURES = tempfile.TemporaryDirectory(prefix="acr-integration-")
FIXTURE_ROOT = Path(FIXTURES.name)
# 目录卫生守卫的默认基准也搬进临时目录：真实 workspace 里有无残留文件不该影响本测试的
# 结论（有残留时"无冲突告警"这类断言会在别人的机器上假失败）。
# 用 setattr 而不是属性赋值：module_from_spec 返回的是 ModuleType，静态检查不允许给
# ModuleType 赋任意属性（ty: unresolved-attribute / pyright: cannot assign）。
GUARD_FIXTURE = FIXTURE_ROOT / "guard"
setattr(mod, "GUARD_DIR", GUARD_FIXTURE)
GUARD_FIXTURE.mkdir()

CLEAN = FIXTURE_ROOT / "clean"
CLEAN.mkdir()


def session(profile: str | None = "default", cwd: Path | None = None,
            resolved: bool | None = True) -> Mapping[str, Any]:
    """构造内核同款 session_info（MappingProxyType），按需带 profile_name / cwd。

    内核真实路径下 profile_resolved 由插件包装 _plugin_session_info 写入；这里手工
    构造 session_info 时必须显式模拟。``resolved=None`` 表示键缺失（用于退化用例）。
    """
    info: dict[str, Any] = {}
    if profile is not None:
        info["profile_name"] = profile
    if cwd is not None:
        info["cwd"] = str(cwd)
    if resolved is not None:
        info["profile_resolved"] = resolved
    return types.MappingProxyType(info)


# 插件按 session_info["profile_name"] 决定注入哪份规则（profile gate）。
SESSION_DEFAULT = session(cwd=CLEAN)


def check(name: str, cond: bool, detail: str = "") -> None:
    print(f"  {'PASS' if cond else 'FAIL'}  {name}{(' — ' + detail) if detail else ''}")
    if not cond:
        failures.append(name)


def render_one(section: PluginSystemPromptSection,
               session_info: Mapping[str, Any] = SESSION_DEFAULT) -> str | None:
    """走内核真实渲染路径（含 max_chars / 保留标记 / 预算检查）。"""
    mixin = PluginDispatchMixin()
    # `_system_prompt_sections` 由宿主类 PluginManager.__init__ 初始化
    # （hermes_cli/plugins.py），PluginDispatchMixin 只消费、不声明它，静态检查因此
    # 看不到该属性（直接赋值会被 ty/pyright 判成 unknown attribute）。这里有意用
    # setattr 越界：本测试只要驱动 mixin 的渲染路径；构造完整 PluginManager 会触发
    # 插件发现与加载副作用，把用户环境整体拖进来，正是这个测试要避开的。
    setattr(mixin, "_system_prompt_sections", {section.id: section})
    rendered = mixin.render_system_prompt_sections(session_info)
    return rendered[0].content if rendered else None


def section(max_chars: int | None = None) -> PluginSystemPromptSection:
    return PluginSystemPromptSection(
        id=mod.SECTION_ID, content=mod._load_rules, position="after_memory",
        max_chars=max_chars if max_chars is not None else mod.MAX_RULES_CHARS,
        plugin="agent-core-rules")


def render_rules(session_info: Mapping[str, Any] = SESSION_DEFAULT) -> str | None:
    """按给定 session 渲染本插件的 section。"""
    return render_one(section(), session_info)


def render_with_rules(path: Path,
                      session_info: Mapping[str, Any] = SESSION_DEFAULT) -> str | None:
    """临时把 default profile 的规则文件指向 path 渲染一次；无论成败都还原。"""
    original = mod.RULES_BY_PROFILE["default"]
    mod.RULES_BY_PROFILE["default"] = path
    try:
        return render_one(section(), session_info)
    finally:
        mod.RULES_BY_PROFILE["default"] = original


print(f"内核上限: 单节={MAX_SYSTEM_PROMPT_SECTION_CHARS} 总量={MAX_SYSTEM_PROMPT_SECTIONS_TOTAL_CHARS}")
print(f"规则文件: {len(RULES.read_text(encoding='utf-8').strip())} 字符（现值，不是常量）\n")

print("=== A. 正常路径：内核真实渲染 ===")
body = mod._load_rules(SESSION_DEFAULT)
out = render_one(section())
check("内核未丢弃 section", out is not None)
check("正文与 _load_rules 一致", out == body.strip())
check("规则全文完整（无截断）", out is not None and RULES.read_text(encoding="utf-8").strip() in out)
check("无失效通知", "核心规则注入失败" not in (out or ""))
check("无冲突告警", "规则文件冲突" not in (out or ""))
check("不含保留标记", out is not None and PLUGIN_SECTIONS_START not in out)

print("\n=== B. 规则文件缺失 ===")
out = render_with_rules(Path(r"D:/nope/missing.md"))
check("内核仍注入（未被丢弃）", out is not None)
check("含失效通知", "核心规则注入失败" in (out or ""))
check("故障类型=规则文件不可用", "规则文件不可用" in (out or ""))
check("不含任何应急规则", "应急" not in (out or ""))
check("通知给出实际尝试的路径", "missing.md" in (out or ""))

print("\n=== B2. 规则文件不是 UTF-8（HIGH-1）===")
utf16 = FIXTURE_ROOT / "utf16.md"
utf16.write_bytes("# 规则\n".encode("utf-16"))
out = render_with_rules(utf16)
check("内核仍注入（未被丢弃）", out is not None)
check("含失效通知", "核心规则注入失败" in (out or ""))
check("点名 UTF-8 与 UTF-16 成因", "UTF-8" in (out or "") and "UTF-16" in (out or ""))
check("通知给出实际尝试的路径", str(utf16) in (out or ""))

print("\n=== C. 规则文件为空 ===")
empty = FIXTURE_ROOT / "empty.md"
empty.write_text("   \n\n  ", encoding="utf-8")
out = render_with_rules(empty)
check("空文件 → 失效通知", "文件存在但内容为空" in (out or ""))

print("\n=== D. 超预算：插件自己拦下，不靠内核静默丢弃 ===")
big = FIXTURE_ROOT / "big.md"
big.write_text("x" * (mod.MAX_RULES_CHARS + 10), encoding="utf-8")
out = render_with_rules(big)
check("内核仍注入（未被丢弃）", out is not None)
check("含失效通知（不是静默跳过）", "超过运行中内核允许的 section 上限" in (out or ""))

print("\n=== E. 规则文件含内核保留标记 ===")
marker = FIXTURE_ROOT / "marker.md"
marker.write_text("规则\n" + PLUGIN_SECTIONS_START + "\n后文\n", encoding="utf-8")
out = render_with_rules(marker)
check("内核仍注入（未被丢弃）", out is not None)
check("含保留标记故障说明", "hermes-plugin-sections" in (out or ""))
check("通知自身不含保留标记原文", PLUGIN_SECTIONS_START not in (out or ""))

print("\n=== F. cwd 自动发现文件冲突（夹具全在临时目录）===")
conflict_dir = FIXTURE_ROOT / "conflict"
conflict_dir.mkdir()
(conflict_dir / "AGENTS.override.md").write_text("# stale\n", encoding="utf-8")
out = render_one(section(), session(cwd=conflict_dir))
check("含冲突告警", "规则文件冲突" in (out or ""))
check("告警列出具体文件", str(conflict_dir / "AGENTS.override.md") in (out or ""))
check("告警基准是 session cwd", str(conflict_dir) in (out or ""))
check("规则全文仍完整", RULES.read_text(encoding="utf-8").strip() in (out or ""))

print("\n=== F2. cwd 就是规则目录 → 规则双份必须点名 ===")
double_dir = FIXTURE_ROOT / "double"
double_dir.mkdir()
double_rules = double_dir / ".hermes.md"
double_rules.write_text("# 规则\n", encoding="utf-8")
out = render_with_rules(double_rules, session(cwd=double_dir))
check("点名规则会被注入两遍", "注入两遍" in (out or ""))

print("\n=== F3. 干净 cwd 不该有告警 ===")
out = render_one(section(), session(cwd=CLEAN))
check("无冲突告警", "规则文件冲突" not in (out or ""))

print("\n=== G. 注册成功 ===")


class CtxOk:
    def __init__(self) -> None:
        self.calls: list[tuple] = []

    def register_system_prompt_section(self, sid, content, *, position, max_chars):
        if not 0 < max_chars <= MAX_SYSTEM_PROMPT_SECTION_CHARS:
            raise ValueError(f"max_chars must be between 1 and {MAX_SYSTEM_PROMPT_SECTION_CHARS}")
        self.calls.append(("section", sid, position, max_chars))

    def register_hook(self, name, cb):
        self.calls.append(("hook", name))


c = CtxOk()
mod.register(c)
check("只注册一个 section", len(c.calls) == 1, str(c.calls))
check("id 正确", c.calls[0][1] == mod.SECTION_ID)
check("position 合法", c.calls[0][2] == "after_memory")
check("max_chars 通过内核校验", c.calls[0][3] <= MAX_SYSTEM_PROMPT_SECTION_CHARS)

print("\n=== H. 主 section 注册失败 → 降级通知 section ===")


class CtxFailMain:
    """模拟内核上限被上游改回 4000：主 section 注册抛错。"""

    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.sections: dict[str, PluginSystemPromptSection] = {}

    def register_system_prompt_section(self, sid, content, *, position, max_chars):
        if not 0 < max_chars <= 4_000:
            raise ValueError("max_chars must be between 1 and 4000")
        self.calls.append(("section", sid, max_chars))
        self.sections[sid] = PluginSystemPromptSection(
            id=sid, content=content, position=position, max_chars=max_chars, plugin="p")

    def register_hook(self, name, cb):
        self.calls.append(("hook", name))


c = CtxFailMain()
mod.register(c)
check("主 section 被拒后不抛异常", True)
check("降级 section 已注册", ("section", f"{mod.SECTION_ID}-notice", mod.NOTICE_MAX_CHARS) in c.calls, str(c.calls))
check("未退到 hook（section 够用）", not any(x[0] == "hook" for x in c.calls))
notice_sec = c.sections.get(f"{mod.SECTION_ID}-notice")
out = render_one(notice_sec) if notice_sec else None
check("降级通知经内核渲染成功", out is not None)
check("降级通知内容含故障说明", "插件注册失败" in (out or ""))

print("\n=== I. 两级都失败 → pre_llm_call ===")


class CtxFailAll:
    def __init__(self) -> None:
        # 必须是可调用类型：写成 object 会让下面对 hooks[...] 的调用在静态检查里报
        # "object is not callable"。
        self.hooks: dict[str, Callable[..., dict[str, str]]] = {}

    def register_system_prompt_section(self, *a, **kw):
        raise ValueError("refused")

    def register_hook(self, name, cb):
        self.hooks[name] = cb


c = CtxFailAll()
mod.register(c)
check("不抛异常（保住已注册通道）", True)
check("pre_llm_call 已注册", "pre_llm_call" in c.hooks)
r = c.hooks["pre_llm_call"](session_id="s", task_id="t", turn_id="1", user_message="hi")
check("hook 返回 {context}", isinstance(r, dict) and "context" in r)
check("hook 内容含故障说明", "插件注册失败" in r["context"])
check("hook 内容含通知要求", "告知用户" in r["context"])

print("\n=== J. 全通道失败 ===")


class CtxDead:
    def register_system_prompt_section(self, *a, **kw):
        raise ValueError("no sections")

    def register_hook(self, *a, **kw):
        raise RuntimeError("no hooks")


try:
    mod.register(CtxDead())
    check("不抛异常", True)
except Exception as exc:  # noqa: BLE001
    check("不抛异常", False, f"raised {exc}")

print("\n=== K. profile gate（真实内核端到端）===")
out = render_rules(session(profile="developer", cwd=CLEAN))
check("非 default profile → 内核渲染为 None（空串被干净跳过，不报错）", out is None, repr(out)[:80])
out = render_rules(session(profile="default", cwd=CLEAN))
check("default profile → 正常渲染出规则", out is not None and "核心规则注入失败" not in (out or ""))
out = render_rules(session(profile=None, cwd=CLEAN))
check("session 无 profile_name → 可见失效通知", "profile 无法识别" in (out or ""), (out or "")[:80])
check("失效通知不含任何规则正文", "应急" not in (out or ""))
out = render_rules(session(profile="Default", cwd=CLEAN))
check("profile 名大小写归一后命中（MEDIUM-1 第 3 项）", out is not None and "核心规则注入失败" not in (out or ""))
out = render_rules(session(profile="default", cwd=CLEAN))
check("附带 cwd 不影响命中", out is not None and "核心规则注入失败" not in (out or ""))

print("\n=== K2. profile_resolved=False：不注入任何规则，只给失效通知 ===")
out = render_rules(session(profile="default", cwd=CLEAN, resolved=False))
check("内核仍注入（通知未被丢弃）", out is not None)
check("含失效通知", "核心规则注入失败" in (out or ""))
check("故障类型=profile 无法识别", "profile 无法识别" in (out or ""))
check("不含规则来源头", "以下规则来自项目规则文件" not in (out or ""))
check("不含任何规则正文", "## 服务器纪律" not in (out or ""))
out = render_rules(session(profile="developer", cwd=CLEAN, resolved=False))
check("False 不会被当成 skip 返回空串", out is not None and "核心规则注入失败" in (out or ""))

print("\n=== L. 真实内核 _plugin_session_info 包装（SPEC-1）===")
from agent import system_prompt as real_sp  # noqa: E402
from hermes_constants import get_hermes_home_override  # noqa: E402

check("插件记录接管成功", mod._PROFILE_PATCH_ACTIVE is True, str(mod._PROFILE_PATCH_DETAIL))
check("内核函数已是本插件包装",
      getattr(real_sp._plugin_session_info, mod._WRAPPER_MARKER, False) is True)
check("测试进程没有 HERMES_HOME override", not get_hermes_home_override())


def _agent_with_home(home: Path) -> Any:
    """最小 agent 替身：_plugin_session_info 只读这些属性 + _session_db.db_path。"""
    return types.SimpleNamespace(
        session_id="20260101_000000_spec1", model="m", provider="p", platform="cli",
        _session_db=types.SimpleNamespace(db_path=str(home / "state.db")))


saved_home = os.environ.get("HERMES_HOME")
try:
    real_root = FIXTURE_ROOT / "home"
    real_root.mkdir()
    os.environ["HERMES_HOME"] = str(real_root)

    info = real_sp._plugin_session_info(_agent_with_home(real_root))
    check("真 default home → profile_resolved=True", info.get("profile_resolved") is True, repr(info))
    check("真 default home → profile_name=default", info.get("profile_name") == "default", repr(info))
    out = render_rules(types.MappingProxyType(dict(info)))
    check("真实路径 default → 规则正常注入", out is not None and "核心规则注入失败" not in (out or ""))

    worker_home = real_root / "profiles" / "developer"
    worker_home.mkdir(parents=True)
    info = real_sp._plugin_session_info(_agent_with_home(worker_home))
    check("profiles/developer → profile_resolved=True", info.get("profile_resolved") is True, repr(info))
    check("profiles/developer → profile_name=developer", info.get("profile_name") == "developer", repr(info))
    out = render_rules(types.MappingProxyType(dict(info)))
    check("未映射 profile → 内核干净跳过（None）", out is None, repr(out)[:80])

    stray_home = real_root / "stray"
    stray_home.mkdir()
    info = real_sp._plugin_session_info(_agent_with_home(stray_home))
    check("判不出的 home → profile_resolved=False（不是默认放行）",
          info.get("profile_resolved") is False, repr(info))
    check("判不出的 home → 内核仍报告 default（复现 SPEC-1）",
          info.get("profile_name") == "default", repr(info))
    out = render_rules(types.MappingProxyType(dict(info)))
    check("判不出的 home → 可见失效通知", out is not None and "核心规则注入失败" in (out or ""))
    check("判不出的 home → 不含任何规则正文", "以下规则来自项目规则文件" not in (out or ""))
finally:
    if saved_home is None:
        os.environ.pop("HERMES_HOME", None)
    else:
        os.environ["HERMES_HOME"] = saved_home

FIXTURES.cleanup()

print()
if failures:
    print(f"❌ {len(failures)} 项失败: {failures}")
    sys.exit(1)
print("✅ 全部通过")
