import json
from pathlib import Path
from queue import Empty, Queue
import re
import subprocess
import sys
import threading
from time import monotonic


ORIGIN_INTENT = re.compile(r"origin|\.opju?\b|散点图|工作表|横轴|纵轴|切到|切换到|^换成|^确认切换", re.I)
ACTIONS = {"open", "list", "select", "plot", "switch"}


def direct_origin_actions(question):
    text = re.sub(r"[\s，,、。！？!?]", "", question).lower()
    text = re.sub(r"^(?:请帮我|帮我|请)?(?:在origin|origin)?(?:当前)?", "", text)
    if re.fullmatch(r"(?:列出|查看)(?:当前工程的)?工作表|(?:当前工程)?有哪些工作表", text):
        return [{"action": "list"}]
    if text == "确认切换":
        return [{"action": "switch"}]
    match = re.fullmatch(r"(?:切到|切换到)([a-z][a-z0-9_]*(?:/[a-z0-9_]+)?)", text)
    if match:
        return [{"action": "select", "sheet": match[1]}]

    column = r"(?:第([一二三四五六七八九十1-9])列|([a-z]{1,3})列)"
    match = re.fullmatch(
        rf"(?:用|把)?{column}(?:做|作|为)(?:横轴|x轴?)"
        rf"(?:用|把|和)?{column}(?:做|作|为)(?:纵轴|y轴?)(?:画|绘制|生成)?散点图",
        text,
    )
    if match:
        digits = "一二三四五六七八九十"
        columns = []
        for ordinal, letter in (match.groups()[:2], match.groups()[2:]):
            if letter:
                columns.append(letter.upper())
            else:
                index = int(ordinal) if ordinal.isascii() else digits.index(ordinal) + 1
                columns.append(chr(ord("A") + index - 1))
        return [{"action": "plot", "x": columns[0], "y": columns[1]}]
    return None


class OriginProcess:
    def __init__(self, app="Origin"):
        self.app = app
        self.process = None
        self.state = ""
        self.pending = None

    def close(self):
        if self.process and self.process.stdin:
            self.process.stdin.close()

    def call(self, action, cancel):
        if self.pending:
            return f"{self.app} 上一步尚未核对，暂缓发送新指令。"
        if self.process is None or self.process.poll() is not None:
            args = ["--origin-worker"] if getattr(sys, "frozen", False) else ["-u", __file__]
            self.process = subprocess.Popen(
                [sys.executable, *args, self.app], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, encoding="utf-8",
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            self.replies = Queue()
            threading.Thread(target=self.read, args=(self.process, self.replies), daemon=True).start()
        if cancel.is_set():
            return "已取消，未发送这一步。"
        try:
            self.process.stdin.write(json.dumps(action) + "\n")
            self.process.stdin.flush()
        except (BrokenPipeError, OSError):
            self.pending = action
            return f"{self.app} 通信中断，请核对这一步是否已生效。"
        self.pending = action
        deadline = monotonic() + 8
        while not cancel.is_set():
            remaining = deadline - monotonic()
            if remaining <= 0:
                return f"{self.app} 8 秒内未返回。下次操作会先核对这一步是否完成。"
            reply = self.receive(timeout=min(remaining, .1))
            if reply is not None:
                return reply
        return self.receive(timeout=0) or "这一步已发送，Origin 尚未返回。下次操作会先核对结果。"

    @staticmethod
    def read(process, replies):
        try:
            for line in process.stdout:
                if line.startswith("JARVIS "):
                    replies.put(json.loads(line[7:]))
        finally:
            replies.put(None)

    def receive(self, timeout):
        try:
            reply = self.replies.get(timeout=timeout)
        except Empty:
            return None
        self.pending = None
        if reply is None:
            self.state = ""
            return f"{self.app} 操作进程退出，未能确认上一步结果。请检查应用窗口。"
        self.state = reply.get("state", self.state)
        return reply["message"]


class OriginSession:
    def __init__(self, op):
        self.op = op
        self.path = None
        self.sheet = None
        self.pending = None
        self.axes = None

    def state(self):
        return json.dumps({"project": str(self.path or ""), "sheet": self.sheet,
                           "axes": self.axes}, ensure_ascii=False)

    def sheets(self):
        return [(f"{book.name}/{sheet.name}", sheet) for book in self.op.pages("w") for sheet in book]

    def run(self, request):
        action = request.get("action")
        if action == "open":
            path = Path(request.get("path", ""))
            if not path.is_absolute() or path.suffix.lower() not in {".opj", ".opju"} or not path.is_file():
                return "请提供存在的 Origin 工程完整路径（.opj 或 .opju）。"
            current = self.project_path()
            if path.resolve() == current:
                return f"当前已打开 {path.name}。"
            if current or list(self.op.pages()):
                if request.get("safe_only"):
                    return "Origin 已有工程或工作表，请先保存并关闭，再重新打开目标文件。"
                self.pending = path
                return f"切换到 {path.name} 可能关闭未保存的内容。请先在 Origin 保存需要保留的修改，再说「确认切换」。"
            return self.open(path)
        if action == "switch":
            if not self.pending:
                return "当前没有等待确认的工程。"
            return self.open(self.pending)
        sheets = self.sheets()
        if not sheets:
            return "当前没有工作表。请给出 Origin 工程路径。"
        choices = "、".join(name for name, _ in sheets[:25])
        if action == "list":
            return "工作表有 " + choices
        target = request.get("sheet") or self.sheet
        matches = [(name, sheet) for name, sheet in sheets if isinstance(target, str) and target.casefold() in
                   {name.casefold(), sheet.name.casefold(), sheet.lname.casefold()}]
        if len(matches) != 1:
            return "请指定唯一的工作表。可选 " + choices
        name, sheet = matches[0]
        if action == "select":
            sheet.activate()
            if self.sheet != name:
                self.axes = None
            self.sheet = name
            return f"已切换到 {name}，共 {sheet.cols} 列。"
        if action != "plot":
            return "支持打开工程、列出或切换工作表，以及画散点图。"
        x, y = request.get("x"), request.get("y")
        columns = []
        for axis, value in (("X", x), ("Y", y)):
            if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z]{1,3}", value):
                return f"请指定 {axis} 轴用哪一列，例如 B。"
            index = 0
            for letter in value.upper():
                index = index * 26 + ord(letter) - 64
            if index > sheet.cols:
                return f"{name} 没有 {value} 列，当前共有 {sheet.cols} 列。"
            columns.append(index - 1)
        title = f"Jarvis Scatter {name} {x.upper()}-{y.upper()}"
        graphs = [graph for graph in self.op.pages("g") if graph.lname == title]
        if graphs:
            graph = graphs[0]
        else:
            graph = self.op.new_graph(lname=title, template="scatter")
            try:
                layer = graph[0]
                plot = layer.add_plot(sheet, colx=columns[0], coly=columns[1], type="s")
                if not plot:
                    raise RuntimeError("Origin 未生成数据图。")
                layer.rescale()
            except Exception:
                graph.destroy()
                raise
        graph.activate()
        self.sheet, self.axes = name, {"x": x.upper(), "y": y.upper()}
        return f"图 {graph.name} 使用 {name} 的 {x.upper()} 列为 X、{y.upper()} 列为 Y。"

    def project_path(self):
        folder = Path(self.op.path("p"))
        name = self.op.get_lt_str("%G")
        extension = self.op.get_lt_str("%@Q").lower()
        if folder.is_absolute() and name and extension in {"opj", "opju"}:
            name = name if Path(name).suffix.lower() in {".opj", ".opju"} else f"{name}.{extension}"
            return (folder / name).resolve()
        return None

    def open(self, path):
        if not self.op.open(str(path), readonly=True, asksave=False):
            return f"Origin 无法打开 {path.name}。请确认文件可读。"
        self.path, self.sheet, self.axes, self.pending = path, None, None, None
        if self.project_path() != path.resolve():
            return f"已提交「{path.name}」，但无法核对 Origin 当前工程的路径。"
        return f"已打开 {path.name}。"


def main(app="Origin"):
    if app == "SolidWorks":
        from cad_files import open_solidworks

        for line in sys.stdin:
            try:
                message = open_solidworks(json.loads(line))
            except (OSError, RuntimeError, ValueError, KeyError) as error:
                message = f"SolidWorks 操作失败：{type(error).__name__}。"
            print("JARVIS " + json.dumps({"message": message}), flush=True)
        return
    session = None
    for line in sys.stdin:
        try:
            if session is None:
                import originpro as op

                op.attach()
                op.set_show(True)
                session = OriginSession(op)
            message = session.run(json.loads(line))
        except Exception as error:
            message = f"Origin 操作失败：{error}"
        print("JARVIS " + json.dumps({"message": message, "state": session.state() if session else ""}), flush=True)


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "Origin")

