# SecondLook（另想）

**测试全绿，谁去查没跑到的路径？**

另想是 Windows 上的独立 AI 审查助手，跟随 Codex 或 Antigravity（AGY）对话。多窗口并行时，每个会话单独跟踪。执行中只读查代码，交卷时对照原始要求查证据。启用[步间提醒](#hooks)后，疑点直接交给主 AI，浮窗留给你挑建议和独立讨论。

[并发案例](#case) · [演进](#evolution) · [证伪](#evaluation) · [分工](#modes) · [安装](#install)

**遥测里的两个反例**　七天记录了 6.7 万多次草稿事件，[为什么反而删掉自动补全](#evolution)？一次回放中，输入字符少了 74.3%，[为什么没更快](#evaluation)？

## 共享接口改完，谁还在读旧配置？

<picture>
  <source media="(max-width: 600px)" srcset="docs/draft-mobile.png">
  <img src="docs/draft.png" width="100%" alt="共享接口重构示例。保留旧调用方时，另想建议先查跨文件引用，再分别验证首次登录和切换账号。">
</picture>

你在一个窗口重构账号配置，另一个窗口修登录。主 AI 统一了读取入口，首次登录测试全绿。切换账号的旧调用方却还在读缓存。

> **执行中**，另想沿引用找到第二个调用方，提醒主 AI 先用两个账号连续切换，再看读到的是谁的配置。
>
> **交卷时**，如果报告只列了首次登录的结果，另想会追问“旧调用方也兼容”的证据。发现漏测、提醒送达、主 AI 补测，是三件要分开验证的事。

上图使用实际浮窗和演示文字。浮窗里是你可以追加的建议，后两步的核查意见只给主 AI。

[试一次草稿审阅](#try) · [配置提醒](#hooks) · [隐私与安全](#privacy)

<a name="case"></a>

<a name="你回退了对话旧提醒怎么办"></a>

## 两路审查能互相撤回意见吗？

开发另想时，执行检查和交卷检查曾经引用同一个意见编号，后一条判断可以覆盖前一条。用刚才的例子看，执行检查提出“切换账号还没测”，交卷检查却可能拿“首次登录已通过”把这条提醒撤掉。

最初用提示词要求双方只改自己的意见，后来又藏起对方的编号。前者挡不住误操作，后者让两个审查者很难明确引用同一条证据。

现在，[意见记录](core/companion.py)在有效对话分支内**只追加，不覆写**。更新和撤回都有自己的编号，指向原意见。交卷检查可以反对执行检查，不能替它撤回。原作者确认问题已解决后，再追加一条撤回记录。原意见退出当前列表，依据仍可追溯。

### 如果你回退了对话

你把“统一账号配置的读取入口”回退改写为“只查引用，先别改”。旧分支里一条“继续迁移”的提醒已经排队。只认窗口就会误发，每次追问都清空队列又会丢掉有用的提醒。

[对话状态管理](core/companion.py)发现回退时会清理失效分支。[递送程序](core/nudge_hook.py)在发送跨轮提醒前，还会复查原消息的位置和内容指纹。即使两次检查之间发生了回退，也有机会截住这条迟到的意见。

<img src="docs/rollback.svg" width="560" alt="跨轮提醒递送前核对原消息的位置和内容。匹配则继续检查，不匹配则丢弃旧提醒。">

接着问“查到哪了？”会保留原消息。回退并改写则会让旧提醒失效。另发一句“上一条不算”属于新消息，不能靠这项检查识别。它也撤销不了已经执行的操作。

**本仓可复现。** 在仓库根目录用 Python 3.11 或更高版本运行下面的测试，无需登录模型账号。

```powershell
python -B -X utf8 -m unittest discover -s tests -k tracks_own_their_cards -k append_only_ref_id -k branch_rollback -k pre_delivery_anchor_guard -v
```

[并发与回退测试](tests/test_companion.py)检查跨审查者撤回、原记录保留，以及改写同一轮后旧状态是否清除。[递送测试](tests/test_nudge_hook.py)用临时对话记录运行实际递送程序，对照正常追问与回退改写。通过这些测试能证明程序怎样处理提醒，模型判断准不准要另测。

<a name="evolution"></a>

## 哪些数据改变了另想的设计？

下图按日期串起五次设计转折，数字来自 2026 年 12 月 22 至 27 日的个人开发遥测和回放。你可以查阅[公开提交历史](https://github.com/feng46430-cloud/SecondLook/commits/main/)，但仓库不含原始私人日志，也没有 12 月 21 日及更早的完整档案。历史数据只描述当时的版本与样本。

<img src="docs/evolution.svg" width="640" alt="12 月 22 日排查权限失败，23 日去重，24 日分开评估成本和质量，26 日发现并发覆盖，27 日保留修改历史并删去自动补全。">

### 12 月 22–23 日 · 先找重复，再谈截断

旧版每次观察都带上大量重复材料。中文内容常在第 16 步前就碰到 180 KB 上限。与此同时，AGY 新开的 22 次观察会话中，12 次首轮就遇到工具权限错误。把这两类失败混在一起，很容易得出“模型处理不了长任务”的结论。

- **输入太大。** 保留原始证据，只去掉重复增量。回放中，新增字符减少 **68.7%–71.6%**。在后续 38 个样本里，提前触顶的有 **0 个**。这批结果让我们暂缓了会丢信息的截断方案。
- **工具权限不匹配。** 当时试过暂时不给观察者任何工具。开发记录里，这组对照在连续调用时的输入成本相差约 **12.7%**。代价是它只能看已经送来的材料。后来需要主动核查引用，才重新接入[限定为只读的工具](core/channels.py)。

### 12 月 24 日 · 省下的成本，拿什么换？

让同一轮推理兼顾执行和交卷，前面形成的判断容易被一路沿用。每一步都并行跑两次完整审查，又要重复支付输入和推理成本。执行检查需要及时，交卷检查需要看完整结论。最终把两者拆开，各自设置模型和检查重点。

另一个问题是多久重开一次观察会话。AGY 从 16 步延长到 24 步后，连续运行时少付了几次重新输入历史的成本。但把更长的历史留在上下文里，也更难收拢旧意见。

| 观察项 | 16 步改到 24 步 |
| --- | --- |
| 两段新回放的热态成本 | 1.3130 → 0.9854 美元，降 25.0% |
| 两份可比复评的十分制差值 | −0.38、−0.32，平均 −0.35 |

成本和质量分开取样。质量复评剔除了读到未来文件的回放，也没混入漏掉重开输入的初评。**0.35 分低于当时设定的 0.5 分噪声线**，样本也少，不能据此断言质量变差。我们只把 AGY 的间隔调到 24 步，Codex 保留 16 步。

### 12 月 26–27 日 · 从写规矩到改数据结构

26 日两路检查并发后，出现了[意见覆盖问题](#case)。27 日凌晨改成追加记录，随后补上回退校验。同期还有一条带 29 张图的历史会话，在重开时一次装入全部图片，通道接连退出。把图片改为按需读取后，重开不必再搬运整段图像历史。

### 12 月 27 日 · 为什么删掉自动补全？

回看此前七天，旧版记下 **6.7 万多次草稿事件**，做了 **62,697 次补全资格判断**。记录里有 59 次草稿建议，其中 19 次有实质内容。同期的 28 次主动讨论全部是自由提问，预设视角按钮一次也没用到。

草稿事件不等于按键数，生成建议也不等于用户看见或采纳。这里没有可计算的采纳率。我们据此删掉随打字触发的补全和预设视角，把“帮我想想”和“帮我说清楚”留作两种主动操作。

同一天还撤掉了自建的代码检索工具和专用图片协议。现在用 Serena 查定义和引用，用只读文件工具按需读取长文本和图片。这项取舍看的是现成工具能否覆盖核查需求，和草稿建议的使用次数无关。

<a name="evaluation"></a>

## 哪些“好结果”经不起复测？

### 输入少了 74.3%，这次却没更快

取一段包含 71 次工具调用的真实工程会话，两次都问“回退修复要和这次大改一起上线吗？”固定模型、推理设置和草稿审阅的其余输入，只改变是否附带工具调用流水。

| 保留工具流水 | 去掉工具流水 |
| --- | --- |
| 44,962 个字符 | 11,558 个字符 |
| 15.2 秒 | 15.5 秒 |

两次都建议把修复和大改分开。于是保留了更短的输入，让草稿审阅从用户的意图出发。**只有一组对照**，不能推出所有任务都不损失质量。计时也只覆盖模型调用，不含发现草稿、启动服务和浮窗显示。0.3 秒的差距同样不足以证明稳定变慢。

### 本仓的一次真实漏验

有一项并发测试要检查初始化失败后，三次同时重试是否只启动一个进程。测试替换了启动过程，却仍然在真实电脑上找工具。开发机安装过依赖，测试能跑。换到干净的 Windows 环境，连并发断言都没走到。

[修复只加了两行](https://github.com/feng46430-cloud/SecondLook/commit/71e4401174c43f783e255363657f33e0a1025679)，把两项工具查找也换成固定返回值，保留全部并发断言。这次修复验证了重试逻辑。真实工具能否启动、关闭后是否退出，还得靠[独立的生命周期测试](tests/test_channels.py)回答。

### 五个曾经误导我们的结论

1. **“新线程只用 83 个 token，缓存命中 99.3%。”** 旧记录用最后一步的读数覆盖了整轮输入。改算累计值的逐轮差，才看见当时新开线程约需 6,000–12,000 个输入 token。
2. **“空跑一次只花 4.15 毫秒。”** 只计函数内部，漏了两次进程启动。从外部调用到返回，中位耗时是 114.8 毫秒，按当时两天的调用量估算，累计等待约 6.4 分钟。
3. **“两个客户端都叫输入量，可以直接相加。”** 当时一个客户端已扣除缓存读取，另一个仍把缓存算在输入里。先统一成未缓存输入、缓存读取和输出，再分别计费。
4. **“回放评分提高了 0.54 分。”** 重放过去的任务，却从今天的磁盘读了后来才修改的文件。这组结果作废。回放只能用当时可见的材料，还要检查评委是否看到了双方实际收到的完整输入。
5. **“几项优化相乘，综合省了上百倍。”** 启动时间、模型账单、代码量和返工次数没有共同分母。各算各的，只有在同一任务里量过前后差，才谈用户省了多少时间。

### 提醒有没有用，分三件事评

旧评法把“本来没问题，另想却开口了”一律算错。假设用户已决定保留旧接口，提醒“给旧调用方补个测试”和劝人“推倒整套方案”显然不是同一种代价。

- **纠偏。** 有没有指出具体遗漏？主 AI 随后查了哪条证据，改了哪个决定？
- **误导。** 有没有编造风险、否定已经确定的目标，或者把正确方案带偏？
- **打扰。** 一句有依据的备注，是否送错了人，或被升级成足以打断工作的警报？

发现问题只证明第一步。算净返工收益，还要比较没有提醒时会怎么走，扣掉阅读、复核、误报和等待的代价。这里没有把提醒条数换算成节省的工时。

### 做下一次实验时，先检查四个前提

- 不同模型的内部状态未必兼容。切换模型时，不能把上一模型的缓存命中率直接带进预算。
- 文件名和正则命中可以触发查证。只凭一个路径，分不清它是示例、已废弃的代码，还是正在执行的分支。
- 执行时还看不到最终交付承诺。想检查“全部验证通过”有没有依据，就要保留交卷检查。
- 需要跨轮因果、缓存又比重新输入便宜时，每轮从头开始会反复支付历史输入成本。是否延长会话，还要一起看质量和过期信息。

<a name="modes"></a>

<a name="哪些话给你哪些话给主-ai"></a>

## 五种模式，谁看什么？

<img src="docs/audience.svg" width="560" alt="思路建议、理清原话和独立讨论面向用户。执行与交卷检查的提醒在启用步间提醒后递送给主 AI。">

**给主 AI 的两种检查**可按需用 Serena 查定义和引用，用只读文件工具核对允许范围内的材料。只读 Git 历史查询可以选装。默认安装只开浮窗。[启用步间提醒](#hooks)后，如果主 AI 已停手，交卷提醒要等下一次符合条件的执行步骤。另想不会替它改代码或强制它重做。

| 检查的时机 | 核查内容 |
| --- | --- |
| 执行期盯梢 | 看正在发生的改动和工具结果，找漏改的调用方 |
| 停手交卷 | 对照原始要求、最终答复和验证结果，查承诺是否成立 |

**给你的三种帮助**都在浮窗里。思路建议和语义润色都不带工具流水。后台检查的意见不会作为草稿建议显示。你可以对着同一段工程上下文另开讨论，问题不会直接发进主对话。

| 浮窗功能 | 输入范围和操作 |
| --- | --- |
| 思路建议 | 按 `Ctrl+Alt+K` 找草稿里的遗漏，点选才追加 |
| 语义润色 | 点 **理清原话**，结合项目目标和最近一轮对话，追加完整改写 |
| 独立讨论 | 点光丝独立提问，可结合会话进展追问，保留自己的讨论历史 |

点下建议时，如果卡片文字已经更新，另想会拒绝追加旧版本。可对照[草稿操作测试](ui/tests/draft.cjs)与[版本检查](tests/test_companion.py)。

[输入如何筛选](core/surge_compiler.py) · [草稿与润色测试](tests/test_surge_context.py) · [浮窗显示范围测试](ui/tests/audience.cjs)

**什么时候值得装？** 如果你只想在提交前审查代码，可以先用现有工具，例如 Claude Code 的 [Codex 插件](https://github.com/openai/codex-plugin-cc)。另想适合长任务中需要独立核查、经常切换窗口或回退重做的人。它需要桌面程序和只读工具，后台观察也消耗模型额度。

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

1. 切回 Codex 或 AGY 中已有对话的窗口。在输入框写一句话，先别发送。可以试试“统一账号配置的读取入口，旧调用方先别动”。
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

`SECONDLOOK_PYTHON`<br>运行 `core/companion.py` 的 Python 可执行文件路径。

`SECONDLOOK_UI_DIR`<br>含 `index.html` 的前端目录。默认使用程序旁的 `ui`。

`SECONDLOOK_CORE_DIR`<br>含 `companion.py` 的后端目录。默认使用程序旁的 `core`。

`SECONDLOOK_CONTEXT_DIR`<br>本地扩展上下文目录。默认读取 `%LocalAppData%\SecondLook\context.d\*.md`。

`SECONDLOOK_AGY_CLI_PATH`<br>指向 `agy.exe` 的绝对路径。

`CODEX_APP_RUNTIME_CLI_PATH`<br>指向 `codex.exe` 的绝对路径。

`SECONDLOOK_CODEX_PROFILE`<br>用户主目录下的 Codex 配置目录名。默认是 `.codex`，也支持 `.codex-` 加字母、数字、下划线或连字符。

`SECONDLOOK_AGY_MODELS_CACHE`<br>AGY 模型列表的缓存文件路径。默认是 `%LocalAppData%\SecondLook\agy_models_cache.json`。

`SECONDLOOK_LOG_LEVEL`<br>本地 JSONL 日志级别，可取 `off`、`compact` 或 `full`。

</details>

<a name="privacy"></a>

## 隐私与安全

另想在本机识别会话，伴随通道只读。默认的模型请求走你自己的 Codex 或 AGY 客户端，另想不设收集使用数据的服务器，也不中转模型请求。上文的遥测数字来自开发者对自己电脑上本地日志的统计。自定义端点在配置时会收到模型列表查询。只有你显式配置端点并为它分配任务后，相应的任务内容才会发往该端点。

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
