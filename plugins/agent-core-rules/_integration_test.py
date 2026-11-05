"""agent-core-rules 插件的真实内核集成验证。

不用 mock：直接调用 hermes_cli.plugins_dispatch 的 PluginSystemPromptSection、
format_system_prompt_section 和 PluginDispatchMixin._render_prompt_section_text，
确保插件行为与内核真实语义一致。
"""
from __future__ import annotations

import importlib.util
import logging
import sys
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

# 插件现在按 session_info["profile_name"] 决定注入哪份规则（profile gate）。
# 内核传的是 MappingProxyType，这里用同一类型，避免插件只对裸 dict 生效。
SESSION_DEFAULT = types.MappingProxyType({"profile_name": "default"})


def check(name: str, cond: bool, detail: str = "") -> None:
    print(f"  {'PASS' if cond else 'FAIL'}  {name}{(' — ' + detail) if detail else ''}")
    if not cond:
        failures.append(name)


def render_one(section: PluginSystemPromptSection,
               session: Mapping[str, Any] = SESSION_DEFAULT) -> str | None:
    """走内核真实渲染路径（含 max_chars / 保留标记 / 预算检查）。"""
    mixin = PluginDispatchMixin()
    # `_system_prompt_sections` 由宿主类 PluginManager.__init__ 初始化
    # （hermes_cli/plugins.py），PluginDispatchMixin 只消费、不声明它，静态检查因此
    # 看不到该属性（直接赋值会被 ty/pyright 判成 unknown attribute）。这里有意用
    # setattr 越界：本测试只要驱动 mixin 的渲染路径；构造完整 PluginManager 会触发
    # 插件发现与加载副作用，把用户环境整体拖进来，正是这个测试要避开的。
    setattr(mixin, "_system_prompt_sections", {section.id: section})
    rendered = mixin.render_system_prompt_sections(session)
    return rendered[0].content if rendered else None


def render_rules(session: Mapping[str, Any] = SESSION_DEFAULT) -> str | None:
    """按给定 session 渲染本插件的 section。"""
    return render_one(PluginSystemPromptSection(
        id=mod.SECTION_ID, content=mod._load_rules, position="after_memory",
        max_chars=mod.MAX_RULES_CHARS, plugin="agent-core-rules"), session)


print(f"内核上限: 单节={MAX_SYSTEM_PROMPT_SECTION_CHARS} 总量={MAX_SYSTEM_PROMPT_SECTIONS_TOTAL_CHARS}")
print(f"规则文件: {len(RULES.read_text(encoding='utf-8').strip())} 字符\n")

print("=== A. 正常路径：内核真实渲染 ===")
body = mod._load_rules(SESSION_DEFAULT)
sec = PluginSystemPromptSection(
    id=mod.SECTION_ID, content=mod._load_rules, position="after_memory",
    max_chars=mod.MAX_RULES_CHARS, plugin="agent-core-rules",
)
out = render_one(sec)
check("内核未丢弃 section", out is not None)
check("正文与 _load_rules 一致", out == body.strip())
check("规则全文完整（无截断）", out is not None and RULES.read_text(encoding="utf-8").strip() in out)
check("无失效通知", "核心规则注入失败" not in (out or ""))
check("无冲突告警", "规则文件冲突" not in (out or ""))
check("不含保留标记", out is not None and PLUGIN_SECTIONS_START not in out)

print("\n=== B. 规则文件缺失 ===")
orig = mod.RULES_BY_PROFILE["default"]
mod.RULES_BY_PROFILE["default"] = Path(r"D:/nope/missing.md")
out = render_one(PluginSystemPromptSection(
    id=mod.SECTION_ID, content=mod._load_rules, position="after_memory",
    max_chars=mod.MAX_RULES_CHARS, plugin="agent-core-rules"))
check("内核仍注入（未被丢弃）", out is not None)
check("含失效通知", "核心规则注入失败" in (out or ""))
check("故障类型=规则文件不可用", "规则文件不可用" in (out or ""))
check("不含任何应急规则", "应急" not in (out or ""))
mod.RULES_BY_PROFILE["default"] = orig

print("\n=== C. 规则文件为空 ===")
tmp = Path(r"D:/myagent/workspace/rules/_empty_test.md")
tmp.write_text("   \n\n  ", encoding="utf-8")
mod.RULES_BY_PROFILE["default"] = tmp
out = render_one(PluginSystemPromptSection(
    id=mod.SECTION_ID, content=mod._load_rules, position="after_memory",
    max_chars=mod.MAX_RULES_CHARS, plugin="agent-core-rules"))
check("空文件 → 失效通知", "文件存在但内容为空" in (out or ""))
tmp.unlink()
mod.RULES_BY_PROFILE["default"] = orig

print("\n=== D. 超预算：插件自己拦下，不靠内核静默丢弃 ===")
big = Path(r"D:/myagent/workspace/rules/_big_test.md")
big.write_text("x" * (mod.MAX_RULES_CHARS + 10), encoding="utf-8")
mod.RULES_BY_PROFILE["default"] = big
out = render_one(PluginSystemPromptSection(
    id=mod.SECTION_ID, content=mod._load_rules, position="after_memory",
    max_chars=mod.MAX_RULES_CHARS, plugin="agent-core-rules"))
check("内核仍注入（未被丢弃）", out is not None)
check("含失效通知（不是静默跳过）", "超过运行中内核允许的 section 上限" in (out or ""))
big.unlink()
mod.RULES_BY_PROFILE["default"] = orig

print("\n=== E. 规则文件含内核保留标记 ===")
bad = Path(r"D:/myagent/workspace/rules/_marker_test.md")
bad.write_text("规则\n" + PLUGIN_SECTIONS_START + "\n后文\n", encoding="utf-8")
mod.RULES_BY_PROFILE["default"] = bad
out = render_one(PluginSystemPromptSection(
    id=mod.SECTION_ID, content=mod._load_rules, position="after_memory",
    max_chars=mod.MAX_RULES_CHARS, plugin="agent-core-rules"))
check("内核仍注入（未被丢弃）", out is not None)
check("含保留标记故障说明", "hermes-plugin-sections" in (out or ""))
check("通知自身不含保留标记原文", PLUGIN_SECTIONS_START not in (out or ""))
bad.unlink()
mod.RULES_BY_PROFILE["default"] = orig

print("\n=== F. workspace 根冲突文件 ===")
conflict = Path(r"D:/myagent/workspace/AGENTS.md")
conflict.write_text("# stale\n", encoding="utf-8")
out = render_one(PluginSystemPromptSection(
    id=mod.SECTION_ID, content=mod._load_rules, position="after_memory",
    max_chars=mod.MAX_RULES_CHARS, plugin="agent-core-rules"))
check("含冲突告警", "规则文件冲突" in (out or ""))
check("告警用常量路径", str(mod.RULES_BY_PROFILE["default"]) in (out or ""))
check("规则全文仍完整", RULES.read_text(encoding="utf-8").strip() in (out or ""))
conflict.unlink()
out = render_one(PluginSystemPromptSection(
    id=mod.SECTION_ID, content=mod._load_rules, position="after_memory",
    max_chars=mod.MAX_RULES_CHARS, plugin="agent-core-rules"))
check("清理后无告警", "规则文件冲突" not in (out or ""))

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
out = render_rules(types.MappingProxyType({"profile_name": "developer"}))
check("非 default profile → 内核渲染为 None（空串被干净跳过，不报错）", out is None, repr(out)[:80])
out = render_rules(types.MappingProxyType({"profile_name": "default"}))
check("default profile → 正常渲染出规则", out is not None and "核心规则注入失败" not in (out or ""))
out = render_rules(types.MappingProxyType({}))
check("session 无 profile_name → 可见失效通知", "profile 无法识别" in (out or ""), (out or "")[:80])
check("失效通知不含任何规则正文", "应急" not in (out or ""))
out = render_rules(types.MappingProxyType({"profile_name": "default", "platform": "cli"}))
check("附带其他 session 字段不影响命中", out is not None and "核心规则注入失败" not in (out or ""))

print()
if failures:
    print(f"❌ {len(failures)} 项失败: {failures}")
    sys.exit(1)
print("✅ 全部通过")
