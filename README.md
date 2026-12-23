# SecondLook（另想）

另想是 Windows 上的只读 AI 伴随浮窗。你在 Codex 或 Antigravity（AGY）里做事时，它在旁边看同一段对话。执行中有值得留意的地方，就提醒一句。等主 AI 交卷，再帮你核对结论和依据。

你也可以在发送前按 `Ctrl+Alt+K`，请另想读一遍草稿。看到合意的建议，点一下就能补进原稿，由你决定何时发送。想多问一句，点击浮窗上的光丝，就能单独和另想聊。

## 让你的 AI 帮你部署

把下面整段复制给你本机的编程 AI（Codex、Antigravity、Claude Code 或 Cursor 等）：

```text
请帮我在这台 Windows 电脑上部署 SecondLook，按顺序操作。全程不要向我索要或打印 API Key，也不要把明文 Key 写进任何文件或日志。

1. 检查我指定的目录，未指定就从当前目录开始。如果已有 SecondLook 仓库，先核对远端地址和 git status，保留未提交的改动。如果还没有，请运行 git clone https://github.com/feng46430-cloud/SecondLook.git。遇到同名目录或仓库来源不符，先停下告诉我。后续命令都在仓库根目录运行。

2. 只读检查系统是否为 Windows 10/11（x64），以及是否已安装 .NET 10 SDK、Python 3.11+ 和 Microsoft Edge WebView2 Runtime。确认我打算跟随的 Codex 或 Antigravity（AGY）会话可用，再核对对应 CLI 是否已安装并登录，或问我是否准备用自定义 OpenAI 兼容端点。缺少所选方案的必备项时，说明缺项，给出对应的官方安装或登录指引后暂停。不要替我安装全局软件或修改系统 PATH。

3. 按 README 逐条运行以下验证，每条成功后再继续。自检前若发现已有 selftest.json，先暂停，保留原文件。

   python -B -X utf8 -m unittest discover -s tests
   python -B -X utf8 -m py_compile scripts/secondlook_nudge_launcher.py scripts/setup_hooks.py
   dotnet build SecondLook.v2.csproj -c Release --nologo
   .\bin\Release\net10.0-windows\SecondLook.v2.exe --self-test --self-test-out selftest.json

   等待自检进程结束，读取本次生成的 selftest.json，确认 all_ok 是布尔值 true 后删掉这个临时文件。任一步失败就停下，告诉我哪一步出错和已查明的原因。

4. 安装前问我是否需要开机自启。等我答复后，运行 powershell -NoProfile -ExecutionPolicy Bypass -File scripts/install.ps1。只有我选择自启时，才在命令末尾加 -CreateStartupShortcut。

5. 问我是否需要可选的步间轻拍 Hook。如果需要，先运行 python scripts/setup_hooks.py --dry-run，把预计改动的位置展示给我。等我看过并明确确认后，再运行 python scripts/setup_hooks.py --install。未经确认不要修改全局 Hook。

6. 如果我选择了自定义 API，提醒我在程序启动后右键单击托盘图标，打开“任务路由配置…”自行填写，密钥优先使用 $ENV_VAR 引用。

7. 完成后用简短中文告诉我安装目录是 %LocalAppData%\SecondLook\app-v2，以及怎样试用：切回 Codex 或 AGY 的已有对话，输入草稿，发送前按 Ctrl+Alt+K 审阅；点击浮窗光丝，或按 Ctrl+Alt+L、Ctrl+Alt+J 中的任意一组打开讨论。附上仓库根目录下的卸载命令 powershell -NoProfile -ExecutionPolicy Bypass -File scripts/uninstall.ps1。如果安装了 Hook，也提醒我卸载前先运行 python scripts/setup_hooks.py --uninstall。
```

## 5 分钟上手教程

### 1. 准备环境

- **系统**　Windows 10 或 11（x64），安装 Microsoft Edge WebView2 Runtime，用于显示浮窗。
- **编译与运行**　编译需要 .NET 10 SDK，运行伴随引擎需要 Python 3.11 或更高版本。将 Python 加入 `PATH`，或用 `SECONDLOOK_PYTHON` 指定解释器。
- **会话与模型**　打开一个 Codex 或 Antigravity 会话供另想跟随。默认使用本机已安装并登录的对应 CLI 调用模型，也可以在第 4 步为任务指定自定义 OpenAI 兼容端点。端点提供模型，浮窗仍从宿主窗口识别当前会话。

### 2. 编译并安装

在仓库根目录打开 PowerShell，依次运行：

```powershell
dotnet build SecondLook.v2.csproj -c Release
powershell -NoProfile -ExecutionPolicy Bypass -File scripts/install.ps1
```

安装脚本将程序放在 `%LocalAppData%\SecondLook\app-v2`，完成后自动启动。安装命令支持两个可选参数，可以合用：

- `-CreateStartupShortcut` 创建启动快捷方式，让另想随 Windows 登录启动。
- `-NoStart` 跳过本次启动。稍后可以打开安装目录里的 `SecondLook.v2.exe`。

### 3. 试一次草稿审阅

1. 切回 Codex 或 AGY 中已有对话的窗口。在输入框写一句你准备发给主 AI 的话，先留在草稿里。
2. 按 `Ctrl+Alt+K` 审阅当前草稿。也可以右键单击另想的系统托盘图标，选择 **审阅当前草稿**。如果浮窗显示“等待绑定会话”，先回到要审阅的对话窗口。
3. 卡片给出可采纳的措辞时，直接点那句话。另想会核对输入框和原稿，按需换行追加。只要追加后还没改过草稿，点 **撤回追加** 就能收回这次建议。

浮窗平时只留光丝和文字，没有常驻操作按钮。主 AI 执行任务时，提醒只显示一句重点。停手交卷、审阅草稿和自由讨论时，你会看到完整卡片。内容较长时，阅读区域会在可用空间内自动增高，收起后恢复紧凑高度。

| 想做什么 | 怎么操作 |
| --- | --- |
| 打开独立讨论 | 点击光丝，或按 `Ctrl+Alt+L`、`Ctrl+Alt+J` 中的任意一组。在讨论框按 `Enter` 发送，按 `Shift+Enter` 换行。 |
| 审阅还没发出去的文字 | 在主会话里写好草稿，按 `Ctrl+Alt+K`。 |
| 移动浮窗 | 拖动光丝，或在浮窗内容区域用 `Alt + 左键拖动`。需要归位时，从托盘菜单选择 **重置另想位置**。 |

浮窗可交互区域以外的点击会穿透到底层窗口。检测到中文输入法正在组字或选词时，另想会让出点击区域，并暂停追加、撤回和手动审稿。等文字上屏，就可以继续。

### 4. 选择每类任务用哪个模型

默认跟随当前会话的主模型和思考深度。想单独调整时，右键单击托盘图标，打开 **任务路由配置…**。

先看主对话开在哪个平台，再找到对应的 `AGY` 或 `Codex` 分区。每个分区都有 **执行期盯梢、停手交卷、审阅草稿、自由讨论** 四行，可逐行选择模型和可用的思考深度。例如，平时在 Codex 工作，只想让 AGY 帮忙看草稿，就在 `Codex` 分区的 **审阅草稿** 一行选择 AGY 模型，其余行保留跟随。点 **保存并生效**。

要接入自己的 OpenAI Chat Completions 兼容服务：

1. 在同一窗口点 **+ 新增兼容 API**，填写名称、Base URL 和服务所需的 API Key。Key 推荐填环境变量引用 `$ENV_VAR`，把 `ENV_VAR` 换成实际变量名。
2. 填好地址或密钥并离开输入框，另想会自动请求模型列表。点 **拉取模型** 可以再测一次连通性。如果服务未返回列表，可以手动补充模型名。
3. 在需要的宿主分区和任务行选中该模型，点 **保存并生效**。

### 5. 按需启用步间提醒和本地上下文

**给主 AI 一句步间提醒。** 常规安装只启用浮窗。若希望主 AI 在执行步骤之间也能收到另想的提醒，先预览 Hook 将写入的位置，再安装：

```powershell
python scripts/setup_hooks.py --dry-run
python scripts/setup_hooks.py --install
```

AGY 使用 `PreInvocation`，Codex 使用 `PostToolUse`。启动器在自身进程内调用提醒逻辑，不挂会阻断交卷的 `Stop` Hook。脚本通过 Codex 原生 `hooks/list` 核对来源、事件和命令，仅精确授信另想自己的 `PostToolUse` 条目。要移除这些 Hook，运行：

```powershell
python scripts/setup_hooks.py --uninstall
```

**让另想记住你的审阅习惯。** 创建 `%LocalAppData%\SecondLook\context.d` 目录，在里面新建 `review.md`，写下一句约定，例如“请区分已经验证的结果和尚待验证的推测”。也可以用 `SECONDLOOK_CONTEXT_DIR` 指向已有目录。每次新建伴随主线程，另想都会在准备首包时只读加载目录顶层的 `*.md`。目录缺失或为空时会静默跳过。

### 卸载

如果启用过 Hook，先用上面的 `--uninstall` 移除，再在仓库根目录运行：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts/uninstall.ps1
```

默认会停止程序、移除安装目录和启动快捷方式，保留用户配置与缓存。仅在确定要一并删除整个 `%LocalAppData%\SecondLook` 数据目录时，才在命令末尾加 `-RemoveData`。

## 环境变量速查表

| 变量 | 用途 |
| --- | --- |
| `SECONDLOOK_PYTHON` | 运行 `core/companion.py` 的 Python 可执行文件路径。 |
| `SECONDLOOK_UI_DIR` | 含 `index.html` 的前端目录。默认使用程序旁的 `ui`。 |
| `SECONDLOOK_CORE_DIR` | 含 `companion.py` 的后端目录。默认使用程序旁的 `core`。 |
| `SECONDLOOK_CONTEXT_DIR` | 本地扩展上下文目录。默认读取 `%LocalAppData%\SecondLook\context.d\*.md`。 |
| `SECONDLOOK_AGY_CLI_PATH` | 指向 `agy.exe` 的绝对路径。 |
| `CODEX_APP_RUNTIME_CLI_PATH` | 指向 `codex.exe` 的绝对路径。 |
| `SECONDLOOK_CODEX_PROFILE` | 用户主目录下的 Codex 配置目录名。默认是 `.codex`，也支持 `.codex-` 加字母、数字、下划线或连字符。 |
| `SECONDLOOK_AGY_MODELS_CACHE` | AGY 模型列表的缓存文件路径。默认是 `%LocalAppData%\SecondLook\agy_models_cache.json`。 |
| `SECONDLOOK_LOG_LEVEL` | 本地 JSONL 日志级别，可取 `off`、`compact` 或 `full`。 |

## 隐私与安全

另想在本机识别会话，伴随通道只读。默认的模型请求走你自己的 Codex 或 AGY 客户端，另想没有遥测或云端中转服务。自定义端点在配置时会收到模型列表查询。只有你显式配置端点并为它分配任务后，相应的任务内容才会发往该端点。

直接填写的 API Key 默认以明文保存在 `%LocalAppData%\SecondLook\options.v2.json`。优先使用 `$ENV_VAR` 引用。密钥不写入日志，也不进入仓库。采纳建议时，粘贴操作会用纯文本覆盖系统剪贴板，不读取或保存原有内容。更多细节见 [SECURITY.md](SECURITY.md)。

## 开发与测试

在仓库根目录运行以下命令，与 Windows CI 的 Python 单测、Hook 语法检查和 Release 编译步骤一致：

```powershell
python -B -X utf8 -m unittest discover -s tests
python -B -X utf8 -m py_compile scripts/secondlook_nudge_launcher.py scripts/setup_hooks.py
dotnet build SecondLook.v2.csproj -c Release --nologo
```

本地还可以运行宿主自检，将结果写入 `selftest.json`：

```powershell
.\bin\Release\net10.0-windows\SecondLook.v2.exe --self-test --self-test-out selftest.json
```

前端无头回归需要 Node.js、Playwright 和已安装的 **Google Chrome**。先安装 Chrome，再用 npm 安装项目声明的 Playwright 依赖。第一条测试命令运行基础面板用例，后两条分别验证中文输入法和阅读高度：

```powershell
npm install
npm run test:ui
npm run test:ui:ime
npm run test:ui:reading
```

其他分项命令见 [package.json](package.json)，自动检查的范围见 [CI 工作流](.github/workflows/ci.yml)。

## 目录结构

| 位置 | 内容 |
| --- | --- |
| [core/](core/) | Python 伴随引擎，负责会话定位、上下文采集、模型调用和步间提醒。 |
| [host/](host/) | C# 桌面宿主，负责浮窗、托盘、任务路由和原生输入框交互。 |
| [ui/](ui/) | 浮窗页面 `index.html`，以及 `tests/` 下的 Playwright 回归用例。 |
| [tests/](tests/) | Python 单元测试。 |
| [scripts/](scripts/) | 安装、卸载脚本和可选 Hook 的配置工具与启动器。 |
| [.github/workflows/](.github/workflows/) | GitHub Actions 工作流。 |

## 许可

SecondLook 使用 [MIT 许可证](LICENSE)。
