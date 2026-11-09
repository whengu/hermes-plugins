"""root-output-guard 插件入口：注册 pre_tool_call hook。

配置读取路径：config.yaml 的 ``plugins.entries.root-output-guard.settings``
（``ctx.get_config`` 的既有语义，兼容旧的 ``config`` 子树）：

    plugins:
      entries:
        root-output-guard:
          settings:
            enabled: true
            workspace_root: D:\\myagent\\workspace
            allowlist: [".gitignore", "README.md"]
            guard_mode: simple            # simple（默认）| full

``enabled: false`` 时本插件不注册 hook（彻底静默，不产生判定开销）。
"""


def register(ctx):
    import importlib.util
    import logging
    from pathlib import Path

    logger = logging.getLogger(__name__)

    # 按文件路径加载为唯一模块身份（root_output_guard_handler），不占通用模块名
    # handler —— 多个插件的 handler.py 同名，共用会在 sys.modules 互相遮蔽。
    path = Path(__file__).resolve().parent / "handler.py"
    spec = importlib.util.spec_from_file_location("root_output_guard_handler", str(path))
    if spec is None or spec.loader is None:
        raise RuntimeError(f"root-output-guard: 无法加载 handler.py：{path}")
    handler = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(handler)
    except Exception as exc:
        # 加载失败必须炸在启动期：hook 系统会吞掉回调异常并按「放行」继续，
        # 静默半加载等于守卫不存在。
        raise RuntimeError(f"root-output-guard: handler.py 执行失败：{path}") from exc

    def setting(key, default):
        getter = getattr(ctx, "get_config", None)
        if getter is None:
            return default
        try:
            return getter(key, default)
        except Exception:
            logger.warning("root-output-guard: 读取配置项 %s 失败，使用默认值", key)
            return default

    def as_bool(value, default=True):
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            return value.strip().lower() not in ("0", "false", "no", "off", "")
        return default

    enabled = as_bool(setting("enabled", True), True)
    workspace_root = setting("workspace_root", None)
    allowlist = setting("allowlist", None)
    guard_mode = setting("guard_mode", None)

    handler.configure(
        enabled=enabled,
        workspace_root=workspace_root if isinstance(workspace_root, str) else None,
        allowlist=allowlist if isinstance(allowlist, (list, tuple)) else None,
        guard_mode=guard_mode,
    )

    if not enabled:
        logger.warning("root-output-guard: settings.enabled=false，未注册 hook（守卫关闭）")
        return

    root = handler.workspace_root()
    if root is None:
        # fail-open 的显式告警：根解析不出来时所有判定都会放行，必须让人看见。
        logger.warning(
            "root-output-guard: 工作区根无法解析（settings.workspace_root / %s / 默认值），"
            "本插件将全部放行", handler.WORKSPACE_ROOT_ENV)
    else:
        logger.warning("root-output-guard 已武装：工作区根 %s，判定模式 %s",
                       root, handler.guard_mode())

    # 会话 cwd：优先宿主公开面（PluginContext.session_cwd），handler 内部再回退
    # 私有读取与 $TERMINAL_CWD / 进程 cwd。
    session_cwd_getter = getattr(ctx, "session_cwd", None)
    if callable(session_cwd_getter):
        handler.set_session_cwd_provider(session_cwd_getter)

    ctx.register_hook("pre_tool_call", handler.on_pre_tool_call)
