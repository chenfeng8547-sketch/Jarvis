"""运行本机豆包语音体验页，复用用户已解压的官方 Demo 和 Jarvis 桌面执行器。"""

import argparse
from collections import Counter
from contextlib import closing
from functools import partial
import importlib.util
import json
import os
import socket
from desktop_runtime import APP_FILES as RESOURCE_ROOT
from pathlib import Path
import sqlite3
from threading import Event
from urllib.parse import urlsplit

from desktop import APP_ALIASES, launch_target, open_desktop_app
from desktop_runtime import USER_DATA


APPS = {"计算器": "计算器", "记事本": "记事本", "资源管理器": "资源管理器",
        "Origin": "Origin", "SolidWorks": "SolidWorks", "QQ": "QQ",
        "微信": "微信", "浏览器": "Microsoft Edge"}
APP_NAMES = {label.casefold(): label for label in APPS}
APP_NAMES.update({key: "浏览器" if target == "Microsoft Edge" else target for key, target in APP_ALIASES.items()})
APP_NAMES.update({"wechat": "微信", "weixin": "微信"})


def usable_key(value):
    return isinstance(value, str) and bool(value) and value.isascii() and all(33 <= ord(c) < 127 for c in value)
TOOLS = [
    {"type": "function", "name": "open_app", "description": "用户要求打开清单中的电脑应用时调用。SW 指 SolidWorks，oringin 指 Origin，浏览器使用 Edge，WeChat 指微信。每个应用单独调用。",
     "parameters": {"type": "object", "properties": {"app": {"type": "string", "enum": list(APPS)}},
                    "required": ["app"], "additionalProperties": False}},
    {"type": "function", "name": "inventory_projects", "description": "用户要求整理、分类或列出项目时，返回本机项目名称和类型，供提出整理建议。",
     "parameters": {"type": "object", "properties": {}, "additionalProperties": False}},
]


def inventory_projects():
    catalog = {}
    db_file = USER_DATA / "jarvis.sqlite3"
    if db_file.exists():
        with closing(sqlite3.connect(db_file.as_uri() + "?mode=ro", uri=True)) as db:
            row = db.execute("SELECT value FROM settings WHERE name='projects'").fetchone()
        for name, project in json.loads(row[0] if row else "{}").items():
            if isinstance(project, str):
                project = {"path": project}
            catalog[Path(project["path"])] = (name, project.get("kind") or "已登记")
    entries = sorted(catalog.values())
    return {"ok": True, "总数": len(entries), "分类数量": dict(Counter(kind for _, kind in entries)),
            "项目": [{"名称": name, "类型": kind} for name, kind in entries[:50]],
            "范围": "已登记项目，最多列出前50项。只读盘点。"}


def desktop_tool(name, args):
    if name == "inventory_projects" and args == {}:
        return inventory_projects()
    if name == "open_app" and isinstance(args, dict) and set(args) == {"app"} and isinstance(args["app"], str):
        label = APP_NAMES.get(args["app"].strip().casefold())
        if not label:
            return {"ok": False, "原因": "可以打开：" + "、".join(APPS)}
        reply = open_known_app(APPS[label])
        if reply.startswith("找到多个"):
            reply = "本机有多个同名目标，请在 Jarvis 桌面版选择具体应用。"
        if "正在启动" in reply:
            return {"ok": True, "状态": "启动中", "结果": reply}
        ready = reply.endswith("已在前台。") or "已打开，请切到" in reply
        return {"ok": ready or reply.startswith("已请求打开"),
                "状态": "窗口可用" if ready else "已发出请求" if reply.startswith("已请求打开") else "待核对",
                "结果": reply}
    return {"ok": False, "原因": "当前只支持列出项目和打开清单里的应用。"}


def origin_windows():
    import psutil
    import win32gui
    import win32process
    origins = {p.pid for p in psutil.process_iter(["name"])
               if (p.info["name"] or "").casefold() in {"origin.exe", "origin64.exe"}}
    windows = []
    def observe(hwnd, _):
        if (win32gui.IsWindowVisible(hwnd) and win32process.GetWindowThreadProcessId(hwnd)[1] in origins
                and "origin" in win32gui.GetWindowText(hwnd).casefold() and not win32gui.GetWindow(hwnd, 4)):
            windows.append(hwnd)
    win32gui.EnumWindows(observe, None)
    return origins, windows


def open_known_app(name):
    if name == "Origin":
        import win32gui
        origins, windows = origin_windows()
        if len(origins) > 1:
            return "已找到多个 Origin 实例，请保留要操作的那一个，再列出工作表。"
        if origins and not windows:
            return "Origin 正在启动，请等主窗口出现。"
        if len(windows) == 1:
            try:
                win32gui.SetForegroundWindow(windows[0])
            except win32gui.error:
                pass
            return "Origin已在前台。" if win32gui.GetForegroundWindow() == windows[0] else "Origin 已打开，请切到工程窗口。"
    if name.casefold() in APP_ALIASES:
        return open_desktop_app(name, {}, Event(), lambda _: None)
    return launch_target(name, exact_app=True)


def load_demo(directory=None):
    directory = Path(directory or os.environ.get("JARVIS_DUPLEX_DEMO") or USER_DATA / "components" / "duplex")
    if not (directory / "server.py").is_file():
        raise FileNotFoundError("实时语音适配器尚未配置，请设置 JARVIS_DUPLEX_DEMO。")
    spec = importlib.util.spec_from_file_location("seeduplex_demo", directory / "server.py")
    demo = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(demo)
    demo.MinimalWebSocketClient = partial(demo.MinimalWebSocketClient, insecure_tls_fallback=False)
    return demo


def acquire_microphone_call():
    lease = socket.socket()
    try:
        lease.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        lease.bind(("127.0.0.1", 18768))
    except OSError as error:
        lease.close()
        raise ValueError("另一个 Jarvis 通话正在使用，请先结束网页或悬浮球通话。") from error
    return lease


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--demo", type=Path, help="实时语音适配器所在目录")
    parser.add_argument("--port", type=int, default=18769)
    args = parser.parse_args()
    demo = load_demo(args.demo)
    static = args.demo / "static"
    origin = f"http://127.0.0.1:{args.port}"
    page = (static / "index.html").read_text(encoding="utf-8").replace(
        "实时语音对话 + 本机文件 Function Calling", "Jarvis 桌面语音 · 打开应用和盘点项目").replace(
        "启用本地文件 FC", "启用桌面工具（可打开应用，盘点时向豆包发送项目名称和类型）")
    schema = json.dumps(TOOLS, ensure_ascii=False)
    page = page.replace("</body>", f"""<script>
        DEFAULT_TOOLS.splice(0, DEFAULT_TOOLS.length, ...{schema});
        resetToolsJson();
        els.toolsJson.readOnly = true;
        els.enableTools.checked = false;
        </script><script src="/jarvis-capture.js"></script></body>""")

    class DesktopSession(demo.DuplexSession):
        def _run(self):
            try:
                with acquire_microphone_call():
                    super()._run()
            except ValueError as error:
                self.closed.set()
                self.ready.set()
                self.emit("local.error", {"message": str(error)})
                self.emit("local.closed", {})

        def _configured_tools(self):
            return TOOLS if self.config.get("enable_tools", False) else []

        def _instructions(self):
            return super()._instructions() + "。操作电脑时仅执行用户明确请求。先等工具返回再报告结果。整理项目先只读盘点，建议和已执行操作分开说明。"

        def _handle_function_call(self, msg):
            items = msg.get("items", [])
            results = []
            if not hasattr(self, "receipts"):
                self.receipts = {}
            for item in ([items] if isinstance(items, dict) else items):
                call_id = item.get("call_id")
                if not call_id or self.close_requested.is_set():
                    continue
                name = item.get("name") or item.get("function", {}).get("name")
                if not self.config.get("enable_tools", False):
                    result = {"ok": False, "原因": "桌面工具已关闭。"}
                elif call_id in self.receipts:
                    result = self.receipts[call_id]
                else:
                    try:
                        raw = item.get("arguments", item.get("function", {}).get("arguments", {}))
                        result = desktop_tool(name, json.loads(raw) if isinstance(raw, str) else raw)
                    except (OSError, sqlite3.Error, ValueError, TypeError):
                        result = {"ok": False, "原因": "本机操作失败，请检查项目目录或应用是否可用。"}
                    self.receipts[call_id] = result
                self.emit("local.tool_result", {"call_id": call_id, "name": name, "result": result})
                results.append({"call_id": call_id, "role": "tool", "content": [
                    {"type": "input_text", "text": json.dumps(result, ensure_ascii=False)}]})
            if results and not self.close_requested.is_set():
                self.ws.send_json({"type": "conversation.item.create", "items": results})

    class Handler(demo.Handler):
        def do_GET(self):
            if self.headers.get("Host") != urlsplit(origin).netloc:
                return self.send_error(403)
            if urlsplit(self.path).path == "/jarvis-capture.js":
                content = (RESOURCE_ROOT / "assets" / "duplex_capture.js").read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "text/javascript; charset=utf-8")
                self.send_header("Content-Length", str(len(content)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(content)
                return
            if urlsplit(self.path).path in ("/", "/index.html"):
                content = page.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(content)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Frame-Options", "DENY")
                self.end_headers()
                self.wfile.write(content)
                return
            super().do_GET()

        def do_POST(self):
            if self.headers.get("Host") != urlsplit(origin).netloc or self.headers.get("Origin") != origin:
                return self.send_error(403)
            if urlsplit(self.path).path == "/api/share-desktop-key":
                import keyring
                if not self.headers.get("Content-Type", "").startswith("application/json"):
                    return self.send_error(415)
                try:
                    length = int(self.headers.get("Content-Length", 0))
                    if not 0 < length <= 4096:
                        return self.send_error(400)
                    key = json.loads(self.rfile.read(length)).get("api_key", "")
                    if not isinstance(key, str) or not usable_key(key.strip()):
                        return self.send_error(400)
                    keyring.set_password("JarvisPublic", "doubao:realtime", key.strip())
                except (ValueError, AttributeError, OSError, keyring.errors.KeyringError):
                    return self.send_error(400, "Credential could not be stored")
                return self._json({"ok": True})
            super().do_POST()

    demo.DuplexSession = DesktopSession
    with demo.QuietThreadingHTTPServer(("127.0.0.1", args.port), partial(Handler, directory=str(static))) as server:
        print(f"Jarvis 桌面语音已启动 {origin}", flush=True)
        server.serve_forever()


if __name__ == "__main__":
    main()
