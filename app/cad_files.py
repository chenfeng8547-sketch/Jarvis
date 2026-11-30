
"""Local CAD file resolution and SolidWorks automation."""

import os
from pathlib import Path
import re
import stat
from time import monotonic


PROJECT_FILES = {"SolidWorks": {".sldprt", ".sldasm", ".slddrw"}, "Origin": {".opj", ".opju"}}
APP_NAME = r"(?P<app>solid\s*works|sw|origin(?:pro)?|oringin)"


def cad_request(text, state):
    """Recognize specific file requests without replacing menu and row selection."""
    if state.get("app") in PROJECT_FILES:
        compact = re.sub(r"[\s，,。]", "", text)
        # 盘符是目录意图，绝不把模糊的「D 盘相关文件」作为文件名打开。
        drive = re.match(r"^(?:(?:帮我|请|再|打开|进入|切到|该)+)(?:(?:本地磁盘|磁盘)([a-z])盘?|([a-z])盘)"
                         r"(?=$|内|里|上|的|中|[:：])", compact, re.I)
        if drive:
            return "CAD目录", (drive[1] or drive[2]).upper() + ":\\"
    ordinal = re.fullmatch(r"(?:打开|选(?:择)?|点)?第([1-9]\d?|[一二三四五六七八九])(?:个|项)(?:文件)?", text)
    if ordinal and state.get("cad_choices"):
        value = ordinal[1]
        return "原生文件候选", int(value) if value.isascii() else "一二三四五六七八九".index(value) + 1
    explicit = (re.fullmatch(rf"用\s*{APP_NAME}\s*(?:帮我)?打开\s*(?P<name>.+)", text, re.I)
                or re.fullmatch(rf"打开\s*{APP_NAME}\s*(?:里(?:面)?的?|中(?:的)?|的|\s+)\s*(?P<name>.+)", text, re.I))
    if explicit:
        app = "SolidWorks" if explicit["app"].casefold().startswith(("solid", "sw")) else "Origin"
        name = re.sub(r"^(?:文件|工程|零件|装配体|图纸)\s+", "", explicit["name"])
    else:
        match = re.fullmatch(r"打开\s*(?P<name>.+)", text)
        if not match:
            return None
        name = match["name"]
        path = Path(name.strip("「」“”\" "))
        app = next((app for app, extensions in PROJECT_FILES.items() if path.suffix.lower() in extensions), None)
        if not app and (state.get("app") == "SolidWorks" or
                        state.get("app") == "Origin" and not state.get("dialog")):
            from desktop import indexed_app
            from realtime_voice import direct_desktop_action

            query = name.strip("「」“”\" ")
            desktop_action = direct_desktop_action(text)
            if ((not desktop_action or desktop_action == ("open_installed", query))
                    and not indexed_app(query)
                    and not re.search(r"文件夹$|菜单$|搜索|设置|软件$|应用$|(?:对话框|窗口)$|[:：]", query)
                    and not re.match(r"(?:文件列表|列表)里", query)):
                app = state["app"]
                name = re.sub(r"^(?:文件|工程|零件|装配体|图纸)\s+", "", name)
    name = name.strip("「」“”\" :：")
    if re.match(r"https?://|www\.", name, re.I):
        return None
    if (app not in PROJECT_FILES or not name or len(name) > 260
            or re.search(r"怎么|如何|是否|能不能|再(?:打开|点|找)|[?!？！，,；;\n]", name)
            or name in {"打开", "文件", "工程", "文件夹", "新建", "取消", "界面", "主界面"}
            or re.fullmatch(r"第[一二三四五六七八九十0-9]+(?:个|行|项)(?:文件)?", name)
            or re.match(r"左栏|左列|右栏|(?:里面|左边|右边|左侧|右侧|窗口)的", name)):
        return None
    return "原生文件", (app, name)


def find_cad_files(app, name, roots, cancel):
    """Search only supplied local directories. Require a complete match set."""
    if cancel.is_set():
        raise InterruptedError("已取消，未发送打开请求。")
    extensions = PROJECT_FILES[app]
    supplied = Path(name)
    if supplied.is_absolute():
        if not supplied.drive or supplied.drive.startswith("\\\\") or supplied.suffix.lower() not in extensions:
            raise ValueError("请指定本机上的 CAD 文件和受支持的扩展名。")
        if not supplied.is_file():
            return []
        resolved = supplied.resolve(strict=True)
        if resolved.drive.startswith("\\\\") or resolved.suffix.lower() not in extensions:
            raise ValueError("该路径指向其他位置或不支持的文件类型。")
        return [resolved]
    if supplied.name != name or supplied.drive or ":" in name:
        raise ValueError("请说文件名或提供本机完整路径。")
    if supplied.suffix.lower() in set().union(*PROJECT_FILES.values()) - extensions:
        raise ValueError(f"文件扩展名与 {app} 不匹配。")
    folders = {}
    for raw, recursive in roots:
        if raw and not str(raw).startswith("\\\\") and Path(raw).is_dir():
            root = Path(raw).resolve()
            folders[root] = recursive or folders.get(root, False)
    if not folders:
        raise ValueError("请先选择已登记的项目目录，或提供文件的完整路径。")
    key = name.casefold()
    exact, partial = set(), set()
    budget, deadline = 12000, monotonic() + 3
    def propagate(error):
        raise error
    for root, recursive in folders.items():
        for folder, directories, files in os.walk(root, onerror=propagate):
            if cancel.is_set():
                raise InterruptedError("已取消，未发送打开请求。")
            budget -= len(files) + len(directories) + 1
            if budget < 0 or monotonic() >= deadline:
                raise ValueError("搜索范围太大，请选择更具体的项目目录或提供完整路径。")
            directories[:] = [d for d in directories if recursive and not d.startswith(".")
                              and d not in {"node_modules", "__pycache__"}
                              and not linked(Path(folder) / d)]
            for file in files:
                path = Path(folder) / file
                if path.suffix.lower() not in extensions or linked(path) or not path.is_file():
                    continue
                if key in (path.name.casefold(), path.stem.casefold()):
                    exact.add(path)
                elif supplied.suffix.lower() not in extensions and key in path.name.casefold():
                    partial.add(path)
    return sorted(exact or partial, key=lambda path: str(path).casefold())


def linked(path):
    return bool(path.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def open_solidworks(request):
    from win32com.client import GetActiveObject, VARIANT
    from pywintypes import com_error
    import pythoncom

    path = Path(request["path"])
    types = {".sldprt": 1, ".sldasm": 2, ".slddrw": 3}
    if not path.is_absolute() or path.suffix.lower() not in types or not path.is_file():
        return "SolidWorks 文件已不可用。"
    try:
        app = GetActiveObject("SldWorks.Application")
        # OpenDoc6 独立返回打开的文档。只读是 2，安静打开是 1。
        error = VARIANT(pythoncom.VT_BYREF | pythoncom.VT_I4, 0)
        warning = VARIANT(pythoncom.VT_BYREF | pythoncom.VT_I4, 0)
        doc = app.OpenDoc6(str(path), types[path.suffix.lower()], 3, "", error, warning)
        if doc is None:
            return f"SolidWorks 未能打开「{path.name}」（错误码 {error.value}）。"
        opened = doc.GetPathName
        opened = opened() if callable(opened) else opened
        if opened and Path(opened).resolve() == path.resolve():
            suffix = f"（加载警告 {warning.value}，请检查引用）" if warning.value else ""
            return f"已打开文件「{path.name}」{suffix}。"
        return f"已提交「{path.name}」，但 SolidWorks 返回的文档路径无法核对。"
    except com_error as error:
        return f"SolidWorks 未返回可核对的文档（COM {error.hresult & 0xffffffff:#010x}）。"

