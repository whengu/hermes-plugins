# ════════════════════════════════════════════════════════════════════════════
# 【改动须知】本文件的可编辑源 = 本仓库 plugins/toast-notify/__init__.py（git 管理）。
#   D:\myagent\.hermes\plugins\toast-notify\ 与 profiles\<name>\plugins\toast-notify\
#   是部署流程复制出来的只读副本：在部署目录手改，下次部署就被静默覆盖。
# 流程：改源 → python selfcheck.py toast-notify → python test_handler.py 全绿 → 按 README 复制。
# ════════════════════════════════════════════════════════════════════════════
"""toast-notify 插件入口：注册 post_llm_call / on_human_input_request 两个观察者 hook。

按 write-guard 同款 R-4 约定：handler 按文件路径加载为唯一模块身份（toast_notify_handler），
不进 sys.path、不占通用模块名，避免多插件同名 handler.py 互相遮蔽。
"""


def register(ctx):
    import logging
    from pathlib import Path

    import importlib.util

    path = Path(__file__).resolve().parent / "handler.py"
    spec = importlib.util.spec_from_file_location("toast_notify_handler", str(path))
    # spec/loader 可能为 None（路径错、文件不可读）：不判空就直接用，pyright 会报
    # Optional 成员访问，而且真出问题时抛的是看不懂的 AttributeError。
    assert spec is not None and spec.loader is not None, f"无法加载 handler.py：{path}"
    handler = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(handler)

    logging.getLogger(__name__).info("toast-notify loaded from %s", path)

    # surface 判据用内核给插件读 surface 的正式入口（ctx.session_surface）；它比模块级的
    # plugin_session.session_surface() 多知道"经典 CLI 进程本身 = cli"。旧内核没有该方法时
    # 保持未绑定，handler 自己退回模块级函数。
    probe = getattr(ctx, "session_surface", None)
    if callable(probe):
        handler.bind_surface_probe(probe)

    ctx.register_hook("post_llm_call", handler.on_post_llm_call)
    ctx.register_hook("on_human_input_request", handler.on_human_input_request)
