import sys
sys.path.insert(0, r"D:/Project/guwh/hermes-agent")

print("=== safe_worker_enabled（会让所有 plugin section 返回 []）===")
try:
    from agent.safe_worker_policy import safe_worker_enabled
    print("  safe_worker_enabled():", safe_worker_enabled())
except Exception as e:
    print("  FAIL:", type(e).__name__, e)

print("\n=== 插件发现状态 ===")
try:
    from hermes_cli.plugins import _ensure_plugins_discovered
    mgr = _ensure_plugins_discovered()
    print("  manager:", type(mgr).__name__)
    print("  已注册 section:", list(getattr(mgr, "_system_prompt_sections", {})))
    loaded = getattr(mgr, "_plugins", {})
    for k, v in loaded.items():
        if "core-rules" in str(k):
            print(f"  plugin {k}: enabled={v.enabled} error={v.error}")
except Exception as e:
    print("  FAIL:", type(e).__name__, e)

print("\n=== 渲染结果 ===")
try:
    from hermes_cli.plugins import render_system_prompt_sections
    s = render_system_prompt_sections({})
    print("  sections:", [(x.id, len(x.content)) for x in s])
except Exception as e:
    print("  FAIL:", type(e).__name__, e)

print("\n=== 配置里的 plugins.enabled ===")
try:
    from hermes_cli.config import load_config
    cfg = load_config() or {}
    p = cfg.get("plugins") or {}
    print("  enabled:", p.get("enabled"))
    print("  disabled:", p.get("disabled"))
except Exception as e:
    print("  FAIL:", type(e).__name__, e)
