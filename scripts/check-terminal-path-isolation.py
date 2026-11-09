#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""terminal-path-isolation 插件外部巡检（cron watchdog）。

设计口径：
- **正常时零输出**（no_agent 模式：空 stdout 不投递，避免每天刷屏）。
- 异常时把人类可读告警写到 stdout，由 cron 直接投递到飞书。
- 退出码 0=正常，1=异常（仅供人工排查用；cron no_agent 只看 stdout）。

为什么需要外部巡检：插件自己的 pre_llm_call 自检只能在「插件已被加载」时生效。
插件根本没加载（config 被改、目录被删、manifest 损坏、插件系统行为变化）时，
它内部任何 hook 都不会执行，只能由这个独立脚本来发现。

检查项：
1. 部署目录存在，且三个交付文件与仓库源 md5 一致（防止手改部署副本）。
2. config.yaml 的 plugins.enabled 含本插件（且不在 plugins.disabled 里）。
3. Hermes 日志里本插件的最后一条状态：出现「未生效 / 既没有」即判失效；
   从未出现过任何记录，判「从未加载」。
"""
from __future__ import annotations

import hashlib
import os
import re
import sys
from pathlib import Path

PLUGIN = "terminal-path-isolation"
FILES = ("__init__.py", "handler.py", "plugin.yaml")

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "plugins" / PLUGIN
HERMES_HOME = Path(os.environ.get("HERMES_HOME") or (Path.home() / ".hermes"))
DEPLOY = HERMES_HOME / "plugins" / PLUGIN
CONFIG = HERMES_HOME / "config.yaml"
LOG = HERMES_HOME / "logs" / "agent.log"

problems: list[str] = []


def md5(path: Path) -> str:
    h = hashlib.md5()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def check_deploy() -> None:
    if not DEPLOY.is_dir():
        problems.append(f"部署目录不存在：{DEPLOY}")
        return
    for name in FILES:
        src, dst = SRC / name, DEPLOY / name
        if not dst.is_file():
            problems.append(f"部署缺失文件：{name}")
        elif not src.is_file():
            problems.append(f"仓库源缺失文件：{name}（工程被破坏？）")
        elif md5(src) != md5(dst):
            problems.append(f"部署副本与仓库源不一致：{name}（有人手改过部署目录，或未同步）")


def check_enabled() -> None:
    if not CONFIG.is_file():
        problems.append(f"找不到配置文件：{CONFIG}")
        return
    text = CONFIG.read_text(encoding="utf-8-sig", errors="replace")
    # 只在一个缩进层级上匹配插件名条目，避免命中注释或插件自己的 description
    enabled = re.search(r"^  enabled:\s*$(.*?)(?=^\S|\Z)", text, re.M | re.S)
    disabled = re.search(r"^  disabled:\s*$(.*?)(?=^\S|\Z)", text, re.M | re.S)
    in_enabled = bool(enabled and re.search(rf"^\s*-\s*{re.escape(PLUGIN)}\s*$", enabled.group(1), re.M))
    in_disabled = bool(disabled and re.search(rf"^\s*-\s*{re.escape(PLUGIN)}\s*$", disabled.group(1), re.M))
    if in_disabled:
        problems.append(f"插件被列在 plugins.disabled 里：{PLUGIN}")
    elif not in_enabled:
        problems.append(f"插件不在 plugins.enabled 白名单里：{PLUGIN}")


def tail_lines(path: Path, limit: int = 40000) -> list[str]:
    """读文件尾部（避免整份日志读进内存）。"""
    try:
        with path.open("rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - limit * 200))
            data = fh.read().decode("utf-8", errors="replace")
        return data.splitlines()
    except OSError:
        return []


def check_runtime_log() -> None:
    if not LOG.is_file():
        problems.append(f"找不到 agent.log，无法确认插件加载状态：{LOG}")
        return
    hits = [ln for ln in tail_lines(LOG) if PLUGIN in ln]
    if not hits:
        problems.append(
            "日志中从未出现本插件的启动记录 —— 插件可能从未被加载"
            "（检查 plugins.enabled、插件目录、manifest 是否损坏）"
        )
        return
    last = hits[-1]
    if "未生效" in last or "既没有" in last:
        problems.append(f"插件报告失效，日志最后状态：{last.strip()[-200:]}")
    elif "已接管" in last:
        return  # 正常
    else:
        # 既不是成功也不是失败：不猜，提示人工确认
        problems.append(f"日志最后一条状态无法判定，请人工确认：{last.strip()[-200:]}")


def main() -> int:
    check_deploy()
    check_enabled()
    check_runtime_log()
    if not problems:
        return 0  # 正常：零输出，cron 不投递
    print(f"[{PLUGIN} 巡检异常]")
    for item in problems:
        print(f"• {item}")
    print("")
    print("处理：先看 D:\\myagent\\workspace\\project\\hermes-plugins\\README.md 的部署口径；")
    print("      源码 = plugins/terminal-path-isolation/，部署 = $HERMES_HOME/plugins/terminal-path-isolation/。")
    return 1


if __name__ == "__main__":
    # 巡检脚本自身崩溃也必须产出 stdout：no_agent watchdog 以「空 stdout = 正常」，
    # 未捕获异常会静默变成假绿灯，这里必须兜住。
    try:
        sys.exit(main())
    except Exception as exc:  # noqa: BLE001 - 兜底就是为了不漏报
        print(f"[{PLUGIN} 巡检脚本自身异常]")
        print(f"• {type(exc).__name__}: {exc}")
        print("")
        print("这是巡检脚本的问题，不代表插件一定失效；请人工确认一次。")
        sys.exit(1)

