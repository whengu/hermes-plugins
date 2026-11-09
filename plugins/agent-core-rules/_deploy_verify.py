"""用内核真实加载器验证已部署插件的加载、注册与渲染。

不用 mock：走 hermes_cli.plugins_loader 的目录扫描 + 真实 PluginContext 注册，
再用 plugins_dispatch 的 render 拿到最终注入正文。

第 0 节先做"工程源 == 部署副本"的逐字节校验（审查报告 MEDIUM-4）：本脚本从前只验证
部署侧自身能否加载/渲染，验证对象就是被改动的那一份，源改坏再 cp 过去照样
DEPLOY VERIFIED——而本插件的行为差异（RULES_BY_PROFILE）只在代码里。
"""
from __future__ import annotations

import hashlib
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
PROFILES_ROOT = Path(r"D:/myagent/.hermes/profiles")
RULES = Path(r"D:/myagent/workspace/rules/.hermes.md")
# 工程源 = 本脚本所在目录。哈希口径统一为磁盘裸字节（不做解析/换行归一），
# 与仓库其它插件的部署校验一致。
SOURCE = Path(__file__).resolve().parent
SHIPPED = ("__init__.py", "plugin.yaml")


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def mirror_dirs() -> list[Path]:
    """已部署的副本目录：主部署 + 各 profile 镜像（profile 下没部署就跳过并明说）。"""
    mirrors = [DEPLOYED]
    if PROFILES_ROOT.is_dir():
        for profile in sorted(p for p in PROFILES_ROOT.iterdir() if p.is_dir()):
            mirror = profile / "plugins" / "agent-core-rules"
            if mirror.is_dir():
                mirrors.append(mirror)
            else:
                print(f"  [跳过] profile '{profile.name}' 未部署本插件")
    return mirrors


print("=== 0. 工程源 == 部署副本（逐字节）===")
# 这一项是部署纪律的唯一机械判据：部署目录是只读副本，副本与源不一致就是漂移。
# 只比交付文件（SHIPPED），测试脚本本来就不该进生产。
for target in mirror_dirs():
    label = "default" if target == DEPLOYED else target.parent.parent.name
    for name in SHIPPED:
        src, dst = SOURCE / name, target / name
        if not dst.is_file():
            check(f"[{label}] {name} 已部署", False, f"缺失：{dst}")
            continue
        try:
            src_hash, dst_hash = sha256(src), sha256(dst)
        except OSError as exc:
            check(f"[{label}] {name} 可读", False, f"{type(exc).__name__}: {exc}")
            continue
        check(f"[{label}] {name} 与工程源一致", src_hash == dst_hash,
              f"源 {src_hash[:12]} / 部署 {dst_hash[:12]}（{dst}）")

print("\n=== 1. 已部署文件存在 ===")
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
    # 期望版本取自工程源 manifest，不写死字面量：版本号会随改动前进，写死必然过期，
    # 而过期的断言只会逼人改断言而不是查漂移。
    src_manifest = parse_manifest_file(SOURCE / "plugin.yaml", SOURCE, "user", "")
    if manifest is not None:
        check("name 正确", manifest.name == "agent-core-rules", manifest.name)
        if src_manifest is not None:
            check("version 与工程源一致", manifest.version == src_manifest.version,
                  f"部署 {manifest.version} / 源 {src_manifest.version}")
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
rendered = mgr.render_system_prompt_sections({"profile_name": "default", "profile_resolved": True})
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
