# 构建与验收

## 构建主分支

使用 Windows 11 x64、PowerShell 7、.NET 10 SDK、Windows SDK 的 NETFX 4.8 Tools（含 x64 TlbImp.exe）和 .NET Framework 4.8 目标包（含 System.Speech.dll）。从较短的可信路径运行。构建使用 NuGet 的 .NET 运行时 10.0.16 和 python.org 的 Python 3.14.11 x64 嵌入版，后者校验脚本固定的 SHA-256。无需平台账号即可构建和自检。

```powershell
.\Install.ps1 -CheckOnly
```

仓库根目录的 `Install.ps1` 默认从源码构建，兼容 `-FromSource`。加 `-CheckOnly` 会在 `local/dist` 生成 Windows ZIP，校验解压后的清单并运行内置引擎自检，跳过安装和启动。改为 `-NoStart` 可安装到当前用户并创建开始菜单快捷方式。包内的 `Install.ps1` 来自 `tools/Install.ps1`，仅管理该目录中的成品。

## 本地验证

单元测试使用 Python 3.14 标准库。以下命令在仓库根目录逐项执行，任一步失败都应先查明原因。

```powershell
python -B -X utf8 tools/verify.py
python -B -X utf8 -m unittest discover -s tests -p 'test_*.py'
.\Install.ps1 -CheckOnly
.\tests\test_install.ps1 -Archive .\local\dist\SecondLook-v1.0.0-rc.2-win-x64.zip
.\tools\package.ps1
```

安装测试在临时用户目录验证缺失和错误哈希、只检查、重复安装、卸载及保留设置，不启动应用或模型。打包脚本从明确的源文件清单生成源码包和校验值，只在输出副本内写匹配 Windows ZIP 的哈希。主分支不绑定二进制包，只有带有可信固定哈希的源码副本才支持 `-Archive`。请勿将本机打包结果当作官方签名。

发布前还应在独立桌面和虚构对话中手工核对首次授权、仅手动、暂停、撤销、同名拒绝、独立回答与对照、复制和撤销。自动测试不能验证平台权限、真实输出价值、语音设备或客户端更新后的界面兼容性。

## 可选流式语音开发

默认包含基于 Windows System.Speech 的本机识别进程。开发者可在完成基础构建后单独运行 `.\BuildVoiceStream.ps1`。它使用本机 NuGet 缓存中 sherpa-onnx 1.13.8 及 win-x64 运行库、NAudio.Core 和 NAudio.WinMM 2.2.1，以及 `local/zip-zh` 中与脚本哈希匹配的四个中文模型文件。自行核对来源与许可。没有这些文件时跳过此扩展即可。

脚本仅构建并自检。测试时将 `local/stream-build` 复制到一份独立的便携目录，与同次构建的 `SecondLook.Voice.exe` 并列，文件夹改名为 `voice-zh`。安装脚本会拒绝清单以外的文件，请勿改动托管的安装目录。扩展的 ready 标记用于判定基础版本兼容，不能证明代码来源。
