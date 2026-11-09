"""mcp-reload v2.1 插件入口：注册 pre_gateway_dispatch hook（只读检测 → 官方全量 MCP reload 自愈）。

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
    # 显式报错而不是 assert：``python -O`` 会剥离 assert，随后 exec_module 在 None 上抛
    # AttributeError，报错信息与真实原因无关。
    if spec is None or spec.loader is None:
        raise RuntimeError(f"无法为 {path} 创建 importlib spec")
    handler = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(handler)

    expected_zero = None
    get_config = getattr(ctx, "get_config", None)
    if callable(get_config):
        try:
            expected_zero = get_config("expected_zero_tool_servers", ())
        except Exception:  # noqa: BLE001 - 配置读取失败退回默认（空允许列表）
            logging.getLogger(__name__).warning(
                "mcp-reload: 读取 expected_zero_tool_servers 失败，使用空允许列表", exc_info=True
            )
    handler.configure(expected_zero_tool_servers=expected_zero or ())

    logging.getLogger(__name__).warning("mcp-reload v2.1 loaded from %s", path)
    ctx.register_hook("pre_gateway_dispatch", handler.on_pre_gateway_dispatch)