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
5. register() 走真实插件入口 + on_unload 恢复；
6. 热路径成本（apply_policy 不得把 _store_path_dirs 的 ~320ms 带回每条命令）；
7. 会话内自检（pre_llm_call）：三态判定 + 会话级去重 + 异常零输出只 WARNING 一次，
   以及 plugin.yaml 必须声明实际注册的钩子（内核 plugins validate 会因此判失败）；
8. PM 清单推导（Dec8 handler 新语义）：``_runtime_bin_roots`` = 当前解释器 venv
   （仅 prefix != base_prefix 且归 Hermes 所有时）∪ PM 枚举（facts.json 登记的当前代，
   含非 ``environments/`` 布局 + 安装目录下所有代 ``environments/*/venv``）；
   损坏/缺字段的 facts.json 被跳过；bin roots 与 site-packages 双缓存的 TTL 语义；
9. PYTHONPATH 包装：``_install_pythonpath_policy`` 对
   ``terminal_backends.local_pythonpath._get_hermes_site_packages`` 的接管——
   marker 置/删、结果为「原结果 ∪ 所有代 PM site-packages」且去重、重复安装不叠包装、
   上游 ``_strip_hermes_owned_pythonpath`` 端到端剥离所有代、缺目标函数时大声失败、
   以及 install()/uninstall() 对该接点的可逆恢复；
10. 硬化回归（三处已报隐患）：facts.json ``environment`` 非字符串条目不外抛且
    被跳过、install() 在首次 PYTHONPATH 接点失败后再次调用能补装（不叠 PATH
    包装）、PM 双缓存按 homes 键控（home 变化即重扫、同 home 仍守 TTL）。
"""

from __future__ import annotations

import importlib
import importlib.util
import json
import logging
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


def _reset_pm_caches() -> None:
    """清空 PM bin roots / site-packages 缓存，让确定性用例不吃前面用例的缓存。

    Dec8 handler 起 ``_pm_env_bin_roots`` / ``_pm_env_site_packages`` 各有 60s TTL
    缓存且缓存不区分 homes：跑在本用例之前的 apply_policy（用真实 HERMES_HOME
    预热）会把真实 PM roots 留在缓存里。临时目录扮演 HERMES_HOME 时若不重置，
    判定结果里就会混进真实安装的 venv——这正是旧 3 条失败的污染源。
    """
    handler._PM_ENV_ROOTS_CACHE = (0.0, ())
    handler._PM_ENV_SITE_CACHE = (0.0, ())
    handler._PM_ENV_ROOTS_CACHE_HOMES = None
    handler._PM_ENV_SITE_CACHE_HOMES = None


def _expire_pm_cache(attr: str) -> None:
    """把指定 PM 缓存的时间戳回拨过 TTL（不改时钟，确定性地触发过期重扫）。"""
    cached_at, cached = getattr(handler, attr)
    setattr(handler, attr, (cached_at - handler._PM_ENV_ROOTS_TTL_SECONDS - 1.0, cached))


def _make_pm_venv(prefix: Path) -> tuple[Path, Path]:
    """在临时目录造一个像样的 venv（脚本目录 + site-packages 都建出来）。"""
    bin_dir = prefix / ("Scripts" if os.name == "nt" else "bin")
    bin_dir.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        site_dir = prefix / "Lib" / "site-packages"
    else:
        site_dir = prefix / "lib" / "python3.11" / "site-packages"
    site_dir.mkdir(parents=True, exist_ok=True)
    return bin_dir, site_dir


def _restore_environ(name: str, saved: str | None) -> None:
    if saved is None:
        os.environ.pop(name, None)
    else:
        os.environ[name] = saved


def test_runtime_venv_bin(roots: list[str]) -> None:
    print("\n[1b] Hermes 自带 venv 的 Scripts/bin 判定")

    # 判定逻辑本身必须与"当前解释器是谁"无关：用临时目录扮演 HERMES_HOME / 用户 venv，
    # 直接驱动 sys.prefix / sys.base_prefix，任何解释器下都能确定性地判对错。
    #
    # Dec8 新语义（不要改回旧行为来迁就断言）：
    # * _runtime_bin_roots = 当前解释器 venv ∪ PM 枚举（facts.json 当前代 +
    #   environments/*/venv 所有代）。本节的 hermes_venv 摆在 installs/fake/venv，
    #   既不匹配 environments/*/venv glob、也没有 facts.json，所以 PM 枚举为空，
    #   每个子用例先 _reset_pm_caches() 隔开真实 HERMES_HOME 预热的缓存。
    # * 非 venv 解释器（prefix == base_prefix，生产 gateway 由 store python 启动的
    #   形态）不再天然返回空：PM 枚举照样给出权威的 venv Scripts。本节第三条只在
    #   「无 PM 环境」的隔离条件下断言空；有 PM 环境时仍返回 roots 的新行为由
    #   [1c] 专门锁定。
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

            _reset_pm_caches()
            sys.prefix = str(hermes_venv)
            detected = handler._runtime_bin_roots()
            expected = handler._norm_key(str(hermes_venv / bin_name))
            check("HERMES_HOME 下的 venv 被识别为运行时 venv", detected == [expected], str(detected))

            _reset_pm_caches()
            sys.prefix = str(user_venv)
            user_detected = handler._runtime_bin_roots()
            check("用户自己的 venv（不在 HERMES_HOME 下）不被误删",
                  user_detected == [] and handler._norm_key(str(user_venv / bin_name)) not in user_detected,
                  str(user_detected))

            _reset_pm_caches()
            sys.prefix = sys.base_prefix
            check("非 venv 解释器且无 PM 环境时返回空（prefix == base_prefix）",
                  handler._runtime_bin_roots() == [], str(handler._runtime_bin_roots()))
        finally:
            sys.prefix, sys.base_prefix = saved_prefix, saved_base
            _restore_environ("HERMES_HOME", saved_home)

    # 真实进程能不能被识别成 Hermes venv，取决于用哪个解释器跑测试（环境事实），
    # 不是插件对错：不适用时明确 SKIP，判定逻辑已由上面的确定性用例覆盖。
    # 注意新语义下真实进程的 detected 还可以包含 PM roots：非 venv 解释器、或
    # 外部 venv 解释器都可能有非空结果，这不是误判——要锁的是「自己的 bin 是否
    # 被正确归属」与「所有结果是否都落在 Hermes 自有目录之下」，不能再断言为空。
    _reset_pm_caches()
    is_venv = sys.prefix != sys.base_prefix
    prefix_path = Path(sys.prefix)
    bin_name = "Scripts" if os.name == "nt" else "bin"
    homes = [Path(os.environ.get("HERMES_HOME") or (Path.home() / ".hermes"))]
    try:
        import tools.environments.local as local_mod

        homes.append(Path(local_mod.__file__).resolve().parents[2])
    except Exception:
        pass
    in_hermes_venv = is_venv and any(_is_relative_to(prefix_path, home) for home in homes)
    own_bin_key = handler._norm_key(str(prefix_path / bin_name))
    home_keys = [handler._norm_key(str(home)) for home in homes]

    def _all_under_homes(keys: list[str]) -> bool:
        return all(any(k == hk or k.startswith(hk + os.sep) for hk in home_keys) for k in keys)

    detected = handler._runtime_bin_roots()
    if in_hermes_venv:
        check("本进程（Hermes venv）识别出自身 Scripts/bin", own_bin_key in detected, str(detected))
        check("识别结果全部位于 Hermes 自有目录之下", _all_under_homes(detected), str(detected))
    elif is_venv:
        check("本进程是外部 venv，其自身 Scripts/bin 不被误判为 Hermes 运行时 venv",
              own_bin_key not in detected, str(detected))
        if detected:
            check("外部 venv 进程下 PM roots 仍全部位于 Hermes 自有目录之下",
                  _all_under_homes(detected), str(detected))
    elif detected:
        check("非 venv 解释器下 PM bin roots 全部位于 Hermes 自有目录之下",
              _all_under_homes(detected), str(detected))
    else:
        skip("真实进程的 Hermes venv 识别",
             f"当前解释器不是 venv 且无 PM 环境 roots（{sys.executable}），此路径不适用；"
             "确定性用例已覆盖判定逻辑")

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


def test_pm_env_and_pythonpath() -> None:
    print("\n[1c] PM 清单推导（多代 env / facts.json / TTL）+ PYTHONPATH 包装")
    marker = handler._PYTHONPATH_MARKER
    lp: Any = None
    real_pp: Any = None
    try:
        lp = importlib.import_module("terminal_backends.local_pythonpath")
    except Exception:
        lp = None

    with tempfile.TemporaryDirectory(prefix="tpi-pm-") as tmp:
        home = Path(tmp) / "hermes-home"
        gen1_prefix = home / "installs" / "inst1" / "environments" / "gen1" / "venv"
        gen2_prefix = home / "installs" / "inst1" / "environments" / "gen2" / "venv"
        gen3_prefix = home / "installs" / "inst1" / "environments" / "gen3" / "venv"
        facts_only_prefix = home / "installs" / "inst2" / "venv"
        user_prefix = Path(tmp) / "user-conda" / "envs" / "tools"
        gen1_bin, gen1_site = _make_pm_venv(gen1_prefix)
        gen2_bin, gen2_site = _make_pm_venv(gen2_prefix)
        facts_bin, _facts_site = _make_pm_venv(facts_only_prefix)
        _user_bin, user_site = _make_pm_venv(user_prefix)

        (home / "installs" / "inst1" / "facts.json").write_text(
            json.dumps({"packages": {"venv": {"environment": str(gen2_prefix)}}}), encoding="utf-8")
        (home / "installs" / "inst2" / "facts.json").write_text(
            json.dumps({"packages": {"venv": {"environment": str(facts_only_prefix)}}}), encoding="utf-8")
        (home / "installs" / "inst3").mkdir(parents=True, exist_ok=True)
        (home / "installs" / "inst3" / "facts.json").write_text("{not json", encoding="utf-8")
        (home / "installs" / "inst4").mkdir(parents=True, exist_ok=True)
        (home / "installs" / "inst4" / "facts.json").write_text("{}", encoding="utf-8")

        saved_prefix, saved_base = sys.prefix, sys.base_prefix
        saved_home = os.environ.get("HERMES_HOME")
        try:
            os.environ["HERMES_HOME"] = str(home)
            sys.base_prefix = str(Path(tmp) / "base-python")
            sys.prefix = sys.base_prefix  # 生产形态：解释器不在任何 venv 里

            _reset_pm_caches()
            root_keys = set(handler._runtime_bin_roots())
            facts_key = handler._norm_key(str(facts_bin))
            gen1_key = handler._norm_key(str(gen1_bin))
            gen2_key = handler._norm_key(str(gen2_bin))
            check("PM facts.json 登记的 venv 被识别（非 environments/ 布局也算）",
                  facts_key in root_keys, str(sorted(root_keys)))
            check("PM 所有代 environments/*/venv 被识别（当前代 + 换代残留）",
                  gen1_key in root_keys and gen2_key in root_keys, str(sorted(root_keys)))
            check("损坏/缺字段 facts.json 被跳过且无多余 roots",
                  root_keys == {facts_key, gen1_key, gen2_key}, str(sorted(root_keys)))
            check("用户 venv 不在 PM bin roots 内（不误删）",
                  handler._norm_key(str(user_prefix / ("Scripts" if os.name == "nt" else "bin"))) not in root_keys,
                  str(sorted(root_keys)))

            handler._PM_ENV_SITE_CACHE = (0.0, ())
            site_keys = set(handler._pm_env_site_packages([home]))
            gen1_site_key = handler._norm_key(str(gen1_site))
            gen2_site_key = handler._norm_key(str(gen2_site))
            user_site_key = handler._norm_key(str(user_site))
            check("PM site-packages 枚举所有代 environments/*/venv（facts-only 布局不在此枚举内）",
                  site_keys == {gen1_site_key, gen2_site_key}, str(sorted(site_keys)))
            check("用户 site-packages 不在 PM 枚举内（不会被 PYTHONPATH 剥离误删）",
                  user_site_key not in site_keys, str(sorted(site_keys)))

            gen3_bin, gen3_site = _make_pm_venv(gen3_prefix)
            gen3_bin_key = handler._norm_key(str(gen3_bin))
            gen3_site_key = handler._norm_key(str(gen3_site))
            check("PM bin roots TTL 内缓存命中（新建的代暂不出现）",
                  gen3_bin_key not in set(handler._runtime_bin_roots()), str(gen3_bin_key))
            check("PM site-packages TTL 内缓存命中（新建的代暂不出现）",
                  gen3_site_key not in set(handler._pm_env_site_packages([home])), str(gen3_site_key))
            _expire_pm_cache("_PM_ENV_ROOTS_CACHE")
            _expire_pm_cache("_PM_ENV_SITE_CACHE")
            check("PM bin roots 缓存过期后重扫（新建的代出现）",
                  gen3_bin_key in set(handler._runtime_bin_roots()), str(gen3_bin_key))
            check("PM site-packages 缓存过期后重扫（新建的代出现）",
                  gen3_site_key in set(handler._pm_env_site_packages([home])), str(gen3_site_key))

            if lp is None:
                skip("PYTHONPATH 包装 _get_hermes_site_packages",
                     "terminal_backends.local_pythonpath 不可导入，此接点不适用")
            else:
                saved_pp_marker = getattr(lp, marker, None)
                if saved_pp_marker is not None:
                    setattr(lp, "_get_hermes_site_packages", saved_pp_marker)
                    delattr(lp, marker)
                real_pp = getattr(lp, "_get_hermes_site_packages", None)
                if real_pp is None:
                    skip("PYTHONPATH 包装 _get_hermes_site_packages",
                         "上游没有 _get_hermes_site_packages，此接点不适用")
                else:
                    # fake 只返回 gen1（模拟上游 _get_hermes_site_packages 返回当前代）；
                    # 用户 site-packages 不在返回值里——上游剥离函数只会剥返回值所列条目，
                    # 所以用户条目该保留。早先把 user_site 放进 fake 返回值又指望它被保留，
                    # 那是自相矛盾的断言（上游按返回值剥离是对的），已按此语义修正。
                    fake_returns = [gen1_site]

                    def fake_get(_env: dict) -> list[Path]:
                        return list(fake_returns)

                    setattr(lp, "_get_hermes_site_packages", fake_get)
                    if hasattr(lp, marker):
                        delattr(lp, marker)
                    _reset_pm_caches()
                    check("PYTHONPATH 策略安装成功并置 marker",
                          handler._install_pythonpath_policy() is True
                          and getattr(lp, marker, None) is fake_get, str(getattr(lp, marker, None)))
                    patched_obj = lp._get_hermes_site_packages
                    check("目标函数已被包装替换", patched_obj is not fake_get, str(patched_obj))
                    wrapped_keys = [handler._norm_key(str(p)) for p in patched_obj({})]
                    expected_site_keys = {gen1_site_key, gen2_site_key, gen3_site_key}
                    check("包装结果 = 原结果 ∪ 所有代 PM site-packages 且去重",
                          set(wrapped_keys) == expected_site_keys
                          and len(wrapped_keys) == len(set(wrapped_keys)),
                          str(wrapped_keys))
                    check("包装保留上游原结果条目（gen1 恰出现一次、不重复追加）",
                          wrapped_keys.count(gen1_site_key) == 1 and user_site_key not in wrapped_keys,
                          str(wrapped_keys))
                    check("重复安装 PYTHONPATH 策略不叠包装",
                          handler._install_pythonpath_policy() is True
                          and lp._get_hermes_site_packages is patched_obj
                          and getattr(lp, marker, None) is fake_get, str(lp._get_hermes_site_packages))
                    if hasattr(lp, "_strip_hermes_owned_pythonpath"):
                        env: dict[str, str] = {"PYTHONPATH": os.pathsep.join(
                            [str(gen1_site), str(user_site), str(gen2_site), str(gen3_site), str(user_prefix)])}
                        lp._strip_hermes_owned_pythonpath(env)
                        check("上游 _strip_hermes_owned_pythonpath 经包装剥掉所有代、保留用户条目",
                              env.get("PYTHONPATH") == os.pathsep.join([str(user_site), str(user_prefix)]),
                              str(env))
                    else:
                        skip("上游 _strip_hermes_owned_pythonpath 端到端剥离", "当前上游无此函数")
                    check("uninstall() 恢复原 _get_hermes_site_packages 对象",
                          handler.uninstall() is True and lp._get_hermes_site_packages is fake_get,
                          str(lp._get_hermes_site_packages))
                    check("卸载后 PYTHONPATH marker 已删除", not hasattr(lp, marker), marker)
                    delattr(lp, "_get_hermes_site_packages")
                    check("上游缺 _get_hermes_site_packages 时安装返回 False（不假装生效）",
                          handler._install_pythonpath_policy() is False and not hasattr(lp, marker),
                          marker)
        finally:
            sys.prefix, sys.base_prefix = saved_prefix, saved_base
            _restore_environ("HERMES_HOME", saved_home)
            _reset_pm_caches()
            if lp is not None and real_pp is not None:
                setattr(lp, "_get_hermes_site_packages", real_pp)
                if hasattr(lp, marker):
                    delattr(lp, marker)


def test_facts_non_string_environment() -> None:
    print("\n[1d] 硬化：facts.json environment 非字符串不外抛")
    with tempfile.TemporaryDirectory(prefix="tpi-facts-") as tmp:
        home = Path(tmp) / "hermes-home"
        good_prefix = home / "installs" / "zzz-good" / "environments" / "gen1" / "venv"
        facts_only_prefix = home / "installs" / "ggg-facts-only" / "venv"
        good_bin, _good_site = _make_pm_venv(good_prefix)
        facts_bin, _facts_site = _make_pm_venv(facts_only_prefix)
        bad_values: dict[str, Any] = {
            "aaa-int": 123,
            "bbb-list": [str(good_prefix)],
            "ccc-dict": {"path": str(good_prefix)},
            "ddd-bool": True,
        }
        for name, value in bad_values.items():
            entry = home / "installs" / name
            entry.mkdir(parents=True)
            (entry / "facts.json").write_text(
                json.dumps({"packages": {"venv": {"environment": value}}}), encoding="utf-8")
        (home / "installs" / "ggg-facts-only" / "facts.json").write_text(
            json.dumps({"packages": {"venv": {"environment": str(facts_only_prefix)}}}), encoding="utf-8")

        saved_home = os.environ.get("HERMES_HOME")
        capture = _LogCapture()
        old_level, old_propagate = handler.logger.level, handler.logger.propagate
        handler.logger.addHandler(capture)
        handler.logger.setLevel(logging.DEBUG)
        handler.logger.propagate = False
        roots: list[str] | None = None
        exc: Exception | None = None
        out: str | None = None
        exc2: Exception | None = None
        try:
            os.environ["HERMES_HOME"] = str(home)
            _reset_pm_caches()
            try:
                roots = handler._pm_env_bin_roots([home])
            except Exception as err:  # 旧实现在此抛 TypeError 并静默回退上游
                exc = err
            check("environment 非字符串时不外抛（坏条目跳过）", exc is None, repr(exc))
            expected = {handler._norm_key(str(good_bin)), handler._norm_key(str(facts_bin))}
            check("坏条目跳过后好条目仍被识别（facts 当前代 + 所有代）",
                  roots is not None and set(roots) == expected, str(roots))
            try:
                out = handler.apply_policy(os.pathsep.join([str(good_bin), r"C:\Windows\System32"]))
            except Exception as err:
                exc2 = err
            kept = {handler._norm_key(p) for p in _path_entries(out or "")}
            check("含坏 facts 时 apply_policy 不外抛且仍剥离 Hermes venv",
                  exc2 is None and handler._norm_key(str(good_bin)) not in kept,
                  f"{exc2!r} out={out}")
        finally:
            handler.logger.removeHandler(capture)
            handler.logger.setLevel(old_level)
            handler.logger.propagate = old_propagate
            _restore_environ("HERMES_HOME", saved_home)
            _reset_pm_caches()
        check("非字符串条目被 DEBUG 记录（含清单名）",
              any("不是字符串" in r.getMessage() and "aaa-int" in r.getMessage()
                  for r in capture.records),
              str([r.getMessage() for r in capture.records]))


def test_pm_cache_keyed_by_homes() -> None:
    print("\n[1e] 硬化：PM 缓存按 homes 键控（home 变化即重扫）")
    with tempfile.TemporaryDirectory(prefix="tpi-cache-") as tmp:
        home_a = Path(tmp) / "home-a"
        home_b = Path(tmp) / "home-b"
        a_bin, a_site = _make_pm_venv(home_a / "installs" / "inst" / "environments" / "gen1" / "venv")
        b_bin, b_site = _make_pm_venv(home_b / "installs" / "inst" / "environments" / "gen1" / "venv")
        a_key = handler._norm_key(str(a_bin))
        b_key = handler._norm_key(str(b_bin))
        a_site_key = handler._norm_key(str(a_site))
        b_site_key = handler._norm_key(str(b_site))

        saved_prefix, saved_base = sys.prefix, sys.base_prefix
        saved_home = os.environ.get("HERMES_HOME")
        try:
            # ── bin roots：homes 变化重扫、同 homes 仍守 TTL ──
            os.environ["HERMES_HOME"] = str(home_a)
            _reset_pm_caches()
            roots_a = set(handler._pm_env_bin_roots([home_a]))
            check("bin roots 首次扫描识别 home A", a_key in roots_a, str(sorted(roots_a)))
            os.environ["HERMES_HOME"] = str(home_b)
            roots_b = set(handler._pm_env_bin_roots([home_b]))
            check("home 变化即重扫 bin roots（不沿用旧 home 缓存）",
                  b_key in roots_b and a_key not in roots_b, str(sorted(roots_b)))
            gen4_bin, _gen4_site = _make_pm_venv(
                home_b / "installs" / "inst" / "environments" / "gen4" / "venv")
            gen4_key = handler._norm_key(str(gen4_bin))
            check("同 homes 下 bin roots 仍守 TTL（新建的代暂不出现）",
                  gen4_key not in set(handler._pm_env_bin_roots([home_b])), gen4_key)
            _expire_pm_cache("_PM_ENV_ROOTS_CACHE")
            check("bin roots 过期后重扫（新建的代出现）",
                  gen4_key in set(handler._pm_env_bin_roots([home_b])), gen4_key)

            # ── site-packages：同一键控规则 ──
            _reset_pm_caches()
            sites_a = set(handler._pm_env_site_packages([home_a]))
            check("site-packages 首次扫描识别 home A", a_site_key in sites_a, str(sorted(sites_a)))
            os.environ["HERMES_HOME"] = str(home_b)
            sites_b = set(handler._pm_env_site_packages([home_b]))
            check("home 变化即重扫 site-packages（不沿用旧 home 缓存）",
                  b_site_key in sites_b and a_site_key not in sites_b, str(sorted(sites_b)))
            gen5_bin, gen5_site = _make_pm_venv(
                home_b / "installs" / "inst" / "environments" / "gen5" / "venv")
            gen5_site_key = handler._norm_key(str(gen5_site))
            check("同 homes 下 site-packages 仍守 TTL（新建的代暂不出现）",
                  gen5_site_key not in set(handler._pm_env_site_packages([home_b])), gen5_site_key)
            _expire_pm_cache("_PM_ENV_SITE_CACHE")
            check("site-packages 过期后重扫（新建的代出现）",
                  gen5_site_key in set(handler._pm_env_site_packages([home_b])), gen5_site_key)

            # ── 生产路径：HERMES_HOME 变化经 _runtime_bin_roots ──
            _reset_pm_caches()
            sys.base_prefix = str(Path(tmp) / "base-python")
            sys.prefix = sys.base_prefix
            os.environ["HERMES_HOME"] = str(home_a)
            runtime_a = set(handler._runtime_bin_roots())
            check("_runtime_bin_roots 识别旧 HERMES_HOME", a_key in runtime_a, str(sorted(runtime_a)))
            os.environ["HERMES_HOME"] = str(home_b)
            runtime_b = set(handler._runtime_bin_roots())
            check("HERMES_HOME 变化时 _runtime_bin_roots 重扫（不沿用旧 home）",
                  b_key in runtime_b and a_key not in runtime_b, str(sorted(runtime_b)))
        finally:
            sys.prefix, sys.base_prefix = saved_prefix, saved_base
            _restore_environ("HERMES_HOME", saved_home)
            _reset_pm_caches()


def test_install_retries_pythonpath_policy() -> None:
    print("\n[1f] 硬化：install 在首次 PYTHONPATH 接点失败后补装")
    marker = handler._PYTHONPATH_MARKER
    try:
        lp = importlib.import_module("terminal_backends.local_pythonpath")
    except Exception:
        skip("install 补装 PYTHONPATH 接点", "terminal_backends.local_pythonpath 不可导入")
        return
    local = importlib.import_module("tools.environments.local")
    handler.uninstall()
    saved_func = getattr(lp, "_get_hermes_site_packages", None)
    if saved_func is None:
        skip("install 补装 PYTHONPATH 接点", "上游没有 _get_hermes_site_packages，此接点不适用")
        return
    try:
        if hasattr(lp, marker):
            delattr(lp, marker)
        delattr(lp, "_get_hermes_site_packages")
        check("首次 install 在 PYTHONPATH 函数缺失时 PATH 仍接管成功",
              handler.install() is True)
        check("首次失败后 PYTHONPATH marker 缺失（补装前置条件）",
              getattr(lp, marker, None) is None, marker)
        layer = handler.status()["layer"]
        path_wrapper_first = getattr(local, layer) if layer else None

        setattr(lp, "_get_hermes_site_packages", saved_func)
        check("二次 install 返回 True", handler.install() is True)
        check("二次 install 补装 PYTHONPATH 接点（marker 保存原函数）",
              getattr(lp, marker, None) is saved_func, str(getattr(lp, marker, None)))
        check("补装后 PYTHONPATH 函数已被包装替换",
              lp._get_hermes_site_packages is not saved_func, str(lp._get_hermes_site_packages))
        check("补装不叠 PATH 包装（同一 wrapper 对象）",
              layer is not None and getattr(local, layer) is path_wrapper_first, str(layer))
        pp_wrapper = lp._get_hermes_site_packages
        check("三次 install 幂等（PATH/PP 均不叠包装）",
              handler.install() is True
              and layer is not None
              and getattr(local, layer) is path_wrapper_first
              and lp._get_hermes_site_packages is pp_wrapper,
              str(layer))
    finally:
        handler.uninstall()
        setattr(lp, "_get_hermes_site_packages", saved_func)
        if hasattr(lp, marker):
            delattr(lp, marker)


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
    # PYTHONPATH 接点同样要可逆：install 置 marker 并替换，uninstall 恢复原对象并删 marker。
    lp_mod: Any = None
    original_pp: Any = None
    try:
        lp_mod = importlib.import_module("terminal_backends.local_pythonpath")
        original_pp = lp_mod._get_hermes_site_packages
    except Exception:
        lp_mod = None
    check("install() 返回 True", handler.install() is True)
    check("目标函数已被替换", local._user_tools_first is not original)
    check("status 报告已安装", handler.status()["installed"] is True)
    if lp_mod is None:
        skip("install 同时接管 _get_hermes_site_packages", "terminal_backends.local_pythonpath 不可导入")
    else:
        check("install 同时接管 _get_hermes_site_packages（marker 保存原函数）",
              getattr(lp_mod, handler._PYTHONPATH_MARKER, None) is original_pp
              and lp_mod._get_hermes_site_packages is not original_pp,
              str(getattr(lp_mod, handler._PYTHONPATH_MARKER, None)))
    check("重复 install 不叠包装", handler.install() is True and local._user_tools_first is not original)
    check("uninstall() 恢复原函数对象", handler.uninstall() is True and local._user_tools_first is original)
    if lp_mod is None:
        skip("uninstall 恢复 _get_hermes_site_packages", "terminal_backends.local_pythonpath 不可导入")
    else:
        check("uninstall 同时恢复 _get_hermes_site_packages 原对象并删 marker",
              lp_mod._get_hermes_site_packages is original_pp
              and not hasattr(lp_mod, handler._PYTHONPATH_MARKER),
              str(lp_mod._get_hermes_site_packages))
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
            self.hooks: dict[str, list[Any]] = {}

        def on_unload(self, callback: Any) -> None:
            self.unload.append(callback)

        def register_hook(self, name: str, callback: Any, **_kwargs: Any) -> None:
            self.hooks.setdefault(name, []).append(callback)

    handler.uninstall()
    ctx = FakeCtx()
    init_mod.register(ctx)
    check("register 后补丁已安装", handler.status()["installed"] is True)
    check("register 接管主接点", handler.status()["layer"] == "_user_tools_first")
    check("register 登记了 on_unload", len(ctx.unload) == 1)
    check("register 注册了 pre_llm_call 自检钩子", len(ctx.hooks.get("pre_llm_call", [])) == 1,
          str(list(ctx.hooks)))
    check("已接管时自检钩子零输出（不打扰模型）",
          ctx.hooks["pre_llm_call"][0](session_id="reg-check") is None)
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
        run_env = getattr(local, "_make_run_env")({"PATH": synthetic})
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


_RAISE = object()


class _LogCapture(logging.Handler):
    """收集插件 logger 的记录（验证「只 WARNING 一次」）。"""

    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


def test_session_notice(local: Any) -> None:
    print("\n[7] 会话内自检（pre_llm_call / TPI-3）")
    saved_installed, saved_patch = handler._installed_layer, handler._source_patch_present

    def fake(installed: Any, patch: Any) -> None:
        """替换两个探测函数；``_RAISE`` 表示该探测本身抛异常。"""
        if installed is _RAISE:
            def _boom_installed() -> str | None:
                raise RuntimeError("模拟：tools.environments.local 不可导入")
            setattr(handler, "_installed_layer", _boom_installed)
        else:
            setattr(handler, "_installed_layer", lambda: installed)
        if patch is _RAISE:
            def _boom_patch() -> bool:
                raise OSError("模拟：上游源文件不可读")
            setattr(handler, "_source_patch_present", _boom_patch)
        else:
            setattr(handler, "_source_patch_present", lambda: patch)

    def reset() -> None:
        handler._NOTIFIED_SESSIONS.clear()
        handler._WARNED_KEYS.clear()
        handler._SOURCE_PATCH_CACHE = None

    try:
        # ── manifest 必须声明实际注册的钩子：内核 plugins validate 会因此判 exit 1 ──
        yaml_module = None
        for name in ("hermes_yaml", "yaml"):   # 内核读 plugin.yaml 用的就是这个加载器
            try:
                yaml_module = importlib.import_module(name)
                break
            except ImportError:
                continue
        if yaml_module is None:
            skip("plugin.yaml 声明了 pre_llm_call", "环境里没有 YAML 加载器，跳过 manifest 断言")
        else:
            manifest = yaml_module.safe_load((HERE / "plugin.yaml").read_text(encoding="utf-8")) or {}
            declared = manifest.get("provides_hooks") or []
            check("plugin.yaml 声明了 pre_llm_call（否则内核 plugins validate 失败）",
                  "pre_llm_call" in declared, str(declared))

        # ── 真实证据：判据必须和现场一致，不能只看替身 ──
        handler.uninstall()
        reset()
        try:
            source = Path(str(local.__file__)).read_text(encoding="utf-8", errors="replace")
        except OSError:
            skip("未接管时 detect_layer 与源文件一致", "读不到 tools/environments/local.py 源文件")
        else:
            expect = "patch" if handler._SOURCE_PATCH_MARKER in source else "none"
            check("未接管时 detect_layer 与源文件一致（patch/none）",
                  handler.detect_layer() == expect, f"{handler.detect_layer()} != {expect}")
        check("判定结果只可能是约定四态之一",
              handler.detect_layer() in {"plugin", "patch", "none", "unknown"}, handler.detect_layer())
        handler.install()
        check("install 接管后 detect_layer 报 plugin", handler.detect_layer() == "plugin",
              handler.detect_layer())

        # ── A：插件已接管 → 零输出，且不占会话去重名额 ──
        reset()
        check("状态A：首轮零输出", handler.pre_llm_call(session_id="tpi-a") is None)
        check("状态A：第二轮仍零输出", handler.pre_llm_call(session_id="tpi-a") is None)
        check("状态A：不记录会话（状态变坏时才提示）", "tpi-a" not in handler._NOTIFIED_SESSIONS)
        handler.uninstall()

        # ── B：源码补丁接管 → 本会话提示一次 ──
        fake(None, True)
        reset()
        first = handler.pre_llm_call(session_id="tpi-b", task_id="t", user_message="hi",
                                     conversation_history=[], is_first_turn=True, model="m")
        check("状态B：首轮注入 context",
              isinstance(first, dict) and isinstance(first.get("context"), str), str(first)[:80])
        check("状态B：提示里点明是源码补丁", "补丁" in str((first or {}).get("context", "")),
              str(first)[:80])
        check("状态B：从不 block（没有 action 字段）",
              not (isinstance(first, dict) and "action" in first), str(first)[:80])
        check("状态B：同会话重复调用不再提示", handler.pre_llm_call(session_id="tpi-b") is None)
        check("状态B：新会话会再提示", isinstance(handler.pre_llm_call(session_id="tpi-b2"), dict))

        # ── C：都没有（上游原版）→ 本会话提示一次 ──
        fake(None, False)
        reset()
        none_notice = handler.pre_llm_call(session_id="tpi-c")
        check("状态C：首轮注入 context",
              isinstance(none_notice, dict) and "未生效" in str(none_notice.get("context", "")),
              str(none_notice)[:80])
        check("状态C：同会话只提示一次", handler.pre_llm_call(session_id="tpi-c") is None)
        check("状态C：新会话重新提示", isinstance(handler.pre_llm_call(session_id="tpi-c2"), dict))

        # ── 源文件不可读：判 unknown，照样提示（不静默） ──
        fake(None, _RAISE)
        reset()
        check("源文件不可读时判 unknown", handler.detect_layer() == "unknown", handler.detect_layer())
        unknown = handler.pre_llm_call(session_id="tpi-u")
        check("unknown：仍然提示（沉默才是 bug）",
              isinstance(unknown, dict) and "判定不出来" in str(unknown.get("context", "")),
              str(unknown)[:80])

        # ── 源文件是 .pyc/二进制：不能把「读不懂」当成「确定没补丁」 ──
        setattr(handler, "_installed_layer", saved_installed)      # 这一段用真实探测函数
        setattr(handler, "_source_patch_present", saved_patch)
        with tempfile.TemporaryDirectory(prefix="tpi-bin-") as tmp:
            binary = Path(tmp) / "local.pyc"
            binary.write_bytes(b"\x00\x01\xff\xfe not python source \x80\x81")
            saved_file = getattr(local, "__file__", None)
            try:
                setattr(local, "__file__", str(binary))
                reset()
                check("源文件是二进制时判 unknown（不误报 none）",
                      handler.detect_layer() == "unknown", handler.detect_layer())
            finally:
                if saved_file is not None:
                    setattr(local, "__file__", saved_file)
                reset()

        # ── 模块不可导入（ImportError）：判 unknown 且照样提示，不往外抛 ──
        def _no_module() -> str | None:
            raise ImportError("模拟：tools.environments.local 不可导入")

        setattr(handler, "_installed_layer", _no_module)
        reset()
        check("模块不可导入时判 unknown（不往外抛）", handler.detect_layer() == "unknown",
              handler.detect_layer())
        check("模块不可导入时仍然提示用户",
              isinstance(handler.pre_llm_call(session_id="tpi-import"), dict))
        fake(None, False)  # 回到替身，后面的用例继续用

        # ── 自检自身异常：零输出 + 只一次 WARNING，绝不外抛 ──
        fake(_RAISE, _RAISE)
        reset()
        capture = _LogCapture()
        old_level, old_propagate = handler.logger.level, handler.logger.propagate
        handler.logger.addHandler(capture)
        handler.logger.setLevel(logging.DEBUG)
        handler.logger.propagate = False
        try:
            check("自检自身异常：零输出（不外抛）", handler.pre_llm_call(session_id="tpi-e") is None)
            check("自检自身异常：不记会话（下一轮还能重试）",
                  "tpi-e" not in handler._NOTIFIED_SESSIONS)
            check("自检自身异常：第二轮同样零输出", handler.pre_llm_call(session_id="tpi-e") is None)
        finally:
            handler.logger.removeHandler(capture)
            handler.logger.setLevel(old_level)
            handler.logger.propagate = old_propagate
        warnings = [r for r in capture.records if r.levelno == logging.WARNING]
        check("自检自身异常：只写一次 WARNING（不每轮刷屏）", len(warnings) == 1,
              f"{len(warnings)} 条")
        check("WARNING 文案点明自检失败", any("会话内自检失败" in r.getMessage() for r in warnings),
              str([r.getMessage() for r in warnings]))

        # ── 子会话不提示（顶层会话已经背了这条说明） ──
        fake(None, False)
        reset()
        check("子会话（parent_session_id 非空）不提示",
              handler.pre_llm_call(session_id="tpi-child", parent_session_id="tpi-parent") is None)
        check("子会话不占会话去重名额", "tpi-child" not in handler._NOTIFIED_SESSIONS)

        # ── 去重有界：淘汰最老的，不做「一次静默、永久静默」 ──
        reset()
        for index in range(handler._NOTIFIED_SESSIONS_MAX + 5):
            handler.pre_llm_call(session_id=f"tpi-bulk-{index}")
        check("去重表有界（不会随会话数无限增长）",
              len(handler._NOTIFIED_SESSIONS) <= handler._NOTIFIED_SESSIONS_MAX,
              str(len(handler._NOTIFIED_SESSIONS)))
        check("被淘汰的老会话会重新提示（不是永久关闭）",
              isinstance(handler.pre_llm_call(session_id="tpi-bulk-0"), dict))

        reset()
        check("无 session_id 时也只提示一次",
              isinstance(handler.pre_llm_call(), dict) and handler.pre_llm_call() is None)

        # ── 提示文案本身：短、且明确要求转述给用户 ──
        texts = handler._NOTICE_TEMPLATES
        check("三种提示都在（patch/none/unknown）", set(texts) == {"patch", "none", "unknown"},
              str(sorted(texts)))
        check("每条提示都 <= 800 字符（每会话只加这点 token）",
              all(len(t) <= 800 for t in texts.values()),
              str({k: len(v) for k, v in texts.items()}))
        check("每条提示都要求模型告知用户", all("告知用户" in t for t in texts.values()),
              str([k for k, v in texts.items() if "告知用户" not in v]))
    finally:
        setattr(handler, "_installed_layer", saved_installed)
        setattr(handler, "_source_patch_present", saved_patch)
        handler._NOTIFIED_SESSIONS.clear()
        handler._WARNED_KEYS.clear()
        handler._SOURCE_PATCH_CACHE = None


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
    test_pm_env_and_pythonpath()
    test_facts_non_string_environment()
    test_pm_cache_keyed_by_homes()
    test_install_retries_pythonpath_policy()
    local = test_install_uninstall(roots)
    run_env = test_make_run_env(local, roots)
    test_real_bash(run_env, roots)
    test_register(roots)
    test_hot_path_cost(roots)
    test_session_notice(local)

    print(f"\n结果: {PASSED} 通过 / {len(FAILURES)} 失败 / {len(SKIPS)} 跳过")
    for name in FAILURES:
        print(f"  - FAIL  {name}")
    for name in SKIPS:
        print(f"  - SKIP  {name}")
    return 0 if not FAILURES else 1


if __name__ == "__main__":
    sys.exit(main())
