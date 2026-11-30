# 贾维斯 工程规则

## 项目地图

整理研究资料、追加优化方案或验收项时，优先更新[公开版 PRD](PRD.md)。用户明确要求单独成文时按其指定交付。

- 桌面入口 **jarvis.py**，悬浮球 **floating_ball.py**，数据和项目任务 **core.py**。
- 收音和播报 **live_audio.py**、**assets/audio.html**、**voice.py**、**clone_speech.py**、**pcm_player.py**。
- 桌面观察和执行 **desktop.py**、**screen_steps.py**、**origin_control.py**。
- 手机 **mobile/**、**mobile_native/**、**mobile_server.py**、**mobile_auth.py**、**mobile_sync.py**。

音频链路、声纹门槛、加密样本、凭据和现用设备设置须按明确需求单独确认。保持手机配对和 Android 签名。项目操作与发布审批分别处理。界面参照 [UI 规范](UI_STANDARD.md)。

语音 Python 静态检查用项目虚拟环境执行 **.venv/Scripts/python.exe -m py_compile app/voice.py app/live_audio.py app/clone_speech.py**。手机 JS 局部检查用 **node --check mobile/app.js**。检查 Origin 时使用只读动作或临时工程。

交互、语音和错误文案的约定见本仓库的 [UI 规范](UI_STANDARD.md)。

## 检查与交付

- 改哪块跑哪块的局部检查。只在改动界面或浏览器交互时跑对应 UI 冒烟。
- 用现有的可传参入口做调试。长任务放后台记录进度，保持前台窗口和现用实例可用。
- 局部改动不重复跑全量测试或全量训练。交付时需要全量回归，先说明原因与预计耗时，等用户确认，再跑一次。
- 业务代码、自检脚本和归档移动按当前任务的授权分开处理。除非明确要求，不新增测试类。
- 数据、模型、原始音频、日志与凭据不上 Git。用户可见日志和错误优先中文，保留库原有技术术语。记录实际检查命令和结果，区分静态检查与实机验证。

## 编码样板

写或审 Jarvis 代码，先读[编码样板与规则](编码样板与规则.md)里与本次改动相关的条目。用户认可的样板、反例和真实回归都在该文档增量维护。

桌面操作返修先查编码样板。用 `.venv/Scripts/python.exe -X utf8 app/monitor.py --desktop-receipts SW` 只读查询最近回执。
