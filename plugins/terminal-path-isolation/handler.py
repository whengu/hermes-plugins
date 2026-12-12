#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""terminal-path-isolation：终端子进程 PATH 零注入（运行时替换，不改 Hermes 源码）。

可编辑源：hermes-plugins/plugins/terminal-path-isolation/handler.py
（部署目录是只读副本，就地修改会在下次部署时被静默覆盖。）

## 为什么需要运行时替换

1. Hermes 进程启动时 ``pm.install.activate()`` 把私有工具店目录
   (``$HERMES_HOME/tools/<pkg>``：store python / node / npm / ripgrep / ffmpeg /
   cua-driver) 插到 ``os.environ["PATH"]`` 最前面；``pm.environments.activate_dependencies()``
   还会把依赖 venv 的 ``Scripts``（POSIX ``bin``）目录加到进程 PATH。
2. 终端子进程的环境由 ``tools.environments.local._make_run_env()`` 组装，它对 PATH 的
   唯一改写入口是 ``_user_tools_first()``；上游实现调用
   ``pm.user_facing.user_facing_path()``，该函数把 store 目录**保留**在终端 PATH 里
   （store python 甚至被提到 WindowsApps 之前，node/npm/ripgrep 挂在尾部）。
   于是终端里的 ``python`` 解析到 Hermes 的 store python，``node``/``npm`` 解析到 store 版本。
3. ``terminal`` 工具的 JSON Schema 没有 env 参数（只有 command/background/timeout/
   workdir/pty/notify/heartbeat/persist_on_release），``pre_tool_call`` 的
   ``{"action": "modify"}`` 只能浅合并**工具参数**，改不到环境字典；改写 command
   前缀（``export PATH=...``）会污染命令文本与守卫判定，且覆盖不到后台/搜索等其它
   spawn 面。所以只能在 **环境组装层** 做运行时替换。

## 做法

``register()`` 在插件进程内（``plugins.isolation: in_process``）把
``tools.environments.local._user_tools_first`` 换成 :func:`apply_policy`：

* 先剔除 store 根（``pm.paths.store_root()`` / ``writable_store_root()`` /
  ``pm.install._store_path_dirs()`` / ``$HERMES_HOME/tools``）下的所有 PATH 条目，
  含 Git Bash 的 ``/d/...`` 形式（仅用于比较，不改写原文）；
* 再剔除**运行中 Hermes 自带 venv** 的 ``Scripts``/``bin`` 目录（仅在能证明它位于
  ``$HERMES_HOME`` 或 Hermes 源码树下时；用户自己的 conda env 不碰）；
* （0.23.6+）同时包装 ``terminal_backends.local_pythonpath._get_hermes_site_packages``：
  把安装目录下**所有**环境代的 venv ``site-packages`` 都算 Hermes 自有；上游
  ``_finalize_child_env()`` 会在每个子进程 env 上剥掉它们，避免环境换代后旧代
  ``PYTHONPATH`` 残留，让终端 ``import`` 命中 Hermes 私有包；
* 再把系统 Git Bash 的 coreutils 目录补回最前（非登录 ``bash -c`` 需要
  cat/mktemp/mv，否则退出 127）；
* 其余用户条目顺序与原文保持不变。

覆盖：``LocalEnvironment._run_bash``（前台/后台终端）、
``ProcessRegistry._spawn_env``（PTY / process_manage）、
``file_operations_search``（rg 子进程）——它们最终都走 ``_user_tools_first``。

不覆盖：Hermes 进程自身的 ``os.environ["PATH"]``（不动，Hermes 用绝对路径解析自己的
工具）；非终端子进程的 PATH（``hermes_subprocess_env()`` 的 PATH 不走
``_user_tools_first``）；docker/ssh 等远程后端。PYTHONPATH 剥离对
``_finalize_child_env()`` 覆盖的所有 spawn 面生效。

## 会话内自检（TPI-3）

日志里的 WARNING 用户不会看。``pre_llm_call`` 钩子每轮判定 PATH 策略的生效方——
plugin（本插件的 marker 属性还在）/ patch（源码里还有补丁指纹）/ none / unknown——
非 plugin 时把一条说明作为 ``{"context": ...}`` 注入**本轮用户消息**，并要求模型显式
转述给用户。同一 session 只提示一次（进程内去重、不落盘：新会话或重启后会重新判定）；
子会话（``parent_session_id`` 非空）不提示，避免一次任务里每个子 Agent 都背一条。
自检自身任何异常都被吞掉、只记一次 WARNING —— 插件绝不允许拖垮钩子链。

卸载（``ctx.on_unload``）恢复原函数对象，禁用插件后行为回到上游。
"""

from __future__ import annotations

import importlib
import json
import logging
import os
import re
import shutil
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any, Callable

logger = logging.getLogger(__name__)

# 本插件挂在 tools.environments.local 上的状态属性（保存被替换的原函数）。
_MARKER_ATTR = "_terminal_path_isolation_original"
_TARGET_NAME = "_user_tools_first"
# 备接点：_user_tools_first 被上游改名时改为包装 _make_run_env。
_MAKE_ENV_ATTR = "_terminal_path_isolation_make_env_original"
_MAKE_ENV_NAME = "_make_run_env"
# Git Bash 的 /d/foo 形式（仅 Windows 需要归一后比较）。
_MSYS_DRIVE = re.compile(r"^/([A-Za-z])/(.*)$")

# 读 install 清单那部分 store 根的缓存：_store_path_dirs() 实测 ~315ms/次，
# 不能放在每条终端命令的 PATH 组装热路径上。字面根每次现算，新装包不会漏。
_STORE_ROOTS_TTL_SECONDS = 60.0
_STORE_ROOTS_CACHE: tuple[float, tuple[str, ...]] = (0.0, ())


def _norm_key(entry: str) -> str:
    """比较用归一：去空白/引号，MSYS 盘符路径转原生，再 normcase+abspath。

    只用于**匹配**，绝不回写：改写分发用的 PATH 条目会改变命令语义。
    """
    text = entry.strip().strip('"')
    if os.name == "nt":
        match = _MSYS_DRIVE.match(text)
        if match:
            text = match.group(1).upper() + ":\\" + match.group(2).replace("/", "\\")
    return os.path.normcase(os.path.abspath(text))


def _literal_store_roots() -> list[str]:
    """零成本的 store 根（纯字符串运算）：所有 store 包都装在这两个目录之下。"""
    home = os.environ.get("HERMES_HOME") or str(Path.home() / ".hermes")
    roots: list[str] = []
    for candidate in (Path(home) / "tools", Path.home() / ".hermes" / "tools"):
        try:
            roots.append(_norm_key(str(candidate)))
        except (OSError, ValueError):
            continue
    return roots


def _expensive_store_roots() -> list[str]:
    """需要读 install 清单的 store 根（``_store_path_dirs`` 实测 ~315ms/次）。"""
    candidates: list[Path] = []
    for attr in ("store_root", "writable_store_root"):
        try:
            module = importlib.import_module("pm.paths")
            value = getattr(module, attr)()
            if value:
                candidates.append(Path(value))
        except Exception:
            logger.debug("terminal-path-isolation: pm.paths.%s() 不可用", attr, exc_info=True)
    try:
        from pm.install import _store_path_dirs

        candidates.extend(Path(d) for d in _store_path_dirs() if d)
    except Exception:
        logger.debug("terminal-path-isolation: pm.install._store_path_dirs() 不可用", exc_info=True)
    roots: list[str] = []
    for candidate in candidates:
        try:
            roots.append(_norm_key(str(candidate)))
        except (OSError, ValueError):
            continue
    return roots


def _store_roots() -> list[str]:
    """Hermes 私有工具店根目录（归一后的 key），去重、失败即少一条而不是抛。

    分两层：字面根（$HERMES_HOME/tools、~/.hermes/tools）每次现算，成本≈0；需要读
    install 清单的那部分缓存 ``_STORE_ROOTS_TTL_SECONDS`` 秒——``_store_path_dirs()``
    实测 ~315ms/次，放在每次终端命令的 PATH 组装里会凭空给每条命令加 0.3 秒。
    新装的包都落在字面根之下，因此即使缓存未过期也不会漏删。
    """
    global _STORE_ROOTS_CACHE
    roots = _literal_store_roots()
    now = time.monotonic()
    cached_at, cached = _STORE_ROOTS_CACHE
    if not cached or now - cached_at >= _STORE_ROOTS_TTL_SECONDS:
        cached = tuple(_expensive_store_roots())
        _STORE_ROOTS_CACHE = (now, cached)
    roots.extend(cached)
    out: list[str] = []
    seen: set[str] = set()
    for root in roots:
        if root and root not in seen:
            seen.add(root)
            out.append(root)
    return out


def _strip_forbidden(path: str, roots: list[str]) -> str:
    """*path* 去掉所有落在 *roots* 下的条目；解析不了的条目原样保留（绝不猜）。"""
    if not path or not roots:
        return path
    kept: list[str] = []
    for entry in path.split(os.pathsep):
        if not entry:
            continue
        try:
            key = _norm_key(entry)
        except (OSError, ValueError):
            kept.append(entry)
            continue
        if any(key == root or key.startswith(root + os.sep) for root in roots):
            continue
        kept.append(entry)
    return os.pathsep.join(kept)


def strip_store_entries(path: str, extra_roots: list[str] | None = None) -> str:
    """*path* 去掉 store 根（以及调用方给的 *extra_roots*）下的条目。"""
    return _strip_forbidden(path, [*_store_roots(), *(extra_roots or [])])


# PM 清单推导出的 venv 脚本目录缓存。读 facts.json 本身不贵，但热路径上每条终端
# 命令都读一遍没必要，沿用与 store 根相同的 TTL 语义。
_PM_ENV_ROOTS_TTL_SECONDS = 60.0
_PM_ENV_ROOTS_CACHE: tuple[float, tuple[str, ...]] = (0.0, ())
# PM venv site-packages 的跨代缓存（与 bin roots 同一个 TTL 语义）。
_PM_ENV_SITE_CACHE: tuple[float, tuple[str, ...]] = (0.0, ())
# 上面两个缓存各自扫描时的 homes 键（归一后的元组）。进程内 HERMES_HOME/profile
# 变化时 homes 会变，TTL 未过期也不能沿用旧 home 的根——键不一致即重扫。
# homes 键与 (时间戳, roots) 分开存，缓存元组的二元形态不变。
_PM_ENV_ROOTS_CACHE_HOMES: tuple[str, ...] | None = None
_PM_ENV_SITE_CACHE_HOMES: tuple[str, ...] | None = None


def _homes_cache_key(homes: list[Path]) -> tuple[str, ...]:
    """homes 的缓存键：每项归一成比较 key，顺序即 homes 的顺序。"""
    keys: list[str] = []
    for home in homes:
        try:
            keys.append(_norm_key(str(home)))
        except (OSError, ValueError, TypeError):
            keys.append(str(home))
    return tuple(keys)


# 上游 terminal_backends.local_pythonpath._get_hermes_site_packages 的原始函数（卸载用）。
_PYTHONPATH_MARKER = "_terminal_path_isolation_site_packages_original"


def _hermes_homes() -> list[Path]:
    """有资格认定「属于 Hermes 自有」的父目录：``$HERMES_HOME`` 与 Hermes 源码树。"""
    homes: list[Path] = []
    home_env = os.environ.get("HERMES_HOME")
    if home_env:
        homes.append(Path(home_env))
    try:
        import tools.environments.local as local

        homes.append(Path(local.__file__).resolve().parents[2])
    except Exception:
        logger.debug("terminal-path-isolation: 无法定位 Hermes 源码树，仅用 $HERMES_HOME 判定归属", exc_info=True)
    return homes


def _owned_bin_dir(prefix: Path, homes: list[Path]) -> str | None:
    """``prefix`` 能证明落在 Hermes 自有目录下时返回其脚本目录的归一 key，否则 None。

    用户自己的 conda env 同样有 ``Scripts`` 目录，靠这条包含关系避免误删。
    """
    bin_dir = prefix / ("Scripts" if os.name == "nt" else "bin")
    for home in homes:
        try:
            if prefix.resolve().is_relative_to(home.resolve()) and bin_dir.is_dir():
                return _norm_key(str(bin_dir))
        except (OSError, ValueError):
            continue
    return None


def _pm_env_bin_roots(homes: list[Path]) -> list[str]:
    """PM 环境的 venv 脚本目录：清单当前项 + 安装目录下所有代。

    生产形态的 gateway 由私有工具店的 python 启动（``tools/python-*/python.exe -m
    hermes_cli.main … gateway run``），那时 ``sys.prefix == sys.base_prefix``，只看
    解释器会一条都认不出来，而 ``activate_dependencies()`` 已经把 env venv 的 Scripts
    追加进了进程 PATH。清单是权威登记，与用哪个解释器启动无关。

    但清单只登记**当前**环境：环境换代后，长时间运行的进程 PATH 里仍可能留着上一代
    venv，按清单剥离就会漏掉它，终端 ``python`` 从而解析到 Hermes 私有环境。安装目录
    下的每个 ``environments/*/venv`` 也都是 Hermes 自有资产，因此一并枚举，覆盖换代
    残留；``_owned_bin_dir`` 的归属校验保证不会误删用户自己的 conda env。
    """
    global _PM_ENV_ROOTS_CACHE, _PM_ENV_ROOTS_CACHE_HOMES
    now = time.monotonic()
    homes_key = _homes_cache_key(homes)
    cached_at, cached = _PM_ENV_ROOTS_CACHE
    if cached_at and _PM_ENV_ROOTS_CACHE_HOMES == homes_key and now - cached_at < _PM_ENV_ROOTS_TTL_SECONDS:
        return list(cached)
    roots: list[str] = []
    home_env = os.environ.get("HERMES_HOME")
    if home_env:
        try:
            manifests = sorted(Path(home_env).glob("installs/*/facts.json"))
        except OSError:
            logger.debug("terminal-path-isolation: installs/*/facts.json 枚举失败", exc_info=True)
            manifests = []
        for manifest in manifests:
            try:
                environment = json.loads(manifest.read_text(encoding="utf-8"))["packages"]["venv"]["environment"]
                if not isinstance(environment, str):
                    logger.debug(
                        "terminal-path-isolation: %s 的 venv environment 不是字符串（%r），跳过该条目",
                        manifest, environment)
                    continue
                if not environment:
                    continue
                key = _owned_bin_dir(Path(environment), homes)
            except Exception:
                logger.debug("terminal-path-isolation: %s 解析不出 venv 路径", manifest, exc_info=True)
                continue
            if key and key not in roots:
                roots.append(key)
    for home in homes:
        try:
            venvs = sorted(home.glob("installs/*/environments/*/venv"))
        except OSError:
            logger.debug("terminal-path-isolation: %s 下的 environments 枚举失败", home, exc_info=True)
            continue
        for venv in venvs:
            key = _owned_bin_dir(venv, homes)
            if key and key not in roots:
                roots.append(key)
    _PM_ENV_ROOTS_CACHE = (now, tuple(roots))
    _PM_ENV_ROOTS_CACHE_HOMES = homes_key
    return list(roots)


def _owned_dir(path: Path, homes: list[Path]) -> str | None:
    """``path`` 存在且能证明落在 Hermes 自有目录下时返回归一 key，否则 None。"""
    for home in homes:
        try:
            if path.is_dir() and path.resolve().is_relative_to(home.resolve()):
                return _norm_key(str(path))
        except (OSError, ValueError):
            continue
    return None


def _pm_env_site_packages(homes: list[Path]) -> list[str]:
    """所有 PM 环境代的 venv site-packages（归一 key，缓存 60 秒）。

    上游 ``_strip_hermes_owned_pythonpath`` 只认**当前** runtime venv；环境换代后，
    已运行进程的 PYTHONPATH 里仍可能留着上一代 site-packages，导致终端 Python 的
    ``import`` 命中 Hermes 私有包。安装目录下每一代的 venv 都是 Hermes 自有资产，
    因此一并枚举，交给上游的精确匹配剥离；用户自己的 site-packages 不在 homes 下，
    不会被误删。
    """
    global _PM_ENV_SITE_CACHE, _PM_ENV_SITE_CACHE_HOMES
    now = time.monotonic()
    homes_key = _homes_cache_key(homes)
    cached_at, cached = _PM_ENV_SITE_CACHE
    if cached_at and _PM_ENV_SITE_CACHE_HOMES == homes_key and now - cached_at < _PM_ENV_ROOTS_TTL_SECONDS:
        return list(cached)
    roots: list[str] = []
    for home in homes:
        try:
            venvs = sorted(home.glob("installs/*/environments/*/venv"))
        except OSError:
            logger.debug("terminal-path-isolation: %s 下的 environments 枚举失败", home, exc_info=True)
            continue
        for venv in venvs:
            if os.name == "nt":
                candidates = [venv / "Lib" / "site-packages"]
            else:
                try:
                    candidates = sorted(venv.glob("lib/python*/site-packages"))
                except OSError:
                    continue
            for candidate in candidates:
                key = _owned_dir(candidate, homes)
                if key and key not in roots:
                    roots.append(key)
    _PM_ENV_SITE_CACHE = (now, tuple(roots))
    _PM_ENV_SITE_CACHE_HOMES = homes_key
    return list(roots)


def _runtime_bin_roots() -> list[str]:
    """运行中 Hermes 自带 venv 的脚本目录（Windows ``Scripts`` / POSIX ``bin``）。

    上游 ``pm/environments.activate_dependencies()`` 会把依赖 venv 的 ``Scripts`` 目录
    **加到进程 PATH**，终端子进程继承它，``python`` 就解析到 Hermes venv 而不是系统
    conda。这里给出必须剔除的目录，两条来源取并集，且都要求能证明位于
    ``$HERMES_HOME`` 或 Hermes 源码树之下（用户自己的 conda env 同样有 ``Scripts``
    目录，靠这条包含关系避免误删）：

    1. 当前解释器自身的 venv（``sys.prefix != sys.base_prefix``，开发态源码运行）；
    2. PM 清单登记的依赖 venv（生产态：gateway 的解释器不在任何 venv 里，只看
       ``sys.prefix`` 会一条都认不出来）。
    """
    import sys

    homes = _hermes_homes()
    roots: list[str] = []
    if sys.prefix != sys.base_prefix:
        owned = _owned_bin_dir(Path(sys.prefix), homes)
        if owned:
            roots.append(owned)
    for key in _pm_env_bin_roots(homes):
        if key not in roots:
            roots.append(key)
    return roots


def _system_bash_dirs(path: str) -> list[str]:
    """系统 Git Bash 的 coreutils 目录（``/etc/profile`` 顺序），非 Windows 返回 []。

    必须在剔除 store 之后解析：store 自带的 bash 目录正是要移除的那批，找回来等于
    重新注入。找不到系统 bash 时返回 []（保持原 PATH，不猜）。
    """
    if os.name != "nt":
        return []
    try:
        bash = shutil.which("bash", path=path)
    except (OSError, ValueError):
        bash = None
    if not bash:
        return []
    parent = os.path.dirname(os.path.dirname(bash))
    root = os.path.dirname(parent) if os.path.basename(parent).lower() == "usr" else parent
    dirs = [os.path.join(root, *sub.split("/"))
            for sub in ("mingw64/bin", "mingw32/bin", "usr/local/bin", "usr/bin", "bin")]
    return list(dict.fromkeys(d for d in dirs if os.path.isdir(d)))


def apply_policy(existing_path: str) -> str:
    """终端子进程 PATH 的目标形态：无 store / Hermes venv 条目，系统 Git Bash 目录在最前。"""
    stripped = strip_store_entries(existing_path, _runtime_bin_roots())
    bash_dirs = _system_bash_dirs(stripped)
    if not bash_dirs:
        return stripped
    keys = {_norm_key(d) for d in bash_dirs}
    rest = [p for p in stripped.split(os.pathsep) if p and _norm_key(p) not in keys]
    return os.pathsep.join([*bash_dirs, *rest])


def _install_primary(local: Any) -> str | None:
    """主接点：替换 ``_user_tools_first``（终端 + PTY + 搜索共用）。成功返回接点名。"""
    try:
        original: Callable[[str], str] = local._user_tools_first
    except AttributeError:
        return None

    def _patched_user_tools_first(existing_path: str) -> str:
        try:
            return apply_policy(existing_path)
        except Exception:
            logger.warning("terminal-path-isolation: 应用 PATH 策略失败，本次回退上游实现", exc_info=True)
            return original(existing_path)

    setattr(local, _MARKER_ATTR, original)
    setattr(local, _TARGET_NAME, _patched_user_tools_first)
    return _TARGET_NAME


def _install_fallback(local: Any) -> str | None:
    """备接点：``_user_tools_first`` 被上游改名/移除时，改为包装 ``_make_run_env``。

    只覆盖终端/搜索（``ProcessRegistry._spawn_env`` 走 ``_terminal_env``，不经过
    ``_make_run_env``）；语义仍是对**最终组装结果**做同一套 PATH 策略，因此上游内部
    重写不影响正确性——这是升级存活能力最强的一层。
    """
    try:
        original_env: Callable[[dict], dict] = local._make_run_env
    except AttributeError:
        return None

    def _patched_make_run_env(env: dict) -> dict:
        result = original_env(env)
        key = next((k for k in result if isinstance(k, str) and k.upper() == "PATH"), None)
        if key is not None:
            try:
                result[key] = apply_policy(result[key])
            except Exception:
                logger.warning("terminal-path-isolation: 备接点应用 PATH 策略失败，本次保留上游结果",
                               exc_info=True)
        return result

    setattr(local, _MAKE_ENV_ATTR, original_env)
    setattr(local, _MAKE_ENV_NAME, _patched_make_run_env)
    return _MAKE_ENV_NAME


def _install_pythonpath_policy() -> bool:
    """扩展上游 PYTHONPATH 剥离：所有 PM 环境代的 site-packages 都算 Hermes 自有。

    上游 ``terminal_backends.local_pythonpath._get_hermes_site_packages`` 只返回
    当前 runtime venv；这里包装它并追加安装目录下所有代的 site-packages。
    ``_finalize_child_env()`` 会在每个子进程 env 上调用上游剥离函数，因此终端、
    execute_code、后台/PTY、搜索 worker 都会受益，且无需改 Hermes 源码。
    """
    try:
        from terminal_backends import local_pythonpath
    except Exception:
        logger.debug("terminal-path-isolation: terminal_backends.local_pythonpath 不可用，跳过 PYTHONPATH 策略", exc_info=True)
        return False
    if getattr(local_pythonpath, _PYTHONPATH_MARKER, None) is not None:
        return True
    original = getattr(local_pythonpath, "_get_hermes_site_packages", None)
    if original is None:
        logger.warning(
            "terminal-path-isolation: %s 里找不到 _get_hermes_site_packages（上游已重构？），"
            "PYTHONPATH 跨代剥离未生效——请更新插件", local_pythonpath.__name__)
        return False

    def _patched_get_hermes_site_packages(env: dict) -> list[Path]:
        result = list(original(env))
        seen = {_norm_key(str(path)) for path in result}
        for key in _pm_env_site_packages(_hermes_homes()):
            if key not in seen:
                seen.add(key)
                result.append(Path(key))
        return result

    setattr(local_pythonpath, _PYTHONPATH_MARKER, original)
    setattr(local_pythonpath, "_get_hermes_site_packages", _patched_get_hermes_site_packages)
    logger.warning(
        "terminal-path-isolation: 已接管 %s._get_hermes_site_packages，"
        "PYTHONPATH 将剔除所有 PM 环境代的 site-packages", local_pythonpath.__name__)
    return True


def _pythonpath_policy_installed() -> bool:
    """PYTHONPATH 接点是否已装（marker 在即已装，与 ``_install_pythonpath_policy`` 同一判据）。"""
    try:
        from terminal_backends import local_pythonpath
    except Exception:
        return False
    return getattr(local_pythonpath, _PYTHONPATH_MARKER, None) is not None


def install() -> bool:
    """在环境组装层安装 PATH 策略：优先 ``_user_tools_first``，缺失时退到 ``_make_run_env``。

    幂等：重复调用不叠包装。两个接点都不存在（上游重构）时**大声失败**并返回 False，
    绝不假装生效——静默失效比没有插件更糟。
    """
    try:
        import tools.environments.local as local
    except Exception as exc:
        logger.warning("terminal-path-isolation: 无法导入 tools.environments.local，PATH 策略未生效: %s", exc)
        return False

    if getattr(local, _MARKER_ATTR, None) is not None or getattr(local, _MAKE_ENV_ATTR, None) is not None:
        # PATH 接点已在，但 PYTHONPATH 接点可能在首次 install 时失败（模块/函数当时
        # 不可用）——早退前补装缺失的那个接点，否则剥离会永久缺失。已装时
        # _install_pythonpath_policy 自带 marker 幂等判据，不会叠包装。
        if not _pythonpath_policy_installed():
            _install_pythonpath_policy()
        logger.debug("terminal-path-isolation: 已安装，跳过重复安装")
        return True

    layer = _install_primary(local)
    if layer is None:
        layer = _install_fallback(local)
    if layer is None:
        logger.warning(
            "terminal-path-isolation: tools.environments.local 里既没有 %s 也没有 %s（上游已重构？），"
            "PATH 策略未生效——请更新插件", _TARGET_NAME, _MAKE_ENV_NAME)
        return False

    roots = _store_roots()
    if roots and strip_store_entries(os.pathsep.join(roots)):
        logger.warning("terminal-path-isolation: 自检未通过——store 根仍出现在合成 PATH 中: %s", roots)
    logger.warning(
        "terminal-path-isolation: 已接管 %s.%s（store 根 %d 个），终端子进程 PATH 将不含 Hermes 私有工具店目录",
        local.__name__, layer, len(roots))
    _install_pythonpath_policy()
    return True


def uninstall() -> bool:
    """恢复上游实现（两个接点都还原）；未安装时返回 False（无副作用）。"""
    try:
        import tools.environments.local as local
    except Exception:
        return False
    restored = False
    for marker, name in ((_MARKER_ATTR, _TARGET_NAME), (_MAKE_ENV_ATTR, _MAKE_ENV_NAME)):
        original = getattr(local, marker, None)
        if original is None:
            continue
        setattr(local, name, original)
        try:
            delattr(local, marker)
        except AttributeError:
            pass
        restored = True
    try:
        from terminal_backends import local_pythonpath
        original_site_packages = getattr(local_pythonpath, _PYTHONPATH_MARKER, None)
        if original_site_packages is not None:
            setattr(local_pythonpath, "_get_hermes_site_packages", original_site_packages)
            delattr(local_pythonpath, _PYTHONPATH_MARKER)
            restored = True
            logger.warning(
                "terminal-path-isolation: 已卸载 PYTHONPATH 跨代剥离，%s 恢复上游实现",
                local_pythonpath.__name__)
    except Exception:
        pass
    if restored:
        logger.warning("terminal-path-isolation: 已卸载，%s 恢复上游实现", local.__name__)
    return restored


def status() -> dict:
    """运行状态快照（测试与排障用，不参与业务）。"""
    try:
        import tools.environments.local as local
    except Exception:
        return {"installed": False, "layer": None, "reason": "tools.environments.local 不可导入",
                "roots": _store_roots()}
    layer = None
    if getattr(local, _MARKER_ATTR, None) is not None:
        layer = _TARGET_NAME
    elif getattr(local, _MAKE_ENV_ATTR, None) is not None:
        layer = _MAKE_ENV_NAME
    return {"installed": layer is not None, "layer": layer, "roots": _store_roots(),
            "target": f"{local.__name__}.{layer or '(未接管)'}"}


# ══════════════════════════════════════════════════════════════════════════════
# TPI-3：会话内自检（pre_llm_call）
#
# 日志 WARNING 用户不会看，插件没接管时用户只会在终端里吃到 store 版 python/node 而
# 不知道原因。这里在**会话内**显式说一次。
#
# 判据全部取自运行中的真实证据，不读日志、不猜：
#   plugin  —— tools.environments.local 上还有本插件装的 marker 属性（install 成功）；
#   patch   —— 该模块源文件里含补丁指纹注释（补丁不在 git 里，升级会把它冲掉）；
#   none    —— 两者都没有，终端 PATH 就是上游原始行为（store python/node 会漏进来）；
#   unknown —— 源文件不可读，patch/none 判不出来：诚实报告，不当成 none 也不沉默。
# 只有 plugin 零输出；其它三种各提示一次。
# ══════════════════════════════════════════════════════════════════════════════

# 源码补丁的稳定指纹：tools/environments/local.py 里那行本地偏差注释。
_SOURCE_PATCH_MARKER = "ambient store-tool PATH injection disabled"

STATE_PLUGIN = "plugin"
STATE_PATCH = "patch"
STATE_NONE = "none"
STATE_UNKNOWN = "unknown"

# 进程内已提示过的会话（有界 FIFO）。**不落盘、不设开关**：重启或新会话会重新判定，
# 不存在「一次静默、永久静默」。
_NOTIFIED_SESSIONS_MAX = 512
_NOTIFIED_SESSIONS: "OrderedDict[str, None]" = OrderedDict()
# 自检自身异常只 WARNING 一次（每轮都写日志会把真正的信号埋掉）。
_WARNED_KEYS: set[str] = set()
# 补丁指纹：按 (路径, mtime_ns, size) 缓存，源文件不变就不重复读盘。
_SOURCE_PATCH_CACHE: tuple[str, int, int, bool] | None = None

_NOTICE_TEMPLATES: dict[str, str] = {
    STATE_PATCH: (
        "[terminal-path-isolation 自检] 终端 PATH 隔离现在靠 Hermes 源码补丁生效，"
        "本插件的运行时替换没有接管（上游函数被改名/移除，或插件安装失败）。"
        "风险：补丁不在 git 里，Hermes 升级会把它冲掉，届时终端里的 python/node/npm 会"
        "重新解析到 Hermes 私有工具店（$HERMES_HOME/tools）版本。"
        "请在本轮回复里用一句话明确告知用户这一状态，并提示排查 $HERMES_HOME/logs/agent.log "
        "里 terminal-path-isolation 的告警。本条提示每个会话只注入一次；"
        "若你是在后续轮次的历史记录里读到它，不要重复告知用户。"
    ),
    STATE_NONE: (
        "[terminal-path-isolation 自检] 终端 PATH 隔离当前未生效：既没有插件运行时替换，"
        "也没有源码补丁。影响：terminal 工具（含后台/PTY/搜索）里的 python/node/npm 会解析到 "
        "Hermes 私有工具店（$HERMES_HOME/tools）或 Hermes 自带 venv 的版本，"
        "而不是用户系统的 conda/nvm。请在本轮回复里用一句话明确告知用户这一状态，"
        "并提示排查：插件是否在 plugins.enabled、plugin.yaml 是否损坏、"
        "$HERMES_HOME/logs/agent.log 里 terminal-path-isolation 的告警。"
        "本条提示每个会话只注入一次；若你是在后续轮次的历史记录里读到它，不要重复告知用户。"
    ),
    STATE_UNKNOWN: (
        "[terminal-path-isolation 自检] 终端 PATH 隔离的生效方判定不出来：插件运行时替换不在，"
        "且 tools/environments/local.py 模块不可导入或其源文件读不懂（可能被编译、打包或不在原位）。"
        "不猜测，按未生效对待。请在本轮回复里用一句话告知用户这一状态。"
        "本条提示每个会话只注入一次；若你是在后续轮次的历史记录里读到它，不要重复告知用户。"
    ),
}


def _installed_layer() -> str | None:
    """本进程里插件的运行时替换是否还在——marker 属性本身就是证据（返回接点名）。"""
    import tools.environments.local as local

    for marker, name in ((_MARKER_ATTR, _TARGET_NAME), (_MAKE_ENV_ATTR, _MAKE_ENV_NAME)):
        if getattr(local, marker, None) is not None:
            return name
    return None


def _source_patch_present() -> bool:
    """上游模块源文件里是否还带着那行本地补丁注释（唯一稳定指纹）。

    只在 marker 属性不在时才调用；结果按 (路径, mtime_ns, size) 缓存，源文件没变就不读盘。
    按**严格 UTF-8** 解码：读到的是 .pyc/二进制（升级后被编译打包）就让它抛出去，
    交给 :func:`detect_layer` 判 unknown —— 不能把「读不懂」当成「确定没补丁」。
    """
    global _SOURCE_PATCH_CACHE
    import tools.environments.local as local

    path = Path(str(local.__file__)).resolve()
    info = path.stat()
    key = (str(path), info.st_mtime_ns, info.st_size)
    if _SOURCE_PATCH_CACHE is not None and _SOURCE_PATCH_CACHE[:3] == key:
        return _SOURCE_PATCH_CACHE[3]
    found = _SOURCE_PATCH_MARKER in path.read_bytes().decode("utf-8")
    _SOURCE_PATCH_CACHE = (*key, found)
    return found


def detect_layer() -> str:
    """PATH 策略的生效方：``plugin`` / ``patch`` / ``none`` / ``unknown``。

    ``tools.environments.local`` 导不进来（ImportError）判 unknown 而不是往外抛：
    那正是「隔离肯定没生效」的场景，沉默才是 bug。其它真异常不在吞——交给
    :func:`pre_llm_call` 统一兜（零输出 + 一次 WARNING），那种情况连「未生效」都没资格断言。
    """
    try:
        if _installed_layer() is not None:
            return STATE_PLUGIN
    except ImportError:
        logger.debug("terminal-path-isolation: tools.environments.local 不可导入，按 unknown 处理", exc_info=True)
        return STATE_UNKNOWN
    try:
        return STATE_PATCH if _source_patch_present() else STATE_NONE
    except Exception:
        logger.debug("terminal-path-isolation: 无法读取上游模块源文件，补丁状态判不出来", exc_info=True)
        return STATE_UNKNOWN


def _warn_once(key: str, message: str) -> None:
    """同一 key 只写一次 WARNING；重复的降到 DEBUG（避免每轮刷屏）。"""
    if key in _WARNED_KEYS:
        logger.debug(message)
        return
    _WARNED_KEYS.add(key)
    logger.warning(message, exc_info=True)


def _first_notice_for(session_key: str) -> bool:
    """该会话是否还没提示过；True 时记下它（有界 FIFO，满了淘汰最老的，不永久关闭）。"""
    if session_key in _NOTIFIED_SESSIONS:
        return False
    _NOTIFIED_SESSIONS[session_key] = None
    while len(_NOTIFIED_SESSIONS) > _NOTIFIED_SESSIONS_MAX:
        _NOTIFIED_SESSIONS.popitem(last=False)
    return True


def pre_llm_call(session_id: str = "", parent_session_id: str = "", **_payload: Any) -> dict[str, str] | None:
    """``pre_llm_call`` 钩子：PATH 策略非 plugin 生效时，在本会话提示一次；正常时零输出。

    契约（``agent/turn_context.py`` 的 ``_collect_pre_llm_call_context``）：入参含
    ``session_id`` / ``parent_session_id`` 等字段；返回 ``{"context": "..."}`` 会被拼进
    **本轮用户消息**（不是 system prompt），返回 ``None`` 表示不注入。

    子会话（``parent_session_id`` 非空）不提示：顶层会话已经背了这条说明，一次任务里
    每个子 Agent 再各背一条纯属烧 token。
    """
    try:
        if parent_session_id:
            return None
        state = detect_layer()
        if state == STATE_PLUGIN:
            return None
        notice = _NOTICE_TEMPLATES.get(state)
        if not notice:  # 不该发生：未知状态不猜、不注入，也不占该会话的唯一一次名额
            return None
        key = str(session_id or "").strip() or "<no-session-id>"
        if not _first_notice_for(key):
            return None
        return {"context": notice}
    except Exception:
        _warn_once("pre_llm_call", "terminal-path-isolation: 会话内自检失败，本轮不提示（终端 PATH 行为不受影响）")
        return None
