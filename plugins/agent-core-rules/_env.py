"""验证脚本共用：定位 Hermes 当前激活的 install workspace。

验证脚本必须先把它插进 sys.path 才能 import 内核代码，所以本模块只依赖标准库，
不得 import hermes_cli（否则循环依赖）。

激活环境由 <HERMES_HOME>/installs/*/facts.json 的 packages.venv.environment 决定。
Hermes 升级会重建该目录，硬编码环境路径会让验证指向废弃环境并给出假绿灯。
"""
from __future__ import annotations

import glob
import json
import os
from pathlib import Path


def _resolve() -> Path:
    """内部实现：返回 workspace 路径，不打印。"""
    home = Path(os.environ.get("HERMES_HOME") or (Path.home() / ".hermes"))
    pattern = str(home / "installs" / "*" / "facts.json")
    candidates = sorted(glob.glob(pattern))

    if not candidates:
        raise RuntimeError(
            f"未找到 facts.json（查找位置: {pattern}）。请检查 HERMES_HOME 是否指向有效安装。"
        )

    if len(candidates) > 1:
        # Fail-closed：Hermes 自身按 install_key(project_root) / owning_home_root() 定位，
        # 且源码注明 "A borrowing launch's own sync leaves facts.json under the borrower
        # too, so state alone cannot name the owner"。用 mtime 或任何启发式选一份，
        # 都可能指向别的 checkout 的环境，正是本次要消除的假绿灯。
        raise RuntimeError(
            "发现多份 facts.json，无法自动判定激活环境（Hermes 自身按 install_key 定位，"
            "state alone cannot name the owner）：\n  "
            + "\n  ".join(candidates)
            + "\n请设置 ACR_WORKSPACE=<workspace 绝对路径> 显式指定后重试。"
        )

    fact = Path(candidates[0])
    try:
        data = json.loads(fact.read_text(encoding="utf-8"))
        env = data["packages"]["venv"]["environment"]
        if not isinstance(env, str) or not env:
            raise ValueError("packages.venv.environment 不是非空字符串")
    except Exception as exc:  # noqa: BLE001 -- 统一错误出口，不泄漏裸 KeyError
        raise RuntimeError(
            f"解析 {fact} 失败: {type(exc).__name__}: {exc}"
        ) from exc

    workspace = Path(env).parent / "workspace"
    return workspace


_cached_workspace: Path | None = None


def _quiet_workspace() -> Path:
    """返回 workspace，不打印；结果缓存，避免重复解析。"""
    global _cached_workspace
    if _cached_workspace is not None:
        return _cached_workspace

    override = os.environ.get("ACR_WORKSPACE")
    workspace = Path(override) if override else _resolve()
    probe = workspace / "hermes_cli" / "plugins_dispatch.py"
    if not probe.is_file():
        raise RuntimeError(
            f"workspace 下缺少 hermes_cli/plugins_dispatch.py: {workspace}"
            + ("（来自 ACR_WORKSPACE）" if override else "")
        )
    _cached_workspace = workspace
    return workspace


def active_workspace() -> Path:
    """返回当前激活环境的 workspace 根目录，并打印实际路径供人工核对。

    可用 ACR_WORKSPACE 环境变量显式覆盖（多份 facts.json 时的唯一出路）。
    """
    workspace = _quiet_workspace()
    print(f"[env] 运行时 workspace: {workspace}")
    return workspace


def active_import_check() -> str:
    """机械证明内核确实从激活 workspace 加载，防止 sys.modules 已有旧模块造成假绿灯。

    在 import hermes_cli.plugins_dispatch 之后调用；不在该 workspace 下直接抛错。
    用 importlib 动态导入，保持本模块只依赖标准库。
    """
    import importlib

    pd = importlib.import_module("hermes_cli.plugins_dispatch")
    source = getattr(pd, "__file__", None)
    if not isinstance(source, str):
        raise RuntimeError("hermes_cli.plugins_dispatch 没有 __file__，无法核对加载来源")

    loaded = Path(source).resolve()
    workspace = _quiet_workspace().resolve()
    if workspace not in loaded.parents:
        raise RuntimeError(
            f"内核加载来源不是激活 workspace:\n  实际: {loaded}\n  期望位于: {workspace}\n"
            "可能 sys.modules 已缓存 hermes_cli，sys.path.insert 未生效。"
        )
    print(f"[env] 内核来源: {loaded}")
    return str(loaded)
