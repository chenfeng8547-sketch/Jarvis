"""Resolve installed components and preserve the existing development setup."""

import json
import os
from pathlib import Path
import shutil
import sys


MODULE_DIR = Path(__file__).resolve().parent
APP_FILES = MODULE_DIR.parent if MODULE_DIR.name == "app" else MODULE_DIR
def user_data_directory():
    configured = os.environ.get("JARVIS_DATA_DIR")
    if configured:
        return Path(configured).resolve()
    if sys.platform == "win32":
        import winreg
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\JarvisPublic") as key:
                return Path(winreg.QueryValueEx(key, "DataDirectory")[0]).resolve()
        except FileNotFoundError:
            pass
    return (Path(sys.executable).parent if getattr(sys, "frozen", False) else APP_FILES) / "data"


USER_DATA = user_data_directory()
CONFIG = USER_DATA / "desktop-components.json"


def components():
    try:
        return json.loads(CONFIG.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_components(values):
    USER_DATA.mkdir(parents=True, exist_ok=True)
    pending = CONFIG.with_suffix(".tmp")
    pending.write_text(json.dumps(values, ensure_ascii=False), encoding="utf-8")
    pending.replace(CONFIG)


def data_directory():
    return Path(components().get("data") or USER_DATA)


def speech_models():
    configured = components().get("speech")
    if configured:
        return Path(configured)
    source = APP_FILES / "models"
    return source if source.is_dir() else data_directory() / "models"


def clone_runtime():
    config = components()
    data = data_directory()
    model = Path(config.get("clone_model") or data / "CosyVoice2-0.5B")
    runtime = Path(config.get("clone_runtime") or data / "CosyVoice")
    python = runtime / "python" / "python.exe"
    if not python.is_file():
        python = runtime / ".venv" / "Scripts" / "python.exe"
    return runtime, python, model


def offline_runtime():
    config = components()
    model = Path(config.get("offline_model") or data_directory() / "models" / "Qwen3-4B-Instruct-2507-Q4_K_M.gguf")
    binary = config.get("offline_runner") or shutil.which("llama-server") or next(
        (Path(os.environ.get("LOCALAPPDATA", Path.home())) / "Microsoft/WinGet/Packages").glob("ggml.llamacpp_*/llama-server.exe"), None)
    return binary, model


def worker_script(name):
    return APP_FILES / "workers" / name if getattr(sys, "frozen", False) else MODULE_DIR / name


def start_monitor():
    """Start this workspace's read-only dashboard without opening a console."""
    import logging
    import socket
    import subprocess

    web = USER_DATA.parent / "web"
    executable = shutil.which("node")
    runner = web / "node_modules/next/dist/bin/next"
    if not executable or not runner.is_file() or not (web / ".next/BUILD_ID").is_file():
        logging.info("本机面板尚未构建，可运行 scripts/start-monitor.ps1 准备")
        return
    try:
        with socket.create_connection(("127.0.0.1", 13107), timeout=.3):
            logging.info("本机面板端口已在使用，保留现有服务")
            return
    except OSError:
        pass
    try:
        USER_DATA.mkdir(parents=True, exist_ok=True)
        environment = dict(os.environ, JARVIS_MONITOR_LOCAL="1", JARVIS_DATA_DIR=str(USER_DATA),
                           NEXT_TELEMETRY_DISABLED="1")
        with (USER_DATA / "monitor-web.log").open("ab") as output:
            process = subprocess.Popen(
                [executable, str(runner), "start", "--hostname", "127.0.0.1", "--port", "13107"],
                cwd=web, env=environment, stdin=subprocess.DEVNULL, stdout=output, stderr=output,
                creationflags=subprocess.CREATE_NO_WINDOW)
        logging.info("本机面板后台启动，进程 %s，地址 http://127.0.0.1:13107/jarvis", process.pid)
    except OSError:
        logging.exception("本机面板启动失败，语音助手可继续使用")


def purge_personal_data():
    import win32cred
    import pywintypes
    from core import Store

    if not USER_DATA.is_dir():
        return
    if USER_DATA.is_symlink() or USER_DATA.is_junction():
        raise OSError("Jarvis 数据目录已重定向，请先核对。")
    store = Store(USER_DATA)
    for person_id, _, _ in store.voice_people():
        store.delete_voice_person(person_id)
    try:
        credentials = win32cred.CredEnumerate(None)
    except pywintypes.error as error:
        if error.winerror != 1168:
            raise
        credentials = []
    for credential in credentials:
        target = credential["TargetName"]
        if (credential["Type"] == win32cred.CRED_TYPE_GENERIC and
                (target in {"JarvisPublic", "JarvisPublicAPIKeysPortal"} or target.endswith(("@JarvisPublic", "@JarvisPublicAPIKeysPortal")))):
            win32cred.CredDelete(target, win32cred.CRED_TYPE_GENERIC)
    shutil.rmtree(USER_DATA)
