# 构建与验收

普通用户只需要 Windows x64 发布包。以下步骤供维护者使用。

## 克隆后安装

在仓库根目录运行 `.\Install.ps1`。默认按 release.json 里的版本和 SHA-256 从 origin 所在 GitHub 仓库下载固定版本的公开 Release，不需要令牌。SSH 克隆也使用 HTTPS 下载。下载失败时停止，不自动安装工具链或切换版本。私有仓库或离线安装可用 `-Archive` 指向已取得的同版本 Windows ZIP。

如果只有源码，且已安装下方工具，可在 PowerShell 7 运行 `.\Install.ps1 -FromSource`。此方式执行本地源码，按构建脚本获取依赖，安装本机生成的包。构建产物与预编译的发布包指纹不同，仅对可信源码使用。附加 `-CheckOnly` 可构建和自检，跳过安装。

## 从源码构建

Windows 11 x64，PowerShell 7，.NET 10 SDK 和带 .NET Framework 4.8 Tools 的 Windows SDK。测试使用 SDK 10.0.403。源码解压到较短的路径，例如用户目录下的 SecondLook。构建不需要登录平台。

```powershell
.\tools\build.ps1
.\tools\package.ps1
```

构建脚本从 NuGet 获取 .NET 运行包，从 [Python 官方发布页](https://www.python.org/downloads/release/python-31411/) 对应地址获取嵌入版并验证 SHA-256。也可预置原始压缩包到 local/cache/python.zip。首次构建需要系统的 UIAutomationCore 类型库及 x64 TlbImp.exe，由项目生成本机互操作程序集。缺少该工具时检查 Windows SDK 的 NETFX 4.8 Tools 组件。构建输出、临时文件和缓存都在 local 下。单独 dotnet build 仅编译窗口，不会组装引擎。

打包脚本只选取清单中的文件。local/dist 中含 Windows ZIP、源码 ZIP、哈希清单、新版 release.json、README 和可复制的 AI 安装说明。README 内的指纹绑定特定二进制包。重新构建后要将产物中的 release.json 和 README 一起更新到待发布的源码。发布时给同一份源码打 v1.0.0-rc.1 标签，给对应的公开 Release 添加 SecondLook-v1.0.0-rc.1-win-x64.zip 附件。仅有源码标签时默认安装无法取得程序。构建时间和本机工具差异可能改变指纹。脚本不创建远端仓库，也不上传文件。

## 验收

用 `pwsh -NoProfile -File .\tests\test_install.ps1 -Archive "Windows ZIP 完整路径"` 验证仓库入口。该测试以本地文件模拟下载，检查地址、损坏包、缺失附件和非 GitHub 来源，不联网或安装。

- 从 Windows ZIP 完整解压，运行 `.\Install.ps1 -CheckOnly`。结果中 engine 应为 true。codexCLI 只表示命令行路径检测，桌面程序还会查找正在运行的 Codex。
- 在源码目录用 Python 3.11 或更新版本运行 `python -B -m unittest discover -s tests`。也可用解压包里的 engine/python/python.exe 加 `-I -B -X utf8 -m unittest discover -s tests` 测试该包的引擎。
- 在专用 Windows 测试环境用空用户配置和带中文空格的目录验证安装、重复安装、首次拒绝和两种授权、重启、托盘暂停恢复、撤销授权、卸载。破坏副本内的引擎文件后再次检查，必须拒绝。
- 用虚构草稿验证唯一对话识别和模型匹配。没有获准回答时只显示独立版。有前文时检查独立、对照、复制、采纳和撤回。切换会话或修改草稿后不应写回旧建议。检查模型不可用和无 CLI 的提示。在线测试会消耗平台额度。
- 对于公开分发，另行核实首次下载后的系统信任提示、目标机器兼容性、账号权限及第三方许可。请勿附个人数据。新功能请补离线测试，并避免引入新的内容发送渠道。
