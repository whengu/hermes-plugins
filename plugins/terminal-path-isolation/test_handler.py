#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# ════════════════════════════════════════════════════════════════════════════
# 【改动须知 · 必读】可编辑源在 hermes-plugins 工程：
#   plugins/terminal-path-isolation/test_handler.py
#   部署目录是只读副本；测试不部署，只在工程内跑。
# ════════════════════════════════════════════════════════════════════════════
"""terminal-path-isolation 单测 —— 直调模块函数 + 真实 bash 解析，不起 Hermes 会话。

运行：``python test_handler.py``（无需 pytest）。退出码：0 = 无失败（允许显式 SKIP），
1 = 有失败，2 = 环境不适用（定位不到 Hermes 运行时 workspace，一个断言都没跑，不能算绿）。

「环境不适用」与「插件错了」必须分开：前者记 SKIP 并计入统计，绝不当 FAIL（假红），
也绝不静默算 PASS（假绿）。

覆盖：
1. store 条目剔除 / 兄弟目录不误删 / MSYS 形式剔除 / 幂等 / 保留 HERMES_HOME/bin；
2. install 真的替换了 tools.environments.local._user_tools_first，uninstall 恢复原对象；
3. 替换后 _make_run_env() 产出的环境里没有 store 条目（终端实际用的就是它）；
4. 用该环境真起一个 bash，确认 python/node 不解析到 store 根下；
5. register() 走真实插件入口 + on_unload 恢复。
"""

from __future__ import annotations

import importlib
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
FAILURES: list[str] = []
SKIPS: list[str] = []
PASSED = 0
handler: Any = None


def check(label: str, ok: bool, detail: str = "") -> None:
    global PASSED
    if ok:
        PASSED += 1
        print(f"  PASS  {label}")
    else:
        FAILURES.append(label)
        print(f"  FAIL  {label}" + (f"  -> {detail}" if detail else ""))


def skip(label: str, reason: str) -> None:
    """环境不适用（非插件缺陷）：显式记录并计入统计，不计通过也不计失败。"""
    SKIPS.append(label)
    print(f"  SKIP  {label}  -> {reason}")


def _is_relative_to(path: Path, parent: Path) -> bool:
    try:
        return path.resolve().is_relative_to(parent.resolve())
    except (OSError, ValueError):
        return False


def _load(module_name: str, filename: str) -> Any:
    spec = importlib.util.spec_from_file_location(module_name, str(HERE / filename))
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _ensure_hermes_importable() -> str | None:
    """让 ``import tools.environments.local`` 可用；返回说明文字，失败返回 None。

    优先用当前解释器已可见的 hermes；否则按 selfcheck.py 同口径从
    ``$HERMES_HOME/installs/*/facts.json`` 解析运行时 workspace（install 目录名是内容
    哈希，不能写死）。多份 facts.json 时不猜——宁可失败，也不给假绿灯。
    """
    try:
        importlib.import_module("tools.environments.local")
        return "already importable"
    except Exception:
        pass
    home = Path(os.environ.get("HERMES_HOME") or (Path.home() / ".hermes"))
    facts = sorted(home.glob("installs/*/facts.json"))
    if len(facts) != 1:
        return None
    try:
        data = json.loads(facts[0].read_text(encoding="utf-8"))
        venv = Path(data["packages"]["venv"]["environment"])
        workspace = venv.parent / "workspace"
    except Exception:
        return None
    if not (workspace / "hermes_cli" / "plugins_dispatch.py").is_file():
        return None
    sys.path.insert(0, str(workspace))
    return str(workspace)


def _path_entries(path: str) -> list[str]:
    return [p for p in path.split(os.pathsep) if p]


def _under_store(entry: str, roots: list[str]) -> bool:
    key = handler._norm_key(entry)
    return any(key == root or key.startswith(root + os.sep) for root in roots)


def test_pure_policy(roots: list[str]) -> None:
    print("\n[1] 纯函数：剔除规则")
    synthetic = os.pathsep.join([
        os.path.join(roots[0], "python-x"),
        r"C:\Windows\System32",
        os.path.join(roots[-1], "node-x", "bin"),
        r"C:\Users\example\bin",
    ])
    out = handler.strip_store_entries(synthetic)
    check("store 子目录被剔除", not any("python-x" in p or "node-x" in p for p in _path_entries(out)), out)
    check("用户条目全部保留", len(_path_entries(out)) == 2, out)

    sibling = roots[0] + "-old"
    inside = os.path.join(roots[0], "pkg")
    out2 = handler.strip_store_entries(os.pathsep.join([sibling, inside, r"C:\Windows"]))
    entries2 = _path_entries(out2)
    check("同前缀兄弟目录不误删", sibling in entries2, out2)
    check("store 内部目录剔除", inside not in entries2, out2)

    if os.name == "nt":
        native = roots[0]
        msys = "/" + native[0].lower() + "/" + native[3:].replace("\\", "/") + "/pkg"
        out3 = handler.strip_store_entries(os.pathsep.join([msys, r"C:\Windows"]))
        check("Git Bash /d/... 形式也剔除", "/pkg" not in out3, out3)
    else:
        skip("Git Bash /d/... 形式剔除", "非 Windows，路径形式不适用")

    once = handler.apply_policy(synthetic)
    twice = handler.apply_policy(once)
    check("apply_policy 幂等", once == twice)
    check("剔除后无空条目", "" not in _path_entries(once), once)

    hermes_bin = os.path.join(os.environ.get("HERMES_HOME") or str(Path.home() / ".hermes"), "bin")
    out4 = handler.apply_policy(os.pathsep.join([hermes_bin, roots[0]]))
    kept = {handler._norm_key(p) for p in _path_entries(out4)}
    check("保留 HERMES_HOME/bin（hermes 命令仍可用）", handler._norm_key(hermes_bin) in kept, out4)
    check("store 根被剔除", not any(_under_store(p, roots) for p in _path_entries(out4)), out4)


def test_runtime_venv_bin(roots: list[str]) -> None:
    print("\n[1b] Hermes 自带 venv 的 Scripts/bin 判定")

    # 判定逻辑本身必须与"当前解释器是谁"无关：用临时目录扮演 HERMES_HOME / 用户 venv，
    # 直接驱动 sys.prefix / sys.base_prefix，任何解释器下都能确定性地判对错。
    with tempfile.TemporaryDirectory(prefix="tpi-venv-") as tmp:
        home = Path(tmp) / "hermes-home"
        hermes_venv = home / "installs" / "fake" / "venv"
        user_venv = Path(tmp) / "user-conda" / "envs" / "tools"
        bin_name = "Scripts" if os.name == "nt" else "bin"
        for prefix in (hermes_venv, user_venv):
            (prefix / bin_name).mkdir(parents=True)

        saved_prefix, saved_base = sys.prefix, sys.base_prefix
        saved_home = os.environ.get("HERMES_HOME")
        try:
            os.environ["HERMES_HOME"] = str(home)
            sys.base_prefix = str(Path(tmp) / "base-python")

            sys.prefix = str(hermes_venv)
            detected = handler._runtime_bin_roots()
            expected = handler._norm_key(str(hermes_venv / bin_name))
            check("HERMES_HOME 下的 venv 被识别为运行时 venv", detected == [expected], str(detected))

            sys.prefix = str(user_venv)
            check("用户自己的 venv（不在 HERMES_HOME 下）不被误删",
                  handler._runtime_bin_roots() == [], str(handler._runtime_bin_roots()))

            sys.prefix = sys.base_prefix
            check("非 venv 解释器（prefix == base_prefix）返回空",
                  handler._runtime_bin_roots() == [], str(handler._runtime_bin_roots()))
        finally:
            sys.prefix, sys.base_prefix = saved_prefix, saved_base
            if saved_home is None:
                os.environ.pop("HERMES_HOME", None)
            else:
                os.environ["HERMES_HOME"] = saved_home

    # 真实进程能不能被识别成 Hermes venv，取决于用哪个解释器跑测试（环境事实），
    # 不是插件对错：不适用时明确 SKIP，判定逻辑已由上面的确定性用例覆盖。
    is_venv = sys.prefix != sys.base_prefix
    prefix_path = Path(sys.prefix)
    homes = [Path(os.environ.get("HERMES_HOME") or (Path.home() / ".hermes"))]
    try:
        import tools.environments.local as local_mod

        homes.append(Path(local_mod.__file__).resolve().parents[2])
    except Exception:
        pass
    in_hermes_venv = is_venv and any(_is_relative_to(prefix_path, home) for home in homes)

    detected = handler._runtime_bin_roots()
    if in_hermes_venv:
        check("本进程（Hermes venv）识别出自身 Scripts/bin", bool(detected), str(detected))
        home_key = os.path.normcase(os.path.abspath(
            os.environ.get("HERMES_HOME") or str(Path.home() / ".hermes")))
        check("识别结果位于 HERMES_HOME 之下", all(d.startswith(home_key) for d in detected), str(detected))
    elif is_venv:
        check("本进程是外部 venv，不被误判为 Hermes venv", detected == [], str(detected))
    else:
        skip("真实进程的 Hermes venv 识别",
             f"当前解释器不是 venv（{sys.executable}），此路径不适用；确定性用例已覆盖判定逻辑")

    fake_venv_bin = os.path.join(os.environ.get("HERMES_HOME") or str(Path.home() / ".hermes"),
                                 "installs", "fake", "venv", "Scripts")
    saved = handler._runtime_bin_roots

    def _fake_runtime_bin_roots() -> list[str]:
        return [handler._norm_key(fake_venv_bin)]

    try:
        setattr(handler, "_runtime_bin_roots", _fake_runtime_bin_roots)
        out = handler.apply_policy(os.pathsep.join([fake_venv_bin, r"C:\Windows\System32"]))
        check("Hermes venv 的 Scripts 被剔除", handler._norm_key(fake_venv_bin) not in
              {handler._norm_key(p) for p in _path_entries(out)}, out)
        check("其它目录保留", len(_path_entries(out)) >= 1, out)
    finally:
        setattr(handler, "_runtime_bin_roots", saved)


def test_install_uninstall(roots: list[str]) -> Any:
    print("\n[2] install / uninstall 对 tools.environments.local 的影响")
    local = importlib.import_module("tools.environments.local")
    if not hasattr(local, "_user_tools_first"):
        # 上游改名/移除属"主接点不适用"，由 [5] 验证备接点；这里不能当插件失败。
        skip("主接点 install/uninstall 断言",
             "当前上游没有 _user_tools_first（已重命名？），主接点不适用；备接点见 [5]")
        return local
    original = local._user_tools_first
    handler.uninstall()
    check("初始状态未安装", handler.status()["installed"] is False)
    check("install() 返回 True", handler.install() is True)
    check("目标函数已被替换", local._user_tools_first is not original)
    check("status 报告已安装", handler.status()["installed"] is True)
    check("重复 install 不叠包装", handler.install() is True and local._user_tools_first is not original)
    check("uninstall() 恢复原函数对象", handler.uninstall() is True and local._user_tools_first is original)
    check("二次 uninstall 返回 False", handler.uninstall() is False)
    return local


def test_make_run_env(local: Any, roots: list[str]) -> dict:
    print("\n[3] _make_run_env（终端实际使用的环境组装函数）")
    if not hasattr(local, "_make_run_env"):
        skip("_make_run_env 产出断言", "当前上游没有 _make_run_env（已重命名？），不适用")
        return {}
    synthetic = os.pathsep.join([*roots, os.environ.get("PATH", "")])
    handler.install()
    try:
        run_env = local._make_run_env({"PATH": synthetic})
    finally:
        handler.uninstall()
    path = next((v for k, v in run_env.items() if k.upper() == "PATH"), "")
    leaked = [p for p in _path_entries(path) if _under_store(p, roots)]
    check("产出的 PATH 不含任何 store 条目", not leaked, str(leaked))
    hermes_bin = os.path.join(os.environ.get("HERMES_HOME") or str(Path.home() / ".hermes"), "bin")
    kept = {handler._norm_key(p) for p in _path_entries(path)}
    check("产出的 PATH 仍含 HERMES_HOME/bin", handler._norm_key(hermes_bin) in kept)
    return run_env


def test_real_bash(run_env: dict, roots: list[str]) -> None:
    print("\n[4] 真实 bash：python / node 不解析到 store 根下")
    if not run_env:
        skip("真实 bash 解析", "上游缺 _make_run_env，拿不到终端环境（见 [3]）")
        return
    bash = shutil.which("bash")
    if not bash:
        skip("真实 bash 解析", "本机 PATH 里找不到 bash")
        return
    proc = subprocess.run(
        [bash, "-c", "command -v python || true; command -v node || true"],
        env=run_env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120,
    )
    resolved = [line.strip() for line in (proc.stdout or "").splitlines() if line.strip()]
    if not resolved:
        skip("真实 bash 解析", "bash 内 python/node 均未解析到（环境无这两个命令）")
        return
    bad = [p for p in resolved if _under_store(p, roots)]
    check("解析结果不在 store 根下", not bad, str(bad))
    print("        解析到: " + " | ".join(resolved))


def test_register(roots: list[str]) -> None:
    print("\n[5] register() 真实入口 + on_unload")
    init_mod = _load("terminal_path_isolation_init_test", "__init__.py")

    class FakeCtx:
        def __init__(self) -> None:
            self.unload: list[Any] = []

        def on_unload(self, callback: Any) -> None:
            self.unload.append(callback)

    handler.uninstall()
    ctx = FakeCtx()
    init_mod.register(ctx)
    check("register 后补丁已安装", handler.status()["installed"] is True)
    check("register 接管主接点", handler.status()["layer"] == "_user_tools_first")
    check("register 登记了 on_unload", len(ctx.unload) == 1)
    for callback in reversed(ctx.unload):
        callback()
    check("on_unload 后恢复上游", handler.status()["installed"] is False)

    # 主接点缺失时必须退到 _make_run_env 备接点，而不是静默失效。
    local = importlib.import_module("tools.environments.local")
    missing = object()
    saved_primary = getattr(local, "_user_tools_first", missing)
    saved_make = getattr(local, "_make_run_env", missing)
    synthetic = os.pathsep.join([*roots, os.environ.get("PATH", "")])

    def _fake_make_run_env(env: dict) -> dict:
        """替身：模拟上游重构后 _make_run_env 不再引用 _user_tools_first。"""
        return dict(env)

    def _drop(name: str, current: Any) -> None:
        if current is not missing and hasattr(local, name):
            delattr(local, name)

    try:
        handler.uninstall()
        _drop("_user_tools_first", saved_primary)
        setattr(local, "_make_run_env", _fake_make_run_env)
        check("主接点缺失时 install() 退到备接点", handler.install() is True)
        check("status 报告备接点", handler.status()["layer"] == "_make_run_env")
        run_env = local._make_run_env({"PATH": synthetic})
        path = next((v for k, v in run_env.items() if k.upper() == "PATH"), "")
        leaked = [p for p in _path_entries(path) if _under_store(p, roots)]
        check("备接点产出的 PATH 也不含 store 条目", not leaked, str(leaked))
    finally:
        handler.uninstall()
        if saved_primary is not missing:
            setattr(local, "_user_tools_first", saved_primary)
        if saved_make is not missing:
            setattr(local, "_make_run_env", saved_make)

    # 两个接点都不存在 → 必须大声失败（返回 False），不能假装生效。
    try:
        handler.uninstall()
        _drop("_user_tools_first", saved_primary)
        _drop("_make_run_env", saved_make)
        check("两个接点都缺失时 install() 返回 False", handler.install() is False)
    finally:
        if saved_primary is not missing:
            setattr(local, "_user_tools_first", saved_primary)
        if saved_make is not missing:
            setattr(local, "_make_run_env", saved_make)
    check("恢复后 install 仍可用", handler.install() is True)
    handler.uninstall()


def test_hot_path_cost(roots: list[str]) -> None:
    print("\n[6] 热路径成本（防止把 _store_path_dirs 的 ~320ms 带回每条命令）")
    synthetic = os.pathsep.join([*roots, os.environ.get("PATH", "")])
    handler.apply_policy(synthetic)  # 预热缓存
    started = time.perf_counter()
    for _ in range(20):
        handler.apply_policy(synthetic)
    per_call = (time.perf_counter() - started) / 20 * 1000
    print(f"        {per_call:.2f} ms/call")
    check("20 次调用平均 < 60ms（源码补丁实测 ~320ms/call）", per_call < 60.0, f"{per_call:.1f} ms/call")


def main() -> int:
    where = _ensure_hermes_importable()
    if where is None:
        print("SKIP（环境不适用，不是插件失败）：无法定位 hermes 运行时 workspace"
              "（$HERMES_HOME/installs/*/facts.json 不唯一或不存在），一个断言都未执行",
              file=sys.stderr)
        return 2
    print(f"hermes 源码: {where}")
    print(f"解释器: {sys.executable}（prefix={sys.prefix}, base_prefix={sys.base_prefix}）")

    global handler
    handler = _load("terminal_path_isolation_handler_test", "handler.py")
    roots = handler._store_roots()
    check("store 根解析非空", bool(roots), str(roots))
    if not roots:
        return 1
    print("store 根: " + " | ".join(roots))

    test_pure_policy(roots)
    test_runtime_venv_bin(roots)
    local = test_install_uninstall(roots)
    run_env = test_make_run_env(local, roots)
    test_real_bash(run_env, roots)
    test_register(roots)
    test_hot_path_cost(roots)

    print(f"\n结果: {PASSED} 通过 / {len(FAILURES)} 失败 / {len(SKIPS)} 跳过")
    for name in FAILURES:
        print(f"  - FAIL  {name}")
    for name in SKIPS:
        print(f"  - SKIP  {name}")
    return 0 if not FAILURES else 1


if __name__ == "__main__":
    sys.exit(main())
