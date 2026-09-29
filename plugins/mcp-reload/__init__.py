"""mcp-reload v2 插件入口：注册 pre_gateway_dispatch hook（只读检测 → 官方全量 MCP reload 自愈）。

按 write-guard / toast-notify 同款约定：handler 按文件路径加载为唯一模块身份
（mcp_reload_handler），不进 sys.path、不占通用模块名，避免多插件同名 handler.py
互相遮蔽。
"""


def register(ctx):
    import importlib.util
    import logging
    from pathlib import Path

    path = Path(__file__).resolve().parent / "handler.py"
    spec = importlib.util.spec_from_file_location("mcp_reload_handler", str(path))
    assert spec is not None and spec.loader is not None
    handler = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(handler)

    logging.getLogger(__name__).info("mcp-reload v2 loaded from %s", path)
    ctx.register_hook("pre_gateway_dispatch", handler.on_pre_gateway_dispatch)