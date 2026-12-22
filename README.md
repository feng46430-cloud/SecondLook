# SecondLook（另想）

面向 Windows 10/11 的本地只读 AI 伴随浮窗：在你与 Codex 或 Antigravity（AGY）协作时，实时观察对话进展、在关键节点给出独立核查意见、支持主动审阅草稿与自由讨论，并通过可选的本地 Hook 向主 AI 发送轻量化步间提醒。

## 核心特性

- **纯本地只读伴随**：不修改代码、不接管主会话、不上传任何内容到第三方服务；所有观察、讨论与草稿审阅均通过独立隔离通道运行。
- **按平台分桶与任务路由配置**：不写死模型列表。Codex 从本机 `~/.codex*/models_cache.json` 自动读取；AGY 通过运行时 `session/new` 自动探测并缓存到 `%LocalAppData%\SecondLook\agy_models_cache.json`。在后台托盘 **`任务路由配置…`** 独立窗口中，按 `AGY` / `Codex` 宿主平台分桶预制 4 类任务（执行期盯梢 / 停手交卷 / 审阅草稿 / 自由讨论），自家模型排前、同时支持按需跨平台选用；默认跟随主模型与主会话思考深度。
- **受众分层提醒**：执行期提醒为轻量大标题（可选通过步间 Hook 轻拍主 AI），停手交卷把关、主动审草稿与讨论为完整卡片并附带可直接追加到草稿的润色话术。
- **主动审草稿与安全写入**：通过托盘菜单或全局快捷键 `Ctrl+Alt+K` 主动触发；采纳时自主换行补入、不改动原稿，并支持一键撤回。
- **中文输入法自然退场**：跨进程检测微软拼音与常见中文输入法组字状态，在打拼音/选字时自动让出点击区域并拦截误触发的写入/撤回/审稿。
- **零按钮简洁浮窗与穿透交互**：分层窗口仅在可见控件区域接收点击，其余区域穿透回底层软件；点击「✦ 另想 ·」展开/收起独立讨论，拖动光丝或 `Alt + 左键拖动` 可自由移动浮窗并记住位置。

## 环境要求

- Windows 10 / 11（x64）
- [.NET 10 SDK](https://dotnet.microsoft.com/download)
- Microsoft Edge WebView2 Runtime（Windows 11 默认自带）
- Python 3.11+（已在 `PATH` 中，或通过 `SECONDLOOK_PYTHON` 指定）
- 至少安装并登录 Codex 或 Antigravity（AGY）之一

## 快速开始

### 1. 编译与安装

```powershell
dotnet build SecondLook.v2.csproj -c Release
powershell -NoProfile -ExecutionPolicy Bypass -File scripts/install.ps1
```

如需卸载（默认保留用户配置 `options.v2.json` 与缓存）：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts/uninstall.ps1
```

### 2. 可选：启用步间轻拍 Hook

默认安装不会改动你的 AGY 或 Codex 全局配置。需要步间提醒时，可先预览再显式安装：

```powershell
python scripts/setup_hooks.py --dry-run
python scripts/setup_hooks.py --install
```

脚本仅维护独立条目（AGY `PreInvocation` 与 Codex `PostToolUse`，不挂 `Stop` 硬拦截），保留你原有的其他 Hook 不变；对 Codex 会调用原生 `hooks/list` **仅精确授信另想自己的 `PostToolUse` 条目**。随时可卸载：

```powershell
python scripts/setup_hooks.py --uninstall
```

### 3. 可选环境变量

| 变量 | 用途 |
| --- | --- |
| `SECONDLOOK_PYTHON` | 指定运行 `core/companion.py` 的 Python 可执行文件 |
| `SECONDLOOK_UI_DIR` | 指定前端静态目录（默认使用程序旁的 `ui/`） |
| `SECONDLOOK_CORE_DIR` | 指定后端脚本目录（默认使用程序旁的 `core/`） |
| `SECONDLOOK_AGY_EXE` | 自定义 Antigravity 客户端可执行文件路径 |
| `SECONDLOOK_CODEX_DIR` | 自定义 Codex 安装目录前缀 |
| `SECONDLOOK_AGY_MODELS_CACHE` | 自定义 AGY 运行时模型目录缓存路径 |
| `SECONDLOOK_LOG_LEVEL` | 本地 JSONL 日志级别：`off` / `compact` / `full` |

## 常用快捷键

- `Ctrl+Alt+L` / `Ctrl+Alt+J`：打开自由讨论面板
- `Ctrl+Alt+K`：主动审阅当前草稿
- `Alt + 左键拖动`：自由移动浮窗

## 运行测试

```powershell
# Python 核心单测
python -B -X utf8 -m unittest discover -s tests

# .NET Release 编译与宿主隔离自检
dotnet build SecondLook.v2.csproj -c Release
.\bin\Release\net10.0-windows\SecondLook.v2.exe --self-test --self-test-out selftest.json

# 前端无头浏览器回归（需先安装 Playwright）
npm install
npx playwright install chromium
npm run test:ui
npm run test:ui:ime
npm run test:ui:model
```

## 隐私与安全

详见 [SECURITY.md](SECURITY.md)。

## 目录结构

```text
core/       Python 只读伴随引擎、日志采集、通道封装、模型定位与轻拍队列
host/       C# (.NET 10 WPF + WebView2) 透明浮窗宿主、UIA 适配与 IME 检测
ui/         单页前端 ui/index.html 与 Playwright 回归脚本
tests/      Python 离线单元测试
scripts/    通用安装/卸载脚本与可选 Hook 配置工具
```

## 开源协议

[MIT](LICENSE)
