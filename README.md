# 另想 SecondLook

在你发送前，帮你看看问题里有没有无意间加上的限制。想再多走一步，点「另想一下」，它会先给出独立思路，再与获准查看的 AI 回答对照。你始终决定要不要采纳和发送。

**Windows 11 x64 · Codex 桌面端 · v1.0.0-rc.1 · MIT**

![另想举例，长视频不方便逐本比较时，试试给封面编号](docs/brief.png)

## 复制给你的 AI 安装

把可信的 GitHub 仓库链接或 Windows 发布包交给能操作本机的 AI，复制下面这段。使用发布包时无需安装 Python、.NET 或开发工具。首次授权由你选择。

```text
请在这台 Windows x64 电脑安装另想 SecondLook v1.0.0-rc.1 并启动，停在首次授权页。只使用我提供的可信仓库链接或发布包，不搜索同名项目。

有仓库链接和 Git 时，用 git clone --depth 1 --branch v1.0.0-rc.1 把该仓库克隆到新的短路径。进入仓库，核对 release.json 的版本及下方 SHA-256，检查根目录 Install.ps1 后用 PowerShell 执行 .\Install.ps1。它会从同一仓库的 Release 下载并校验 Windows 包。若我已提供 ZIP，给脚本加 -Archive 并传入 ZIP 的完整路径。

没装 Git 或没有仓库链接时，用已有发布包，或从我给的仓库的 v1.0.0-rc.1 Release 取得 SecondLook-v1.0.0-rc.1-win-x64.zip。整个 ZIP 的 SHA-256 必须为 E41E641F6DA8045292D70715D09CEA87DEEC9293C77F24E759A98C15EED7CAA9。校验通过后完整解压，检查并执行其中 SecondLook\Install.ps1。若系统不允许脚本，保留安全策略，直接使用已验证的便携版 SecondLook.exe。

若版本、来源、校验不符或缺少发布包，立即停下并告诉我原因。不提权、不强退旧版、不代替我授权或发送草稿、不读取聊天与凭据、不上传文件。请报告安装位置、启动状态及还需我亲自做的一步。
```

### 已装 Git 的用户

在 PowerShell 中运行下列命令。需要仓库已经有对应的标签和 Windows Release 附件。

```powershell
$repo = Read-Host "粘贴可信的 GitHub 仓库链接"
git clone --depth 1 --branch v1.0.0-rc.1 -- $repo SecondLook
if ($LASTEXITCODE -ne 0) { throw "克隆失败，请检查链接、标签和目标目录" }
Set-Location -LiteralPath .\SecondLook
.\Install.ps1
```

仓库根目录的安装入口支持 HTTPS 和 SSH 形式的 GitHub 地址，下载使用公开 HTTPS。可用 `-CheckOnly` 只验证，或用 `-NoStart` 安装后暂不启动。已有 Windows ZIP 时可执行 `.\Install.ps1 -Archive "压缩包完整路径"`，无须联网。若只有源码，已具备开发环境的用户可按 [构建说明](BUILD.md) 使用 `-FromSource`。仓库里的 `tools\Install.ps1` 供打包使用。

如果 AI 只能聊天，完整解压 `SecondLook-v1.0.0-rc.1-win-x64.zip`，双击其中的 **SecondLook.exe**。便携模式不用执行脚本。不要只复制 exe，也不要在压缩包内运行。此候选包没有代码签名，请从可信渠道取得，核对上方哈希。系统阻止运行时请遵守设备的安全策略。

## 第一次体验

1. 打开已登录的 Codex 桌面端，在本地项目中进入有唯一标题的对话，展开侧栏。
2. 启动另想，选「仅手动」试用，或选「开启实时建议」让它在停笔时复核。日常无须选择策略。
3. 在输入框写下「我有四十本闲书想借给邻居，打算逐本拍成一部长视频方便他们挑。帮我安排一下拍摄顺序。」保留草稿，点右侧入口的「另想一下」。例如，另想可能会提醒你，编号封面墙更方便邻居回头比较。
4. 想看两种回答的区别，在高级复核里勾选近期问答，或开启实时前文。没有获准的回答时只生成独立版。你可以复制、采纳或关闭。自动模式没有关键建议时保持安静。

<details><summary>查看首次启动和建议卡示例</summary>

![首次启动和数据授权](docs/welcome.png)

![建议展开和采纳示例](docs/full.png)

</details>

## 隐私和费用

复核会把未发送的草稿、偏好和你允许的前文交给当前平台的云端模型，使用你的账号额度。它不提供免费模型。自动复核、附前文、边写边预判和答后建议可分别控制。禁止外发的工作请先退出另想。请先读 [隐私说明](PRIVACY.md)。

## 支持范围与排查

- 主路径是 Windows 商店版 Codex、可用的官方 Codex CLI、OpenAI 平台模型、本地项目会话。依赖桌面界面与本地会话索引，平台升级可能影响识别。网页、远程工作区、其他模型提供商及 macOS、Linux、ARM64 暂不列为支持环境。
- 找不到 CLI 时，先打开最新版 Codex 桌面端，再重开另想。程序尝试使用桌面端自带的 CLI 或已有的 codex.exe。检测到文件不等于已有登录与模型权限。请在原平台处理登录、额度和权限，勿把密钥发给安装助手。
- 没有右侧入口时，检查是否已暂停、是否在受支持的输入框中。标题重复时改成不同名称。按 Ctrl + Alt + J 或右键系统托盘打开高级复核。仍失败时在完整解压目录执行 `.\Install.ps1 -CheckOnly`，只检查本地文件和引擎。
- AGY 是默认关闭的实验功能，需要兼容的 Antigravity 桌面端、AGY CLI 和本地记录。随包提供只读限制，平台可能保存历史。此候选版没有完成 AGY 在线验收。无法确认平台或模型时停止，不自动转投其他模型。
- 按托盘「暂停」临时停用，选「撤销授权并退出」可重新选择首次设置。

## 升级与移除

安装脚本只写当前用户的 `%LOCALAPPDATA%\Programs\SecondLook\1.0.0-rc.1` 和开始菜单，重复执行先验证已有文件。升级前从托盘退出旧版，校验新包后再安装。若要回退，退出新版后打开保留的旧版。

通过 Git 或发布包脚本安装的用户，请先从托盘退出，然后在 PowerShell 中执行以下命令。安装完成后可移走克隆目录，卸载时无需重新下载。

```powershell
& "$env:LOCALAPPDATA\Programs\SecondLook\1.0.0-rc.1\Install.ps1" -Remove
```

便携版直接删除解压文件夹。两种方式都保留本机偏好。需要清空时另行删除 `%LOCALAPPDATA%\SecondLook.Community`。此操作不会清除平台侧数据。

## 开发与贡献

参见 [构建和验收](BUILD.md)、[安全反馈](SECURITY.md)、[MIT 许可](LICENSE) 与 [第三方声明](THIRD_PARTY_NOTICES.md)。本项目独立开发。
