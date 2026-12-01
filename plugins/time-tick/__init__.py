"""time-tick 插件入口：只注册 pre_llm_call 一个 hook。

注入内容由宿主追加到**本轮**用户消息（绝不进 system prompt、绝不改历史消息），
所有逻辑与可测入口都在 ``handler.py``。
"""

from __future__ import annotations

from typing import Any


def register(ctx: Any) -> None:
    """插件加载时调用一次：把时间注入挂到 pre_llm_call。"""
    # 在函数内导入：Hermes 以包（hermes_plugins.<slug>）加载本文件，相对导入可用；
    # 而 pytest 收集 tests/ 时会把本文件当独立模块导入（无包上下文），模块级相对
    # 导入会 ImportError —— 放到 register 内两条路径都能跑。
    from . import handler  # ty: ignore[unresolved-import]

    ctx.register_hook("pre_llm_call", handler.on_pre_llm_call)
