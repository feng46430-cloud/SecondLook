# SecondLook（另想）

**发送前帮你补遗漏，执行中帮 AI 查证。**

另想是 Windows 上的只读伴随浮窗，跟随你正在用的 **Codex** 或 **Antigravity（AGY）** 对话。草稿建议由你挑选。启用步间提醒后，另想还能把执行中发现的疑点直接交给主 AI，省去你来回传话。

[AI 安装](#install) · [草稿试用](#try) · [工程案例](#case) · [隐私](#privacy)

<picture>
  <source media="(max-width: 600px)" srcset="docs/draft-mobile.png">
  <img src="docs/draft.png" width="100%" alt="草稿审阅示例。你想在飞机上改稿，另想建议断网修改一行，关闭再打开，确认修改还在。">
</picture>

*草稿审阅示例，使用实际浮窗界面和演示文字。*

**还没发出去？** 在浮窗里点一下建议，就能把“断网改一行，关掉再打开”加进草稿。

**已经开始迁移了？** 假设主 AI 只报告“笔记全部导出，篇数一致”。如果启用了[步间提醒](#hooks)，另想可以直接问主 AI：“篇数对上了，断网保存试过吗？”你不用再复制一遍这段话。

## 哪些话给你，哪些话给主 AI

```mermaid
flowchart TD
    A[另想跟随当前对话] --> B[草稿审阅与独立讨论]
    A --> C[执行与交卷核查]
    B --> D[你在浮窗里查看]
    C -->|启用步间提醒后| E[主 AI 收到提醒]
```

- **草稿审阅。** 按 `Ctrl+Alt+K` 获取思路建议，挑一句追加。只想把已有想法说清楚时，点 **理清原话**，另想会把改写追加到原稿后。两种操作都由你最后发送。
- **独立讨论。** 点光丝，问一句“只看导出篇数，会漏掉什么？”讨论留在另想里，问题不会发进主对话。
- **执行与交卷核查。** 另想可以用 Serena 查代码定义和调用位置，用只读文件工具核对允许范围内的材料。需要追溯改动时，还可选装只读 Git 工具。给主 AI 的提醒不显示为浮窗卡片。

默认安装只开浮窗。开启递送后，如果主 AI 已停手，交卷后发现的问题仍要等下一次可递送的机会。另想不会强制主 AI 采纳建议或重新执行。

**什么时候值得装？** 如果你只想在提交前审查一份代码改动，直接用现有的代码审查工具就够了。比如，在 Claude Code 里可以用 [Codex 插件](https://github.com/openai/codex-plugin-cc) 发起审查。另想适合希望沿用 Codex 或 AGY 窗口，从起草需求到检查交付都多一个视角的人。代价是需要安装桌面程序和只读工具，后台观察也会消耗模型额度。

<a name="case"></a>

## 你回退了对话，旧提醒怎么办？

假设你把“迁移笔记”那条消息退回去，改成“只统计篇数”。几秒后，另想才准备把“记得断网验证”交给主 AI。此时再发，反而可能把任务带偏。

只看对话编号会误发，因为你还在同一个窗口。每次有新消息就清空提醒，又会丢掉正常追问时仍然有用的意见。所以，另想在递送前会核对**提醒所依据的原消息**。

| 对话里发生的事 | 尚未发出的跨轮提醒 |
| --- | --- |
| 你接着问“还要多久？” | 原消息还在，未过期的提醒可以继续递送 |
| 你回退并改写了原消息 | 原消息已变，丢弃旧提醒 |

另发一句“上一条不算”是新的消息，不能靠这项检查识别。已经执行的操作也不会被撤销。

<details>
<summary><strong>看实现与复现步骤</strong> · 原消息校验、消息分流和草稿保护</summary>

### 原消息还在吗

对可以跨轮保留的提醒，另想记录原消息在对话中的位置和内容指纹。递送时再读一遍当前记录。下面展示的是能读到记录、提醒仍在有效期内的两条路径。

```mermaid
flowchart TD
    A[待发送的跨轮提醒] --> B{原位置和内容仍匹配}
    B -->|是| C[继续检查递送条件]
    B -->|否| D[丢弃旧提醒]
```

[对话状态管理](core/companion.py) 负责跟踪回退，清理旧分支留下的意见。[递送前校验](core/nudge_hook.py) 在取出提醒时再检查一次，覆盖提醒已排队、对话随后才改写的情况。

在仓库根目录用 Python 3.11 或更高版本运行下面的[离线测试](tests/test_nudge_hook.py)。它在临时目录里构造 Codex 和 AGY 的对话记录，运行实际的提醒递送程序，不需要登录模型账号。

```powershell
python -B -X utf8 -m unittest discover -s tests -p test_nudge_hook.py -k pre_delivery_anchor_guard -v
```

其中 Codex 用例会先追加一轮正常追问，检查旧提醒仍能送达。接着改写原消息，检查输出为空且丢弃原因是对话回退。这个测试只验证递送行为，不评价模型判断得准不准。

### 同一条意见，谁能看到

执行和交卷时的意见面向主 AI。即使内容还在逐字生成，[浮窗](ui/index.html) 也不展示这类正文。[界面测试](ui/tests/audience.cjs) 同时检查生成中、生成后和切换成草稿建议时的显示结果。

### 点下建议时，文字已经变了

卡片内容可能在你看到它和点击它之间更新。点击时会带上当时看到的版本和文字。如果已经不匹配，就拒绝追加。[后端测试](tests/test_companion.py) 检查过期文字，[草稿测试](ui/tests/draft.cjs) 检查追加与撤回。

</details>

<a name="install"></a>

## 让你的 AI 帮你部署

需要 **Windows 10/11 x64** 和一个能跟随的 Codex 或 AGY 对话。负责安装的编程 AI 可以是别的工具。自定义模型也可以单独配置，不能代替对话窗口。

<details>
<summary><strong>展开完整安装提示，复制给本机的编程 AI</strong></summary>

它会先检查你已经装了什么，列出缺项和命令，等你确认后再安装。也可以跳到[手动安装](#manual)。

```text
请帮我在这台 Windows 电脑上部署 SecondLook（另想），按顺序操作。不要假设我已装好任何依赖；先做只读盘点，把缺项和命令一次列清，经我明确确认后再装任何全局软件或修改环境变量。全程不要向我索要、打印或落盘明文 API Key。

1. 仓库准备：检查我指定的目录，未指定就从当前目录开始。若已有 SecondLook 仓库，先核对远端地址和 git status，保留未提交改动；若没有，请运行 git clone https://github.com/feng46430-cloud/SecondLook.git。遇到同名目录或来源不符先停下告诉我。后续命令均在仓库根目录运行。

2. 只读盘点本机环境（此时不要安装任何东西）：
   - 基础环境：Windows 10/11（x64）、Git、.NET 10 SDK、Microsoft Edge WebView2 Runtime、Node.js 24+（含 npm；@modelcontextprotocol/server-filesystem 2.6.0 要求 Node 24+，补装后请在新终端复查 node -v）、uv（或 PATH 中已有 serena）。
   - 宿主选用 Python 解释器：按实际启动优先级确认——先看环境变量 SECONDLOOK_PYTHON，其次看 %USERPROFILE%\.local\share\ai-runtime\venv\Scripts\python.exe，最后看 PATH 默认 python（需 Python 3.11+）。记录这个最终解释器路径，后面检查和安装 Python 可选依赖都用这同一份，不要为了过检查去改全局 PATH。
   - 必需的只读 MCP 工具（伴随通道启动时需要）：
     * serena（建议通过 uv 安装：uv tool install --from git+https://github.com/oraios/serena serena-agent，或按官方 Serena CLI 安装指南）
     * @modelcontextprotocol/server-filesystem@2.6.0（通过 npm install -g @modelcontextprotocol/server-filesystem@2.6.0 安装；需要 >=2.2.0 才支持 --read-only 和 --confine-roots，本机已实测 2.6.0；若发现已装旧版/日期版请一并升级确认）
   - 可选工具（仅在我需要时安装）：
     * @cyanheads/git-mcp-server@3.0.5（npm install -g @cyanheads/git-mcp-server@3.0.5）—— 提供只读 Git 历史与差异查询；不装也能正常启动，只是安全跳过 Git 查询，不会借用宿主带写权限的旧 Git MCP。
     * openai-agents（使用上面确认的同一份 Python 执行 -m pip install openai-agents）—— 仅在接入自定义 OpenAI 兼容 API 端点时需要。
   - 宿主窗口与模型通道检查（分开确认两件事）：
     * 跟随哪个宿主窗口：问我平时用 Codex 还是 Antigravity（AGY）窗口对话（浮窗需要绑定其中一个宿主会话；自定义 API 不能代替宿主窗口）。
     * 用哪个模型通道：默认跟随对应 CLI，只读核对所选 CLI 是否已安装且已登录；若我另外打算给某些任务接自定义 OpenAI 兼容 API 端点，再检查上面那份 Python 里的 openai-agents 以及端点地址/环境变量是否就绪。

3. 一次确认并补齐缺项：把上一步查出的「必需缺项 + 我选中的可选项 + 对应安装命令」合并成一张清单展示给我，等我明确确认后再执行安装。若某项失败，停下说明报错和原因，不要静默跳过或换用带写权限的替代品。

4. 编译（不需要为装浮窗额外跑开发者测试套件或完整桌面自检）：
   dotnet build SecondLook.v2.csproj -c Release --nologo
   编译失败就停下汇报原因。只有后续启动或浮窗异常需要排查时，再按下方「开发与测试」里的 `--self-test`（使用 `Start-Process -Wait -PassThru`）做诊断。

5. 正式安装：问我是否需要开机自启。等我答复后运行 powershell -NoProfile -ExecutionPolicy Bypass -File scripts/install.ps1；仅在我明确要求自启时才追加 -CreateStartupShortcut。

6. 可选步间轻拍 Hook：问我是否需要让主 AI 在执行步骤间自动收到另想提醒。若需要，先用第 2 步记录的同一份 Python 运行 <Python路径> scripts/setup_hooks.py --dry-run 把预计改动的位置和内容完整展示给我，经我确认后再运行 --install；未经确认不要修改全局 Hook。

7. 模型路由提醒：提示我启动后右键托盘图标打开「任务路由配置…」。如需让浮窗「理清原话」按钮走快模型消歧义，建议在「语义润色」行单独指定一个快模型（默认跟随当前会话主模型并以低档运行）；如接入自定义兼容 API，密钥优先填 $ENV_VAR 环境变量引用。

8. 验收与卸载说明：用简短中文告诉我安装目录是 %LocalAppData%\SecondLook\app-v2，以及怎样做一次不发消息的安全试用：切回 Codex 或 AGY 的已有对话，在输入框打一句草稿先不发送，试一次「理清原话」或草稿思路建议（Ctrl+Alt+K）以及独立讨论（点光丝或 Ctrl+Alt+L / Ctrl+Alt+J）。同时附上卸载命令 powershell -NoProfile -ExecutionPolicy Bypass -File scripts/uninstall.ps1（若装过 Hook，提醒先用同一份 Python 运行 <Python路径> scripts/setup_hooks.py --uninstall）。
```

</details>

<a name="manual"></a>
<a name="5-分钟上手教程"></a>

## 手动安装与上手

已经让 AI 装好？直接从[第 3 步](#try)开始。需要移除时，见[卸载](#remove)。

### 1. 准备环境

- **系统与基础运行时**　Windows 10 或 11（x64），安装 Git、Microsoft Edge WebView2 Runtime、.NET 10 SDK、Python 3.11+（可用 `SECONDLOOK_PYTHON` 指定解释器），以及 Node.js 24+（含 `npm`）。
- **必需的只读 MCP 工具**　伴随通道启动时会用到 `serena`（如通过 `uv` 安装 `serena-agent`）和 `@modelcontextprotocol/server-filesystem@2.6.0`（通过 `npm install -g @modelcontextprotocol/server-filesystem@2.6.0` 安装；需 `>=2.2.0` 才支持 `--read-only` 与 `--confine-roots`）。
- **可选组件**　`@cyanheads/git-mcp-server@3.0.5` 提供只读 Git 历史查询（未安装时安全跳过，不会借用带写权限的宿主 Git MCP）；Python 包 `openai-agents` 仅在接入自定义 OpenAI 兼容 API 端点时需要。
- **会话与模型**　打开一个 Codex 或 Antigravity 会话供另想跟随。默认使用本机已安装并登录的对应 CLI 调用模型，也可以在第 4 步为任务指定自定义 OpenAI 兼容端点。

### 2. 编译并安装

在仓库根目录打开 PowerShell，依次运行：

```powershell
dotnet build SecondLook.v2.csproj -c Release
powershell -NoProfile -ExecutionPolicy Bypass -File scripts/install.ps1
```

安装脚本将程序放在 `%LocalAppData%\SecondLook\app-v2`，完成后自动启动。安装命令支持两个可选参数，可以合用：

- `-CreateStartupShortcut` 创建启动快捷方式，让另想随 Windows 登录启动。
- `-NoStart` 跳过本次启动。稍后可以打开安装目录里的 `SecondLook.v2.exe`。

<a name="try"></a>

### 3. 试一次草稿审阅

1. 切回 Codex 或 AGY 中已有对话的窗口。在输入框写一句话，先别发送。可以试试“帮我把笔记迁到本地，明天我想在飞机上改稿”。
2. 按 `Ctrl+Alt+K` 审阅当前草稿。也可以右键单击另想的系统托盘图标，选择 **生成思路建议**。如果浮窗显示“等待绑定会话”，先回到要审阅的对话窗口。
3. 卡片给出可采纳的措辞时，直接点那句话。另想会核对输入框和原稿，按需换行追加。只要追加后还没改过草稿，点 **撤回追加** 就能收回这次建议。

试完这一步，输入框里的文字仍由你决定是否发送。每次建议可能不同。想单独问另想，点光丝打开讨论。长内容会在可用空间内展开，收起后浮窗恢复紧凑高度。

| 想做什么 | 怎么操作 |
| --- | --- |
| 打开独立讨论 | 点击光丝，或按 `Ctrl+Alt+L`、`Ctrl+Alt+J` 中的任意一组。在讨论框按 `Enter` 发送，按 `Shift+Enter` 换行。 |
| 审阅还没发出去的文字 | 在主会话里写好草稿，按 `Ctrl+Alt+K`。 |
| 移动浮窗 | 拖动光丝，或在浮窗内容区域用 `Alt + 左键拖动`。需要归位时，从托盘菜单选择 **重置另想位置**。 |

浮窗可交互区域以外的点击会穿透到底层窗口。检测到中文输入法正在组字或选词时，另想会让出点击区域，并暂停追加、撤回和手动审稿。等文字上屏，就可以继续。

### 4. 选择每类任务用哪个模型

默认跟随当前会话的主模型和思考深度。想单独调整时，右键单击托盘图标，打开 **任务路由配置…**。

先看主对话开在哪个平台，再找到对应的 `AGY` 或 `Codex` 分区。每个分区都有 **执行期盯梢、停手交卷、思路建议、语义润色、自由讨论** 五行（**思路建议** 对应草稿审阅，**语义润色** 对应 **理清原话** 按钮），可逐行选择模型和可用的思考深度。其中 **语义润色** 未单独指定时会默认跟随当前会话主模型并以低档运行；希望更跟手时建议为它单独选一个快模型。例如，平时在 Codex 工作，只想让 AGY 帮忙看思路或理清原话，就在 `Codex` 分区对应行选择 AGY 模型，其余行保留跟随。点 **保存并生效**。

要接入自己的 OpenAI Chat Completions 兼容服务：

1. 在同一窗口点 **+ 新增兼容 API**，填写名称、Base URL 和服务所需的 API Key。Key 推荐填环境变量引用 `$ENV_VAR`，把 `ENV_VAR` 换成实际变量名。
2. 填好地址或密钥并离开输入框，另想会自动请求模型列表。点 **拉取模型** 可以再测一次连通性。如果服务未返回列表，可以手动补充模型名。
3. 在需要的宿主分区和任务行选中该模型，点 **保存并生效**。

<a name="hooks"></a>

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

<a name="remove"></a>

### 卸载

如果启用过 Hook，先用上面的 `--uninstall` 移除，再在仓库根目录运行：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts/uninstall.ps1
```

默认会停止程序、移除安装目录和启动快捷方式，保留用户配置与缓存。仅在确定要一并删除整个 `%LocalAppData%\SecondLook` 数据目录时，才在命令末尾加 `-RemoveData`。

## 环境变量速查表

<details>
<summary>展开路径、账号、缓存和日志设置</summary>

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

</details>

<a name="privacy"></a>

## 隐私与安全

另想在本机识别会话，伴随通道只读。默认的模型请求走你自己的 Codex 或 AGY 客户端，另想没有遥测或云端中转服务。自定义端点在配置时会收到模型列表查询。只有你显式配置端点并为它分配任务后，相应的任务内容才会发往该端点。

直接填写的 API Key 默认以明文保存在 `%LocalAppData%\SecondLook\options.v2.json`。优先使用 `$ENV_VAR` 引用。密钥不写入日志，也不进入仓库。采纳建议时，粘贴操作会用纯文本覆盖系统剪贴板，不读取或保存原有内容。更多细节见 [SECURITY.md](SECURITY.md)。

## 开发与测试

[![Windows CI](https://github.com/feng46430-cloud/SecondLook/actions/workflows/ci.yml/badge.svg)](https://github.com/feng46430-cloud/SecondLook/actions/workflows/ci.yml)

在仓库根目录运行以下命令，与 Windows CI 的 Python 单测、Hook 语法检查和 Release 编译步骤一致：

```powershell
python -B -X utf8 -m unittest discover -s tests
python -B -X utf8 -m py_compile scripts/secondlook_nudge_launcher.py scripts/setup_hooks.py
dotnet build SecondLook.v2.csproj -c Release --nologo
```

本地还可以运行宿主自检，将结果写入 `selftest.json`：

```powershell
Start-Process -FilePath '.\bin\Release\net10.0-windows\SecondLook.v2.exe' -ArgumentList '--self-test','--self-test-out','selftest.json' -Wait -PassThru
```

前端无头回归需要 Node.js、Playwright 和已安装的 **Google Chrome**。先安装 Chrome，再用 npm 安装项目声明的 Playwright 依赖。下列命令覆盖基础面板、中文输入法、阅读高度、消息显示范围、草稿追加和理清原话：

```powershell
npm install
npm run test:ui
npm run test:ui:ime
npm run test:ui:reading
npm run test:ui:audience
npm run test:ui:draft
node ui/tests/panel.cjs --polish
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
