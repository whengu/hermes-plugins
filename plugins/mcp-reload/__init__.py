"""mcp-reload 插件入口：注册 on_session_start / post_auxiliary_call 两个 hook。

按 write-guard / toast-notify 同款约定：handler 按文件路径加载为唯一模块身份
（mcp_reload_handler），不进 sys.path、不占通用模块名，避免多插件同名 handler.py
互相遮蔽。
"""


def register(ctx):
    import logging
    from pathlib import Path

    import importlib.util

    path = Path(__file__).resolve().parent / "handler.py"
    spec = importlib.util.spec_from_file_location("mcp_reload_handler", str(path))
    assert spec is not None and spec.loader is not None
    handler = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(handler)

    logging.getLogger(__name__).info("mcp-reload loaded from %s", path)
    ctx.register_hook("on_session_start", handler.on_session_start)
    ctx.register_hook("post_auxiliary_call", handler.on_post_auxiliary_call)
