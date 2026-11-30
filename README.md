# Jarvis

Jarvis 是一个面向 Windows 的个人桌面助理。可以在同一个窗口聊天、打开应用和定位界面里的文件。你也可以用麦克风发出指令，或把项目目录登记为只读评审对象。

## 从源码启动

在 Windows 11 x64 的 PowerShell 中进入源码目录。建议使用 Python 3.14 x64。

~~~powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r app/requirements.txt
.\.venv\Scripts\python.exe .\app\jarvis.py
~~~

如果安装 Qt 时遇到 Windows 路径长度错误，把源码或虚拟环境放到靠近盘符的短目录再安装。

主窗口打开后输入「打开计算器」，按回车。Windows 应显示计算器，Jarvis 显示执行结果。这条指令可以在未配置对话模型、未下载语音模型时使用。关闭聊天面板后，双击桌宠可以重新打开。退出程序请使用托盘菜单。

| 想体验 | 怎么开始 |
|---|---|
| 聊天 | 从「⋯ → 配置对话模型」填写自己的模型接口与凭据，或用「本机组件」准备离线模型和 llama-server。 |
| 语音 | 从设置打开「本机组件」，准备识别和播报组件。使用个人音色唤醒需要先录入声纹。豆包实时语音还需有权使用兼容的 Seeduplex 适配器，将 JARVIS_DUPLEX_DEMO 指向包含 server.py 的目录，再配置自己的凭据。 |
| 桌面操作 | 可以直接输入「打开 SolidWorks」。出现文件打开窗口后，可以按可见目录名、文件名或行号继续。Origin、SolidWorks 和微信需要自行安装。 |
| 手机和运行面板 | 手机通过设置中的「手机」入口配对。运行面板及 Android 源码准备步骤见 [Windows 和附加入口](docs/WINDOWS_DESKTOP.md)。 |

源码首次运行会在目录内创建 data。可以在启动前设定 JARVIS_DATA_DIR 使用其他本地路径。API 密钥由系统凭据管理器保存，公开版使用独立的 JarvisPublic 项。语音识别、本地模型和桌面操作能在相应资源就绪后离线运行。使用云端对话或语音时，本轮请求会发往所选服务商。

## 更多功能

- Origin 和 SolidWorks 支持当前打开框内的文件续操作，以及按文件名查找、返回上一个目录和打开选中的项目文件。[桌面管家](docs/桌面管家使用说明.md)
- 插件接入支持本机 HTTP、局域网 HTTPS、MCP 和自己部署的公网 API Keys 管理页。[插件接入](docs/插件接入.md)
- OpenClaw 桌面后备、语音适配器、离线组件和手机版构建说明见 [Windows 和附加入口](docs/WINDOWS_DESKTOP.md)。

产品范围、评委可试场景及当前验证状态见 [公开 PRD](docs/PRD.md)。组件来源与分发状态见 [第三方组件说明](docs/THIRD_PARTY.md)。
