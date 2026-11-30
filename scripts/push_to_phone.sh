#!/usr/bin/env bash
# 手机已开 USB 调试并连接后运行：装 APK + 推离线模型
set -e
cd "$(dirname "$0")/.."
export MSYS_NO_PATHCONV=1  # Git Bash 会把 /sdcard/... 改写成 C:/Program Files/Git/...

ADB="${ADB:-adb}"
"$ADB" version >/dev/null || { echo "请把 Android platform-tools 加入 PATH，或设置 ADB"; exit 1; }
APK="mobile_native/android/app/build/outputs/apk/release/app-release.apk"
DEST="/sdcard/Android/data/org.jarvisassistant.app/files/models"

"$ADB" devices | grep -q "device$" || { echo "没有检测到手机，请插线并允许 USB 调试"; exit 1; }

echo "1/4 安装 APK"
"$ADB" -d install -r "${1:-$APK}"
# 先启动一次，让 App 建出自己的外部私有目录
"$ADB" -d shell am start -n org.jarvisassistant.app/.MainActivity >/dev/null
sleep 4

echo "2/4 建目录"
"$ADB" -d shell mkdir -p "$DEST/sense-voice" "$DEST/kokoro"

echo "3/4 推送 SenseVoice + Kokoro"
"$ADB" -d push models/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17/model.int8.onnx "$DEST/sense-voice/"
"$ADB" -d push models/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17/tokens.txt "$DEST/sense-voice/"
"$ADB" -d push models/kokoro-int8-multi-lang-v1_0/model.int8.onnx "$DEST/kokoro/"
"$ADB" -d push models/kokoro-int8-multi-lang-v1_0/tokens.txt "$DEST/kokoro/"
"$ADB" -d push models/kokoro-int8-multi-lang-v1_0/voices.bin "$DEST/kokoro/"
"$ADB" -d push models/kokoro-int8-multi-lang-v1_0/lexicon-gb-en.txt "$DEST/kokoro/"
"$ADB" -d push models/kokoro-int8-multi-lang-v1_0/lexicon-zh.txt "$DEST/kokoro/"
"$ADB" -d push models/kokoro-multi-lang-v1_1/espeak-ng-data "$DEST/kokoro/espeak-ng-data"
"$ADB" -d push models/kokoro-multi-lang-v1_1/dict "$DEST/kokoro/dict"

echo "4/4 推送 Qwen3-0.6B"
"$ADB" -d push models/qwen3/Qwen3-0.6B-Q4_K_M.gguf "$DEST/qwen3-0.6b-q4_k_m.gguf"

echo "完成。在手机桌面上打开 贾维斯 即可。"
