# 组件与再分发

另想自身的源码、界面和随附提示词适用根目录 LICENSE 的 MIT 许可。第三方组件保留各自的权利和条件。

- Windows x64 便携包内含 .NET Runtime 与 Windows Desktop Runtime 10.0.16。原始许可以及第三方声明见 licenses/dotnet.txt、licenses/desktop.txt 和 licenses/dotnet-third-party.txt。
- Python 3.14.11 使用 python.org 的 Windows x64 嵌入版，仅修改 python314._pth 以隔离模块搜索路径并加入上级引擎目录。原始许可、捆绑库及 Microsoft Distributable Code 条件见 engine/python/LICENSE.txt。使用和再分发其中的 Microsoft 组件时须遵守该文件所列条件，保留权利声明，仅用于 Microsoft 平台，不冒用 Microsoft 背书，不用于恶意、欺骗性或违法程序。
- 使用系统字体。Windows UI Automation 通过构建时生成的互操作绑定调用，系统 DLL 不包含在包内。
- Codex、Antigravity、AGY 及各自的 CLI 和服务由用户自行取得和登录，不随本项目分发。本项目独立开发，与这些平台无隶属关系。
- 可选流式识别扩展依赖 sherpa-onnx、ONNX Runtime、NAudio 和独立模型。默认包和源码均不提供这些库与模型。自行准备或分发时请分别核对许可和声明。
