"""Build and install Jarvis on the explicitly selected USB device."""

import hashlib
from desktop_runtime import APP_FILES as RESOURCE_ROOT
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import sys

from desktop_runtime import USER_DATA

ROOT = (USER_DATA.parent if getattr(sys, "frozen", False) else RESOURCE_ROOT) / "mobile_native"
ANDROID = ROOT / "android"
PACKAGE = "org.jarvisassistant.app"
USB_URL = "http://127.0.0.1:18765"


def android_sdk():
    settings = ANDROID / "local.properties"
    if not settings.is_file():
        raise RuntimeError("找不到手机构建配置，请检查项目目录中的 mobile_native/android/local.properties")
    for line in settings.read_text(encoding="utf-8-sig").splitlines():
        name, _, value = line.partition("=")
        if name.strip() == "sdk.dir":
            return Path(value.strip().replace(r"\:", ":").replace(r"\\", "\\"))
    raise RuntimeError("找不到 Android SDK，请检查 android/local.properties")


def run(args, *, timeout=15, cwd=None):
    try:
        result = subprocess.run([str(arg) for arg in args], cwd=cwd, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace",
                                creationflags=subprocess.CREATE_NO_WINDOW, timeout=timeout, check=False)
    except subprocess.TimeoutExpired as error:
        raise RuntimeError("操作超时，请检查手机与 USB 连接后重试") from error
    output = result.stdout.strip()
    if result.returncode:
        raise RuntimeError(output[-500:] or f"命令退出码 {result.returncode}")
    return output


def usb_device():
    adb = android_sdk() / "platform-tools" / "adb.exe"
    if not adb.is_file():
        raise RuntimeError("Android SDK 中找不到 ADB")
    try:
        # ADB 的 -d 只选 USB 设备，也适用于不显示 usb: 字段的 Windows 后端。
        serial = run([adb, "-d", "get-serialno"], timeout=5).splitlines()[-1]
        if run([adb, "-s", serial, "get-state"], timeout=5) != "device":
            raise RuntimeError("USB 手机当前不可用")
    except RuntimeError as error:
        detail = str(error).lower()
        if "unauthorized" in detail or "authentication" in detail:
            raise RuntimeError("请解锁手机并允许 USB 调试") from error
        if "more than one" in detail or "multiple" in detail:
            raise RuntimeError("连接了多台 USB 手机，请只保留要更新的一台") from error
        if "offline" in detail:
            raise RuntimeError("USB 手机离线，请解锁并重插数据线") from error
        raise RuntimeError("未找到可用的 USB 手机，请插线并开启 USB 调试") from error
    return adb, serial


def phone_command(device, *args, timeout=15):
    adb, serial = device
    return run([adb, "-s", serial, *args], timeout=timeout)


def apk_digest(path):
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def apk_info(apk):
    apk = Path(apk).resolve()
    tool_dirs = sorted((android_sdk() / "build-tools").iterdir(), reverse=True)
    tools = next((folder for folder in tool_dirs
                  if (folder / "apksigner.bat").is_file() and (folder / "aapt.exe").is_file()), None)
    if tools is None:
        raise RuntimeError("Android SDK 缺少 APK 签名或版本检查工具")
    signing = run([tools / "apksigner.bat", "verify", "--print-certs", apk.name], cwd=apk.parent)
    certs = re.findall(r"certificate SHA-256 digest:\s*([a-f0-9]{64})", signing, re.I)
    # aapt 在 Windows 上不能可靠地解析传入的中文绝对路径。
    badge = run([tools / "aapt.exe", "dump", "badging", apk.name], cwd=apk.parent)
    identity = re.search(r"package: name='([^']+)' versionCode='(\d+)'", badge)
    if not identity or identity[1] != PACKAGE or not certs:
        raise RuntimeError("APK 包名或签名无效")
    return int(identity[2]), frozenset(certs)


def update_apk(device, report):
    report("正在构建签名 APK…")
    node = shutil.which("node")
    capacitor = ROOT / "node_modules" / "@capacitor" / "cli" / "bin" / "capacitor"
    if not node or not capacitor.is_file():
        raise RuntimeError("找不到 Node.js 或已安装的 Capacitor 依赖")
    run([node, capacitor, "copy", "android"], cwd=ROOT, timeout=90)
    run([ANDROID / "gradlew.bat", "--offline", "assembleRelease"], cwd=ANDROID, timeout=360)
    apk = ANDROID / "app" / "build" / "outputs" / "apk" / "release" / "app-release.apk"
    if not apk.is_file():
        raise RuntimeError("构建未生成签名 APK")
    report("正在检查手机上的 Jarvis…")
    installed = phone_command(device, "shell", "pm", "path", PACKAGE)
    paths = [line.removeprefix("package:") for line in installed.splitlines() if line.startswith("package:")]
    if len(paths) != 1:
        raise RuntimeError("手机上的 Jarvis 安装结构无法核对，请检查应用")
    old_apk = paths[0]
    current_digest = phone_command(device, "shell", "sha256sum", old_apk, timeout=30).split()[0]
    if apk_digest(apk) == current_digest:
        return "手机版已是最新"
    with tempfile.TemporaryDirectory(prefix="jarvis-apk-") as directory:
        staging = Path(directory)
        package = staging / "update.apk"
        shutil.copyfile(apk, package)
        version, certificates = apk_info(package)
        current = staging / "installed.apk"
        phone_command(device, "pull", old_apk, current, timeout=60)
        current_version, current_certificates = apk_info(current)
        if current_certificates != certificates:
            raise RuntimeError("签名和手机上的 Jarvis 不同，已停止更新")
        if version < current_version:
            raise RuntimeError("电脑构建的 APK 版本低于手机，已停止更新")
        report("正在覆盖安装 Jarvis…")
        phone_command(device, "install", "-r", package, timeout=90)
    return "手机版已更新"
