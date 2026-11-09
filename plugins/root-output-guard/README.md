# root-output-guard

工作区根目录产物守卫。当 agent 的工具调用会**直接在工作区根目录创建或覆盖文件/目录**时，
本插件返回 `approve` 请用户确认；写到任何子目录一律放行。

工作区根默认 `D:\myagent\workspace`（可配置）。根目录只放分区目录：
`project/`、`work/`、`调查/`、`ops/`、`reference/`、`logs/`、`secrets/`、`rules/`。

## 定位

**这不是沙箱。** 它只拦「能静态确定落点」的简单字面量写法：路径就写在字面上
（`> a.txt`、`curl -o a.zip`、`cp x .`、`mkdir newdir`、`git clone url repo`），
插件才有把握判断落点是不是工作区根。

复杂 shell 语法一律不猜——默认的 `simple` 模式在入口整条放行，由
`workspace-maintenance` 的周巡检兜底（根目录散落文件会被巡检扫出来）。理由：管道、
heredoc、子 shell、后台作业里的 `cd` 传播无法可靠静态推导，继续补漏没有收敛终点，
误拦和漏拦两头都吃亏。

`simple` 模式的放行清单（出现任一即整条放行）：

| 语法 | 例子 |
|---|---|
| 管道 `\|` | `echo x \| tee a.log` |
| heredoc `<<` | `cat > a.md <<'EOF' … EOF` |
| 命令替换 `$(` | `echo $(date) > a.txt` |
| 反引号 | ``cd `pwd` && echo x > a.txt`` |
| 分号 `;` | `cd work; echo x > a.txt` |
| 子 shell `( )` | `(cd work && echo x > a.txt)` |
| 后台 `&` | `echo x > a.txt &`（`simple` / `full` 都放行） |
| 未展开变量 `$` | `echo x > $UNDEFINED/x.txt` |

仍然照常判定：`&&` / `||` 链（链中的 `cd` 会推进判定基准）、`&>`、`>&`、`>|` 这类
纯重定向写法，以及全部字面量命令（重定向、tee、curl/wget 的 `-o`/`--output`、
cp/mv、touch/mkdir、tar `-C`、unzip `-d`、git clone）。

**已知漏拦（`simple` 模式）**：上面清单里的写法若真的往根目录写了东西，本插件不拦
——`echo x | tee root.md`、`cat > root.md <<'EOF'`、`(echo x > root.md)`、
`cd work; echo x > ../root.md` 都会放行。这是刻意的取舍：宁可漏拦，也不误拦。
需要更严格时切到 `full`（见「判定模式」）。后台操作符 `&` 例外：`simple` / `full`
两种模式都整条放行（见「已知限制」）。

## 判定模式

`settings.guard_mode`，两种模式共用同一套字面量判定，只差入口的一道闸门：

| 模式 | 行为 |
|---|---|
| `simple`（默认） | 命令含「定位」一节清单里的任一复杂语法 → 整条放行（DEBUG 日志记录原因）；其余照常判定 |
| `full` | 不加闸门，走完整解析：管道、heredoc、子 shell 的 `cd` 传播都参与判定；`python -c` / `node -e` / heredoc 脚本里的写文件调用也会识别。含后台操作符 `&` 的命令仍整条放行（见「已知限制」） |

- 选 `simple`：误拦少，根目录散落风险交给周巡检。
- 选 `full`：需要更严格时启用，代价是复杂写法的 cwd 传播仍有已知漏拦（见「已知限制」），
  且更容易多弹确认。
- 闸门只管 `terminal.command`。`write_file` / `patch` 的 `path` 与 `execute_code`
  的脚本扫描两种模式一致（它们不是 shell 命令）。

## 安装

插件源在本仓库 `plugins/root-output-guard/`，部署到 `$HERMES_HOME/plugins/`：

```bash
cp -r plugins/root-output-guard D:/myagent/.hermes/plugins/
```

- 部署目录是**只读副本**，改代码要改本仓库源再重新复制（与仓库其他插件同规矩）。
- 插件在进程启动时加载一次，**不热加载**：装完或改完要重启对应 Hermes 进程/gateway 才生效。
- 多 profile 时按需复制到 `$HERMES_HOME/profiles/<name>/plugins/`；插件只发现
  `$HERMES_HOME/plugins/` 这一层（profile 会话的 `$HERMES_HOME` 是 profile 目录）。
- `plugin.yaml` 里 `provides_hooks: [pre_tool_call]`；`register()` 只注册一个 hook。

## 开关

三层开关，互不影响其他插件：

1. **插件级**（推荐）：`config.yaml`

   ```yaml
   plugins:
     entries:
       root-output-guard:
         settings:
           enabled: true                 # false = 不注册 hook，彻底静默
           workspace_root: D:\myagent\workspace
           allowlist: [".gitignore", ".gitattributes", ".git", ".git/*", ".gitkeep"]
           guard_mode: simple            # simple（默认）| full
   ```

   `settings.allowlist` 是**相对工作区根**的 glob，命中即放行；不写则用内置默认
   （`.gitignore`、`.gitattributes`、`.git`、`.git/*`、`.gitkeep`）。

2. **环境变量急停**：`ROOT_OUTPUT_GUARD_DISABLE=1`（也在 `.env` 里生效）。
   适合临时排查「是不是这个插件弹的卡」，不用改配置、不用重启。

3. **换根**：`ROOT_OUTPUT_GUARD_WORKSPACE` 环境变量可覆盖工作区根（优先级：
   `settings.workspace_root` > 该环境变量 > 内置默认）。

`hermes plugins disable root-output-guard` 仍可整插件停用。

## 判定口径（fail-open）

> 下面 1–5 条两种模式都生效；6–7 条只在 `full` 模式生效——`simple` 模式遇到这类
> 语法已在入口整条放行（见「定位」）。

1. 解析出目标绝对路径；解析不出来（未定义变量、动态变量、未知命令、根取不到）→ **放行**。
2. **文件型目标**（重定向、touch、tee、下载输出、脚本 `open(...,'w')` 等）：
   只有「父目录 == 工作区根」才算根目录产物。
3. **目录型落点**（复制/解包/克隆的目标）：落点 == 工作区根，或落点是根下某个名字、
   且该名字既不是既有目录也不是分区目录名，才算根目录产物。
   所以 `cp x work/`、`cp x work`、`tar -C project`、`git clone url work/repo` 全部放行。
4. **目标名由命令决定**（`git clone` 不给目录、`curl -O`、裸 `wget`、无目标参数的
   `tar`/`unzip`/`Expand-Archive`）且当前目录就是工作区根 → 弹确认。
5. `write_file` / `patch` 的 `path` 参数按文件型目标判定；`patch` 缺 `path` 时读
   V4A 补丁头（`*** Update File:` / `*** Add File:` / `*** Move File: src -> dst`，
   移动的落点取 `->` 右侧；`***` 后无空格的 `***Update File:` 内核也接受，同样识别）。
6. 被子目录内的 `cd` 改变基准时按新基准判定。「当前 cwd」是沿原文顺序推进的显式状态，
   跨 `|`、`&&`、`||`、`;`、换行、子 shell `( )` 与 heredoc 正文传播：
   `cd work && echo hi | tee a.txt` 的 `tee` 按 `work/a.txt` 判定 → 放行，
   `… | tee ../root.md` → 弹确认；`(cd work && …)` 里的 cd 只在子 shell 内生效，
   `(cd work) && echo x > a.txt` 仍按根判定。管道段内与后台作业里的 `cd` 不写回外层
   （shell 语义）。heredoc 正文同样跟随**引入行之前**的 `cd`（按原文顺序推进分段后
   取基准，不是 fail-open 跳过）：`cd work && python - <<'PY'` 里的
   `open('a.txt','w')` 按 `work/a.txt` 判定 → 放行；`open('../root.md','w')` 按根下的
   `root.md` 判定 → 弹确认。`cd` 目标解析不出来（含 `cd` 无目标、`cd -`、`popd`、
   目录栈跳转 `pushd +1`），或 `||` 左侧含有 `cd`（右侧可能根本不执行）时，相关段落
   放行（fail-open）。
7. heredoc 引入行上 `<<EOF` **之后**的重定向/管道/后续命令照常判定：
   `cat <<'EOF' > a.md`、`cat <<EOF | tee a.md`、`cat <<EOF && cmd` 与
   `cat > a.md <<'EOF'` 等价处理。接收正文的命令按 `<<MARKER` **之前**命令链的
   最后一个命令词识别：`cd work && bash <<'EOF'` 的正文是 shell 命令，
   `cd work && cat <<'EOF' | bash` 也按管道末段的 `bash` 判定正文。

命中的返回结构（与平台审批门对接）：

```python
{"action": "approve",
 "message": "root-output-guard 需您确认：…（含被拦路径、原因、work/<任务>/、调查/<主题>/、project/<项目>/ 建议落点）",
 "rule_key": "root_output_guard:<解析后的绝对路径>"}
```

用 `approve` 而不是 `block`：用户可以在审批卡上直接放行；能解析出落点时 `rule_key`
按路径分粒度，一次「always」只对该条路径生效。消息文案同时是 agent 看到的返回内容，
所以写清了原因与落点。

## 覆盖的写法

下表是**完整解析能识别的写法**（`full` 模式全部生效；`simple` 模式只判其中的字面量
部分，含管道/heredoc/子 shell 等复杂语法的行会整条放行）。

| 类别 | 命中示例（cwd = 工作区根） |
|---|---|
| 输出重定向 | `echo x > a.txt`、`>> a.log`、`2>err.txt`、`&> all.txt`、`>| force.txt`、`cat > a.md <<'EOF'`、`cat <<'EOF' > a.md` |
| 下载 | `curl -o a.zip URL`、`--output=a.json`、`-O`、`wget -O b.zip URL`、裸 `wget URL` |
| 复制/移动 | `cp x .`、`cp x newname`、`cp -r dir newdir`、`mv x .`、`cp -t . x`、`rsync -a src/ ./` |
| tee | `cmd \| tee a.log`、`tee -a a.log`、`cat <<EOF \| tee a.log` |
| 建目录/文件 | `mkdir newdir`、`mkdir -p a/b/c`（根下建了 a）、`touch a.txt`、`New-Item -ItemType Directory -Path a` |
| 解包 | `tar -xf a.tar`、`tar -xzf a.tgz -C .`、`unzip a.zip`、`7z x a.7z`、`Expand-Archive a.zip` |
| 归档 | `tar -czf out.tar.gz dir`、`zip out.zip dir`、`7z a out.7z dir` |
| 克隆 | `git clone URL`、`git clone URL repo`、`git -C <dir> clone URL`、`gh repo clone o/r` |
| 脚本写文件 | `python -c "open('x','w')"`、`python - <<'PY'` 里的 `Path('x').write_text`、`os.makedirs`、`shutil.copy`、`node -e "require('fs').writeFileSync('x')"`、`execute_code` 里的同类调用 |
| 文件工具 | `write_file(path="a.txt")`、`patch(path="a.txt")`、V4A 头（含 `*** Move File: a -> b` 的 `b`）指向根下文件 |
| 内嵌 shell | `bash -c "echo x > a.txt"`、`cmd /c echo x > a.txt`、`pwsh -Command "Set-Content -Path a.txt"`、`bash <<'EOF'` / `sh <<'EOF'` 的正文（含 `cd work && bash <<'EOF'` 这类前置 cd，正文按 cd 后的基准逐行判定） |

命令词前的包装前缀（`sudo`、`env FOO=1`、`X=1`、`nohup`、`time`…）不影响落点判定：
`sudo mkdir work/x`、`X=1 touch work/a`、`sudo tee work/a` 一律按真实落点放行。

同样写法只要落在子目录（`> work/a.txt`、`curl -o work/a.zip`、`cp x work/`、
`tar -C work`、`git clone URL work/repo`、`write_file(path="work/a.txt")`）一律放行。

## 明确放行的情形

- `>`/`<` 出现在引号里（`echo "a > b"`、`grep '>' f`）——不是重定向。
- fd 复制与空设备：`2>&1`、`>&2`、`> /dev/null`、`2>nul`。
- 未定义变量：`> $UNDEFINED/x.txt`、`--output "$NOPE/x.zip"`。
- 分区目录名与既有目录：`cp x work`、`echo x > project`（后者会失败，不算产物）。
- 根目录白名单：`.gitignore`、`.gitattributes`、`.git/**` 等。
- 非目标工具（`read_file`、`search_files`、`web_search` …）完全不扫描。
- 只读命令、`python -m http.server`、`docker compose …`、未知命令。

## 已知限制

**`simple` 模式（默认）的已知漏拦**：见「定位」一节的放行清单——管道、heredoc、
命令替换、反引号、分号、子 shell、后台作业、未展开变量出现即整条放行，哪怕里面
确实往根目录写了文件（`echo x | tee root.md`、`cat > root.md <<'EOF'`、
`cd work; echo x > ../root.md`）。`python -c` / `node -e` / `bash -c` 这类内联代码
通常含括号或分号，同样整条放行。这些写法由 `workspace-maintenance` 的周巡检兜底；
需要严格时切 `full`。

以下各条是 `full` 模式的已知漏拦（`simple` 模式的字面量判定部分同样适用）：

- **含后台操作符 `&` 的命令不判定**：引号外出现裸 `&`（`echo x > root.md &`、
  `nohup … &`、`a & b`）时整条放行，`simple` 与 `full` 都如此——后台作业的列表边界
  无法可靠静态推导，硬猜会一边漏拦一边误拦。`&&`、`&>`、`2>&1` / `>&2` 不是后台
  操作符，仍按原逻辑判定；引号内的 `&`（`echo "a & b"`、URL 里的 `?a=1&b=2`）按
  字面量处理，也不触发本条。
- **只认字面量路径**：路径来自变量（`f = "x"; open(f, "w")`）、字符串拼接、
  配置读取，一律放行。脚本里真的调用了 `chdir(` 时整体放行（基准不可静态确定）；
  注释或字符串里**提到** `chdir(` 不再触发放行（先剥掉注释与字符串再找调用）。
- **`$PWD` / `$OLDPWD` 不解析**：它们指的是执行命令的那个 shell 的当前目录，与
  Hermes 进程的 `os.environ` 通常不同。用进程值解析会解析出**错误**路径，所以按
  「不可静态解析」处理 → 放行。`%CD%` 同理（未定义即原样保留）。
- 脚本内容按文本扫描：把写文件代码当作**字符串或注释**（如 `print("open('x','w')")`）
  也会被当成真实写入判定——方向是多确认一次，不会漏掉真实写入。
- **`cd` 只做语法解析，不探测目录是否存在**：`cd nonexistent && echo x > a.txt`
  按 `nonexistent/a.txt` 判定（真实 `cd` 失败后 `&&` 短路，本来也不会产生文件）；
  `cd work; echo x > ../root.md` 这类 `;` 后的写法按 cd 生效推进，cd 实际失败时
  基准会偏一层 → 漏拦方向。`||` 左侧含 `cd` 时相关段落直接放行（fail-open）。
- **`python script.py` / `bash script.sh` 不分析脚本内容**（只分析命令行内联代码与
  heredoc 脚本）。要覆盖已有脚本，得让它自己写到子目录，或在命令里显式给出路径。
- **`code_execution.mode=strict` 下脚本判定是误报方向**：`strict` 把代码放到隔离临时
  目录执行，`open('a.txt','w')` 并不会落到工作区根，本插件仍按 cwd 判定 → 会多弹一次
  确认。默认值 `project`（在会话 cwd 执行）不受影响。
- **`sed -i` / `perl -pi` 等原地改写不拦**：目标通常是既有文件，不属于「根目录堆积产物」。
- **容器/SSH 后端**：插件只看命令文本与本地 cwd，容器或远端里的绝对路径按本地语义解析，
  通常落不到根目录 → 放行。跨后端无保证。
- **cwd 判定**：优先 `terminal.workdir`，其次会话 cwd（宿主公开面 `ctx.session_cwd`；
  取不到回退内核内部 API `tools.terminal_tool.get_session_cwd`，这是本插件唯一的私有导入，
  保留原因：公开面在 CLI 下只等于进程 cwd，拿不到会话里 `cd` 之后的真实基准），
  再回退 `$TERMINAL_CWD`（只认绝对路径与非哨兵值），最后才是进程 cwd。回退顺序与内核
  `tools/file_tools_paths.py` 的 workspace root 解析一致。最终基准与工作区根既不相同
  也无父子关系时打一次 `WARNING`（按 base 限流），避免守卫静默失效。持久 shell 里手工
  `cd` 造成的漂移按会话记录走，记录缺失时仍可能漏拦。
- **符号链接/大小写**：不做 realpath 解析；比较按大小写不敏感、按文本前缀，符号链接指向根目录的
  子目录可能被当作子目录放行。
- **`rule_key` 粒度**：「目标名由命令决定」的写法（`git clone URL` 不给目录、裸 `wget`、
  无目标参数的 `tar`/`unzip`）用常量 `<root>` 作 key，点一次「always」会永久放行**整类**
  根目录写入，而不是某一条路径；能解析出落点时才按路径分粒度。
- 只做**入口确认**，不做事后清理，不判断文件大小，不重复临时目录/HERMES_HOME 配置写保护。
- 判定为 fail-open：解析不出、异常、根取不到都放行；`WARNING` 日志里能看到每次弹卡、
  「根不可用」告警与基准失配告警（`agent.log` / `errors.log`）。
- **非交互上下文会 fail closed**（内核行为，不是插件决定）：cron / subagent 等无人可确认
  的会话里，审批门 `fail_closed_when_no_human=True` 会把「根目录写文件」直接判为
  BLOCKED，而不是弹卡等人点。无人值守任务请把产物写到子目录，或改用 `write_file` 到
  `work/<任务>/`。

## 自测

```bash
cd plugins/root-output-guard
python -m unittest discover -s tests -v      # 标准库 unittest，不依赖 pytest
python -W error::SyntaxWarning -c "import pathlib; [compile(pathlib.Path(p).read_text(encoding='utf-8'), p, 'exec') for p in ['handler.py','__init__.py','tests/test_handler.py','tests/test_register.py']]"
pyright handler.py __init__.py
ty check handler.py __init__.py
```

测试通过 `set_workspace_root()` / `set_cwd()` 注入假的 `D:\ws`，不落盘、不读 Hermes 运行时；
`handler.check_tool_call(tool_name, args)` 就是 hook 的判定入口，可直接单测。
