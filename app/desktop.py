import os
import re
import subprocess
import json
import difflib
import winreg
import threading
import ctypes
import time
from ctypes import wintypes
from urllib.parse import urlsplit
from pathlib import Path

_index = {}
_index_lock = threading.Lock()
_sites = {"github": "https://github.com", "百度": "https://www.baidu.com"}
APP_ALIASES = {"origin": "Origin", "oringin": "Origin", "oringini": "Origin", "绘图软件": "Origin",
               "数据绘图软件": "Origin", "数据作图软件": "Origin", "画曲线的软件": "Origin",
               "画散点图的软件": "Origin", "画实验数据的软件": "Origin", "solidworks": "SolidWorks",
               "sw": "SolidWorks", "solid works": "SolidWorks", "建模软件": "SolidWorks",
               "三维建模软件": "SolidWorks", "三维建模": "SolidWorks", "三维建模的软件": "SolidWorks",
               "做三维零件的软件": "SolidWorks", "3d建模软件": "SolidWorks", "3d 建模软件": "SolidWorks",
               "qq": "QQ", "腾讯qq": "QQ", "扣扣": "QQ", "腾讯扣扣": "QQ",
               "微信": "微信", "wechat": "微信", "weixin": "微信",
               "浏览器": "Microsoft Edge", "edge": "Microsoft Edge", "microsoft edge": "Microsoft Edge"}
APP_NOT_FOUND = "没找到这个目标。请告诉我完整应用名、程序路径或网址。"
APP_PROCESSES = {"Origin": {"origin.exe", "origin64.exe"}, "SolidWorks": {"sldworks.exe"},
                 "QQ": {"qq.exe"}, "微信": {"wechat.exe", "weixin.exe"}, "Microsoft Edge": {"msedge.exe"}}


def login_app(target):
    words = re.sub(r"\s+", "", target.casefold())
    match = re.fullmatch(r"(.+?)(?:的)?(?:扫码)?登[录陆](?:界面|窗口|页面|页)?", words)
    if match:
        app = APP_ALIASES.get(match[1])
        if app in {"QQ", "微信"}:
            return app
    return None


def app_windows(name):
    import psutil
    import win32gui
    import win32process
    pids = {p.pid for p in psutil.process_iter(["name"])
            if (p.info["name"] or "").lower() in APP_PROCESSES[name]}
    windows = []
    def collect(hwnd, _):
        pid = win32process.GetWindowThreadProcessId(hwnd)[1]
        if pid not in pids or not win32gui.IsWindowVisible(hwnd) or win32gui.GetWindow(hwnd, 4):
            return
        title = win32gui.GetWindowText(hwnd).strip()
        cls = win32gui.GetClassName(hwnd).lower()
        if title and "splash" not in (title + cls).lower() and not win32gui.GetWindowLong(hwnd, -20) & 0x80:
            windows.append((hwnd, pid, title))
    win32gui.EnumWindows(collect, None)
    return pids, windows


def bring_forward(hwnd):
    import win32gui
    from pywinauto import Desktop
    if win32gui.GetForegroundWindow() == hwnd:
        return True
    if win32gui.IsIconic(hwnd):
        win32gui.ShowWindow(hwnd, 9)
    try:
        win32gui.SetForegroundWindow(hwnd)
    except win32gui.error:
        pass
    if win32gui.GetForegroundWindow() != hwnd:
        try:
            Desktop(backend="uia").window(handle=hwnd).wrapper_object().element_info.element.SetFocus()
        except Exception:
            return False
    return win32gui.GetForegroundWindow() == hwnd


def cad_popup(hwnd):
    import win32gui
    import win32process

    if win32gui.IsWindowEnabled(hwnd):
        return None
    popup = ctypes.windll.user32.GetLastActivePopup(hwnd)
    if (popup and popup != hwnd and win32gui.GetAncestor(popup, 3) == hwnd
            and win32gui.IsWindowVisible(popup) and win32gui.IsWindowEnabled(popup)
            and win32process.GetWindowThreadProcessId(popup)[1] == win32process.GetWindowThreadProcessId(hwnd)[1]):
        return popup
    return None


def activate_choice(state, name, choice, cancel):
    import win32gui
    hwnd, _, _ = choice
    if cancel.is_set() or choice not in app_windows(name)[1]:
        return "目标窗口已变化，请重新指定。"
    if name in {"Origin", "SolidWorks"} and not win32gui.IsWindowEnabled(hwnd):
        popup = cad_popup(hwnd)
        if not popup or cancel.is_set() or not bring_forward(popup) or cad_popup(hwnd) != popup:
            return f"{name} 已运行，主窗口在等待弹窗。请切回软件看一下。"
        from screen_steps import is_open_dialog

        state.clear()
        state.update(app=name, root=hwnd, dialog=is_open_dialog(popup))
        title = win32gui.GetWindowText(popup).strip() or "当前提示"
        if state["dialog"]:
            return f"{name} 的文件选择框已在前台。可以继续说文件名或文件夹。"
        return f"{name} 已切到「{title}」弹窗。请先处理弹窗，再继续。"
    if cancel.is_set() or not bring_forward(hwnd):
        return name + " 已打开，请切到目标窗口。"
    state.clear()
    state.update(app=name, root=hwnd)
    return name + "已在前台。"


def is_login_window(window):
    from pywinauto import Desktop

    hwnd, _, title = window
    if re.search(r"登[录陆]|扫码|sign in|login", title, re.I):
        return True
    labels = {"登录", "扫码登录", "二维码登录", "登录QQ", "进入微信", "Sign in", "Log in"}
    try:
        buttons = Desktop(backend="uia").window(handle=hwnd).descendants(control_type="Button")
        return any(button.is_visible() and button.window_text().strip() in labels for button in buttons)
    except (RuntimeError, OSError):
        return False


def open_desktop_app(name, state, cancel, progress, *, login=False, observe=None):
    name = APP_ALIASES[name.casefold()]
    state.clear()
    state["app"] = name
    if cancel.is_set():
        if observe:
            observe(None, "cancelled")
        return "已取消打开。"
    pids, windows = app_windows(name)
    if not windows:
        if not pids or name not in ("Origin", "SolidWorks"):
            result = launch_target(name, exact_app=True, cancel=cancel, observe=observe, probe_window=False)
            if not (result.startswith("已请求打开") or result.endswith("已在前台。")):
                return result
        if observe:
            observe(None, "starting")
        progress(name + " 正在启动")
        for _ in range(32):
            if cancel.wait(.25):
                if observe:
                    observe(None, "cancelled")
                return "已停止等待，请以实际窗口为准。"
            _, windows = app_windows(name)
            if windows:
                break
    if windows and observe:
        observe("window", "unverified")
    if name == "QQ" and not login and len(windows) > 1 and not cancel.is_set():
        from screen_steps import qq_main_window

        if main := qq_main_window(windows):
            windows = [main]
    login_windows = [window for window in windows if is_login_window(window)] if login else []
    if login_windows:
        windows = login_windows
    if len(windows) == 1:
        result = activate_choice(state, name, windows[0], cancel)
        if observe:
            if result == name + "已在前台。":
                observe("foreground", "login_confirmed" if login_windows else "login_unverified" if login else "confirmed")
            elif cancel.is_set():
                observe(None, "cancelled")
        if login:
            state.clear()
            if login_windows and result.endswith("已在前台。"):
                return name + "登录窗口已在前台，请完成登录。"
            if result.endswith("已在前台。"):
                return name + "窗口已在前台，请查看当前是否显示登录页。"
        return result
    if windows:
        if observe:
            observe(None, "ambiguous")
        state["window_choices"] = tuple(windows)
        return "请选择窗口：" + "；".join(f"{i}. {title}（进程 {pid}）" for i, (_, pid, title) in enumerate(windows, 1))
    return name + " 正在启动，还未看到主窗口。"


def dictated_text(question):
    match = re.fullmatch(r"(?:贾维斯[，, ]*)?(?:(?:请帮我|帮我|请)(?:输入|键入|打字)(?:[：:，,]| +)?|(?:请帮我|帮我|请)回复(?:[：:，,]| +)+|(?:输入|键入|打字)[：:])(.+)", question)
    return match[1] if match else None


def site_url(target):
    if re.search(r'[\s\\"<>\x00-\x1f]', target):
        return ""
    if not re.match(r"https?://", target, re.I):
        if not re.match(r"^[\w-]+(?:\.[\w-]+)+(?=[:/?#]|$)", target):
            return ""
        target = "https://" + target
    try:
        parts = urlsplit(target)
        port = parts.port
        return target if parts.hostname and not parts.username and "@" not in parts.netloc else ""
    except ValueError:
        return ""


_FUZZY_APPS = {"origin": "Origin", "solidworks": "SolidWorks", "qq": "QQ",
               "edge": "Microsoft Edge", "microsoftedge": "Microsoft Edge"}


def fuzzy_app_name(spoken):
    """英文软件名音近兜底：转写与英文候选名做编辑距离相似度。
    返回 (canonical_name, confident) 或 None；只处理英文，中文走别名表。"""
    if not spoken or not spoken.isascii():
        return None
    normalized = re.sub(r"[\s\-_.]+", "", spoken.casefold())
    normalized = re.sub(r"\d+$", "", normalized)
    if len(normalized) < 4:
        return None
    best, best_ratio = None, 0.0
    for key, app in _FUZZY_APPS.items():
        ratio = difflib.SequenceMatcher(None, normalized, key).ratio()
        if ratio > best_ratio:
            best, best_ratio = app, ratio
    if best_ratio >= 0.78:
        return best, True
    if best_ratio >= 0.62:
        return best, False
    return None


def refresh_launch_index():
    with _index_lock:
        found = {}
        def add(name, kind, value):
            if name and value:
                found.setdefault(name.casefold(), set()).add((kind, value))
        for name, url in _sites.items():
            add(name, "url", url)
        for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
            try:
                with winreg.OpenKey(hive, r"Software\Microsoft\Windows\CurrentVersion\App Paths") as root:
                    for pos in range(winreg.QueryInfoKey(root)[0]):
                        name = winreg.EnumKey(root, pos)
                        try:
                            path = Path(os.path.expandvars(winreg.QueryValue(root, name)).strip('"'))
                            if path.is_file() and path.suffix.lower() == ".exe":
                                add(Path(name).stem, "exe", str(path))
                        except OSError:
                            continue
            except OSError:
                pass
        result = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
            "[Console]::OutputEncoding=[Text.UTF8Encoding]::new($false); Get-StartApps | ConvertTo-Json -Compress"],
            capture_output=True, timeout=15, creationflags=subprocess.CREATE_NO_WINDOW)
        for item in json.loads(result.stdout or b"[]"):
            path = Path(item["AppID"])
            kind = "exe" if path.is_absolute() and path.suffix.lower() == ".exe" else "app"
            add(item["Name"], kind, item["AppID"])
            base = re.fullmatch(r"(.+?)\s+(?:19|20)\d{2}", item["Name"])
            if base:
                add(base[1], kind, item["AppID"])
        def bookmarks(node):
            if node.get("type") == "url" and site_url(node.get("url", "")):
                add(node.get("name"), "url", node["url"])
            for child in node.get("children", []):
                bookmarks(child)
        for browser in ("Microsoft/Edge", "Google/Chrome"):
            for file in (Path(os.environ["LOCALAPPDATA"]) / browser / "User Data").glob("*/Bookmarks"):
                try:
                    for root in json.loads(file.read_bytes())["roots"].values():
                        bookmarks(root)
                except (KeyError, OSError, ValueError):
                    continue
        global _index
        _index = found


def show_app_window(name):
    user = ctypes.WinDLL("user32", use_last_error=True)
    user.GetForegroundWindow.restype = wintypes.HWND
    callback = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    matches = []
    @callback
    def inspect(hwnd, unused):
        if user.IsWindowVisible(hwnd):
            title = ctypes.create_unicode_buffer(512)
            user.GetWindowTextW(hwnd, title, len(title))
            label = title.value.casefold()
            if label == name.casefold() or label.endswith(" - " + name.casefold()):
                matches.append(hwnd)
        return True
    user.EnumWindows(inspect, 0)
    if len(matches) != 1:
        return False
    handle = wintypes.HWND(matches[0])
    if user.IsIconic(handle):
        user.ShowWindow(handle, 9)
    user.SetForegroundWindow(handle)
    return user.GetForegroundWindow() == handle.value


def qq_executable():
    uninstall = r"Software\Microsoft\Windows\CurrentVersion\Uninstall"
    matches = set()
    for hive, access in ((winreg.HKEY_CURRENT_USER, winreg.KEY_READ),
                         (winreg.HKEY_LOCAL_MACHINE, winreg.KEY_READ | winreg.KEY_WOW64_64KEY),
                         (winreg.HKEY_LOCAL_MACHINE, winreg.KEY_READ | winreg.KEY_WOW64_32KEY)):
        try:
            with winreg.OpenKey(hive, uninstall, access=access) as root:
                for index in range(winreg.QueryInfoKey(root)[0]):
                    try:
                        with winreg.OpenKey(root, winreg.EnumKey(root, index), access=access) as entry:
                            name = winreg.QueryValueEx(entry, "DisplayName")[0]
                            if not isinstance(name, str) or name.casefold() not in {"qq", "腾讯qq"}:
                                continue
                            icon = winreg.QueryValueEx(entry, "DisplayIcon")[0]
                            if not isinstance(icon, str):
                                continue
                            path = Path(os.path.expandvars(icon.rsplit(",", 1)[0].strip().strip('"')))
                            if path.drive and path.is_absolute() and path.name.lower() == "qq.exe" and path.is_file():
                                matches.add(path)
                    except OSError:
                        continue
        except OSError:
            continue
    return next(iter(matches)) if len(matches) == 1 else None


def solidworks_executable():
    uninstall = r"Software\Microsoft\Windows\CurrentVersion\Uninstall"
    matches = set()
    for hive, access in ((winreg.HKEY_CURRENT_USER, winreg.KEY_READ),
                         (winreg.HKEY_LOCAL_MACHINE, winreg.KEY_READ | winreg.KEY_WOW64_64KEY),
                         (winreg.HKEY_LOCAL_MACHINE, winreg.KEY_READ | winreg.KEY_WOW64_32KEY)):
        try:
            with winreg.OpenKey(hive, uninstall, access=access) as root:
                for index in range(winreg.QueryInfoKey(root)[0]):
                    try:
                        with winreg.OpenKey(root, winreg.EnumKey(root, index), access=access) as entry:
                            name = winreg.QueryValueEx(entry, "DisplayName")[0]
                            if not isinstance(name, str) or "solidworks" not in name.casefold():
                                continue
                            location = winreg.QueryValueEx(entry, "InstallLocation")[0]
                            if not isinstance(location, str):
                                continue
                            exe = Path(os.path.expandvars(location.strip().strip('"'))).joinpath("SLDWORKS.exe")
                            if exe.is_file():
                                matches.add(exe)
                    except OSError:
                        continue
        except OSError:
            continue
    return next(iter(matches)) if len(matches) == 1 else None


def launch_target(name, browser="", aliases=None, *, exact_app=False, cancel=None, observe=None, probe_window=True):
    name = (aliases or {}).get(name.casefold(), name)
    if cancel and cancel.is_set():
        if observe:
            observe(None, "cancelled")
        return "已取消，未发送桌面操作。"
    if name in ("资源管理器", "文件管理器", "文件资源管理器"):
        os.startfile(os.path.join(os.environ["WINDIR"], "explorer.exe"))
        if observe:
            observe("requested", "unverified")
        return "已请求打开资源管理器。"
    url = site_url(name)
    path = Path(name)
    if exact_app and name.casefold() == "qq" and (qq := qq_executable()):
        choices = {("exe", str(qq))}
    elif exact_app and name.casefold() == "solidworks" and (sw := solidworks_executable()):
        choices = {("exe", str(sw))}
    elif url and not exact_app:
        choices = {("url", url)}
    elif not exact_app and path.drive and not name.startswith("\\\\") and path.is_absolute() and path.suffix.lower() == ".exe" and path.is_file():
        choices = {("exe", str(path))}
    else:
        key = name.casefold()
        for refresh in (False, True):
            if refresh:
                refresh_launch_index()
            choices = _index.get(key, set())
            if exact_app:
                choices = {entry for entry in choices if entry[0] in ("app", "exe")}
            elif not choices and len(key) >= 2:
                choices = {entry for label, entries in _index.items() if key in label for entry in entries}
            if choices:
                break
    if browser:
        choices = {item for item in choices if item[0] == "url"}
    executables = {item for item in choices if item[0] == "exe"}
    if len(choices) > 1 and len(executables) == 1:
        executable = next(iter(executables))
        filename = re.escape(Path(executable[1]).name)
        if all(kind == "app" and re.search(rf"(?:^|\.){filename}(?=\.|$)", value, re.I)
               for kind, value in choices - executables):
            choices = executables
    if len(choices) > 1:
        if observe:
            observe(None, "ambiguous")
        labels = [value if typ != "app" else next((label for label, entries in _index.items()
                  if (typ, value) in entries), value) for typ, value in sorted(choices)[:4]]
        return "找到多个目标，请指定完整名称、网址或路径：" + "、".join(labels)
    if not choices:
        if observe:
            observe(None, "not_found")
        return APP_NOT_FOUND
    kind, value = next(iter(choices))
    if cancel and cancel.is_set():
        if observe:
            observe(None, "cancelled")
        return "已取消，未发送桌面操作。"
    if probe_window and kind != "url" and show_app_window(name):
        if observe:
            observe("foreground", "confirmed")
        return name + "已在前台。"
    if kind == "url" and browser:
        key = {"edge":"msedge", "chrome":"chrome", "firefox":"firefox"}[browser.lower()]
        exe = next((file for typ, file in _index.get(key, ()) if typ == "exe"), None)
        if not exe:
            refresh_launch_index()
            exe = next((file for typ, file in _index.get(key, ()) if typ == "exe"), None)
        if not exe:
            return "没找到指定的浏览器。"
        subprocess.Popen([exe, value])
    elif kind == "app":
        subprocess.Popen([os.path.join(os.environ["WINDIR"], "explorer.exe"), "shell:AppsFolder\\" + value])
    else:
        os.startfile(value, cwd=str(Path(value).parent))
    if kind == "url":
        if observe:
            observe(None, "website")
        return "网址已交给" + (browser or "默认浏览器") + "。"
    if observe:
        observe("requested", "unverified")
    for _ in range(5 if probe_window else 0):
        if cancel and cancel.is_set():
            if observe:
                observe(None, "cancelled")
            return "已停止等待，请以实际窗口为准。"
        if show_app_window(name):
            if observe:
                observe("foreground", "confirmed")
            return name + "已在前台。"
        time.sleep(.08)
    return "已请求打开" + name + "。"


def indexed_app(name):
    return any(kind in {"app", "exe"} for kind, _ in _index.get(name.casefold(), ()))


def desktop_receipt_app(target):
    name = target.casefold()
    if name in APP_ALIASES:
        return APP_ALIASES[name]
    # 仅采用应用索引里的精确名称。自由输入的路径、网址和匹配片段不进回执。
    if re.fullmatch(r"[\w .()（）+&-]{1,80}", target) and indexed_app(target):
        return target
    return "其他应用"


def desktop_command(question):
    question = re.sub(r"^(?:请帮我|帮我|请)?\s*(?:在(?:我的)?(?:电脑屏幕|电脑|桌面)(?:里|上))?\s*", "", question).rstrip("。！？ ")
    calculation = re.fullmatch(r"(?:用)?计算器(?:算一下|算|计算)\s*(\d{1,9})\s*(加|减|乘以|乘|除以|除|[+*/×÷−-])\s*(\d{1,9})", question)
    if calculation:
        left, symbol, right = calculation.groups()
        symbol = {"加": "+", "减": "-", "−": "-", "乘": "*", "乘以": "*",
                  "×": "*", "除": "/", "除以": "/", "÷": "/"}.get(symbol, symbol)
        return "calculate", "计算器", left + symbol + right
    click = re.fullmatch(r"在「?([^」]+?)」?(?:里)?点击「?([^」]+)」?", question)
    if click:
        return "click", *click.groups()
    inspect = re.fullmatch(r"查看「?([^」]+?)」?(?:的)?按钮", question)
    if inspect:
        return "inspect", inspect[1], ""
    launch = re.fullmatch(r"(?:用\s*(Edge|Chrome|Firefox)\s*)?(?:打开|启动|切到|切回)\s*(?:应用|网站|网址)?\s*(.+)", question, re.I)
    if launch:
        name = launch[2].strip(" 「」")
        if not launch[1] and (app := login_app(name)):
            return "open_login", app, ""
        if not launch[1] and (view := re.fullmatch(r"(.+?)(?:的)?(?:主)?界面", name)):
            if (app := APP_ALIASES.get(view[1].strip().casefold())) in {"Origin", "SolidWorks", "QQ", "微信"}:
                return "open", app, ""
        if name == "记示本":
            name = "记事本"
        return "open", name, launch[1] or ""
    return None


def operate_desktop(action, app, value):
    if action == "open":
        return launch_target(app, value)
    result = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
         "-File", str(Path(__file__).with_name("desktop.ps1")),
         "-Action", action],
        env={**os.environ, "JARVIS_DESKTOP_APP": app, "JARVIS_DESKTOP_VALUE": value},
        capture_output=True, encoding="utf-8", errors="replace", timeout=8,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if result.returncode:
        raise RuntimeError(result.stderr.strip()[:300] or "请检查应用名、窗口标题或按钮名称。")
    return result.stdout.strip()
