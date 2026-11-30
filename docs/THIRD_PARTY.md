# 素材和第三方组件

- 参评版的桌宠、头像和移动图标是本次从几何图形绘制的默认素材。
- Python 依赖见 [requirements.txt](../app/requirements.txt)，Web 与移动端依赖以各自的 package-lock.json 为准。
- 可选语音与离线推理组件的下载地址和校验配置见 [组件清单](../assets/desktop-components.json)。权重和运行库由使用者自行准备，使用时以对应上游版本的许可为准。
- 安装包依赖另行准备的 FFmpeg、uv 和打包工具。Android 原生构建需要另行准备 sherpa-onnx AAR 与 llama.cpp 源码。发布二进制时应按实际构建组件补齐第三方声明及对应发行材料。
- Gradle 8.14.3 Wrapper 采用经官方哈希核对的原始 JAR，许可与声明见 [Gradle 许可](../mobile_native/android/gradle/wrapper/GRADLE-LICENSE.txt)。
- 豆包实时语音使用独立的 Seeduplex 适配器。参评版通过 JARVIS_DUPLEX_DEMO 指定使用者自行取得的兼容版本。
- Jarvis 项目自身的发行许可证待项目负责人确定。
