"""用内核真实加载器验证已部署插件的加载、注册与渲染。

不用 mock：走 hermes_cli.plugins_loader 的目录扫描 + 真实 PluginContext 注册，
再用 plugins_dispatch 的 render 拿到最终注入正文。
"""
from __future__ import annotations

import logging
import sys
from pathlib import Path

from _env import active_import_check, active_workspace

sys.path.insert(0, str(active_workspace()))

logging.basicConfig(level=logging.WARNING, format="  [%(levelname)s] %(name)s: %(message)s")

from hermes_cli.plugins import PluginManager  # noqa: E402
from hermes_cli.plugins_dispatch import format_system_prompt_sections  # noqa: E402

active_import_check()

failures: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    print(f"  {'PASS' if cond else 'FAIL'}  {name}{(' — ' + detail) if detail else ''}")
    if not cond:
        failures.append(name)


DEPLOYED = Path(r"D:/myagent/.hermes/plugins/agent-core-rules")
RULES = Path(r"D:/myagent/workspace/rules/.hermes.md")

print("=== 1. 已部署文件存在且一致 ===")
check("__init__.py 存在", (DEPLOYED / "__init__.py").is_file())
check("plugin.yaml 存在", (DEPLOYED / "plugin.yaml").is_file())
# __pycache__ 是 Python 导入时的正常产物，不作为部署完整性判据。

print("\n=== 2. 内核真实加载该插件 ===")
mgr = PluginManager()
loaded = None
try:
    from hermes_cli.plugins_manifest import parse_manifest_file
    manifest = parse_manifest_file(DEPLOYED / "plugin.yaml", DEPLOYED, "user", "")
    check("manifest 解析成功", manifest is not None)
    if manifest is not None:
        check("name 正确", manifest.name == "agent-core-rules", manifest.name)
        check("version 1.2.0", manifest.version == "1.2.0", manifest.version)
        mgr._load_plugin(manifest)
        loaded = mgr._plugins.get("agent-core-rules")
        check("插件已加载", loaded is not None)
        if loaded is not None:
            check("无加载错误", not loaded.error, str(loaded.error))
            check("enabled=True", bool(loaded.enabled))
except Exception as exc:  # noqa: BLE001
    check("加载过程无异常", False, f"{type(exc).__name__}: {exc}")

print("\n=== 3. 注册结果 ===")
sections = getattr(mgr, "_system_prompt_sections", {})
check("注册了 section", "agent-core-rules" in sections, str(list(sections)))
if "agent-core-rules" in sections:
    s = sections["agent-core-rules"]
    check("position=after_memory", s.position == "after_memory", s.position)
    check("max_chars 足够容纳规则", s.max_chars >= len(RULES.read_text(encoding="utf-8").strip()), str(s.max_chars))
    check("content 可调用", callable(s.content))
hooks = getattr(mgr, "_hooks", {})
check("未注册 pre_llm_call（正常路径不该有）", not hooks.get("pre_llm_call"), str(hooks.get("pre_llm_call")))

print("\n=== 4. 内核真实渲染出注入正文 ===")
rendered = mgr.render_system_prompt_sections({"profile_name": "default"})
check("渲染出 1 个 section", len(rendered) == 1, str(len(rendered)))
if rendered:
    text = rendered[0].content
    rules_text = RULES.read_text(encoding="utf-8").strip()
    check("规则全文完整注入", rules_text in text)
    check("注入长度不小于规则全文", len(text) >= len(rules_text), str(len(text)))
    check("无失效通知", "核心规则注入失败" not in text)
    check("无冲突告警", "规则文件冲突" not in text)
    block = format_system_prompt_sections(rendered)
    check("容器可格式化", "hermes-plugin-sections:start" in block)
    check("section 标题正确", "agent-core-rules" in block)

print()
if failures:
    print(f"FAILED {len(failures)}: {failures}")
    sys.exit(1)
print("DEPLOY VERIFIED")
