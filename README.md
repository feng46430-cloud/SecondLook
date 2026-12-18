# 另想 SecondLook

在你发送前，帮你看看问题里有没有无意间加上的限制。想再多走一步，点「另想一下」，它会先给出独立思路，再与获准查看的 AI 回答对照。你始终决定要不要采纳和发送。

**Windows 11 x64 · Codex 桌面端 · v1.0.0-rc.2 · MIT**

![另想举例，长视频不方便逐本比较时，试试给封面编号](docs/brief.png)

[![验证](https://github.com/feng46430-cloud/SecondLook/actions/workflows/verify.yml/badge.svg)](https://github.com/feng46430-cloud/SecondLook/actions/workflows/verify.yml)

当前主分支是 **v1.0.0-rc.2 源码候选版**。新增自动评分表、细分跳过原因、答后核查和可选本机中文听写。主分支从源码构建。只想下载现成 Windows 包时，可使用[上一版 RC1](https://github.com/feng46430-cloud/SecondLook/releases/tag/v1.0.0-rc.1)，它不包含这些改进。

## 复制给你的 AI 安装

适用于可以操作本机的 AI。请先准备好 Git、PowerShell 7、.NET 10 SDK、Windows SDK 中的 NETFX 4.8 Tools 和 .NET Framework 4.8 目标包。构建会从 NuGet 和 python.org 获取依赖，安装后无需单独配置 Python。首次授权由你选择。

```text
请在这台 Windows 11 x64 电脑安装另想 SecondLook v1.0.0-rc.2。只使用官方仓库 https://github.com/feng46430-cloud/SecondLook.git。在新的短路径中执行 git clone --depth 1 --branch main -- https://github.com/feng46430-cloud/SecondLook.git SecondLook，成功后进入 SecondLook。不要覆盖已有目录。

检查 release.json 版本、BUILD.md、根目录 Install.ps1 和 tools 中的构建与安装脚本。检查 PowerShell 7、.NET 10 SDK、NETFX 4.8 Tools 和 .NET Framework 4.8 目标包。版本一致且环境齐备时运行 pwsh -NoProfile -File .\Install.ps1 从源码构建并安装。检查内置引擎自检结果和开始菜单快捷方式。首次授权请留给我本人。已有配置或正在运行旧版时加 -NoStart，仅安装，不代我启动。

来源、版本、校验不符或缺少依赖时请停止并报告具体原因。不要换装旧版，不提权，不修改安全策略，不强退旧版，不代替我授权、访问对话、使用麦克风或上传文件。请报告安装位置、启动状态和下一步。
```

### 自己从 Git 安装

在 PowerShell 7 的空目录运行下列命令。安装位置和卸载步骤见下方。

```powershell
git clone --depth 1 --branch main -- https://github.com/feng46430-cloud/SecondLook.git SecondLook
if ($LASTEXITCODE -ne 0) { throw "克隆失败，请检查链接和目标目录" }
Set-Location -LiteralPath .\SecondLook
.\Install.ps1
```

可加 `-CheckOnly` 构建并自检，或加 `-NoStart` 安装后暂不启动。请使用仓库根目录的安装入口。构建会在 `local/dist` 生成未签名的便携包。需要便携使用时完整解压，双击其中的 **SecondLook.exe**。遵守设备的安全策略，勿单独复制 exe。

## 第一次体验

1. 打开已登录的 Codex 桌面端，在本地项目中进入有唯一标题的对话，展开侧栏。
2. 启动另想，选「仅手动」试用，或选「开启实时建议」让它在停笔时复核。日常无须选择策略。
3. 在输入框写下「我有四十本闲书想借给邻居，打算逐本拍成一部长视频方便他们挑。帮我安排一下拍摄顺序。」保留草稿，点右侧入口的「另想一下」。例如，另想可能会提醒你，编号封面墙更方便邻居回头比较。
4. 想看两种回答的区别，在高级复核里勾选近期问答，或开启实时前文。没有获准的回答时只生成独立版。你可以复制、采纳或关闭。自动模式没有关键建议时保持安静。

<details><summary>查看首次启动和建议卡示例（RC1 截图）</summary>

![首次启动和数据授权](docs/welcome.png)

![建议展开和采纳示例](docs/full.png)

</details>

## 了解实际效果

- 右键托盘打开「自动评分表」，可区分生成、展示、复制、补入、撤回和明确评价。遇到「自动已跳过」先看原因。分数只说明可观察的过程，不能说明建议一定有用。详见[评分标准](SCORING.md)。
- 「说话中给想法」默认关闭。可在托盘单独开启，需开启实时建议并允许自动展开。跟随前台 Codex 听写时会同时使用默认麦克风，需要系统支持本机中文识别。普通文字复核无需麦克风。

## 隐私和费用

复核会把未发送的草稿、偏好和你允许的前文交给当前平台的云端模型，使用你的账号额度。它不提供免费模型。自动复核、附前文、边写边预判和答后建议可分别控制。禁止外发的工作请先退出另想。请先读 [隐私说明](PRIVACY.md)。

## 支持范围与排查

- 主路径是 Windows 商店版 Codex、可用的官方 Codex CLI、OpenAI 平台模型、本地项目会话。依赖桌面界面与本地会话索引，平台升级可能影响识别。网页、远程工作区、其他模型提供商及 macOS、Linux、ARM64 暂不列为支持环境。
- 找不到 CLI 时，先打开最新版 Codex 桌面端，再重开另想。程序尝试使用桌面端自带的 CLI 或已有的 codex.exe。检测到文件不等于已有登录与模型权限。请在原平台处理登录、额度和权限，勿把密钥发给安装助手。
- 没有右侧入口时，检查是否已暂停、是否在受支持的输入框中。标题重复时改成不同名称。按 Ctrl + Alt + J 或右键系统托盘打开高级复核。仍失败时在完整解压目录执行 `.\Install.ps1 -CheckOnly`，只检查本地文件和引擎。
- AGY 是默认关闭的实验功能，需要兼容的 Antigravity 桌面端、AGY CLI 和本地记录。随包提供只读限制，平台可能保存历史。此候选版没有完成 AGY 在线验收。无法确认平台或模型时停止，不自动转投其他模型。
- 按托盘「暂停」临时停用，选「撤销授权并退出」可重新选择首次设置。

## 升级与移除

安装脚本只写当前用户的 `%LOCALAPPDATA%\Programs\SecondLook\1.0.0-rc.2` 和开始菜单，重复执行先验证已有文件。升级前从托盘退出旧版。同版本已有文件与新构建不一致时会停止，请先用下方命令移除旧构建。若要回退，退出新版后打开保留的旧版。

通过 Git 或发布包脚本安装的用户，请先从托盘退出，然后在 PowerShell 中执行以下命令。安装完成后可移走克隆目录，卸载时无需重新下载。

```powershell
& "$env:LOCALAPPDATA\Programs\SecondLook\1.0.0-rc.2\Install.ps1" -Remove
```

便携版直接删除解压文件夹。两种方式都保留本机偏好。需要清空时另行删除 `%LOCALAPPDATA%\SecondLook.Community`。此操作不会清除平台侧数据。

## 开发与贡献

参见 [构建和验收](BUILD.md)、[安全反馈](SECURITY.md)、[MIT 许可](LICENSE) 与 [第三方声明](THIRD_PARTY_NOTICES.md)。本项目独立开发。
