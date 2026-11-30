
"""Local, window-scoped OpenClaw backup for Windows controls."""
import json
import os
import re
import socket
import shutil
from pathlib import Path
import subprocess
from time import monotonic
from uuid import uuid4

from desktop_runtime import USER_DATA


PORT = 18792
MENU_NAMES = (("文件", "file"), ("查看", "view"), ("帮助", "help"))
MENU_LABELS = {name for pair in MENU_NAMES for name in pair}
CONTROL_ROLES = {"Menu", "MenuItem", "Button", "TabItem", "ToolBar"}
_gateway_start = None


def observe_window(hwnd, cancel, click=None, *, menu_backup=False, wait_for_node=False):
    global _gateway_start

    import psutil
    import win32gui
    import win32process

    menu_names = next((pair for pair in MENU_NAMES if click and click.casefold() in pair), ())
    if click and not menu_names:
        return "OpenClaw 首版可以查看控件，或尝试打开文件、查看、帮助菜单。"
    root = Path(os.environ.get("JARVIS_OPENCLAW_HOME") or USER_DATA / "components" / "openclaw").resolve()
    node_path = shutil.which("node")
    node = Path(node_path) if node_path else next(root.glob("node-v*-win-x64/node.exe"), None)
    native = root / "node_modules" / "openclaw" / "openclaw.mjs"
    config = root / "state" / "openclaw.json"
    node_name = os.environ.get("JARVIS_OPENCLAW_NODE", "Jarvis Desktop")
    if not (node and native.is_file() and config.is_file()):
        return "这个窗口暂时无法用本机控件读取，OpenClaw 环境也未就绪。"
    if cancel.is_set() or hwnd != win32gui.GetForegroundWindow():
        return "窗口已切换或操作已取消。"
    rect = win32gui.GetWindowRect(hwnd)
    title = win32gui.GetWindowText(hwnd).strip()
    _, pid = win32process.GetWindowThreadProcessId(hwnd)
    proc = psutil.Process(pid).name().casefold()
    if not title or pid == os.getpid():
        return "请先把要查看的应用窗口切到前台。"
    env = dict(os.environ, OPENCLAW_STATE_DIR=str(config.parent), OPENCLAW_CONFIG_PATH=str(config),
               PATH=str(node.parent) + os.pathsep + os.environ.get("PATH", ""))
    workspace = root
    execution = str(uuid4())

    def current_window():
        return (not cancel.is_set() and win32gui.GetForegroundWindow() == hwnd
                and win32process.GetWindowThreadProcessId(hwnd)[1] == pid
                and win32gui.GetWindowText(hwnd).strip() == title
                and win32gui.GetWindowRect(hwnd) == rect)

    def invoke(action, *, timeout=8, **kwargs):
        result = subprocess.run(
            [str(node), str(native), "nodes", "invoke", "--node", node_name, "--command", "computer.act",
             "--params", json.dumps({"action": action, "executionId": execution, **kwargs}, ensure_ascii=True),
             "--invoke-timeout", "3500", "--timeout", "4500", "--json"],
            cwd=workspace, env=env, capture_output=True, encoding="utf-8", errors="replace", timeout=timeout,
            creationflags=subprocess.CREATE_NO_WINDOW)
        if result.returncode:
            raise RuntimeError("OpenClaw 节点未返回可用的窗口控件。")
        data = json.loads(result.stdout)
        if not data.get("ok") or not data.get("payload", {}).get("ok"):
            raise RuntimeError("OpenClaw 未确认窗口操作。")
        return data["payload"]

    def start(args, name):
        with (root / f"{name}.log").open("ab") as stream:
            return subprocess.Popen([str(node), str(native), *args], cwd=workspace, env=env, stdout=stream,
                                    stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                    creationflags=subprocess.CREATE_NO_WINDOW)

    cold_deadline = None
    try:
        with socket.create_connection(("127.0.0.1", PORT), timeout=.3):
            pass
    except OSError:
        if not current_window():
            return "窗口已切换或操作已取消。"
        try:
            if _gateway_start is None or _gateway_start.poll() is not None:
                _gateway_start = start(["gateway", "run", "--port", str(PORT)], "jarvis-gateway")
                start(["node", "run", "--host", "127.0.0.1", "--port", str(PORT), "--display-name", node_name],
                      "jarvis-node")
        except OSError:
            return "OpenClaw 本机服务无法启动。"
        if not (menu_backup or wait_for_node):
            return "正在启动本机 OpenClaw，稍后可再说一次查看窗口。"
        cold_deadline = monotonic() + 30

    entered = click_sent = False
    try:
        while current_window():
            remaining = cold_deadline - monotonic() if cold_deadline is not None else 8
            if remaining <= 0:
                return "OpenClaw 本机节点尚未就绪，未点击。"
            try:
                window_result = invoke("list_windows", timeout=min(8, remaining))
                break
            except (OSError, RuntimeError, ValueError, KeyError, subprocess.TimeoutExpired):
                if cold_deadline is None:
                    raise
                cancel.wait(min(1, max(0, cold_deadline - monotonic())))
        else:
            return "窗口已切换或操作已取消。"
        entered = True
        windows = window_result["details"]["windows"]
        matches = []
        for window in windows:
            box = window.get("bounds", {})
            bounds = (box.get("x"), box.get("y"), box.get("width"), box.get("height"))
            actual = (rect[0], rect[1], rect[2] - rect[0], rect[3] - rect[1])
            if (window.get("title") == title and window.get("appName", "").casefold() == proc
                    and window.get("isOnScreen") and not window.get("minimized")
                    and all(isinstance(a, (int, float)) and abs(a - b) <= 24 for a, b in zip(bounds, actual))):
                matches.append(window)
        if len(matches) != 1 or not current_window():
            return "OpenClaw 找不到唯一匹配的当前窗口。"
        ref = matches[0]["windowRef"]
        state = invoke("get_window_state", windowRef=ref, includeScreenshot=False)["observation"]
        if not current_window():
            return "窗口在观察期间变化，请重新指定。"
        elements = [(elem["label"].strip(), elem) for elem in state.get("elements", [])
                    if elem.get("role") in CONTROL_ROLES and isinstance(elem.get("label"), str) and elem["label"].strip()]
        if not click:
            labels = "、".join(dict.fromkeys(name[:32] for name, _ in elements))[:160]
            return ("OpenClaw 在当前窗口核对到：" + labels) if labels else "OpenClaw 未读到可核对的菜单或按钮。"
        roles = {"Menu", "MenuItem"} if menu_backup else {"Menu", "MenuItem", "Button"}
        options = [elem for name, elem in elements
                   if re.sub(r"\([A-Za-z]\)|[&…\.\s]", "", name.split("\t")[0]).casefold() in menu_names
                   and elem.get("role") in roles]
        if len(options) != 1 or not current_window():
            return "菜单没有唯一定位，本轮未点击。"
        click_sent = True
        invoke("left_click", windowRef=ref, observationId=state["observationId"],
               elementRef=options[0]["elementRef"], deliveryMode="foreground")
        if current_window():
            latest = invoke("get_window_state", windowRef=ref, includeScreenshot=False)["observation"]
            old_labels = {(e.get("role"), e.get("label")) for e in state.get("elements", [])}
            new_labels = {(e.get("role"), e.get("label")) for e in latest.get("elements", [])}
            if current_window() and new_labels - old_labels:
                return f"已点击「{click}」，并核对到窗口出现了新控件。"
        return f"已提交点击「{click}」，请核对菜单是否展开。"
    except (OSError, RuntimeError, ValueError, KeyError, subprocess.TimeoutExpired):
        if click_sent:
            return f"已提交点击「{click}」，结果待核对。"
        return "OpenClaw 未完成该步骤，请检查本机 Gateway 和 Windows 节点。"
    finally:
        if entered:
            try:
                invoke("__close_execution", reason="completed")
            except (OSError, RuntimeError, ValueError, KeyError, subprocess.TimeoutExpired):
                pass

