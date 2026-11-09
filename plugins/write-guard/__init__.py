"""write-guard 插件入口：注册 pre_tool_call hook。"""

# 期望的守卫数量（M-4：与 handler.GUARDS 长度绑定）。守卫增删时同步改这里——
# 数量不符即启动期抛错，而不是让插件"半武装"静默运行。
_EXPECTED_GUARDS = 7


def register(ctx):
    import logging
    from pathlib import Path

    import importlib.util

    logger = logging.getLogger(__name__)

    # R-4：handler 本体按文件路径加载为唯一模块身份（write_guard_handler），
    # 不通过 sys.path 解析、不占通用模块名 handler —— 避免多插件同名 handler.py
    # 在 sys.modules 互相遮蔽。实现包 write_guard_impl/ 在导入窗口内临时借用
    # 插件目录（导入后立即撤除该 sys.path 条目，见 handler.py 顶部）。
    path = Path(__file__).resolve().parent / "handler.py"
    spec = importlib.util.spec_from_file_location("write_guard_handler", str(path))
    # spec/loader 可能为 None（路径错、文件不可读）：显式判空抛错，不用 assert
    # （python -O 下 assert 被剥掉，届时抛的是看不懂的 AttributeError）。
    if spec is None or spec.loader is None:
        raise RuntimeError(f"write-guard: 无法加载 handler.py：{path}")
    handler = importlib.util.module_from_spec(spec)
    # M-4：加载失败必须炸在启动期。hook 系统会吞掉回调异常并按"未命中"继续，而
    # import 失败的表现是"插件不存在"——七个守卫（含 block 类的 C/F）全部静默
    # 消失，模型和用户都收不到任何 in-band 信号（安全插件最典型的 fail-open）。
    try:
        spec.loader.exec_module(handler)
    except Exception as exc:
        raise RuntimeError(f"write-guard: handler.py 执行失败：{path}") from exc
    # 已武装自检（正向信号）：数量不符 → 启动期炸；正常 → WARNING 级留痕
    # （按项目日志口径 WARNING 才稳定落盘，才可能被当作验收证据）。
    armed = len(getattr(handler, "GUARDS", ()) or ())
    if armed != _EXPECTED_GUARDS:
        raise RuntimeError(
            f"write-guard: 守卫数量异常 {armed} != {_EXPECTED_GUARDS}（{path}）")
    logger.warning("write-guard 已武装：%d 项守卫（%s）", armed, path)
    ctx.register_hook("pre_tool_call", handler.on_pre_tool_call)

