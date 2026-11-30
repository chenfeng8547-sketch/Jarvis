# Windows 和附加入口

## Windows

源码启动见 [README](../README.md)。公开版默认使用程序旁的 data。可用 JARVIS_DATA_DIR 指定新目录。安装版查找的 Windows 注册表名为 HKCU\Software\JarvisPublic，Windows 凭据名为 JarvisPublic。

运行面板可选。从 web 目录运行 npm ci 和 npm run build 后，运行主程序或执行以下命令。

~~~powershell
.\scripts\start-monitor.ps1 -OpenBrowser
~~~

面板仅在本机监听 http://127.0.0.1:13107/jarvis。它显示功能状态、耗时和执行结果。

如需自行打包，先在项目虚拟环境安装 PyInstaller 和 uv，并准备具备相应许可的 FFmpeg Windows 构建及其 LICENSE.txt。用 .NET Framework 编译器的 Windows x64 环境执行 scripts/build-desktop.ps1，传入 -FFmpegRoot 指定解包目录。公开候选版的安装包构建待验证。

## 手机

主界面「设置 → 手机」可以开启网页访问并配对。实际地址由设置窗口显示。Android 浏览器通过 USB 调试连接时可用 adb reverse tcp:18765 tcp:18765，再在手机打开 http://127.0.0.1:18765。

mobile_native 提供 Capacitor、Android 与 JNI 源码，包名 org.jarvisassistant.app。原生构建需自行准备 JDK、Android SDK、Gradle 8.14.3、配置中指定的 NDK 和 CMake。有头文件与源代码的兼容 llama.cpp 放到 android/app/src/main/cpp/llama.cpp，匹配 JNI 调用的 sherpa-onnx Android AAR 放到 android/app/libs/sherpa-onnx-2.0.2.aar。用自己的 Android SDK 路径配置 local.properties。

在 mobile_native 运行 npm ci 和 npx cap sync android。从 android 运行 gradlew.bat assembleDebug。Capacitor 配置会从同级 mobile 目录同步网页资源。使用带签名的发布或 USB 更新时，另行配置自己的签名。上述步骤在参评版待完整构建与手机实测。

## 可选本机服务

- **OpenClaw 桌面后备**。配置兼容 `computer.act` 的 Windows 节点及本机 Gateway。将 OpenClaw 安装到独立目录下的 `node_modules/openclaw`，同目录下的 `state/openclaw.json` 保存自己的 Gateway 配置。将 `JARVIS_OPENCLAW_HOME` 设为此独立目录，在 PATH 中提供 Node.js。Gateway 限定环回端口 `18792`，节点名默认 `Jarvis Desktop`，可通过 `JARVIS_OPENCLAW_NODE` 设置。核对节点已配对后，可以说「用 OpenClaw 查看当前窗口」。菜单点击仅在唯一匹配且窗口仍在前台时提交。
- **本机股票预警**。接入同机 `127.0.0.1:8001` 的 `GET /api/risk/alerts` 时，可以查询预警名单和原因。详情页交给同机 `127.0.0.1:3000` 上配套的网页服务。
- **语音和风格**。先用设置里的「本机组件」配置语音模型和本地推理。通用音色可直接合成，个人音色由使用者自行录入或导入授权素材。用 `scripts/train-personal-style.py --help` 查看可选的风格训练入口。
- **工具代理**。`app/translate_proxy.py` 是本机请求转换入口，默认端口 `18767`。使用 `--help` 查看上游设置。
