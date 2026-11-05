import sys
sys.path.insert(0, r"D:/Project/guwh/hermes-agent")
print("python:", sys.executable)
try:
    import ruamel.yaml
    print("ruamel: OK")
except Exception as e:
    print("ruamel FAIL:", e)
try:
    from hermes_cli.plugins import render_system_prompt_sections
    s = render_system_prompt_sections({})
    print("sections:", [(x.id, len(x.content)) for x in s])
except Exception as e:
    print("render FAIL:", type(e).__name__, e)
