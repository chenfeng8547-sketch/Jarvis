"""桌面指令只操作当前核对过的窗口；不执行模型生成的代码。"""
import logging
import ctypes
import hashlib
import os
import re
import time
from datetime import date, timedelta
from pathlib import Path

import win32gui
import win32process
from comtypes import COMError
from pywinauto import Desktop
from pywinauto.uia_defines import NoPatternInterfaceError
from desktop import APP_PROCESSES, app_windows, bring_forward, dictated_text
from cad_files import PROJECT_FILES, cad_request


def root(hwnd):
    return win32gui.GetAncestor(hwnd, 3) or hwnd


def bind_app(state, name):
    state.clear()
    state["app"] = name
    hwnd = win32gui.GetForegroundWindow()
    title = win32gui.GetWindowText(hwnd).casefold()
    if name.casefold() in title and title != "splash":
        state["root"] = root(hwnd)


def editable_role(editor, app):
    info = editor.element_info
    return (info.control_type in {"Edit", "Document"} or
            app == "QQ" and info.control_type == "Group"
            and "ExEditor-qq-msg-editor" in info.class_name.split()
            and "msg-input" in editor.parent().element_info.class_name.split())


def editable_control(editor):
    # HTML 页面、聊天记录也可能是 Document。读不到可编辑属性时不输入。
    try:
        return not editor.iface_value.CurrentIsReadOnly
    except NoPatternInterfaceError:
        try:
            return editor.iface_text.DocumentRange.GetAttributeValue(40015) is False
        except NoPatternInterfaceError:
            return False


def focused_draft(hwnd):
    """只返回可编辑目标及其身份。草稿正文不进入后台快照。"""
    from pywinauto.uia_defines import IUIA
    from pywinauto.uia_element_info import UIAElementInfo
    from pywinauto.controls.uiawrapper import UIAWrapper
    import psutil

    pid = win32process.GetWindowThreadProcessId(hwnd)[1]
    app = psutil.Process(pid).name().lower()
    if app not in {"qq.exe", "weixin.exe", "wechat.exe", "msedge.exe", "chrome.exe", "firefox.exe", "notepad.exe",
                   "origin64.exe", "origin.exe", "sldworks.exe"}:
        return None
    automation = IUIA().iuia
    raw = automation.GetFocusedElement()
    if not raw or raw.CurrentIsPassword or not raw.CurrentIsEnabled or raw.CurrentIsOffscreen:
        return None
    editor = UIAWrapper(UIAElementInfo(raw))
    chat = "QQ" if app in APP_PROCESSES["QQ"] else "微信" if app in APP_PROCESSES["微信"] else ""
    if not editable_role(editor, chat):
        return None
    if not editable_control(editor):
        return None
    ancestor = raw
    while ancestor and ancestor.CurrentNativeWindowHandle != hwnd:
        ancestor = automation.ControlViewWalker.GetParentElement(ancestor)
    if not ancestor or win32gui.GetForegroundWindow() != hwnd:
        return None
    title = win32gui.GetWindowText(hwnd)
    room = ""
    if chat:
        window = Desktop(backend="uia").window(handle=hwnd).wrapper_object()
        room = active_contact(window, chat)
        if not room or not composer(window, editor):
            return None
    identity = (hwnd, pid, chat or title, room, tuple(raw.GetRuntimeId()))
    return identity, editor


def verified_composer(target):
    """Return only the exact focused chat composer captured during preview."""
    found = focused_draft(target[0])
    if not found or found[0] != target or not target[3]:
        return None, None
    editor = found[1]
    value = draft_text(editor)
    return (editor, value) if value is not None else (None, None)


def draft_text(editor):
    try:
        return editor.iface_value.CurrentValue
    except NoPatternInterfaceError:
        try:
            return editor.iface_text.DocumentRange.GetText(-1).rstrip("\r\n")
        except NoPatternInterfaceError:
            return None


def send_previewed_reply(target, text, cancel):
    # Recheck the live conversation and exact text. Never type a send key.
    hwnd = target[0]
    _, current = verified_composer(target)
    if cancel.is_set() or current != text:
        return "会话、焦点或草稿已变化，发送已停止。"
    window = Desktop(backend="uia").window(handle=hwnd).wrapper_object()
    buttons = [item for item in window.descendants(control_type="Button") if
               str(item.window_text()).strip() in {"发送", "Send"} and composer(window, item)]
    if len(buttons) != 1:
        return "没有核对到唯一的发送按钮，草稿可在聊天窗口手动发送。"
    button = buttons[0]
    try:
        invoke = button.iface_invoke
    except NoPatternInterfaceError:
        invoke = None
    _, current = verified_composer(target)
    point = tuple(button.rectangle().mid_point())
    if (cancel.is_set() or current != text or not button.is_enabled()
            or win32gui.GetForegroundWindow() != hwnd or root(win32gui.WindowFromPoint(point)) != root(hwnd)):
        return "会话、焦点、草稿或发送按钮已变化，发送已停止。"
    if invoke:
        invoke.Invoke()
    else:
        button.click_input()
    for _ in range(7):
        if cancel.wait(.08):
            break
        if verified_composer(target)[1] == "":
            return "发送已提交，输入框已清空。请以聊天记录为准。"
    return "发送已提交，尚未核对结果。请看聊天记录。"


def remember_draft(window, done):
    import pythoncom
    pythoncom.CoInitialize()
    try:
        while not done.wait(.35):
            try:
                hwnd = win32gui.GetForegroundWindow()
                if hwnd and win32process.GetWindowThreadProcessId(hwnd)[1] == os.getpid():
                    continue
                found = focused_draft(hwnd) if hwnd else None
                if win32gui.GetForegroundWindow() == hwnd:
                    window.draft_target = found[0] if found else None
            except Exception:
                window.draft_target = None
    finally:
        pythoncom.CoUninitialize()


def insert_draft(target, text, cancel, *, replace=None):
    from pywinauto import win32functions, win32structures
    from pywinauto.keyboard import KeyAction, VirtualKeyAction
    if not target:
        return "请先点一下要写入的草稿框或搜索框，再说「帮我输入」；QQ 和微信需要能辨认当前会话。"
    if (not text and not replace) or len(text) > 2000 or any(not ch.isprintable() for ch in text):
        return "一次可以输入一段 2000 字以内的单行文字。"
    hwnd = target[0]
    foreground = win32gui.GetForegroundWindow()
    if cancel.is_set():
        return "已取消输入。"
    if foreground != hwnd:
        if not foreground or win32process.GetWindowThreadProcessId(foreground)[1] != os.getpid():
            return "前台窗口已变化，请重新选中输入框。"
        from desktop import bring_forward
        if not bring_forward(hwnd):
            return "没能切回目标窗口，请点一下输入框。"
    found = focused_draft(hwnd)
    if not found or found[0] != target:
        return "窗口、会话或输入框已变化，请重新选中要写的位置。"
    editor = found[1]
    classes = editor.element_info.class_name.split()
    qq_empty = "ExEditor-qq-msg-editor" in classes and "is-empty" in classes
    expected = None
    if replace is not None:
        if not target[3] or draft_text(editor) != replace:
            return "会话或草稿已变，请重新核对。"
    else:
        try:
            pattern = editor.iface_text
            selection = pattern.GetSelection()
            if selection.Length != 1:
                return "请把光标放在要写的位置。"
            selected = selection.GetElement(0)
            if selected.GetText(1):
                return "已有文字被选中，请先把光标放到要插入的位置，以免替换原草稿。"
            before, after = pattern.DocumentRange.Clone(), pattern.DocumentRange.Clone()
            before.MoveEndpointByRange(1, selected, 0)
            after.MoveEndpointByRange(0, selected, 1)
            expected = text if qq_empty else before.GetText(-1) + text + after.GetText(-1)
        except NoPatternInterfaceError:
            if editor.iface_value.CurrentValue:
                return "已有草稿，这个输入框没有提供光标位置，请换到能核对插入位置的输入框。"
    # 同一批 Unicode 输入保留光标和原草稿；标点、花括号均作为原文输入。
    units = memoryview(text.encode("utf-16-le")).cast("H")
    keys = []
    if replace is not None:
        keys.extend((VirtualKeyAction(17, up=False), VirtualKeyAction(65), VirtualKeyAction(17, down=False)))
    if text:
        keys.extend(KeyAction(chr(unit)) for unit in units)
    else:
        keys.append(VirtualKeyAction(8))
    events = [item for key in keys for item in key.GetInput()]
    packets = (win32structures.INPUT * len(events))(*events)
    latest = focused_draft(hwnd)
    # QQ 刷新聊天区时可能短暂无焦点。只复查一次，识别到不同目标即停止。
    if latest is None and not cancel.wait(.06) and win32gui.GetForegroundWindow() == hwnd:
        latest = focused_draft(hwnd)
    if cancel.is_set() or not latest or latest[0] != target:
        return "已停止，目标变化或本轮已取消。"
    if replace is not None:
        if draft_text(latest[1]) != replace:
            return "草稿已变，未修改。"
    elif expected is not None:
        current = pattern.GetSelection()
        if current.Length != 1:
            return "光标位置已变化，请重新发出输入指令。"
        caret = current.GetElement(0)
        if caret.GetText(1) or caret.CompareEndpoints(0, selected, 0) != 0:
            return "光标或选区已变化，请重新发出输入指令。"
    if any(ctypes.windll.user32.GetAsyncKeyState(key) & 0x8000 for key in (16, 17, 18, 91, 92)):
        return "请松开修饰键后重新发出输入指令。"
    if cancel.is_set() or win32gui.GetForegroundWindow() != hwnd:
        return "已停止，未写入草稿。"
    count = win32functions.SendInput(len(packets), ctypes.byref(packets), ctypes.sizeof(win32structures.INPUT))
    logging.info("桌面草稿输入，正文 %d 字，系统接收 %d 个键盘事件", len(text), count)
    if count != len(packets):
        return "系统只接收了部分输入，请检查草稿。"
    if replace is not None:
        for _ in range(5):
            if cancel.wait(.06):
                break
            if verified_composer(target)[1] == text:
                return f"已核对输入 {len(text)} 个字。" if text else "已核对草稿已清空。"
        return "已提交替换，请核对草稿。"
    for _ in range(5):
        if expected is None or cancel.wait(.06) or win32gui.GetForegroundWindow() != hwnd:
            break
        try:
            observed = pattern.DocumentRange.GetText(-1)
            if (observed.rstrip("\r\n") if qq_empty else observed) == expected:
                return f"已核对输入 {len(text)} 个字。"
        except Exception:
            break
    return "文字输入已发出，请看一下草稿。"


ORDINAL = "一二三四五六七八九"
POSITION = r"第\s*([1-9]\d?|[一二三四五六七八九]?十[一二三四五六七八九]?|[一二三四五六七八九])\s*(?:个|行|项)"
CHAT_APPS = ("QQ", "微信")


def displayed_index(match):
    value = match[1]
    if "十" in value:
        tens, units = value.split("十")
        return 10 * (ORDINAL.index(tens)+1 if tens else 1) + (ORDINAL.index(units)+1 if units else 0) - 1
    return int(value) - 1 if value.isdigit() else ORDINAL.index(value)


CHAT_INPUT = r"打开(?:当前)?(?:聊天|对话)框|打(?:一下|下)?字|输入|写消息|发消息|对话操作"


def chat_input_command(text, state):
    current_app = state.get("app")
    app = current_app if current_app in CHAT_APPS else None
    explicit_app, recipient = None, None
    requested_input = False
    text = re.sub(r"(?<![A-Z])q\s+q(?![A-Z])", "QQ", text, flags=re.I)
    text = re.sub(r"^(?:在|用)\s*(QQ|扣扣|微信)\s*(?:里面|里|中)\s*(?=(?:打开|点|选|第|左))",
                  r"打开\1，", text, flags=re.I)
    for part in re.split(r"[，,。；;]+|\s*(?:然后|接着)\s*|(?<=QQ|微信|扣扣)(?=\s*(?:的)?(?:左列|左边|左侧|第))", text, flags=re.I):
        part = re.sub(r"^(?:(?:然后|接着|再|请|帮我|那就)\s*)+", "", part.strip())
        if part in {"", "在", "对", "给"}:
            continue
        opened = re.fullmatch(r"(?:先)?(?:打开|切到|切回)\s*(QQ|扣扣|微信)(?:\s*(?:的)?(?:主)?界面)?", part, re.I)
        if opened:
            target_app = "微信" if opened[1] == "微信" else "QQ"
            if explicit_app and explicit_app != target_app:
                return None
            explicit_app = app = target_app
            continue
        if re.fullmatch(CHAT_INPUT, part):
            requested_input = True
            continue
        match = re.fullmatch(
            r"(?P<select>打开|点开|选中|选择|点|选)?\s*(?:在|对|给|和)?(?:的)?(?:左边|左侧|左列)?"
            r"(?P<row>" + POSITION + r")(?:的)?(?:联系人|会话)?"
            r"(?:里面|里|中)?\s*(?P<action>" + CHAT_INPUT + r"|聊天框|对话框)?", part)
        if match:
            index = displayed_index(re.fullmatch(POSITION, match["row"]))
            target = f"左列第{index + 1}行"
            requested_input |= bool(match["action"] or match["select"] and "联系人" in part)
        else:
            named = re.fullmatch(r"(?:对|给)(.{1,40}?)\s*(?:" + CHAT_INPUT + r")", part)
            if (not named or app != current_app
                    or named[1].strip().casefold() not in state.get("visible_contact_names", ())):
                return None
            target = named[1].strip()
            requested_input = True
        if recipient and recipient.casefold() != target.casefold():
            return None
        recipient = target
    if not requested_input or not app:
        return None
    if recipient:
        return "联系人输入", (app, recipient)
    if app == current_app:
        return "草稿输入", ""
    return None


def screen_command(question, state):
    text = re.sub(r"^(?:我需要你|我想请你)[\s，,。…]*", "", question.strip("。！？!? "))
    text = re.sub(r"^(?:[嗯呃啊][，,\s]+)*(?:(?:请帮我|请|帮我|然后|继续|再)[，,\s]*)*",
                  "", text.removeprefix("你").lstrip())
    text = re.sub(r"^不是[^，,]+[，,]\s*", "", text)
    if re.match(r"^(?:不要|别|先不|不用|怎么|如何)", text):
        return None
    if re.fullmatch(r"(?:先)?(?:打开|启动|切到|切回)(?P<app>origin(?:pro)?|oringin)(?:的)?(?:主)?界面"
                    r"[，,。；;]?(?:然后|接着)再?(?:打开|进入)(?P=app)(?:里(?:面)?的?|的)文件夹",
                    re.sub(r"\s+", "", text), re.I):
        return "CAD文件入口", "Origin"
    if text in {"确认发送草稿", "确认发送这条草稿", "确认发送当前草稿"}:
        return "回复确认", ""
    inline = re.search(r"(?:[，,。；;]\s*(?:(?:然后|接着|再)\s*)?|(?:然后|接着|再)\s*|(?<=框)\s*)"
                       r"(?:请帮我|帮我|请)?\s*(?:输入|打字|回复)(?:[：:，,。\s]+|(?=\S))(.+)$", text)
    if inline:
        entry = chat_input_command(text[:inline.start()] + "，输入", state)
        if entry and entry[0] == "联系人输入":
            ending = re.search(r"[。！？!?]+$", question.strip())
            tail = inline[1] + (ending[0] if ending else "")
            body = re.sub(r"(?:[，,；;]\s*(?:(?:然后|接着|先)\s*)?|(?:然后|接着|先)\s*)"
                          r"(?:帮我)?(?:别发送|不发送|确认发送|发送)(?:草稿|消息)?[。！？!?]*$", "", tail).strip()
            if body:
                return "联系人输入", (*entry[1], body)
    if action := chat_input_command(text, state):
        return action
    chat_text = re.sub(r"^(?:那就|那|嗯[，,])\s*", "", text)
    chat_box = r"(?:当前|这个)(?:的)?(?:对话|聊天|会话)框"
    directive = r"(?:输入|键入|打字)"
    current = re.fullmatch(rf"(?:在)?{chat_box}\s*(?:里|中)?\s*(?:帮我)?{directive}[：:，,\s]*(.+)", chat_text)
    if not current:
        current = re.fullmatch(rf"{directive}[：:，,\s]+(.+?)[，,；;]\s*(?:在|但|到){chat_box}(?:里|中)?", chat_text)
    if current and (body := current[1].strip()):
        if re.search(rf"[。！？!?；;]\s*(?:不用了|取消|别输入|(?:在)?{chat_box}\s*{directive})", body):
            return "草稿输入", ""
        ending = re.search(r"[。！？!?]+$", question.strip())
        return "草稿输入", body + (ending[0] if ending and body[-1] not in "。！？!?" else "")
    if re.fullmatch(rf"(?:关闭|关掉|收起){chat_box}", chat_text):
        return "关闭聊天", ""
    if state.get("app") in CHAT_APPS or state.get("chat_target"):
        if re.fullmatch(r"(?:在(?:QQ|微信)(?:里|界面)?\s*)?(?:帮我|请)?"
                        r"(?:(?:点击|点一下|点)?(?:右下角的)?(?:确认)?发送(?:(?:当前|这条)的?)?(?:草稿|消息|对话|按钮)?"
                        r"(?:[，,]\s*(?:右下角的)?(?:点击|点)?发送)?|发吧|把(?:当前|这条)(?:草稿|消息)?发出去)",
                        chat_text, re.I):
            return "回复确认", ""
        if re.fullmatch(r"(?:(?:删除|删|清空|清掉)[，,\s]*)+(?:当前|这条|这个)?草稿", chat_text):
            return "清空草稿", ""
        if re.fullmatch(r"(?:帮我|请)?(?:关闭|关掉|收起)(?:当前|这个|这条)?(?:聊天|对话|会话)(?:窗口|框)?", text):
            return "关闭聊天", ""
        remove = re.fullmatch(r"(?:(?:帮我)?重新(?:输入|打(?:一下)?字)[，,]\s*)?把[，,\s]*"
                              r"(?:(?:草稿|刚才输入的(?:句子|语句|内容|文字))(?:里面中的|里面的?|中的?|里的?)[，,：:\s]*)?"
                              r"(.+?)(?:(?:给|被)?(?:去掉|删掉|删除))", text)
        if remove:
            fragment = remove[1].strip(" 「」“”")
            if fragment:
                return "草稿删字", fragment
        rewrite = re.fullmatch(r"(?:(?:帮我)?重新(?:帮我)?(?:输入|打(?:一下|下)?字)|重写(?:当前|这条)?草稿|把(?:当前|这条)?草稿改成|改成|换成)"
                               r"(?:[\s，,：:]+)?(.*)", chat_text)
        if rewrite:
            body = rewrite[1].strip()
            ending = re.search(r"[。！？!?]+$", question.strip())
            return "草稿重写", body + (ending[0] if body and ending else "")
        if state.get("draft_prompt", 0) > time.monotonic() and text == "取消":
            return "取消改写", ""
        if (state.get("draft_prompt", 0) > time.monotonic() and text
                and not re.match(r"^(?:打开|切到|关闭|关掉|发送|点击|点|列出|选择|查|换人|暂停|停止|不要|不用|算了|取消)", text)):
            mode = "草稿输入" if state.get("draft_prompt_mode") == "input" else "草稿重写"
            source = question.strip()
            explicit = re.fullmatch(r"(?:(?:然后|接着|再)[，,\s]*)*(?:帮我|请)?(?:输入|键入|打字)"
                                    r"[：:，,。\s]*(.+)", source)
            return mode, (explicit[1] if explicit else dictated_text(source)) or source
    if re.fullmatch(r"(?:(?:用|让)\s*)?open\s*claw\s*(?:(?:看看|看一下|查看|观察)(?:当前)?(?:窗口|界面|电脑|屏幕)"
                    r"|(?:接手|接管)(?:当前)?(?:桌面|窗口)?)", text, re.I):
        return "OpenClaw观察", ""
    if menu := re.fullmatch(r"(?:(?:用|让)\s*)?open\s*claw\s*(?:点击|点开|点一下|点|展开|打开)\s*(文件|查看|帮助)(?:菜单)?", text, re.I):
        return "OpenClaw菜单", menu[1]
    if menu := re.fullmatch(r"(?:点击|点开|点|展开|打开)\s*(文件|查看|帮助)菜单", text):
        return "点击", menu[1]
    draft = re.fullmatch(
        r"给\s*(.{1,40}?)\s*(?:拟|写)(?:一条|一段|一个|个)?\s*(QQ|微信)?\s*(?:回复|消息)"
        r"(?:\s*[：:，,]\s*(?:说[：:]?\s*)?(.+))?", text, re.I)
    if draft:
        app = ("QQ" if draft[2] and draft[2].casefold() == "qq" else draft[2]) or (
            state.get("app") if state.get("app") in CHAT_APPS else "QQ")
        return "回复预览", (app, draft[1].strip(" 「」“”"), draft[3] or "")
    contact = re.fullmatch(
        r"(?:在|用)?\s*(微信|QQ)?\s*(?:左边|左侧|左列)?\s*"
        r"(?:(?:点击|点开|点|选中|选择|切到|打开)\s*(微信|QQ)?\s*(?:的|里)?(?:左边|左侧|左列)?\s*)?"
        r"(?:的)?(?:联系人|会话|聊天)(?:\s*[：:])?\s*(.+)", text, re.I)
    contact_row = re.fullmatch(
        r"(?:(?:点击|点开|点|选中|选择|切到|打开)\s*)?(微信|QQ)?\s*(?:的|里)?"
        r"\s*(?:左边|左侧|左列)\s*(" + POSITION + r")(?:的)?(?:联系人|会话|聊天)?", text, re.I)
    match = contact or contact_row
    if match:
        app = (contact[1] or contact[2]) if contact else contact_row[1]
        if app or state.get("app") in CHAT_APPS:
            app = "QQ" if app and app.casefold() == "qq" else app
            target = contact[3] if contact else '左列' + contact_row[2]
            if contact and re.search(r"左边|左侧|左列", text) and re.fullmatch(POSITION, target):
                target = "左列" + target
            return "联系人", (app or state["app"], target)
    exact_row = re.fullmatch(r"(?:选择|选|点|打开)?" + POSITION, text)
    if state.get("window_choices") and (pick := re.fullmatch(r"(?:选择|选|打开)?(第[一二三四五六七八九1-9]个)", text)):
        return "点击", pick[1]
    if exact_row and state.get("contact_choices"):
        return "联系人", (state["app"], text)
    if state.get("app") in CHAT_APPS:
        # 本机转写回放中的序数同音，只在明确点选联系人时承接。
        text = re.sub(r"^((?:打开|点开|点|选择|选|切到)(?:左边|左侧|左列)?)地异行(?=(?:的)?(?:联系人|会话)$)",
                      r"\1第一行", text)
        chat_row = re.fullmatch(r"(?:打开|点开|点|选择|选|切到)?(?:左边|左侧|左列)?"
                                r"(?P<row>" + POSITION + r")(?:的)?(?:联系人|会话)?", text)
        if chat_row:
            return "联系人", (state["app"], "左列" + chat_row["row"])
        if re.fullmatch(r"(?:列出|看看|查看|有哪些)(?:左列|左侧|可见|当前)?(?:的)?(?:联系人|会话)", text):
            return "会话列表", state["app"]
        if text.casefold() in state.get("visible_contact_names", ()):
            return "联系人", (state["app"], text)
        opened = re.fullmatch(r"(?:打开|点开)\s*(.+)", text)
        if opened and opened[1].casefold() in state.get("visible_contact_names", ()):
            return "联系人", (state["app"], opened[1])
        by_name = re.fullmatch(r"(?:点开|打开|选中|选择|切到)\s*(?:和)?(.+?)的(?:聊天|会话)", text)
        by_name = by_name or re.fullmatch(r"(?:选中|选择|切到)\s*(.+)", text)
        if by_name and not exact_row:
            return "联系人", (state['app'], by_name[1])
    project_app = state.get("app")
    if project_app in PROJECT_FILES:
        if re.fullmatch(r"(?:撤回|后退|退回|回到|返回)(?:到?(?:上一个|刚才的)(?:文件夹|目录))?", text):
            return "文件夹后退", ""
        if re.fullmatch(r"(?:打开|点开)(?:你)?(?:当下|当前|现在|刚才)?识别(?:到|出|出来)?的(?:那个|这个)?(?:工程)?文件", text):
            return "打开识别文件", ""
    if project_app in PROJECT_FILES and state.get("dialog"):
        text = re.sub(r"^(?:no|嗯|哦)[，,、 ]+", "", text, flags=re.I)
        pending = state.get("folder_choices")
        row = re.fullmatch(
            r"(?:帮我)?(?:点击|点开|点|打开|进入|选择|选)?\s*"
            r"(?P<side>左侧|左边|左列|左栏|右侧|右边|右列|右栏)?(?:的)?"
            r"(?:在)?\s*(?P<row>" + POSITION + r")(?:的)?(?P<kind>文件夹|目录|文件)?", text)
        if pending and not row and not re.match(r"^(?:不是|别|不要|不用)", text):
            row = re.fullmatch(r"(?:(?:" + POSITION + r"|[李第]奇[杭航行])[，,]\s*)?(?P<row>" + POSITION +
                               r")\s*(?:看到了?没有|能看到吗)", text)
        if row:
            side, kind = (row.groupdict().get(key) for key in ("side", "kind"))
            if side and side.startswith("左") and kind != "文件":
                return "导航目录", row["row"]
            if kind in {"文件夹", "目录"} or (pending and not side and kind != "文件"):
                return ("导航目录" if pending and pending[0] and not side else "列表目录"), row["row"]
            if not state.get("cad_choices") or side or kind == "文件" or row["row"].endswith("行"):
                return "可见文件", row["row"]
        spoken_name = re.fullmatch(
            r"(?P<kind>文件夹|文件)(?:的)?名(?:字)?(?:是|叫)\s*(?P<name>.+?)"
            r"(?:[，, ]*[一二三四五六七八九十0-9]+\s*个(?:英文)?字母(?:的那个)?)?", text)
        if spoken_name:
            name = re.sub(r"\s*的那个$", "", spoken_name["name"].strip(" 「」“”\""))
            if spoken_name["kind"] == "文件夹" or pending and cad_label_key(name) in pending[2]:
                return ("导航目录" if pending and pending[0] else "列表目录"), name
            return "可见文件", name
        if pending and cad_label_key(text) in pending[2]:
            return ("导航目录" if pending[0] else "列表目录"), text
        if text in {"在", "嗯", "哦", "啊", "对", "好的", "不"}:
            return None
    if request := cad_request(text, state):
        return request
    if re.fullmatch(r"(?:打开文件(?:选择)?(?:对话框|窗口)?|选个文件|打开工程(?:对话框|窗口)?)", text):
        return ("点击", "打开") if project_app in PROJECT_FILES else ("文件入口", "")
    if project_app in PROJECT_FILES:
        nav = re.fullmatch(r"(?:打开|进入|点开|点击|点|选中|选择|进)?(?:左列|左栏|左边|左侧|导航栏|导航窗格)(?:里|上)?的?\s*(.*)", text)
        if nav:
            return "导航目录", nav[1].strip(" 「」“”").removeprefix("文件夹").strip()
        folder = re.fullmatch(r"(?:进入|打开|点开)\s*(?:里面的|右侧的|列表里的)?(?:文件夹\s*([^，,]+)|([^，,]+?)文件夹)", text)
        if folder:
            name = (folder[1] or folder[2]).strip(" 「」“”")
            return "列表目录", re.sub(r"\s*的(?:那个)?$", "", name)
        inner = re.fullmatch(r"(?:打开|点开|选择)(?:里面的|右边的|右侧的)\s*(.+)", text)
        if inner:
            return "可见文件", inner[1].removeprefix("文件").strip()
        if re.fullmatch(r"把(?:它的?)?(?:左上角的?)?文件(?:文件|菜单)?(?:点开|打开)", text):
            return "点击", "文件"
    file = re.fullmatch(r"(?:打开|选中|选择)\s*(?:文件列表里(?:面)?的|列表里(?:面)?的)?\s*(.+)", text)
    if project_app in PROJECT_FILES and re.match(r"^打开(?:文件列表|列表)里(?:面)?的", text) and file:
        return "可见文件", file[1]
    if project_app in PROJECT_FILES and state.get("dialog"):
        if exact_row:
            return "可见文件", text
        if file and file[1] not in {"文件", "新建", "打开", "取消"}:
            return "可见文件", file[1].removesuffix("文件") if re.fullmatch(POSITION + "文件", file[1]) else file[1]
        if len(text) < 100 and not re.search(r"[？?]|为什么|怎么|解释|^(?:点|选|进入|返回|打开|取消|新建)", text):
            return "可见文件", text
    if text in ("为什么这么点", "为什么这样点"):
        return ("解释", "") if state else None
    if text in ("看看当前窗口", "看看屏幕", "看一下当前窗口", "看一下电脑", "看一下屏幕"):
        return "观察", ""
    if text in ("取消", "返回上一层", "打开", "新建"):
        return "点击", text
    match = re.fullmatch(r"(?:点击|点开|点一下|点|选择|选)(.+)", text)
    if match:
        return "点击", match[1].strip()
    if text.startswith(("进入", "进到", "进桌面", "进当前")):
        path = text.removeprefix("进入").removeprefix("进到").removeprefix("进").strip()
        return ("目录后查找",path) if re.search(r"[，,]\s*再找",path) else ("目录",path)
    if state.get("dialog") and len(text) < 100 and not re.search(r"[？?]|为什么|怎么|聊|解释", text):
        return "文件", text.removeprefix("打开").strip()
    return None


def label(value):
    return re.sub(r"\([A-Za-z]\)|[&….\s]", "", value.split("\t")[0]).casefold()


def is_open_dialog(hwnd):
    return bool(hwnd) and win32gui.GetClassName(hwnd) == "#32770" and bool(
        re.fullmatch(r"(?:打开(?:文件|工程|项目)?|Open(?: (?:File|Project|Document))?)",
                     win32gui.GetWindowText(hwnd).strip(), re.I))


def owned_open_dialog(family):
    dialogs = []

    def collect(hwnd, _):
        if win32gui.IsWindowVisible(hwnd) and is_open_dialog(hwnd) and root(hwnd) == family:
            dialogs.append(hwnd)

    win32gui.EnumWindows(collect, None)
    return dialogs[0] if len(dialogs) == 1 else None


def guarded_window(state, cancel, *, resume_cad=False, resume_application=False):
    hwnd = win32gui.GetForegroundWindow()
    if not hwnd or cancel.is_set():
        raise InterruptedError("桌面步骤已取消。")
    family = root(hwnd)
    title = win32gui.GetWindowText(hwnd)
    if win32process.GetWindowThreadProcessId(hwnd)[1] == os.getpid():
        app = state.get("app")
        can_resume = (resume_cad and app in PROJECT_FILES) or (resume_application and app in APP_PROCESSES)
        if not can_resume:
            raise RuntimeError("现在前台是 Jarvis，请先切到目标窗口，再用语音指挥。")
        _, windows = app_windows(app)
        candidates = [h for h, _, _ in windows if not state.get("root") or h == state["root"]]
        if len(candidates) != 1:
            raise RuntimeError(f"没找到唯一可继续的 {app} 主窗口。请先切到目标工程窗口。")
        target = candidates[0]
        popup = ctypes.windll.user32.GetLastActivePopup(target)
        if popup and popup != target and root(popup) == target and win32gui.IsWindowVisible(popup):
            target = popup
        elif dialog := owned_open_dialog(target):
            target = dialog
        if cancel.is_set() or not bring_forward(target):
            raise RuntimeError(f"还未切回 {app}。请把目标窗口切到前台。")
        return guarded_window(state, cancel)
    if state.get("root") != family:
        app = state.get("app", "")
        if state.get("root") or (app and app.casefold() not in win32gui.GetWindowText(family).casefold()):
            raise RuntimeError("前台窗口已变化或应用还在启动。我没有点；请切回目标窗口，或说“看看当前窗口”重新定位。")
        state["root"] = family
    if title.casefold() == "splash":
        raise RuntimeError("应用还在启动画面。")
    popup = ctypes.windll.user32.GetLastActivePopup(family)
    if hwnd == family and popup != hwnd and win32gui.IsWindowVisible(popup) and win32gui.GetClassName(popup) == "#32770":
        if resume_cad and state.get("app") in PROJECT_FILES and is_open_dialog(popup) and bring_forward(popup):
            return guarded_window(state, cancel)
        raise RuntimeError("当前有「"+win32gui.GetWindowText(popup)+"」对话框，请先处理它。")
    if resume_cad and state.get("app") in PROJECT_FILES and hwnd == family:
        dialog = owned_open_dialog(family)
        if dialog and not cancel.is_set():
            if bring_forward(dialog):
                return guarded_window(state, cancel)
            raise RuntimeError("文件选择窗口已经打开，请切到该窗口再继续。")
        if not win32gui.IsWindowEnabled(hwnd):
            raise RuntimeError("应用主窗口正在等待弹窗，请先处理屏幕上的提示。")
    return hwnd


def snapshot(hwnd):
    desktop = Desktop(backend="uia")
    window = desktop.window(handle=hwnd).wrapper_object()
    menus = [w for w in desktop.windows(process=window.process_id(), control_type="Menu")
             if w.is_visible() and w.handle != hwnd and root(w.handle) == root(hwnd)]
    items = (menus[0] if len(menus) == 1 else window).descendants()
    return window, [e for e in items if e.is_visible() and e.is_enabled() and e.window_text()]


def origin_file_menu(items):
    return any(e.element_info.control_type == "Menu" and label(e.window_text()) in {"文件", "file"}
               and e.rectangle().width() > 0 for e in items)


DIALOG_ADDRESS = re.compile(r"(?:地址|Address)\s*[:：]\s*(.+)", re.I)


def dialog_address(window):
    return next((text for control in window.descendants(control_type="ToolBar")
                 if DIALOG_ADDRESS.match(text := control.window_text())), "")


def dialog_folder(address):
    match = DIALOG_ADDRESS.match(address)
    if match:
        address = match[1].strip()
        drive = re.fullmatch(r"(?:.*\s)?\(([A-Z]):\)", address, re.I)
        path = Path(drive[1].upper() + ":\\") if drive else Path(address)
        if path.is_absolute() and path.is_dir():
            return path
        # 公共打开框会把已知目录显示为“下载”等本地化名称，实际路径可能已重定向。
        known = {"下载": "Downloads", "downloads": "Downloads", "桌面": "Desktop",
                 "desktop": "Desktop", "文档": "Personal", "documents": "Personal",
                 "图片": "My Pictures", "pictures": "My Pictures", "音乐": "My Music",
                 "music": "My Music", "视频": "My Video", "videos": "My Video"}
        if key := known.get(address.casefold()):
            from win32com.client import Dispatch
            shell_folder = Dispatch("Shell.Application").NameSpace("shell:" + key)
            if shell_folder and (resolved := Path(shell_folder.Self.Path)).is_absolute() and resolved.is_dir():
                return resolved
    return None


def displayed_rows(window, *, left_only=False):
    rect = window.rectangle()
    rows = []
    for row in window.descendants():
        info = row.element_info
        if info.control_type not in {"ListItem", "DataItem"} or not row.is_visible() or not row.is_enabled():
            continue
        box = row.rectangle()
        point = tuple(box.mid_point())
        if not (rect.left < point[0] < rect.right and rect.top < point[1] < rect.bottom):
            continue
        if left_only and point[0] >= rect.left + rect.width() * .5:
            continue
        name = row.window_text().strip()
        if name and name not in {"搜索", "联系人", "群聊", "最近", "消息", "更多", "聊天", "网络搜索"}:
            rows.append((name, point, tuple(info.element.GetRuntimeId()), row))
    return sorted(rows, key=lambda item: (item[1][1], item[1][0]))


def cad_label_key(name):
    return re.sub(r"\s+", "", name).casefold()


def file_dialog_rows(window):
    lists = [control for control in window.descendants(control_type="List") if control.is_visible()]
    return displayed_rows(lists[0]) if len(lists) == 1 else displayed_rows(window)


def composer(window, editor):
    # 聊天编辑区位于右下方，搜索框和聊天记录区域不属于草稿目的地。
    rect = window.rectangle()
    box = editor.rectangle()
    return (editor.is_enabled() and editor.is_visible() and
            box.left >= rect.left + rect.width() * .15 and
            box.top >= rect.top + rect.height() * .47 and box.right <= rect.right)


def qq_contact_pane(window):
    panes = [e for e in window.descendants(control_type="Pane")
             if "recent-contact-list" in e.element_info.class_name.split()]
    return panes[0] if len(panes) == 1 else None


def qq_main_window(windows):
    desktop = Desktop(backend="uia")
    choices = []
    for item in windows:
        window = desktop.window(handle=item[0]).wrapper_object()
        if qq_contact_pane(window) is not None:
            choices.append((item, window))
    if len(choices) == 1:
        return choices[0][0]
    # QQ 主窗和独立会话窗都可能有列表。优先保留正在使用的会话窗。
    visible = [choice for choice in choices if not win32gui.IsIconic(choice[0][0])]
    if len(visible) == 1:
        return visible[0][0]
    foreground = win32gui.GetForegroundWindow()
    if current := next((item for item, _ in visible if item[0] == foreground), None):
        return current
    candidates = visible or choices
    composing = [item for item, window in candidates if any(
        "ExEditor-qq-msg-editor" in editor.element_info.class_name.split()
        for editor in window.descendants(control_type="Group"))]
    if len(composing) == 1:
        return composing[0]
    main = [item for item, _ in candidates if item[2] == "QQ"]
    return main[0] if len(main) == 1 else None


def qq_contact_rows(window):
    pane = qq_contact_pane(window)
    if pane is None:
        return []
    bounds = pane.rectangle()
    rows = []
    for row in pane.children(control_type="Group"):
        if ("recent-contact-item" not in row.element_info.class_name.split()
                or not row.is_visible() or not row.is_enabled()):
            continue
        box = row.rectangle()
        point = tuple(box.mid_point())
        if not (bounds.left < point[0] < bounds.right and bounds.top <= point[1] < bounds.bottom):
            continue
        # 标题在头像右边的上半行。排除下半行的消息预览和右侧时间。
        title = next((text.window_text().strip() for text in row.descendants(control_type="Text")
                      if text.is_visible() and box.left < text.rectangle().left < point[0]
                      and box.top <= text.rectangle().top < point[1] and text.window_text().strip()), "")
        rows.append((title, point, tuple(row.element_info.element.GetRuntimeId()), row))
    return sorted(rows, key=lambda item: item[1][1])


def contact_header(window, name, app):
    if app == "QQ":
        headers = [e for e in window.descendants(control_type="Button")
                   if "chat-header__contact-name" in e.element_info.class_name.split() and e.is_visible()]
        if headers:
            return len(headers) == 1 and headers[0].window_text().strip() == name
    title = window.window_text().strip()
    if title == name:
        return True
    rect = window.rectangle()
    for item in window.descendants(control_type="Text"):
        if not item.is_visible() or item.window_text().strip() != name:
            continue
        box = item.rectangle()
        if box.left >= rect.left + rect.width() * .24 and box.top < rect.top + rect.height() * .20:
            return True
    return False


def active_contact(window, app):
    selected = []
    rows = qq_contact_rows(window) if app == "QQ" else []
    if rows:
        selected = [(name, runtime_id) for name, _, runtime_id, row in rows
                    if name and "recent-contact-item--selected" in row.element_info.class_name.split()]
    else:
        for name, _, runtime_id, row in displayed_rows(window, left_only=True):
            try:
                if row.iface_selection_item.CurrentIsSelected:
                    selected.append((name, runtime_id))
            except NoPatternInterfaceError:
                continue
    if len(selected) == 1 and contact_header(window, selected[0][0], app):
        return selected[0]
    return None


def close_chat(target, cancel):
    hwnd, _, app, room, _ = target
    if app != "QQ":
        return "请在微信界面关闭当前会话，我暂时无法核对会话关闭控件。"
    if cancel.is_set() or win32gui.GetForegroundWindow() != hwnd:
        return "当前窗口已变化，请切回要关闭的会话。"
    window = Desktop(backend="uia").window(handle=hwnd).wrapper_object()
    if active_contact(window, app) != room:
        return "当前会话已变，请重新选择。"
    rows = [(point, row) for _, point, rid, row in qq_contact_rows(window) if rid == room[1]]
    if len(rows) != 1:
        return "没有核对到唯一的会话行，未关闭。"
    point, row = rows[0]
    if cancel.is_set() or win32gui.GetForegroundWindow() != hwnd or root(win32gui.WindowFromPoint(point)) != root(hwnd):
        return "会话窗口已变，未关闭。"
    row.click_input()
    for _ in range(8):
        if cancel.wait(.08) or win32gui.GetForegroundWindow() != hwnd:
            break
        if active_contact(window, app) is None and not contact_header(window, room[0], app):
            return "已关闭当前 QQ 会话。"
    return "已请求关闭当前会话，请核对 QQ。"


def wechat_picture(hwnd):
    import numpy as np
    from PIL import ImageGrab
    if win32gui.GetForegroundWindow() != hwnd or win32gui.IsIconic(hwnd):
        return None
    box = win32gui.GetWindowRect(hwnd)
    # Qt 窗口的桌面合成有时仍是上一帧，优先请当前前台窗口绘制自己的客户区。
    import win32ui
    width, height = box[2]-box[0], box[3]-box[1]
    source = win32ui.CreateDCFromHandle(win32gui.CreateDC("DISPLAY", None, None))
    buffer = source.CreateCompatibleDC()
    bitmap = win32ui.CreateBitmap()
    pixels = None
    try:
        bitmap.CreateCompatibleBitmap(source, width, height)
        old = buffer.SelectObject(bitmap)
        try:
            if ctypes.windll.user32.PrintWindow(hwnd, buffer.GetSafeHdc(), 2):
                drawn = np.frombuffer(bitmap.GetBitmapBits(True), np.uint8).reshape(height, width, 4)
                if drawn[::8, ::8, 0].std() > 4:
                    pixels = drawn[:, :, :3].copy()
        finally:
            buffer.SelectObject(old)
    finally:
        buffer.DeleteDC()
        source.DeleteDC()
        win32gui.DeleteObject(bitmap.GetHandle())
    if pixels is None:
        pixels = np.asarray(ImageGrab.grab(bbox=box, all_screens=True))[:, :, ::-1].copy()
    return (box, pixels) if win32gui.GetForegroundWindow() == hwnd and box == win32gui.GetWindowRect(hwnd) else None


def read_labels(image):
    from rapidocr_onnxruntime import RapidOCR
    if not hasattr(screen_step, "ocr"):
        screen_step.ocr = RapidOCR(intra_op_num_threads=2, inter_op_num_threads=1)
    rows, _ = screen_step.ocr(image.copy())
    return [(box, name.strip()) for box, name, score in rows or () if float(score) >= .60 and name.strip()]


def wechat_picture_rows(hwnd):
    """用同列等距头像确定行号，在每个头像右侧的标题行读取名字。"""
    import cv2
    import numpy as np
    picture = wechat_picture(hwnd)
    if picture is None:
        return []
    (left, top, _, _), pixels = picture
    height, width = pixels.shape[:2]
    scale = ctypes.windll.user32.GetDpiForWindow(hwnd) / 96 or 1
    edge = cv2.Canny(pixels[:, :width//3], 40, 100)
    edge = cv2.morphologyEx(edge, cv2.MORPH_CLOSE, np.ones((3, 3), np.uint8))
    contours, _ = cv2.findContours(edge, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
    squares = sorted((x+w//2, y+h//2, w) for c in contours for x,y,w,h in [cv2.boundingRect(c)]
                     if 28*scale <= w <= 46*scale and .83 < w/h < 1.16
                     and 52*scale < x < 120*scale)
    groups = []
    for cx, cy, size in squares:
        group = next((g for g in groups if abs(g[0][0]-cx) < 6*scale), None)
        if group is None:
            groups.append([(cx, cy, size)])
        elif all(abs(y-cy) > 9*scale for _,y,_ in group):
            group.append((cx,cy,size))
    columns = []
    for group in groups:
        group.sort(key=lambda p:p[1])
        if len(group) < 3 or not 62*scale < group[0][1] < 123*scale:
            continue
        pitch = float(np.median(np.diff([p[1] for p in group])))
        if not 46*scale <= pitch <= 80*scale:
            continue
        prefix = group[:1]
        for p in group[1:]:
            if abs(p[1]-prefix[-1][1]-pitch) > pitch*.16:
                break
            prefix.append(p)
        if len(prefix) >= 3:
            columns.append(prefix)
    if len(columns) != 1:
        return []
    points = columns[0]
    x0 = int(np.median([x+w/2 for x,_,w in points]))
    labels = read_labels(pixels[:, x0:min(width, x0+int(210*scale))])
    rows = []
    for cx, cy, size in points:
        names = [name for box,name in labels if box[0][0] < 30*scale and
                 cy-size*.65 <= (box[0][1]+box[2][1])/2 < cy-size*.02]
        radius = size // 4
        avatar = pixels[cy-radius:cy+radius, cx-radius:cx+radius]
        identity = hashlib.sha256(avatar.tobytes()).digest()
        rows.append((names[0] if len(names)==1 else "", (left+x0+int(20*scale),top+cy), identity, None))
    return rows


def visible_contacts(window, app, hwnd):
    if app == "QQ" and (rows := qq_contact_rows(window)):
        return rows
    rows = displayed_rows(window, left_only=True)
    return wechat_picture_rows(hwnd) if not rows and app == "微信" else rows


def select_contact(state, app, target, cancel, *, listing=False):
    hwnd = win32gui.GetForegroundWindow()
    _, windows = app_windows(app)
    if app == "QQ" and len(windows) > 1 and (main := qq_main_window(windows)):
        windows = [main]
    if hwnd not in {item[0] for item in windows}:
        if len(windows) != 1:
            return f"请先打开并切到唯一的{app}聊天窗口。"
        hwnd = windows[0][0]
        if cancel.is_set() or not bring_forward(hwnd):
            return f"请先切到{app}聊天窗口。"
    if cancel.is_set():
        return "已取消选择联系人。"
    if win32gui.GetForegroundWindow() != hwnd:
        return "微信或 QQ 窗口已切换，请重新选择。"
    # Qt 主窗口有时已经拿到焦点，实际堆叠顺序仍落在其他桌面窗口后面。
    import win32con
    win32gui.SetWindowPos(hwnd, win32con.HWND_TOP, 0, 0, 0, 0,
                          win32con.SWP_NOSIZE | win32con.SWP_NOMOVE | win32con.SWP_NOACTIVATE)
    if state.get("app") != app or state.get("root") != root(hwnd):
        state.clear()
        state.update(app=app, root=root(hwnd))
    window = Desktop(backend="uia").window(handle=hwnd).wrapper_object()
    rows = visible_contacts(window, app, hwnd)
    state["visible_contact_names"] = tuple(r[0].casefold() for r in rows if r[0])
    if listing:
        return ("当前可见：" + "；".join(f"第{i}行 {r[0] or '名字未读清'}" for i,r in enumerate(rows,1))
                if rows else "没有读到会话行，请切到微信或 QQ 的聊天列表。")
    numbered = re.fullmatch(r"(?:左列|点|打开|选择|选)?" + POSITION + r"(?:联系人|会话)?", target)
    prior = state.pop("contact_choices", None)
    duplicate = False
    def identity(items):
        return [(name, point, runtime_id) for name, point, runtime_id, _ in items]

    if numbered:
        options = rows
        if prior and not target.startswith("左列"):
            duplicate = True
            if prior[0] != identity(rows):
                return "联系人列表已经变动，请重新说名字或行号。"
            options = prior[1]
        index = displayed_index(numbered)
        if not 0 <= index < len(options):
            return f"当前只核对到 {len(options)} 行联系人。"
        matches = [options[index]]
    else:
        target = target.strip(" 「」“”")
        matches = [item for item in rows if item[0].casefold() == target.casefold()]
        if not matches:
            search = [e for e in window.descendants(control_type="Edit")
                      if e.is_visible() and e.is_enabled() and
                      label(e.window_text()) in {"搜索", "搜索联系人", "search"} and
                      e.rectangle().top < window.rectangle().top + window.rectangle().height() * .20]
            if len(search) == 1 and not cancel.is_set() and win32gui.GetForegroundWindow() == hwnd:
                search[0].set_edit_text(target)
                if cancel.wait(.45) or win32gui.GetForegroundWindow() != hwnd:
                    return "已停止选择联系人。"
                rows = displayed_rows(window, left_only=True)
                matches = [item for item in rows if item[0].casefold() == target.casefold()]
        if len(matches) > 1:
            state["contact_choices"] = (identity(rows), matches)
            return "有多个同名会话，请对照屏幕选择：" + "；".join(
                f"第{i}个在可见列表第{rows.index(item) + 1}行" for i, item in enumerate(matches[:9], 1))
        if not matches:
            return f"没能在{app}的可见列表或搜索结果中核对这个联系人。"
    name, point, runtime_id, _ = matches[0]
    if not name and not numbered:
        return "这一行的名字没有读清，请调整列表后再试。"
    latest = visible_contacts(window, app, hwnd)
    if numbered and not duplicate:
        index = rows.index(matches[0]) + 1
        unchanged = identity(latest[:index]) == identity(rows[:index])
    elif not duplicate and len(matches) == 1:
        unchanged = identity([r for r in latest if r[0].casefold() == name.casefold()]) == identity(matches)
    else:
        unchanged = identity(latest) == identity(rows)
    if (cancel.is_set() or win32gui.GetForegroundWindow() != hwnd or not unchanged
            or root(win32gui.WindowFromPoint(point)) != root(hwnd)):
        return "联系人列表或窗口变了，请重新指定。"
    selected = next(item[3] for item in latest if item[2] == runtime_id and item[1] == point)
    if selected is None:
        import win32api
        win32api.SetCursorPos(point)
        if (cancel.is_set() or win32api.GetCursorPos() != point or win32gui.GetForegroundWindow() != hwnd
                or root(win32gui.WindowFromPoint(point)) != root(hwnd)):
            return "会话行已被遮挡，请切回微信。"
        win32api.mouse_event(win32con.MOUSEEVENTF_LEFTDOWN, 0, 0)
        win32api.mouse_event(win32con.MOUSEEVENTF_LEFTUP, 0, 0)
        for delay in (.35, .45):
            if cancel.wait(delay) or not (picture := wechat_picture(hwnd)):
                break
            (left, top, _, _), pixels = picture
            scale = ctypes.windll.user32.GetDpiForWindow(hwnd) / 96 or 1
            header = pixels[:int(84*scale), point[0]-left+int(145*scale):]
            if name and header.size and any(re.sub(r"\s*[（(]\d+[)）]$", "", t).strip().casefold() == name.casefold()
                                   for _,t in read_labels(header)):
                return f"已打开「{name}」的会话。"
        return "已点击选定行，尚未读清聊天标题，请核对屏幕。"
    room = active_contact(window, app)
    # QQ 再点已选会话会收起聊天区。已有正确会话时直接核对输入框。
    if room != (name, runtime_id):
        selected.click_input()
        for _ in range(8):
            if cancel.wait(.08) or win32gui.GetForegroundWindow() != hwnd:
                return "已停止，请核对当前聊天窗口。"
            room = active_contact(window, app)
            if room and room[0] == name and (room[1] == runtime_id or
                    (not duplicate and sum(row[0] == name for row in rows) == 1)):
                break
        else:
            return "已点击这行，但还无法核对聊天标题和会话。"
    if (found := focused_draft(hwnd)) and found[0][3] == room and not cancel.is_set():
        state["chat_target"] = found[0]
        return f"已选中「{name}」，可以说「帮我回复」加上正文。"
    editors = [e for e in window.descendants() if editable_role(e, app)
               and composer(window, e) and editable_control(e)]
    if len(editors) != 1:
        return f"已选中「{name}」，请点一下该会话的消息输入框。"
    if cancel.is_set() or win32gui.GetForegroundWindow() != hwnd or active_contact(window, app) != room:
        return "会话已变化，未聚焦输入框。"
    editors[0].set_focus()
    for delay in (0, .06, .10):
        if cancel.wait(delay) or win32gui.GetForegroundWindow() != hwnd:
            break
        if (found := focused_draft(hwnd)) and found[0][3] == room:
            state["chat_target"] = found[0]
            return f"已选中「{name}」，可以说「帮我回复」加上正文。"
    return f"已选中「{name}」，请核对消息输入框是否获得焦点。"


def navigate_visible_folder(state, hwnd, window, target, cancel, sidebar, address, listed=None):
    def options(visible=None):
        if sidebar:
            trees = [t for t in window.descendants(control_type="Tree") if t.is_visible()
                     and t.rectangle().mid_point().x < window.rectangle().mid_point().x]
            if len(trees) != 1:
                return []
            bounds = trees[0].rectangle()
            choices = []
            for row in trees[0].descendants(control_type="TreeItem"):
                point = tuple(row.rectangle().mid_point())
                if (row.is_visible() and row.is_enabled() and bounds.left < point[0] < bounds.right
                        and bounds.top <= point[1] < bounds.bottom):
                    choices.append((row.window_text().strip(), point, tuple(row.element_info.element.GetRuntimeId()), row))
            return sorted(choices, key=lambda item: item[1][1])
        folder = dialog_folder(address)
        if not folder:
            return []
        return [item for item in (file_dialog_rows(window) if visible is None else visible)
                if Path(item[0]).name == item[0] and (folder / item[0]).is_dir()]

    rows = options(listed)
    term = target.removesuffix("文件夹") if target != "主文件夹" else target
    ordinal = re.fullmatch(POSITION, term)
    def short(name):
        return re.sub(r"\s*[（(](?:已固定|pinned)[)）]$", "", re.sub(r"^快速访问开始\s*[-－]\s*", "", name), flags=re.I)
    matches = rows[displayed_index(ordinal):displayed_index(ordinal)+1] if ordinal else [
        item for item in rows if term and (item[0].casefold() == term.casefold() or short(item[0]).casefold() == term.casefold()
        or re.split(r"\s*[（(]", short(item[0]))[0].casefold() == term.casefold())]
    if not ordinal and not matches and term:
        matches = [item for item in rows if cad_label_key(short(item[0])) == cad_label_key(term)]
    identities = [item[:3] for item in rows]
    previous = state.get("folder_choices")
    if ordinal and previous and previous[0] == sidebar and previous[3:] != (hwnd, address):
        state.pop("folder_choices", None)
        return "目录窗口已变化，请重新指定。"
    if ordinal and previous and previous[0] == sidebar and previous[1] != identities:
        state.pop("folder_choices", None)
        return "目录列表已变化，请重新指定。"
    if len(matches) != 1:
        state["folder_choices"] = (sidebar, identities, {cad_label_key(short(x[0])) for x in rows}, hwnd, address)
        return "请按名字或可见行号指定目录：" + "；".join(f"第{i}行 {item[0]}" for i,item in enumerate(rows[:20],1)) if rows else "当前没有读到可核对的可见目录。"
    name, point, _, row = matches[0]
    if (cancel.is_set() or dialog_address(window) != address or [x[:3] for x in options()] != identities
            or win32gui.GetForegroundWindow() != hwnd or root(win32gui.WindowFromPoint(point)) != state["root"]):
        return "目录或窗口已变化，请重新选择。"
    if sidebar:
        row.click_input()
    else:
        row.double_click_input()
    state.pop("folder_choices", None)
    state.pop("project_choices", None)
    state.pop("choices", None)
    for _ in range(4):
        if cancel.wait(.1) or win32gui.GetForegroundWindow() != hwnd:
            break
        current = dialog_address(window)
        if current and current != address:
            if folder := dialog_folder(current):
                state["cad_directory"] = folder
            return f"已进入 {DIALOG_ADDRESS.match(current)[1]}。可以继续说文件名或第几个文件。"
    return f"已点「{name}」，目录变化尚未核实。"


def open_visible_project(state, hwnd, window, target, cancel, address, folder, listed):
    def project_rows(visible):
        suffixes = PROJECT_FILES[state["app"]]
        choices = []
        for display, center, runtime_id, row in visible:
            name = display if Path(display).suffix.lower() in suffixes else None
            if name is None and folder and Path(display).name == display:
                visible = [display + ext for ext in sorted(suffixes) if (folder / (display + ext)).is_file()]
                if len(visible) == 1:
                    name = visible[0]
            if name:
                choices.append((name, center, runtime_id, row))
        return choices

    def identity(choices):
        return [item[:3] for item in choices]

    rows = project_rows(listed)
    if not rows:
        return "没有读到当前对话框里可核对的工程文件。请先切到文件列表或说出可见文件名。"
    index = re.fullmatch(r"(?:打开|选择|选|点)?" + POSITION + r"(?:文件)?", target or "")
    prior = state.pop("project_choices", None)
    if target is None:
        matches = rows
        if len(rows) > 1:
            try:
                selected = [item for item in rows if item[3].is_selected()]
            except (AttributeError, NoPatternInterfaceError, COMError):
                selected = []
            matches = selected or rows
    elif index:
        if prior and prior[0] != identity(rows):
            return "文件列表或排序变了，请重新指定文件。"
        options = prior[1] if prior else identity(rows)
        ordinal = displayed_index(index)
        if not 0 <= ordinal < len(options):
            return f"当前只有 {len(options)} 个可核对的文件。"
        matches = [item for item in rows if item[:3] == options[ordinal]]
    else:
        term = target.strip("「」“” ").casefold()
        matches = [item for item in rows if term in (item[0].casefold(), Path(item[0]).stem.casefold())]
        if not matches:
            matches = [item for item in rows if cad_label_key(term) in
                       (cad_label_key(item[0]), cad_label_key(Path(item[0]).stem))]
        if not matches:
            matches = [item for item in rows if term and term in item[0].casefold()]
    if len(matches) != 1:
        state["project_choices"] = (identity(rows), identity(matches or rows))
        return ("找到多个文件，请选：" if matches else "没找到这个名称。当前可选：") + "；".join(
            f"{index}. {item[0]}" for index, item in enumerate((matches or rows)[:9], 1))
    name, center, runtime_id, _ = matches[0]
    latest = project_rows(file_dialog_rows(window))
    if (cancel.is_set() or guarded_window(state, cancel) != hwnd or dialog_address(window) != address
            or identity(latest) != identity(rows)
            or root(win32gui.WindowFromPoint(center)) != state["root"]):
        return "当前文件列表或窗口已变化，请重新指定。"
    selected = next(item[3] for item in latest if item[2] == runtime_id and item[1] == center)
    selected.double_click_input()
    stem = Path(name).stem
    title_match = re.compile(r"(?<![\w.])" + re.escape(stem) + r"(?=\.|[\s\[\]()（）—–-]|$)", re.I)
    for _ in range(30):
        if cancel.wait(.12):
            return f"已请求打开「{name}」，已停止后续检查。"
        current = win32gui.GetForegroundWindow()
        if root(current) == state["root"] and win32gui.GetClassName(current) == "#32770":
            if current != hwnd:
                return f"已请求打开「{name}」，应用弹出了提示，请先处理。"
            continue
        if not win32gui.IsWindowVisible(hwnd) and title_match.search(win32gui.GetWindowText(state["root"])):
            state["dialog"] = False
            return f"已打开文件「{name}」。"
    return f"已请求打开「{name}」，请核对应用当前文档。"


def screen_step(state, action, target, cancel, progress):
    if action in {"OpenClaw观察", "OpenClaw菜单"}:
        from openclaw_desktop import observe_window
        hwnd = win32gui.GetForegroundWindow()
        if not hwnd:
            return "请先切到要操作的窗口。"
        if win32process.GetWindowThreadProcessId(hwnd)[1] == os.getpid():
            if state.get("app") not in APP_PROCESSES:
                return "请先在聊天框打开目标软件，再用 OpenClaw 接手。"
            hwnd = guarded_window(state, cancel, resume_application=True)
        if action == "OpenClaw菜单" and (hwnd != root(hwnd) or not win32gui.IsWindowEnabled(hwnd)
                                       or win32gui.GetClassName(hwnd) == "#32770"):
            return "当前窗口有对话框，请先处理，再让 OpenClaw 操作菜单。"
        if action == "OpenClaw观察" and not cancel.is_set():
            try:
                window, items = snapshot(hwnd)
                names = [item.window_text().strip() for item in items
                         if item.element_info.control_type in {"MenuItem", "Button", "TabItem"}]
                title = window.window_text()
            except (COMError, RuntimeError):
                names = []
            if cancel.is_set() or win32gui.GetForegroundWindow() != hwnd:
                return "窗口已切换或操作已取消。"
            visible = "、".join(dict.fromkeys(filter(None, names)))[:160]
            if visible:
                logging.info("OpenClaw 观察复用本机可见控件")
                return f"当前是{title}。可见：{visible}"
        progress("OpenClaw 正在核对目标窗口")
        return observe_window(hwnd, cancel, click=target or None, wait_for_node=True)
    if action == "会话列表":
        return select_contact(state, target, "", cancel, listing=True)
    if action == "文件入口":
        return "你要在哪个软件里打开文件？可以先说「打开 Origin」或「打开 SW」。"
    if action in {"联系人", "联系人输入"}:
        return select_contact(state, *target[:2], cancel)
    if action == "解释":
        policy = Path(__file__).with_name("desktop_prompt.txt").read_text(encoding="utf-8").splitlines()
        return state.get("last",policy[-1])
    if action == "观察":
        state.clear()
    hwnd = guarded_window(state, cancel, resume_cad=action != "观察")
    if action == "关闭文件选择":
        if hwnd != target or not is_open_dialog(hwnd):
            return "文件选择窗口已变，请先看一下 SW。"
        window = Desktop(backend="uia").window(handle=hwnd).wrapper_object()
        buttons = [e for e in window.descendants(control_type="Button")
                   if e.element_info.automation_id == "2" and e.is_visible()
                   and e.is_enabled() and label(e.window_text()) in {"取消", "cancel"}]
        if len(buttons) != 1 or cancel.is_set() or win32gui.GetForegroundWindow() != hwnd:
            return "未能核对文件选择框的取消按钮，请先收起文件选择框。"
        buttons[0].invoke()
        for _ in range(16):
            if cancel.wait(.1):
                return "已取消后续打开文件。"
            if not win32gui.IsWindowVisible(hwnd) and win32gui.IsWindowEnabled(state["root"]):
                state["dialog"] = False
                return "文件选择框已关闭。"
        return "SW 有其他弹窗或还在处理，请核对当前窗口。"
    is_open = is_open_dialog(hwnd)
    cad_dialog = is_open and state.get("app") in PROJECT_FILES and action in {
        "CAD目录", "目录", "导航目录", "列表目录", "可见文件", "找文件", "文件"
    }
    if cad_dialog:
        progress("正在核对文件选择窗口")
        window = Desktop(backend="uia").window(handle=hwnd).wrapper_object()
        items = ()
    else:
        window, items = snapshot(hwnd)
    title = window.window_text()
    progress("当前窗口：" + title)
    logging.info("桌面观察开始，动作 %s", action)
    names = [e.window_text() for e in items]
    address = dialog_address(window) if is_open else ""
    folder = dialog_folder(address)
    state["dialog"] = is_open
    if is_open and folder and state.get("app") in PROJECT_FILES:
        state["cad_directory"] = folder
    if action == "观察":
        if not any(e.element_info.control_type in {"Menu", "MenuItem", "Button", "TabItem"} and e.window_text().strip()
                   for e in items):
            from openclaw_desktop import observe_window
            return "当前是" + title + "。" + observe_window(hwnd, cancel)
        return "当前是" + title + "。可见：" + "、".join(dict.fromkeys(names))[:220]
    if re.search(r"是否保存|要保存.*更改|保存更改|save changes", " ".join(names), re.I):
        return "当前窗口在询问是否保存更改。我已停下，请先处理这个提示。"
    if action in {"文件夹后退", "打开识别文件"}:
        if not is_open or state.get("app") not in PROJECT_FILES:
            return "请先打开 Origin 或 SolidWorks 的文件选择窗口。"
        if action == "打开识别文件":
            return open_visible_project(state, hwnd, window, None, cancel, address, folder, file_dialog_rows(window))
        if not address or cancel.is_set() or guarded_window(state, cancel) != hwnd or dialog_address(window) != address:
            return "当前目录无法核对，请重新指定。"
        window.type_keys("%{LEFT}", set_foreground=False)
        for _ in range(20):
            if cancel.wait(.1) or win32gui.GetForegroundWindow() != hwnd:
                return "已停止核对返回结果。"
            previous = dialog_address(window)
            if previous and previous != address:
                for key in ("folder_choices", "project_choices", "cad_choices", "choices"):
                    state.pop(key, None)
                state["cad_directory"] = dialog_folder(previous)
                return f"已返回：{previous}"
        return "没有观察到目录变化，可能已经是第一个文件夹。"
    if action == "CAD目录":
        if not is_open:
            reply = screen_step(state, "点击", "打开", cancel, progress)
            if not state.get("dialog"):
                return reply
        reply = screen_step(state, "目录", target, cancel, progress)
        if reply.startswith("已进入："):
            return reply + "。请说文件名，或告诉我进哪个文件夹。"
        return reply
    if action in {"导航目录", "列表目录"}:
        if not is_open or state.get("app") not in PROJECT_FILES:
            return "请先说「打开文件」，看到文件选择框后再选目录。"
        return navigate_visible_folder(state, hwnd, window, target, cancel, action == "导航目录", address)
    path = Path(target.strip("「」“”\" ")) if action == "文件" else None
    absolute_file = (path.resolve() if path and path.is_absolute() and not path.drive.startswith("\\\\")
                     and path.is_file() else None)
    if absolute_file and (absolute_file.drive.startswith("\\\\") or
                          absolute_file.suffix.lower() not in PROJECT_FILES.get(state.get("app"), ())):
        return "请指定本机上受支持的 CAD 文件。"
    if not absolute_file and (action == "可见文件" or
            action in {"找文件", "文件"} and is_open and state.get("app") in PROJECT_FILES):
        if not is_open:
            return "请先点文件菜单里的「打开」。"
        rows = file_dialog_rows(window)
        if folder and any(cad_label_key(name) == cad_label_key(target) and Path(name).name == name
                          and (folder / name).is_dir() for name, *_ in rows):
            return navigate_visible_folder(state, hwnd, window, target, cancel, False, address, rows)
        return open_visible_project(state, hwnd, window, target, cancel, address, folder, rows)
    if action == "找文件":
        if not is_open:
            if Path(target).suffix.lower() in (".exe",".bat",".cmd",".ps1",".lnk"):
                return "没有找到指定应用。"
            if not any(label(e.window_text()) in ("打开","open") for e in items):
                reply = screen_step(state,"点击","文件",cancel,progress)
                progress(reply)
                if not reply.startswith("已点"):
                    return reply
            reply = screen_step(state,"点击","打开",cancel,progress)
            progress(reply)
            if not state.get("dialog"):
                return reply
        return screen_step(state,"文件",target,cancel,progress)
    def check():
        if guarded_window(state, cancel) != hwnd:
            raise RuntimeError("窗口已经切换，我没有继续。")
    if action == "目录后查找":
        directory, filename = re.split(r"[，,]\s*再找",target,maxsplit=1)
        result = screen_step(state,"目录",directory,cancel,progress)
        progress(result)
        return screen_step(state,"文件",filename,cancel,progress) if result.startswith("已进入：") else result
    selected = re.fullmatch(r"(?:选)?第([一二三四五六七八九1-9])个", target)
    if selected:
        picks = state.get("choices", ())
        index = "一二三四五六七八九".find(selected[1]) if not selected[1].isdigit() else int(selected[1])-1
        if not (0 <= index < len(picks)) or state.get("choice_hwnd") != hwnd or state.get("choice_folder") != folder:
            return "现在没有对应的候选，请再说一次文件名。"
        action, target = picks[index]
    if target == "返回上一层" and is_open and folder:
        action, target = "目录", str(folder.parent)
    if action in ("文件", "目录"):
        absolute_dir = Path(target.strip("「」“”\" ")) if action == "目录" else None
        if not is_open or (not folder and not absolute_file and not (absolute_dir and absolute_dir.is_absolute())):
            return "没有读到打开对话框的当前目录。请先打开文件选择窗口，或切到实际文件夹。"
        current = folder
        if action == "目录" and target.startswith("桌面"):
            from win32com.shell import shell, shellcon
            current = Path(shell.SHGetFolderPath(0, shellcon.CSIDL_DESKTOPDIRECTORY, None, 0))
            target = target.removeprefix("桌面").lstrip("上的")
        yesterday = target.startswith("昨天的")
        term = target.removeprefix("昨天的").strip()
        if absolute_file:
            paths = [absolute_file]
        elif absolute_dir and absolute_dir.is_absolute():
            if str(absolute_dir).startswith("\\\\") or not absolute_dir.is_dir():
                return "这个目录无法使用，请提供存在的本地目录。"
            paths = [absolute_dir]
        else:
            paths = [p for p in current.iterdir() if p.is_dir() == (action == "目录") and
                     term.casefold() in p.name.casefold() and (not yesterday or
                     date.fromtimestamp(p.stat().st_mtime) == date.today()-timedelta(days=1))]
        exact = [p for p in paths if term.casefold() == p.name.casefold()]
        paths = exact or sorted(paths)
        if action == "目录" and folder and (target == str(folder.parent) or not term):
            paths = [folder.parent if term else current]
        if len(paths) != 1:
            state["choices"] = [(action, p.name) for p in paths[:9]]
            state["choice_hwnd"] = hwnd
            state["choice_folder"] = folder
            return ("在" + str(current) + "找到：" + "；".join(f"{i+1}. {p.name}" for i,p in enumerate(paths[:9]))) if paths else f"在 {current} 没找到「{target}」。下一步去哪一层？"
        for attempt in range(3):
            edits = [e for e in window.descendants(control_type="Edit") if e.is_visible() and
                     (e.element_info.automation_id == "1148" or re.search(r"文件名|File name", e.window_text(), re.I)
                      or e.parent().element_info.automation_id == "1148")]
            if edits or attempt == 2 or cancel.wait(.18):
                break
            check()
        if len(edits) != 1:
            return "已找到文件位置，但不能唯一定位文件名输入框。"
        check()
        edits[0].set_edit_text(str(paths[0]))
        check()
        edits[0].type_keys("{ENTER}", set_foreground=False)
        state["choices"] = ()
        for _ in range(30 if action == "文件" else 12):
            if cancel.wait(.12):
                break
            current_hwnd = win32gui.GetForegroundWindow()
            if root(current_hwnd) != state["root"]:
                break
            if action == "文件" and not win32gui.IsWindowVisible(hwnd):
                if current_hwnd != state["root"] and win32gui.GetClassName(current_hwnd) == "#32770":
                    return "已提交文件，应用弹出了提示，请先核对窗口。"
                stem = re.escape(paths[0].stem)
                if re.search(r"(?<![\w.])" + stem + r"(?=\.|[\s\[\]()（）—–-]|$)",
                             win32gui.GetWindowText(state["root"]), re.I):
                    state["dialog"] = False
                    return "已打开文件：" + paths[0].name
            if action == "目录" and current_hwnd == hwnd and dialog_folder(dialog_address(window)) == paths[0]:
                state.pop("folder_choices", None)
                state.pop("project_choices", None)
                state["cad_directory"] = paths[0]
                return "已进入：" + str(paths[0])
        return "已提交路径，请核对窗口：" + str(paths[0])
    corner = re.match(r"(左上角|右上角|左下角|右下角)(?:的)?", target)
    target = target[corner.end():] if corner else target
    def menu_backup():
        # 只在本机未找到目标且尚未发出点击时切换执行器。
        if action != "点击" or corner or is_open or hwnd != state["root"] or not win32gui.IsWindowEnabled(hwnd):
            return None
        if win32gui.GetClassName(hwnd) == "#32770":
            return None
        from openclaw_desktop import MENU_LABELS, observe_window
        menu = label(target).removesuffix("菜单")
        if menu not in MENU_LABELS:
            return None
        check()
        progress("本机未定位菜单，正在用 OpenClaw 核对")
        logging.info("桌面菜单未派发，转 OpenClaw 备用")
        reply = "OpenClaw 备用 · " + observe_window(hwnd, cancel, click=menu, menu_backup=True)
        state["last"] = reply
        return reply

    cad = state.get("app") in PROJECT_FILES
    equivalent = {"文件": "file", "文件菜单": "file", "打开": "open", "打开按钮": "open",
                  "取消": "cancel", "新建": "new"} if cad else {}
    target_label = equivalent.get(label(target), label(target))
    if cad and is_open and target_label == "open":
        return "文件选择窗口已打开。请说文件名，或说「第几个」。"
    if cad and win32gui.GetClassName(hwnd) == "#32770" and not is_open and target_label in {"file", "open"}:
        return f"当前有「{title}」对话框，请先处理它。"
    rect = window.rectangle()
    def in_region(x,y):
        return not corner or ((x < (rect.left+rect.right)/2) == ("左" in corner[1]) and
                              (y < (rect.top+rect.bottom)/2) == ("上" in corner[1]))
    matches = [e for e in items if equivalent.get(label(e.window_text()), label(e.window_text())) == target_label and
               e.element_info.control_type in ("MenuItem","Button","TabItem","ListItem","TreeItem","Hyperlink")
               and in_region(*e.rectangle().mid_point())]
    if cad and target_label == "open" and hwnd == state["root"] and not corner:
        # 避免把同名工具栏、欢迎页按钮或没有 Invoke 的自绘控件当成文件打开。
        matches = []
    if len(matches) > 1:
        return "这里有多个「"+target+"」，请指定方位。"
    if state.get("app") == "Origin" and hwnd == state["root"] and target_label == "file":
        from pywinauto.keyboard import send_keys
        if not origin_file_menu(items):
            check()
            send_keys("%f", vk_packet=False)
        if cancel.wait(.2):
            return "已停止核对文件菜单。"
        check()
        if origin_file_menu(snapshot(hwnd)[1]):
            state["last"] = "在 Origin 主窗口展开并核对了文件菜单。"
            return "Origin 的文件菜单已展开。下一步可以说「打开」。"
        return "没有确认 Origin 的文件菜单已展开。可以说「打开文件」。"
    if matches:
        item = matches[0]
        check()
        point = item.rectangle().mid_point()
        if root(win32gui.WindowFromPoint((point.x,point.y))) != state["root"]:
            return "目标被其他窗口遮挡，没有点击。"
        try:
            if item.element_info.control_type == "MenuItem" and item.iface_expand_collapse:
                item.expand()
            else:
                item.invoke()
        except COMError:
            return f"「{target}」的控件已变化，请再说一次。"
        except (AttributeError, NotImplementedError, NoPatternInterfaceError):
            if cad and target_label == "file":
                return "当前文件菜单没有可核对的展开动作。你可以说「打开文件」进入文件选择窗口。"
            check()
            item.click_input()
        method = "控件名称和位置"
    elif cad and target_label == "open" and hwnd == state["root"] and not is_open:
        from pywinauto.keyboard import send_keys
        check()
        if state["app"] == "Origin" and origin_file_menu(items):
            send_keys("{ESC}{ESC}", vk_packet=False)
            if cancel.wait(.18):
                return "已停止打开文件。"
            check()
            if origin_file_menu(snapshot(hwnd)[1]):
                return "Origin 的文件菜单还未收起，请先关闭菜单再说「打开」。"
            check()
        send_keys("^o", vk_packet=False)
        method = "打开文件快捷键"
    else:
        if cad and target_label == "file":
            return menu_backup() or "当前没有看到唯一的「文件」菜单。你可以说「打开文件」进入文件选择窗口。"
        if not target or target == "那个":
            return "请说一下目标上写的文字。"
        from PIL import ImageGrab
        from rapidocr_onnxruntime import RapidOCR
        import numpy as np
        from pywinauto import mouse
        if not hasattr(screen_step, "ocr"):
            screen_step.ocr = RapidOCR(intra_op_num_threads=2, inter_op_num_threads=1)
        def locate():
            check()
            box = (rect.left,rect.top,rect.right,rect.bottom)
            rows,_ = screen_step.ocr(np.asarray(ImageGrab.grab(bbox=box, all_screens=True))[:,:,::-1].copy())
            points = [(rect.left+round(sum(p[0] for p in poly)/4),rect.top+round(sum(p[1] for p in poly)/4))
                      for poly,text,score in rows or [] if float(score) >= .9 and label(text)==label(target)]
            return [point for point in points if in_region(*point)]
        points = locate()
        if not points and (reply := menu_backup()):
            return reply
        if len(points)!=1 or locate()!=points or root(win32gui.WindowFromPoint(points[0]))!=state["root"]:
            return "在当前窗口没能唯一核对「"+target+"」。请说更具体的位置或名称。"
        check()
        mouse.click(coords=points[0])
        method = "两次画面文字和位置"
    if cad and target_label == "open":
        for _ in range(30):
            if cancel.wait(.1):
                return "已停止等待文件选择窗口。"
            after = win32gui.GetForegroundWindow()
            if root(after) != state["root"]:
                if owned_open_dialog(state["root"]):
                    state["dialog"] = True
                    return "已看到文件选择窗口。请切到该应用后继续选择文件。"
                break
            if is_open_dialog(after):
                state["dialog"] = True
                state["last"] = f"在「{title}」通过{method}打开了同一应用的文件选择窗口。"
                return "已看到打开文件对话框。要打开哪个文件？"
            if win32gui.GetClassName(after) == "#32770":
                return "应用弹出了提示，请先处理后再发下一步。"
            dialog = owned_open_dialog(state["root"])
            if dialog and bring_forward(dialog):
                state["dialog"] = True
                state["last"] = f"在「{title}」通过{method}打开了同一应用的文件选择窗口。"
                return "已看到打开文件对话框。要打开哪个文件？"
        return "已请求打开文件选择窗口，目前还没看到它。"
    time.sleep(.25)
    after = win32gui.GetForegroundWindow()
    state["dialog"] = root(after) == state["root"] and is_open_dialog(after)
    state["last"] = f"我在「{title}」用{method}唯一匹配到「{target}」，才点击它。"
    if state["dialog"]:
        return "已看到打开文件对话框。要打开哪个文件？"
    if root(after)==state["root"]:
        new = [e.window_text() for e in snapshot(after)[1] if e.window_text() not in names]
        if new:
            return "已点「"+target+"」，现在可见："+"、".join(dict.fromkeys(new))[:110]
    return "已点「"+target+"」，未核实进一步变化。"
