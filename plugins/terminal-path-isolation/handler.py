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
* 再把系统 Git Bash 的 coreutils 目录补回最前（非登录 ``bash -c`` 需要
  cat/mktemp/mv，否则退出 127）；
* 其余用户条目顺序与原文保持不变。

覆盖：``LocalEnvironment._run_bash``（前台/后台终端）、
``ProcessRegistry._spawn_env``（PTY / process_manage）、
``file_operations_search``（rg 子进程）——它们最终都走 ``_user_tools_first``。

不覆盖：Hermes 进程自身的 ``os.environ["PATH"]``（不动，Hermes 用绝对路径解析自己的
工具）；非终端子进程 ``hermes_subprocess_env()``；docker/ssh 等远程后端。

卸载（``ctx.on_unload``）恢复原函数对象，禁用插件后行为回到上游。
"""

from __future__ import annotations

import importlib
import logging
import os
import re
import shutil
import time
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


def _runtime_bin_roots() -> list[str]:
    """运行中 Hermes 自带 venv 的脚本目录（Windows ``Scripts`` / POSIX ``bin``）。

    上游 ``pm/environments.activate_dependencies()`` 会把依赖 venv 的 ``Scripts`` 目录
    **加到进程 PATH**（本地补丁把这一行注释掉了）。源码补丁被升级冲掉后，终端子进程
    会继承它，``python`` 就解析到 Hermes venv 而不是系统 conda。

    只剔除能证明属于 Hermes 的那一个：``sys.prefix`` 必须是 venv（``!= sys.base_prefix``）
    且位于 ``$HERMES_HOME`` 或 Hermes 源码树之下。用户自己的 conda env 同样有
    ``Scripts`` 目录，靠这条包含关系避免误删。
    """
    import sys

    if sys.prefix == sys.base_prefix:
        return []
    prefix = Path(sys.prefix)
    homes: list[Path] = []
    home_env = os.environ.get("HERMES_HOME")
    if home_env:
        homes.append(Path(home_env))
    try:
        import tools.environments.local as local

        homes.append(Path(local.__file__).resolve().parents[2])
    except Exception:
        logger.debug("terminal-path-isolation: 无法定位 Hermes 源码树，跳过 venv 目录判定", exc_info=True)
    bin_dir = prefix / ("Scripts" if os.name == "nt" else "bin")
    for home in homes:
        try:
            if prefix.resolve().is_relative_to(home.resolve()) and bin_dir.is_dir():
                return [_norm_key(str(bin_dir))]
        except (OSError, ValueError):
            continue
    return []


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
