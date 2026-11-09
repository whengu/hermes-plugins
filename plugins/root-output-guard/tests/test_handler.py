"""root-output-guard 单元测试（标准库 unittest，不依赖 pytest）。

运行：
    cd plugins/root-output-guard
    python -m unittest discover -s tests -v

测试不部署插件、不依赖 Hermes 运行时：handler 通过文件路径加载，
工作区根与 cwd 用 ``set_workspace_root`` / ``set_cwd`` 注入。
"""

import importlib.util
import os
import sys
import unittest
from collections.abc import Iterator
from pathlib import Path

PLUGIN_DIR = Path(__file__).resolve().parents[1]
HANDLER_PATH = PLUGIN_DIR / "handler.py"

_spec = importlib.util.spec_from_file_location("root_output_guard_handler", HANDLER_PATH)
if _spec is None or _spec.loader is None:  # pragma: no cover - 环境异常
    raise RuntimeError(f"无法加载 handler.py：{HANDLER_PATH}")
handler = importlib.util.module_from_spec(_spec)
sys.modules["root_output_guard_handler"] = handler
_spec.loader.exec_module(handler)

ROOT = r"D:\ws"
SUB = "work"


class GuardTestCase(unittest.TestCase):
    """统一注入工作区根与 cwd，避免依赖真实磁盘布局。

    既有用例全部在 ``full`` 模式下运行——它们锁的是完整解析（管道/heredoc/子 shell/
    后台作业的 cwd 传播）的行为，改插件时不能靠换模式让它们变绿。``simple`` 模式的
    早退契约由 ``TestSimpleMode`` 单独锁定。
    """

    def setUp(self) -> None:
        handler.set_workspace_root(ROOT)
        handler.set_cwd(ROOT)
        handler.set_enabled(True)
        handler.set_allowlist(None)
        handler.set_guard_mode(handler.GUARD_MODE_FULL)

    def tearDown(self) -> None:
        handler.set_workspace_root(None)
        handler.set_cwd(None)
        handler.set_enabled(True)
        handler.set_allowlist(None)
        handler.set_guard_mode(None)

    def terminal(self, command: str, workdir: str | None = None) -> "dict | None":
        args: dict = {"command": command}
        if workdir is not None:
            args["workdir"] = workdir
        return handler.check_tool_call("terminal", args)

    def tool(self, name: str, path: str) -> "dict | None":
        return handler.check_tool_call(name, {"path": path, "content": "x"})

    def assert_hit(self, command: str, workdir: str | None = None) -> dict:
        result = self.terminal(command, workdir)
        self.assertIsNotNone(result, f"应要求确认：{command!r}")
        assert result is not None
        self.assertEqual(result.get("action"), "approve", f"动作应为 approve：{command!r}")
        return result

    def assert_pass(self, command: str, workdir: str | None = None) -> None:
        result = self.terminal(command, workdir)
        self.assertIsNone(result, f"应放行：{command!r} -> {result!r}")


class TestRedirect(GuardTestCase):
    def test_root_redirect(self) -> None:
        for command in (
            "echo hi > a.txt",
            "echo hi >> a.log",
            "cmd 2>err.txt",
            "cmd 1>out.txt",
            "cmd &> all.txt",
            "echo hi >| force.txt",
            "echo hi>tight.txt",
            "> empty.txt",
        ):
            with self.subTest(command=command):
                self.assert_hit(command)

    def test_subdir_redirect(self) -> None:
        for command in (
            "echo hi > work/a.txt",
            "echo hi >> project/a.log",
            "cmd 2>logs/err.txt",
            "echo hi > 调查/notes.md",
            "echo hi > work/",
            "echo hi > work",  # 目标是既有分区目录：命令会失败，不算产物
        ):
            with self.subTest(command=command):
                self.assert_pass(command)

    def test_quoted_gt_is_not_redirect(self) -> None:
        for command in (
            "echo 'a > b'",
            'echo "a > b"',
            "grep '>' file.txt",
            "python -c \"print('a > b')\"",
        ):
            with self.subTest(command=command):
                self.assert_pass(command)

    def test_fd_duplication_is_not_file(self) -> None:
        for command in (
            "cmd 2>&1",
            "cmd >&2",
            "cmd > /dev/null 2>&1",
            "cmd 2>nul",
            "cmd > NUL",
        ):
            with self.subTest(command=command):
                self.assert_pass(command)

    def test_heredoc_to_root(self) -> None:
        command = "cat > root.md <<'EOF'\nhello\nEOF"
        self.assert_hit(command)

    def test_heredoc_to_subdir(self) -> None:
        command = "cat > work/note.md <<'EOF'\nhello\nEOF"
        self.assert_pass(command)

    def test_heredoc_suffix_after_marker(self) -> None:
        """``<<EOF`` 之后的重定向/管道/后续命令必须继续判定，不能被吞掉。"""
        cases = {
            "redirect": "cat <<'EOF' > root.md\nhello\nEOF",
            "append": "cat <<EOF >> root.log\nhello\nEOF",
            "pipe_tee": "cat <<'EOF' | tee root.md\nhello\nEOF",
            "and_then": "cat <<'EOF' && echo hi > root.md\nhello\nEOF",
        }
        for label, command in cases.items():
            with self.subTest(label=label):
                self.assert_hit(command)

    def test_heredoc_suffix_to_subdir(self) -> None:
        for command in (
            "cat <<'EOF' > work/a.md\nhello\nEOF",
            "cat <<'EOF' | tee work/a.md\nhello\nEOF",
            "python - <<'PY' > work/out.txt\nprint(1)\nPY",
        ):
            with self.subTest(command=command):
                self.assert_pass(command)


class TestDownload(GuardTestCase):
    def test_root_download(self) -> None:
        for command in (
            "curl -o a.zip https://example.com/x",
            "curl --output a.json https://example.com/x",
            "curl --output=report.csv https://example.com/x",
            "curl -sSL -o bundle.tgz https://example.com/x",
            "curl -O https://example.com/x.zip",
            "curl --remote-name https://example.com/x.zip",
            "wget -O b.zip https://example.com/x",
            "wget --output-document=b.zip https://example.com/x",
            "wget https://example.com/x.zip",
        ):
            with self.subTest(command=command):
                self.assert_hit(command)

    def test_subdir_download(self) -> None:
        for command in (
            "curl -o work/a.zip https://example.com/x",
            "curl --output work/a.json https://example.com/x",
            "cd work && curl -O https://example.com/x.zip",
            "wget -O work/b.zip https://example.com/x",
            "wget -P work https://example.com/x.zip",
        ):
            with self.subTest(command=command):
                self.assert_pass(command)

    def test_stdout_download(self) -> None:
        for command in (
            "curl -o - https://example.com/x",
            "curl -qO- https://example.com/x",
            "curl -I https://example.com/x",
            "wget -O- https://example.com/x",
            "wget --spider https://example.com/x",
        ):
            with self.subTest(command=command):
                self.assert_pass(command)

    def test_output_dir(self) -> None:
        self.assert_pass("curl --output-dir work -O https://example.com/x.zip")
        self.assert_hit("curl --output-dir . -O https://example.com/x.zip")


class TestCopyMove(GuardTestCase):
    def test_root_copy(self) -> None:
        for command in (
            "cp work/a.txt .",
            "cp work/a.txt b.txt",
            "cp -r work/tree newdir",
            "cp work/a.txt /d/ws/",
            "mv work/a.txt b.txt",
            "mv work/a.txt .",
            "cp -t . work/a.txt",
            "rsync -a work/ ./",
        ):
            with self.subTest(command=command):
                self.assert_hit(command)

    def test_subdir_copy(self) -> None:
        for command in (
            "cp a.txt work/",
            "cp a.txt work/b.txt",
            "cp -r work/tree project/tree",
            "mv a.txt work/",
            "cp -t work work/a.txt",
            "rsync -a work/ project/",
            "cp src project/tmp",  # project 是分区目录：按目录放行
        ):
            with self.subTest(command=command):
                self.assert_pass(command)


class TestTee(GuardTestCase):
    def test_root_tee(self) -> None:
        for command in ("echo x | tee a.log", "echo x | tee -a a.log", "cmd | tee out.txt err.txt"):
            with self.subTest(command=command):
                self.assert_hit(command)

    def test_subdir_tee(self) -> None:
        for command in ("echo x | tee work/a.log", "cmd | tee logs/out.txt"):
            with self.subTest(command=command):
                self.assert_pass(command)

    def test_wrapper_prefix_tee(self) -> None:
        """``sudo``/``X=1`` 前缀不能把命令名当成落点（H2）。"""
        self.assert_pass("sudo tee work/a.txt")
        self.assert_pass("X=1 tee work/a.txt")
        result = self.assert_hit("sudo tee a.txt")
        self.assertIn("d:/ws/a.txt", result["rule_key"])
        self.assertNotIn("sudo", result["rule_key"])


class TestMakeDirAndTouch(GuardTestCase):
    def test_root_create(self) -> None:
        for command in (
            "mkdir newdir",
            "mkdir -p a/b/c",  # 根下新建 a（b/c 在其内）
            "md newdir",
            "touch a.txt",
            "New-Item -ItemType Directory -Path newdir",
        ):
            with self.subTest(command=command):
                self.assert_hit(command)

    def test_subdir_create(self) -> None:
        for command in (
            "mkdir work/newdir",
            "mkdir -p work/a/b",
            "touch work/a.txt",
            "New-Item -ItemType Directory -Path work/newdir",
        ):
            with self.subTest(command=command):
                self.assert_pass(command)

    def test_wrapper_prefix_create(self) -> None:
        """wrapper / 环境赋值前缀下，位置参数下标必须从命令词之后开始（H2）。"""
        for command in (
            "X=1 mkdir work/x",
            "sudo mkdir work/x",
            "sudo touch work/a",
            "X=1 touch work/a.txt",
            "env FOO=1 mkdir work/y",
        ):
            with self.subTest(command=command):
                self.assert_pass(command)
        result = self.assert_hit("sudo mkdir newdir")
        self.assertIn("d:/ws/newdir", result["rule_key"])
        self.assertNotIn("mkdir", result["rule_key"])

    def test_touch_value_options(self) -> None:
        """``-d/-r/-t`` 的取值不是落点（M3）。"""
        for command in (
            "touch -d 2020-01-01 work/a.txt",
            "touch -r a.txt work/b.txt",
            "touch --date=2020-01-01 work/c.txt",
            "touch -t 202001010000 work/d.txt",
        ):
            with self.subTest(command=command):
                self.assert_pass(command)
        self.assert_hit("touch -d 2020-01-01 a.txt")


class TestExtract(GuardTestCase):
    def test_root_extract(self) -> None:
        for command in (
            "tar -xf a.tar",
            "tar -xzf a.tgz -C .",
            "tar --extract --file a.tar",
            "unzip a.zip",
            "unzip a.zip -d .",
            "7z x a.7z",
            "Expand-Archive a.zip",
            "Expand-Archive a.zip -DestinationPath .",
        ):
            with self.subTest(command=command):
                self.assert_hit(command)

    def test_subdir_extract(self) -> None:
        for command in (
            "tar -xzf a.tgz -C work",
            "tar --extract --file a.tar --directory work",
            "unzip a.zip -d work",
            "7z x a.7z -owork",
            "Expand-Archive a.zip -DestinationPath work",
        ):
            with self.subTest(command=command):
                self.assert_pass(command)

    def test_listing_modes_pass(self) -> None:
        for command in ("unzip -l a.zip", "unzip -t a.zip", "tar -tzf a.tgz", "7z l a.7z"):
            with self.subTest(command=command):
                self.assert_pass(command)

    def test_archive_creation(self) -> None:
        self.assert_hit("tar -czf out.tar.gz dir")
        self.assert_hit("tar -cf out.tar dir")
        self.assert_hit("zip out.zip dir")
        self.assert_hit("7z a out.7z dir")
        self.assert_pass("tar -czf work/out.tar.gz dir")
        self.assert_pass("zip work/out.zip dir")

    def test_wrapper_prefix_seven_zip(self) -> None:
        """``7z`` 的模式词也要按命令词下标取，前缀不能吃掉模式（H2）。"""
        self.assert_pass("sudo 7z x a.7z -owork")
        self.assert_pass("sudo 7z a work/out.7z dir")
        self.assert_hit("sudo 7z x a.7z")
        self.assert_hit("sudo 7z a out.7z dir")

    def test_dangling_directory_option_passes(self) -> None:
        # -C 没给取值：命令本身会报错，落点不可确定 → 放行
        self.assert_pass("tar -xzf a.tgz -C")


class TestClone(GuardTestCase):
    def test_root_clone(self) -> None:
        for command in (
            "git clone https://github.com/x/y",
            "git clone https://github.com/x/y repo",
            "git clone -b main --depth 1 https://github.com/x/y repo",
            "gh repo clone owner/repo",
            "gh repo clone owner/repo repo",
        ):
            with self.subTest(command=command):
                self.assert_hit(command)

    def test_subdir_clone(self) -> None:
        for command in (
            "git clone https://github.com/x/y work/repo",
            "git clone -b dev https://github.com/x/y project/repo",
            "gh repo clone owner/repo work/repo",
            "cd work && git clone https://github.com/x/y",
        ):
            with self.subTest(command=command):
                self.assert_pass(command)

    def test_global_options_before_subcommand(self) -> None:
        """``git -C/-c …`` 等全局选项不能短路子命令识别（M2）。"""
        self.assert_hit("git -C D:/ws clone https://github.com/x/y")
        self.assert_hit("git -c core.autocrlf=false clone https://github.com/x/y")
        self.assert_hit("git --no-pager clone https://github.com/x/y")
        # -C 改变了落点基准：克隆进 work 是合法子目录写入
        self.assert_pass("git -C work clone https://github.com/x/y")
        self.assert_pass("git -C D:/ws clone https://github.com/x/y work/repo")
        self.assert_pass("git -C $ROOT_OUTPUT_GUARD_UNDEFINED_VAR_XYZ clone https://github.com/x/y")
        # 带唯一前缀 wrapper 时依然按真实落点判定
        self.assert_hit("sudo git clone https://github.com/x/y")
        self.assert_pass("sudo git clone https://github.com/x/y work/repo")
        self.assert_pass("sudo gh repo clone owner/repo work/repo")
        self.assert_hit("sudo gh repo clone owner/repo")


class TestScriptWrite(GuardTestCase):
    def test_python_inline_root(self) -> None:
        for command in (
            "python -c \"open('x.txt','w').write('1')\"",
            "python3 -c \"open('x.txt','a').write('1')\"",
            "py -c \"open('x.txt','x').write('1')\"",
            "python -c \"import os; os.makedirs('newdir')\"",
            "python -c \"from pathlib import Path; Path('x.txt').write_text('1')\"",
            "python -c \"import shutil; shutil.copy('a.txt','b.txt')\"",
        ):
            with self.subTest(command=command):
                self.assert_hit(command)

    def test_python_inline_subdir(self) -> None:
        for command in (
            "python -c \"open('work/x.txt','w').write('1')\"",
            "python -c \"import os; os.makedirs('work/newdir')\"",
            "python -c \"from pathlib import Path; Path('work/x.txt').write_text('1')\"",
            "python -c \"open('x.txt').read()\"",  # 只读
        ):
            with self.subTest(command=command):
                self.assert_pass(command)

    def test_python_heredoc(self) -> None:
        self.assert_hit("python - <<'PY'\nopen('x.txt','w').write('1')\nPY")
        self.assert_pass("python - <<'PY'\nopen('work/x.txt','w').write('1')\nPY")
        # 纯文本 heredoc 里的代码字样不按脚本判定
        self.assert_pass("cat > work/doc.md <<'EOF'\nopen('x.txt','w') 只是示例\nEOF")

    def test_python_heredoc_follows_cd(self) -> None:
        """R2-H1：正文的判定基准跟随引入行之前的 cd（误拦/漏拦双向）。"""
        self.assert_pass("cd work && python - <<'PY'\nopen('notes.md','w')\nPY")
        self.assert_pass("cd work\npython - <<'PY'\nopen('notes.md','w')\nPY")
        self.assert_hit("cd work && python - <<'PY'\nopen('../root.md','w')\nPY")
        # 同语义 inline 写法作对照：结论必须与 heredoc 一致
        self.assert_pass("cd work && python -c \"open('notes.md','w')\"")
        self.assert_hit("cd work && python -c \"open('../root.md','w')\"")

    def test_node_inline(self) -> None:
        self.assert_hit("node -e \"require('fs').writeFileSync('z.txt','1')\"")
        self.assert_hit("node -e \"require('fs').mkdirSync('newdir')\"")
        self.assert_pass("node -e \"require('fs').writeFileSync('work/z.txt','1')\"")

    def test_chdir_in_comment_or_string_keeps_scanning(self) -> None:
        """注释/字符串里出现 ``chdir(`` 不该让整段脚本判定失效（L1）。"""
        for code in (
            "# os.chdir('x')\nopen('a.txt','w')",
            "print('os.chdir(')\nopen('a.txt','w')",
            "open('a.txt','w')  # os.chdir('x')",
            '"""os.chdir(x)"""\nopen("b.txt","w")',
        ):
            with self.subTest(code=code):
                self.assertIsNotNone(
                    handler.check_tool_call("execute_code", {"code": code}))

    def test_execute_code_tool(self) -> None:
        self.assertIsNotNone(
            handler.check_tool_call("execute_code", {"code": "open('a.txt', 'w').write('x')"}))
        self.assertIsNotNone(
            handler.check_tool_call("execute_code", {"code": "from pathlib import Path\nPath('d').mkdir()"}))
        self.assertIsNone(
            handler.check_tool_call("execute_code", {"code": "open('work/a.txt', 'w').write('x')"}))
        self.assertIsNone(
            handler.check_tool_call("execute_code", {"code": "print(open('a.txt').read())"}))
        # chdir 后基准不可静态确定 → 放行
        self.assertIsNone(
            handler.check_tool_call(
                "execute_code", {"code": "import os\nos.chdir('work')\nopen('a.txt','w')"}))


class TestShellStructure(GuardTestCase):
    def test_cd_tracking(self) -> None:
        self.assert_pass("cd work && echo hi > a.txt")
        self.assert_pass("cd work; echo hi > a.txt")
        self.assert_hit(f"cd {ROOT} && echo hi > a.txt".replace("\\", "/"))
        handler.set_cwd(r"D:\ws\project")
        self.assert_hit("cd .. && echo hi > b.txt")

    def test_embedded_shell(self) -> None:
        self.assert_hit('bash -c "echo x > a.txt"')
        self.assert_pass('bash -c "echo x > work/a.txt"')
        self.assert_hit('cmd /c echo hi > a.txt')

    def test_shell_heredoc(self) -> None:
        """``bash <<'EOF'`` / ``cat <<'EOF' | bash`` 的正文就是 shell 命令（M4）。"""
        for command in (
            "bash <<'EOF'\necho x > a.txt\nEOF",
            "sh <<'EOF'\necho x > a.txt\nEOF",
            "bash -s <<'EOF'\necho x > a.txt\nEOF",
            "cat <<'EOF' | bash\necho x > a.txt\nEOF",
        ):
            with self.subTest(command=command):
                self.assert_hit(command)
        self.assert_pass("bash <<'EOF'\necho x > work/a.txt\nEOF")
        # 纯文本 heredoc（写文档）不按 shell 脚本判定
        self.assert_pass("cat > work/doc.md <<'EOF'\necho x > a.txt\nEOF")

    def test_shell_heredoc_follows_cd(self) -> None:
        """R2-H1 / R2-M1：cd 之后的 shell heredoc 既不误拦子目录，也不漏拦 ../。"""
        self.assert_pass("cd work && cat <<'EOF' | bash\necho hi > notes.txt\nEOF")
        self.assert_pass("cd work && bash <<'EOF'\necho hi > notes.txt\nEOF")
        self.assert_pass("cd work && cat <<'EOF' > notes.md\nhello\nEOF")
        self.assert_hit("cd work && cat <<'EOF' | bash\necho hi > ../root.md\nEOF")
        self.assert_hit("cd work && bash <<'EOF'\necho x > ../root.md\nEOF")
        self.assert_hit("cd work && cat <<'EOF' > ../root.md\nhello\nEOF")
        # 同语义 inline 写法作对照：结论必须与 heredoc 一致
        self.assert_pass("cd work && bash -c 'echo hi > notes.txt'")
        self.assert_hit("cd work && bash -c 'echo x > ../root.md'")

    def test_pwd_is_not_taken_from_process_env(self) -> None:
        """``$PWD``/``$OLDPWD`` 属于执行命令的 shell，进程 env 里的值不可信（M5）。"""
        saved_pwd = os.environ.get("PWD")
        saved_oldpwd = os.environ.get("OLDPWD")
        os.environ["PWD"] = ROOT
        os.environ["OLDPWD"] = ROOT
        try:
            self.assertIsNone(handler._normalize("$PWD/a.txt", ROOT))
            self.assertIsNone(handler._normalize("$OLDPWD/a.txt", ROOT))
            self.assert_pass("echo x > $PWD/a.txt")
        finally:
            for name, value in (("PWD", saved_pwd), ("OLDPWD", saved_oldpwd)):
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value

    def test_child_dir_cwd_is_pass(self) -> None:
        handler.set_cwd(r"D:\ws\project")
        self.assert_pass("echo hi > a.txt")
        self.assert_hit("echo hi > " + ROOT.replace("\\", "/") + "/b.txt")

    def test_workdir_parameter(self) -> None:
        result = self.terminal("echo hi > a.txt", workdir=r"D:\ws\work")
        self.assertIsNone(result)
        result = self.terminal("echo hi > a.txt", workdir=ROOT)
        self.assertIsNotNone(result)

    def test_undefined_variable_passes(self) -> None:
        for command in (
            "echo hi > $ROOT_OUTPUT_GUARD_UNDEFINED_VAR_XYZ/log.txt",
            "echo hi > ${ROOT_OUTPUT_GUARD_UNDEFINED_VAR_XYZ}/log.txt",
            "curl -o \"%ROOT_OUTPUT_GUARD_UNDEFINED_VAR_XYZ%/x.zip\" https://example.com/x",
            "cp a.txt $ROOT_OUTPUT_GUARD_UNDEFINED_VAR_XYZ",
            "git clone https://github.com/x/y $ROOT_OUTPUT_GUARD_UNDEFINED_VAR_XYZ",
        ):
            with self.subTest(command=command):
                self.assert_pass(command)

    def test_unparsable_cd_passes(self) -> None:
        self.assert_pass("cd && echo hi > a.txt")
        self.assert_pass("cd $ROOT_OUTPUT_GUARD_UNDEFINED_VAR_XYZ && echo hi > a.txt")

    def test_unknown_command_passes(self) -> None:
        for command in (
            "ls -la",
            "git status",
            "pytest -q",
            "python -m http.server 8000",
            "docker compose -f project/x.yml ps",
            "rg foo project/",
        ):
            with self.subTest(command=command):
                self.assert_pass(command)


class TestCwdPropagation(GuardTestCase):
    """R3-H1：cd 状态必须沿 管道/&&/||/;/子shell/heredoc 传播。

    每种分割器都覆盖两个方向：写入子目录 → 放行；写回根 → 弹确认。
    """

    ROOT_FWD = ROOT.replace("\\", "/")

    def test_pipe_follows_cd(self) -> None:
        self.assert_pass("cd work && echo hi | tee a.txt")
        self.assert_pass("cd work && echo hi 2>&1 | tee a2.txt")
        self.assert_pass("cd work && seq 1 3 | grep 2 | tee filtered.txt")
        self.assert_hit("cd work && echo hi | tee ../root_p.md")
        self.assert_hit("cd work && echo hi 2>&1 | tee ../root_p2.md")

    def test_pipe_heredoc_follows_cd(self) -> None:
        self.assert_pass("cd work && cat <<'EOF' | tee notes.md\nhi\nEOF")
        self.assert_hit("cd work && cat <<'EOF' | tee ../root_q.md\nhi\nEOF")
        self.assert_pass("cd work && python - <<'PY' 2>&1 | tee run.log\nopen('x','w')\nPY")
        self.assert_hit("cd work && python - <<'PY' 2>&1 | tee ../root_run.md\nopen('x','w')\nPY")

    def test_and_follows_cd(self) -> None:
        self.assert_pass("cd work && echo hi > amp.txt")
        self.assert_pass("cd work && mkdir nested && touch nested/a")
        self.assert_hit("cd work && echo hi > ../root_amp.md")
        self.assert_hit("cd work && mkdir ../root_newdir")

    def test_or_is_fail_open(self) -> None:
        self.assert_pass("cd work || echo noop")
        self.assert_pass("cd work || cd backup && echo hi > a.txt")
        # || 右侧可能根本不执行：不能用它恢复基准，整条 fail-open
        self.assert_pass(f"cd work || cd {self.ROOT_FWD} && echo hi > root_or.md")
        # 左支没有 cd 时基准确定，照常判定
        self.assert_hit(f"false || cd {self.ROOT_FWD} && echo hi > root_or2.md")

    def test_semicolon_follows_cd(self) -> None:
        self.assert_pass("cd work; echo hi > semi.txt")
        self.assert_pass("cd work; cd sub; echo hi > deep.txt")
        self.assert_hit("cd work; echo hi > ../root_semi.md")
        self.assert_hit("cd work; cd sub; echo hi > ../../root_semi2.md")

    def test_newline_follows_cd(self) -> None:
        self.assert_pass("cd work\necho hi > nl.txt")
        self.assert_hit("cd work\necho hi > ../root_nl.md")

    def test_subshell_scope(self) -> None:
        self.assert_pass("(cd work && echo x > paren.txt)")
        self.assert_pass("cd work && (cd sub && echo a > inner.txt)")
        self.assert_hit("(cd work && echo x > ../root_paren.md)")
        # 子 shell 里的 cd 不能泄漏到外层
        self.assert_hit("(cd work) && echo x > root_leak.md")
        self.assert_hit("cd work && (cd sub && echo a > ../../root_inner.md)")

    def test_pipeline_stage_cd_does_not_leak(self) -> None:
        self.assert_hit("cd work | cat && echo x > root_pipe.md")
        self.assert_pass("echo x | cd work && echo y > work/pipe3.md")
        self.assert_hit("echo x | cd work && echo y > root_pipe2.md")

    def test_multiple_and_absolute_cd(self) -> None:
        self.assert_pass("cd work && cd sub && echo x > multi.txt")
        self.assert_hit("cd work && cd sub && echo x > ../../root_multi.md")
        self.assert_hit(f"cd {self.ROOT_FWD} && echo x > root_abs.md")
        self.assert_pass(f"cd {self.ROOT_FWD}/work && echo x > inside.txt")
        self.assert_hit(f"cd {self.ROOT_FWD}/work && echo x > ../root_abs2.md")

    def test_unresolvable_cd_fails_open(self) -> None:
        self.assert_pass("cd nonexistent && echo x > never.md")
        self.assert_pass("cd - && echo x > dash.txt")
        self.assert_pass("cd work && cd - && echo x > dash2.txt")
        self.assert_pass("popd && echo x > popd.txt")
        self.assert_pass("cd $ROOT_OUTPUT_GUARD_UNDEFINED_VAR_XYZ && echo x > a.txt")

    def test_cd_redirect_suffix_is_not_target(self) -> None:
        self.assert_hit("cd work 2>/dev/null && echo x > ../root_dn.md")
        self.assert_pass("cd work 2>/dev/null && echo x > dn.txt")


class TestSimpleMode(GuardTestCase):
    """simple 模式（默认）：复杂 shell 语法整条放行，只判简单字面量写法。

    这是刻意的契约——本插件不是 shell 解析器，复杂写法的兜底是
    workspace-maintenance 的周巡检。用例覆盖每种复杂语法各至少一条，方向全是
    「必须放行」；``&&`` / ``||`` 链与纯重定向写法仍按字面量判定。
    """

    ROOT_FWD = ROOT.replace("\\", "/")

    def setUp(self) -> None:
        super().setUp()
        handler.set_guard_mode(handler.GUARD_MODE_SIMPLE)

    def test_complex_syntax_fails_open(self) -> None:
        cases = {
            "管道": "cd work && echo hi | tee a.txt",
            "管道写根": "echo hi | tee root_pipe.md",
            "heredoc 写根": "cat > root.md <<'EOF'\nhello\nEOF",
            "heredoc 管道": "cat <<'EOF' | tee root.md\nhi\nEOF",
            "命令替换": "echo $(date) > a.txt",
            "反引号": "cd `pwd` && echo x > a.txt",
            "分号": "cd work; echo hi > semicolon.md",
            "子 shell": "(cd work && echo x > paren.md)",
            "后台作业": "echo hi > background.md &",
            "未展开变量": "echo hi > $ROOT_OUTPUT_GUARD_UNDEFINED_VAR_XYZ/a.txt",
        }
        for label, command in cases.items():
            with self.subTest(label=label):
                self.assertIsNotNone(handler._complex_syntax(command), label)
                self.assert_pass(command)

    def test_simple_literals_still_guarded(self) -> None:
        self.assert_hit("echo hi > a.txt")
        self.assert_hit("curl -o a.zip https://example.com/x")
        self.assert_hit("mkdir newdir")
        self.assert_pass("echo hi > work/a.txt")
        self.assert_pass("cp x work/")
        self.assert_pass("git clone https://github.com/x/y work/repo")

    def test_supported_spellings_are_not_complex(self) -> None:
        """``&&`` / ``&>`` / ``>&`` / ``>|`` 不引入新执行上下文，不算复杂语法。"""
        for command in ("cmd &> all.txt", "echo hi >| force.txt"):
            with self.subTest(command=command):
                self.assertIsNone(handler._complex_syntax(command))
                self.assert_hit(command)
        for command in ("cmd 2>&1", "cmd >&2"):
            with self.subTest(command=command):
                self.assertIsNone(handler._complex_syntax(command))
                self.assert_pass(command)

    def test_and_chain_cd_still_guarded(self) -> None:
        self.assert_pass("cd work && echo hi > amp.txt")
        self.assert_pass("cd work && mkdir nested && touch nested/a")
        self.assert_hit("cd work && echo hi > ../root_amp.md")
        self.assert_hit(f"cd {self.ROOT_FWD} && echo hi > root_abs.md")
        self.assert_pass("cd && echo hi > a.txt")  # cd 无目标：基准不可确定 → 放行

    def test_mode_normalization(self) -> None:
        handler.set_guard_mode(None)
        self.assertEqual(handler.guard_mode(), handler.GUARD_MODE_SIMPLE)
        handler.set_guard_mode("FULL")
        self.assertEqual(handler.guard_mode(), handler.GUARD_MODE_FULL)
        handler.set_guard_mode("  Simple  ")
        self.assertEqual(handler.guard_mode(), handler.GUARD_MODE_SIMPLE)
        handler.set_guard_mode("nonsense")
        self.assertEqual(handler.guard_mode(), handler.GUARD_MODE_SIMPLE)
        handler.set_guard_mode(123)
        self.assertEqual(handler.guard_mode(), handler.GUARD_MODE_SIMPLE)

    def test_configure_keeps_mode_when_absent(self) -> None:
        handler.configure(guard_mode="full")
        self.assertEqual(handler.guard_mode(), handler.GUARD_MODE_FULL)
        handler.configure(guard_mode="simple")
        self.assertEqual(handler.guard_mode(), handler.GUARD_MODE_SIMPLE)
        handler.configure()  # 不带该项 = 保持现状
        self.assertEqual(handler.guard_mode(), handler.GUARD_MODE_SIMPLE)

    def test_full_mode_keeps_deep_parsing(self) -> None:
        """切到 full 后同一批复杂写法恢复完整解析：子目录放行、写根弹确认。"""
        handler.set_guard_mode(handler.GUARD_MODE_FULL)
        self.assert_pass("cd work && echo hi | tee a.txt")
        self.assert_hit("cd work && echo hi | tee ../root_from_pipe.md")
        self.assert_pass("cat > work/note.md <<'EOF'\nhello\nEOF")
        self.assert_hit("cat > root_from_heredoc.md <<'EOF'\nhello\nEOF")


class TestBackgroundOperator(GuardTestCase):
    """R4-H1 收敛：含后台操作符 ``&`` 的命令整条放行，``simple`` / ``full`` 一致。

    后台作业的列表边界无法可靠静态推导（`a & b; c` 与 `a & b && c` 里 c 的归属不同），
    硬猜只会一边漏拦一边误拦，所以入口直接不做判定，漏拦交给周巡检。
    ``&&`` / ``&>`` / ``2>&1`` 这类不是后台操作符，仍按原逻辑判定。
    """

    ROOT_FWD = ROOT.replace("\\", "/")
    MODES = (handler.GUARD_MODE_SIMPLE, handler.GUARD_MODE_FULL)

    def each_mode(self) -> "Iterator[str]":
        for mode in self.MODES:
            handler.set_guard_mode(mode)
            yield mode

    def test_operator_detection(self) -> None:
        for command in ("cmd &", "a & b", "&", "nohup x &", "cd work && x > a.txt &"):
            with self.subTest(background=command):
                self.assertTrue(handler._has_background_operator(command), command)
        for command in ("a && b", "a && b && c", "cmd &> f", "cmd &>f", "cmd 2>&1",
                        "cmd >&2", "cmd > /dev/null 2>&1", 'echo "a & b"',
                        "echo 'a & b'", "echo hi > a.txt"):
            with self.subTest(not_background=command):
                self.assertFalse(handler._has_background_operator(command), command)

    def test_background_write_to_root_passes(self) -> None:
        for mode in self.each_mode():
            for command in (
                "echo hi > bg_root.md &",
                "echo hi > bg_root.md & echo done",
                "nohup python build.py > bg_root.log &",
                "echo hi > bg_root2.md & wait",
                f"cd {self.ROOT_FWD} && echo hi > bg_root3.md &",
            ):
                with self.subTest(mode=mode, command=command):
                    self.assert_pass(command)

    def test_background_write_to_subdir_passes(self) -> None:
        for mode in self.each_mode():
            for command in (
                "echo hi > work/bg.txt &",
                "cd work && echo hi > bg.txt &",
                "echo hi > work/bg2.txt & wait",
            ):
                with self.subTest(mode=mode, command=command):
                    self.assert_pass(command)

    def test_and_chain_still_judged(self) -> None:
        for mode in self.each_mode():
            with self.subTest(mode=mode, target="root"):
                self.assert_hit("echo hi > amp_root.md && echo ok")
            with self.subTest(mode=mode, target="subdir"):
                self.assert_pass("cd work && echo hi > amp.txt")

    def test_amp_redirect_forms_still_judged(self) -> None:
        for mode in self.each_mode():
            for command in ("cmd &> amp_all.txt", "cmd 2>&1 > amp_fd.md",
                            "echo hi >| amp_force.txt"):
                with self.subTest(mode=mode, command=command):
                    self.assert_hit(command)
            for command in ("cmd 2>&1", "cmd >&2", "cmd > /dev/null 2>&1"):
                with self.subTest(mode=mode, command=command):
                    self.assert_pass(command)

    def test_quoted_amp_is_literal(self) -> None:
        """引号里的 ``&`` 是字面量，不触发放行：full 模式照常判定同条命令的重定向。"""
        handler.set_guard_mode(handler.GUARD_MODE_FULL)
        self.assert_hit('echo "a & b" > quoted_root.md')
        self.assert_hit('curl -o quoted.zip "https://x/y?a=1&b=2"')
        self.assert_pass('echo "a & b" > work/quoted.txt')
        # simple 模式的复杂语法闸门是引号盲扫，这类写法整条放行（既有行为，fail-open）
        handler.set_guard_mode(handler.GUARD_MODE_SIMPLE)
        self.assert_pass('echo "a & b" > quoted_root.md')


class TestWriteTools(GuardTestCase):
    def test_write_file_root(self) -> None:
        for path in ("a.txt", "report.md", r"D:\ws\b.txt", "./c.txt"):
            with self.subTest(path=path):
                result = self.tool("write_file", path)
                self.assertIsNotNone(result, path)
                assert result is not None
                self.assertEqual(result["action"], "approve")

    def test_write_file_subdir(self) -> None:
        for path in ("work/a.txt", "project/hermes-plugins/x.py", r"D:\ws\logs\x.log"):
            with self.subTest(path=path):
                self.assertIsNone(self.tool("write_file", path))

    def test_patch_root(self) -> None:
        self.assertIsNotNone(self.tool("patch", "a.txt"))
        self.assertIsNone(self.tool("patch", "work/a.txt"))

    def test_patch_v4a_headers(self) -> None:
        patch_text = (
            "*** Begin Patch\n"
            "*** Update File: work/a.py\n"
            "-old\n"
            "+new\n"
            "*** Add File: root_new.py\n"
            "+x\n"
            "*** End Patch\n"
        )
        result = handler.check_tool_call("patch", {"patch": patch_text})
        self.assertIsNotNone(result)

    def test_patch_v4a_move_header(self) -> None:
        """移动头的真实写法是 ``*** Move File: src -> dst``，落点取 ``->`` 右侧（M1）。"""
        moved_to_root = (
            "*** Begin Patch\n"
            "*** Update File: work/a.py\n"
            "-old\n"
            "+new\n"
            "*** Move File: work/a.py -> root_moved.py\n"
            "*** End Patch\n"
        )
        result = handler.check_tool_call("patch", {"patch": moved_to_root})
        assert result is not None
        self.assertEqual(result["action"], "approve")
        self.assertIn("root_moved.py", result["rule_key"])

        moved_in_subdir = (
            "*** Begin Patch\n"
            "*** Move File: work/a.py -> work/b.py\n"
            "*** End Patch\n"
        )
        self.assertIsNone(handler.check_tool_call("patch", {"patch": moved_in_subdir}))

    def test_patch_v4a_header_without_space(self) -> None:
        """内核接受 ``***Update File:``（``***`` 后无空格），插件必须同样识别（M1）。"""
        patch_text = "*** Begin Patch\n***Update File: root_new.py\n+new\n*** End Patch\n"
        self.assertIsNotNone(handler.check_tool_call("patch", {"patch": patch_text}))

    def test_other_tools_pass(self) -> None:
        for name in ("read_file", "search_files", "web_search", "todo_list"):
            with self.subTest(name=name):
                self.assertIsNone(handler.check_tool_call(name, {"path": "a.txt"}))


class TestAllowlist(GuardTestCase):
    def test_git_metadata_allowed(self) -> None:
        for command in (
            "echo x > .gitignore",
            "echo x > .gitattributes",
            "mkdir .git",
            "touch .gitkeep",
        ):
            with self.subTest(command=command):
                self.assert_pass(command)

    def test_gitignore_path_allowed_for_write_file(self) -> None:
        self.assertIsNone(self.tool("write_file", ".gitignore"))

    def test_custom_allowlist(self) -> None:
        handler.set_allowlist([".gitignore", "README.md"])
        self.assert_pass("echo x > README.md")
        self.assert_hit("echo x > other.md")


class TestSwitchAndMessage(GuardTestCase):
    def test_disable_switch(self) -> None:
        handler.set_enabled(False)
        self.assertIsNone(self.terminal("echo hi > a.txt"))
        self.assertIsNone(self.tool("write_file", "a.txt"))
        handler.set_enabled(True)
        self.assertIsNotNone(self.terminal("echo hi > a.txt"))

    def test_env_kill_switch(self) -> None:
        os.environ[handler.DISABLE_ENV] = "1"
        try:
            self.assertIsNone(self.terminal("echo hi > a.txt"))
        finally:
            os.environ.pop(handler.DISABLE_ENV, None)
        self.assertIsNotNone(self.terminal("echo hi > a.txt"))

    def test_message_contains_required_parts(self) -> None:
        result = self.assert_hit("echo hi > a.txt")
        message = result["message"]
        self.assertIn("a.txt", message)
        self.assertIn("工作区根", message)
        self.assertIn("work/<任务>/", message)
        self.assertIn("调查/<主题>/", message)
        self.assertIn("project/<项目>/", message)
        self.assertIn("请确认", message)
        self.assertNotIn("block", message)
        self.assertTrue(result["rule_key"].startswith("root_output_guard:"))
        # 平台无关：工作区根的最后一段（D:\ws → ws）必须出现在 rule_key 里
        self.assertIn(handler._basename(handler.workspace_root() or ""), result["rule_key"])

    def test_rule_key_distinguishes_paths(self) -> None:
        first = self.assert_hit("echo hi > a.txt")
        second = self.assert_hit("echo hi > b.txt")
        self.assertNotEqual(first["rule_key"], second["rule_key"])

    def test_unknown_filename_message(self) -> None:
        result = self.assert_hit("git clone https://github.com/x/y")
        self.assertIn("目标名由命令决定", result["message"])

    def test_hook_entry_point_fail_open(self) -> None:
        self.assertIsNotNone(
            handler.on_pre_tool_call("terminal", {"command": "echo hi > a.txt"}))

        def boom(*args: object, **kwargs: object) -> None:
            raise RuntimeError("boom")

        original = handler.check_tool_call
        setattr(handler, "check_tool_call", boom)
        try:
            self.assertIsNone(handler.on_pre_tool_call("terminal", {"command": "echo hi > a.txt"}))
        finally:
            setattr(handler, "check_tool_call", original)


class TestBaseCwd(GuardTestCase):
    """M6：基准回退链（会话 cwd → $TERMINAL_CWD → 进程 cwd）与失效告警。"""

    def setUp(self) -> None:
        super().setUp()
        handler.set_cwd(None)
        self._originals = {
            "_session_cwd": handler._session_cwd,
            "_terminal_cwd_env": handler._terminal_cwd_env,
            "_process_cwd": handler._process_cwd,
        }
        setattr(handler, "_last_base_mismatch", None)

    def tearDown(self) -> None:
        for name, value in self._originals.items():
            setattr(handler, name, value)
        setattr(handler, "_last_base_mismatch", None)
        super().tearDown()

    def test_fallback_chain(self) -> None:
        setattr(handler, "_session_cwd", lambda task_id: r"D:\ws\work")
        setattr(handler, "_terminal_cwd_env", lambda: r"D:\ws\project")
        setattr(handler, "_process_cwd", lambda: r"C:\elsewhere")
        self.assertEqual(handler._base_cwd(None, "t"), "D:/ws/work")

        setattr(handler, "_session_cwd", lambda task_id: None)
        self.assertEqual(handler._base_cwd(None, "t"), "D:/ws/project")

        setattr(handler, "_terminal_cwd_env", lambda: None)
        self.assertEqual(handler._base_cwd(None, "t"), "C:/elsewhere")

    def test_terminal_cwd_env_requires_absolute(self) -> None:
        saved = os.environ.get("TERMINAL_CWD")
        try:
            for value in ("", ".", "auto", "cwd", "work"):
                os.environ["TERMINAL_CWD"] = value
                self.assertIsNone(handler._terminal_cwd_env(), value)
            os.environ["TERMINAL_CWD"] = r"D:\ws\project"
            self.assertEqual(handler._terminal_cwd_env(), "D:/ws/project")
        finally:
            if saved is None:
                os.environ.pop("TERMINAL_CWD", None)
            else:
                os.environ["TERMINAL_CWD"] = saved

    def test_mismatch_base_warns_once(self) -> None:
        setattr(handler, "_session_cwd", lambda task_id: None)
        setattr(handler, "_terminal_cwd_env", lambda: None)
        setattr(handler, "_process_cwd", lambda: r"C:\elsewhere")
        with self.assertLogs(handler.logger, level="WARNING") as captured:
            self.assertEqual(handler._base_cwd(None, "t"), "C:/elsewhere")
            handler._base_cwd(None, "t")
        self.assertEqual(len(captured.records), 1)
        self.assertIn("不在工作区根", captured.records[0].getMessage())


class TestNormalize(GuardTestCase):
    def test_absolute_paths_keep_shape(self) -> None:
        self.assertEqual(handler._normalize("/dev/null"), "/dev/null")
        self.assertEqual(handler._normalize(r"D:\ws\a.txt"), "D:/ws/a.txt")
        self.assertEqual(handler._normalize("/d/ws/a.txt"), "d:/ws/a.txt")
        self.assertEqual(handler._normalize("./a/../b.txt", r"D:\ws"), "D:/ws/b.txt")

    def test_undefined_variable_returns_none(self) -> None:
        self.assertIsNone(handler._normalize("$ROOT_OUTPUT_GUARD_UNDEFINED_VAR_XYZ/x"))

    def test_workspace_root_override(self) -> None:
        handler.set_workspace_root(r"E:\other")
        self.assertEqual(handler.workspace_root(), "E:/other")
        self.assertIsNone(self.terminal("echo hi > a.txt"))  # cwd 仍是 D:\ws
        handler.set_cwd(r"E:\other")
        self.assertIsNotNone(self.terminal("echo hi > a.txt"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
