"""悬浮球的豆包会话，按设置把本人核验通过的片段交给桌面归档。"""
import json
import logging
import base64
from collections import deque
from desktop_runtime import APP_FILES as RESOURCE_ROOT
from pathlib import Path
from queue import Empty, Full, Queue
import re
import threading
import time
from uuid import uuid4

from PySide6.QtCore import QObject, Signal
from core import dialogue_recall_kind, voice_habit_query
from duplex_desktop import APPS, APP_NAMES, TOOLS, acquire_microphone_call, load_demo
from desktop import APP_NOT_FOUND, desktop_command, dictated_text, fuzzy_app_name, indexed_app, login_app, site_url
import monitor
from stock_lookup import stock_intent
from voice import WAKE_STANDBY, desktop_wake, openclaw_utterance


# 等的是转写进展。持续有输入电平时多给长句一些时间，但仍有上限。
ASR_QUIET_TIMEOUT = 5
ASR_ACTIVE_TIMEOUT = 30
ASR_RECENT_VOICE = 2
RECOVERY_CONNECT_TIMEOUT = 15

FOLLOW = {"type": "function", "name": "desktop_followup",
          "description": "明确要求打开开始菜单里的其他应用、打开登录窗口、查询上一款软件是否打开、打开网站、听写、查看当前窗口、点击文件菜单、列出 Origin 工作表或选择候选、联系人的名字或行号、打开可见文件时调用。按实际回执回答。",
          "parameters": {"type": "object", "properties": {}, "additionalProperties": False}}

APP_NAME_ONLY = {key.replace(" ", ""): app for key, app in APP_NAMES.items()}
SPOKEN_APP_NAMES = APP_NAME_ONLY.copy()
SOLIDWORKS_TRANSCRIPTS = {"solidwork", "solidworks"}
SPOKEN_APP_NAMES.update(dict.fromkeys(SOLIDWORKS_TRANSCRIPTS, "SolidWorks"))
UNCLEAR_CAD_NAMES = {"orange": "Origin", "solid": "SolidWorks"}


def _load_voice_aliases():
    """语音别名从外部配置加载，方便按个人 ASR 转写习惯增删，不改代码。"""
    path = RESOURCE_ROOT / "assets" / "app_voice_aliases.json"
    certain, uncertain = {}, {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        certain = {alias.casefold(): app for app, aliases in data.get("certain", {}).items() for alias in aliases}
        uncertain = {alias.casefold(): app for app, aliases in data.get("uncertain", {}).items() for alias in aliases}
    except (OSError, ValueError):
        pass
    return certain, uncertain


_VOICE_ALIASES = _load_voice_aliases()
SPOKEN_APP_NAMES.update(_VOICE_ALIASES[0])
UNCLEAR_CAD_TARGETS = _VOICE_ALIASES[1]
OPEN_CONFIRMATION = re.compile(r"打开吧|帮我打开|可以|对会|嗯*(?:对的?|是的?|确认|没错)+(?:嗯|啊|呀)*")
OPEN_PHRASE = re.compile(
    r"(?:嗯|好的?|那(?:么|就)?)*(?:贾维斯|javis|jarvis)?(?:我你|你)?(?:现在)?"
    r"(?:先|再)?(?:请你?(?:帮我)?|帮我|麻烦你|给我|能帮我|可以帮我)?"
    r"(?:先|再|重新|直接)?(?:打开|启动|切到|切回|开(?!始))(?:一下)?(.+?)(?:一下|吧|吗)?"
)
DESKTOP_LOCATION = re.compile(r"[，,](?:我的?电脑的?|这台电脑的?|电脑的?)*(?:桌面|电脑)(?:上的?|里的?)?$")
RETRY_OPEN = re.compile(r"(?:现在)?(?:(?:能)?帮我|请)?(?:再|重新)?(?:打开|启动|切回)(?:它|刚才那个(?:应用|软件)?)?(?:吧|吗)?")
OPEN_STATUS = re.compile(r"(?:现在)?(?:打开|启动|启动好)了(?:吗|没有|没)(?:快点)?")
LIST_SHEETS = re.compile(
    r"(?:请|帮我)*(?:看看|看一下|列出|查看|看下|列一下)"
    r"(?:刚才那个工程|当前工程|origin|里面|当前|这个工程|里|的|有|哪些|所有)*工作表"
)
MIXED_DESKTOP_CHAT = re.compile(r"(.+?)[，,；;。\s]*(?:然后|接着|再)\s*(?:陪我聊|随便聊).*")
PROJECT_STATUS = re.compile(
    r"(?:请|帮我|查一下|查看|查|看看|看一下)*(?:我(?:的|那个)?|当前|这个)?"
    r"项目(?:现在)?(?:的)?(?:进度|进展(?:怎么样|如何)?|做到哪(?:里|一步)?了)"
)


def direct_desktop_action(text):
    """只解析明确的内置指令。例如「怎么打开浏览器」交还给聊天。"""
    command = desktop_command(text)
    if command and command[0] == "open" and (site_url(command[1]) or command[1].casefold() in {"github", "百度"}):
        return "website", text
    if command and command[0] == "open" and not command[2] and command[1] in {"Origin", "SolidWorks", "QQ", "微信"}:
        return "open", command[1]
    if (body := openclaw_utterance(text)) is not None:
        chat = re.fullmatch(r"(?:执行桌面操作[\s，,：:]*)?(?:打开|启动|切到|切回)\s*(qq|微信)"
                            r"(?:的?(?:主)?界面)?[。！？!? .]*", body, re.I)
        if chat:
            return "open", APPS[APP_NAME_ONLY[chat[1].casefold()]]
    spoken = re.sub(r"\s+", "", text).rstrip("。！？!?.").casefold()
    request = DESKTOP_LOCATION.sub("", spoken)
    parts = re.split(r"[，,]", text.strip().rstrip("。！？!?."))
    if len(parts) == 2 and all(OPEN_PHRASE.fullmatch(re.sub(r"\s+", "", part).casefold()) for part in parts):
        first, second = (direct_desktop_action(part.strip()) for part in parts)
        if all(action and action[0] in {"open", "open_installed", "clarify_open"} for action in (first, second)):
            if first[1].casefold() == second[1].casefold():
                return second
            return "ask_app", (first[1], second[1])
    # 动词后有语气词和明确停顿时，保留后面的应用名。
    request = re.sub(r"(打开|启动|切到|切回)(一下)?[呀啊][，,]", r"\1\2", request, count=1)
    echo = re.fullmatch(r"(.+?)[，,](?:缩写(?:是)?|全称(?:是)?|也叫)([a-z0-9]+)的?", request)
    if echo:
        intro = OPEN_PHRASE.fullmatch(re.sub(r"[，,]", "", echo[1]))
        app = SPOKEN_APP_NAMES.get(intro[1]) if intro else None
        if app and app == SPOKEN_APP_NAMES.get(echo[2]):
            request = echo[1]
    request = request.replace("，", "").replace(",", "")
    if request.startswith("我打开") and request.removeprefix("我打开") in SOLIDWORKS_TRANSCRIPTS:
        request = request[1:]
    match = OPEN_PHRASE.fullmatch(request)
    subject = re.fullmatch(r"(?:把|将|用来)?(.+?)(?:给我)?(?:打开|启动)(?:一下|吧)?", request) if not match else None
    if subject and SPOKEN_APP_NAMES.get(subject[1]) in {"Origin", "SolidWorks"}:
        return "open", SPOKEN_APP_NAMES[subject[1]]
    if match:
        name = match[1]
        if name in {"文件", "工程", "文件窗口", "文件选择窗口", "文件对话框"}:
            return None
        tail = re.search(r"(?:打开|启动|切到|切回|开)(?:一下)?\s*(.+?)(?:一下|吧|吗)?$",
                         text.strip().rstrip("。！？!? ."))
        if not command and tail and site_url(tail[1]):
            return "website", "打开" + tail[1]
        if app := login_app(name):
            return "open_login", app
        spoken_name = re.sub(r"^(?:那个|这个|用来)", "", name).removesuffix("应用")
        view = re.fullmatch(r"(qq|扣扣|腾讯扣扣|微信|wechat|weixin)(?:的)?(?:主)?界面", spoken_name)
        if view:
            return "open", APPS[SPOKEN_APP_NAMES[view[1]]]
        if spoken_name in {"word", "word文档", "微软word", "microsoftword"}:
            return "open_installed", "Word"
        if spoken_name in {"我名字", "所有窗口", "所有的窗口"} and not indexed_app(name):
            return "ask_app", ()
        if app := SPOKEN_APP_NAMES.get(spoken_name) or SPOKEN_APP_NAMES.get(spoken_name.removesuffix("软件")):
            return "open", APPS[app]
        # 优先保留本机实际登记的名字，包括含空格的英文显示名。
        if tail and indexed_app(tail[1]):
            return "open_installed", tail[1]
        if app := UNCLEAR_CAD_TARGETS.get(name):
            return "clarify_open", app
        if fuzzy := fuzzy_app_name(spoken_name):
            app, confident = fuzzy
            if confident:
                return "open", app
            return "clarify_open", app
        if command and command[0] == "open" and not command[2]:
            target = command[1].removesuffix("吧").rstrip()
            if indexed_app(target):
                return "open_installed", target
            if (re.fullmatch(r"[\w .+#()（）-]{2,80}", target)
                and not site_url(target) and target.casefold() not in {"github", "百度"}
                and not re.search(r"然后|接着|登[录陆]|卸载|修复|uninstall|\.(exe|lnk|bat|cmd|ps1)$", target, re.I)):
                return "open_installed", target
    if command and command[0] in {"calculate", "click", "inspect"}:
        return "desktop_step", command
    if LIST_SHEETS.fullmatch(request):
        return "sheets", ""
    if PROJECT_STATUS.fullmatch(request):
        return "project_status", ""
    if request in {"看看当前窗口", "查看当前窗口", "看一下当前窗口"}:
        return "inspect_window", ""
    if request in {"点文件", "点一下文件", "点击文件", "点开文件菜单", "点击文件菜单"}:
        return "file_menu", ""
    return None


def app_question(action):
    kind, target = action
    if kind == "clarify_open":
        return f"你是要打开 {target} 吗？说「对」，我就打开。"
    if target:
        return f"听到两个可能的软件名：{target[0]} 和 {target[1]}。你要开哪个？"
    return "我没听清软件名。请再说一次名字，例如「Origin」或「Word」。"


def app_choice(text, choices):
    label = text.strip().rstrip("。！？!?.").strip()
    key = re.sub(r"\s+", "", label).casefold()
    pick = re.fullmatch(r"(?:选|选择)?第([一二12])个", key)
    if pick:
        pos = 0 if pick[1] in "一1" else 1
        return direct_desktop_action("打开" + choices[pos]) if pos < len(choices) else None
    if app := SPOKEN_APP_NAMES.get(key):
        return "open", APPS[app]
    if indexed_app(label):
        return "open_installed", label
    return None


def connection_failure(msg, connected=False):
    """仅从上游事件提取分类与 HTTP 状态，不回显响应正文或请求头。"""
    status = re.search(r"\b([1-5]\d{2})\b", str(msg.get("status") or msg.get("status_line") or ""))
    if status:
        code = int(status[1])
        hints = {401: "请核对实时语音 API Key", 403: "请核对该 Key 的实时语音服务权限",
                 429: "服务限流或额度受限，请核对控制台",
                 502: "服务网关暂时不可用", 503: "服务暂时不可用", 504: "服务网关超时"}
        return f"豆包握手失败（HTTP {code}），" + hints.get(code, "请核对实时语音服务状态") + "。", code in {502, 503, 504}
    detail = str(msg.get("message") or "").lower()
    if any(term in detail for term in ("certificate", "cert_verify", "ssl:", "tlsv")):
        return "豆包 TLS 校验失败，请检查系统时间、证书或代理。", False
    if any(term in detail for term in ("getaddrinfo", "11001", "11002", "name resolution")):
        return "无法解析豆包语音服务域名，请检查 DNS 或网络。", True
    phase = "通话期间" if connected else "建立连接时"
    if any(term in detail for term in ("timed out", "timeout", "10060", "超时")):
        return f"豆包在{phase}等待服务响应超时。", True
    if any(term in detail for term in ("closed", "reset", "refused", "10054", "10061", "10053")):
        return f"豆包在{phase}连接中断。", True
    return f"豆包在{phase}发生未分类错误，请重新开麦。", False


def allowed_action(name, args, question, *, resolved=None):
    if resolved and resolved[0] in {"project_review", "voice_habits"}:
        # 项目评审和语音习惯查询由客户端独立回答。
        return None
    text = re.sub(r"[\s，,。！？!?]", "", question).casefold()
    direct = resolved or direct_desktop_action(question)
    if name == "open_app" and isinstance(args, dict) and set(args) == {"app"}:
        app = APP_NAMES.get(str(args["app"]).strip().casefold())
        if app and direct in (("open", APPS[app]), ("open_login", APPS[app]), ("clarify_open", APPS[app])):
            return direct
        if app and not direct and text and not re.search(r"不要|别|不用|不想|不需要|取消|举例|假如|假设", text):
            return "clarify_open", APPS[app]
    if name == "desktop_followup" and args == {}:
        draft = dictated_text(question)
        if draft is not None:
            return "dictate", draft
        command = desktop_command(question)
        if command and command[0] == "open" and (site_url(command[1]) or command[1].casefold() in {"github", "百度"}):
            return "website", question
        if direct and direct[0] in {"sheets", "inspect_window", "file_menu", "open_login", "open_installed",
                                    "open_status", "screen", "desktop_step", "project_status", "website"}:
            return direct
        pick = re.fullmatch(r"(?:请|帮我)?(?:选择|选|打开)?(第[一二三四五六七八九1-9]个)", text)
        if pick:
            return "pick", pick[1]
    if name == "inventory_projects" and args == {} and re.fullmatch(
            r"(?:请|帮我|看看|看一下|列出|盘点|整理|查看)+(?:我的|我|电脑里|本机|当前|所有|有哪些|的)*项目", text):
        return "inventory", ""
    return None


class RealtimeCall(QObject):
    event = Signal(object, str, object)

    def __init__(self, key, tools_enabled, context, execute, template=None, *, receipt_context=False,
                 first_turn=None, screen_action=None, personal_template=None, first_overlap=False,
                 project_action=None, spoken_receipt=None, dialogue_context=None):
        super().__init__()
        self.first_turn = first_turn
        self.first_overlap = first_overlap
        self.first_transcript = None
        self.capture_started = threading.Event()
        self.screen_action = screen_action
        self.project_action = project_action
        self.spoken_receipt = spoken_receipt
        self.dialogue_context = dialogue_context
        self.send_voice = None
        self.output_muted = False
        self.direct_voice_lock = threading.Lock()
        self.pending_direct_voice = None
        self.direct_voice_response = None
        self.frames = Queue(maxsize=32)
        self.stopped = threading.Event()
        self.cancel_step = threading.Event()
        self.execute = execute
        self.receipt_context = receipt_context
        self.receipt_session = uuid4().hex
        self.stock_queried = False
        self.receipt_turn = None
        self.previous_receipt_turn = None
        self.previous_receipt_at = 0
        self.turn = 0
        self.question = ""
        self.pending = []
        self.seen = set()
        self.written_turn = None
        self.tool_queue = Queue()
        self.direct_action = None
        self.tool_rejected = False
        self.last_open = None
        self.unresolved_open = None
        self.pending_open_confirmation = None
        self.confirmed_open_turn = None
        self.tool_answer_turn = None
        self.mixed_chat = False
        self.current_audio = None
        self.session = None
        self.turn_key = ""
        self.last_stats = 0
        self.last_voice = None
        self.asr_item = ""
        self.asr_progress = None
        self.asr_partials = set()
        self.recovering = False
        self.trace = None
        self.end_at = None
        self.finished_ids = set()
        self.blocked_responses = set()
        self.frames_sent = 0
        self.template = template
        self.archive_owner_audio = False
        self.personal_template = personal_template
        self.preroll = deque(maxlen=60)
        self.samples = None
        self.samples_lock = threading.Lock()
        self.capture_key = ""
        self.audio_active = False
        self.overlap = False
        self.peak = 0
        self.key, self.tools_enabled, self.context = key, tools_enabled, context

    def start(self):
        threading.Thread(target=self.run, name="豆包会话", daemon=True).start()

    def emit(self, kind, value=""):
        self.event.emit(self, kind, value)

    def stop(self):
        if not self.stopped.is_set():
            logging.info("豆包通话 %s 结束于第 %s 轮", self.receipt_session[:8], self.turn)
        self.stopped.set()
        self.capture_started.set()
        self.first_turn = None
        self.cancel_step.set()
        with self.samples_lock:
            self.preroll.clear()
            self.samples = None
        session = self.session
        if session:
            session.close_requested.set()
            threading.Thread(target=session.close, daemon=True).start()

    def cancel_reply(self):
        self.cancel_step.set()
        self.send_voice = None
        self.unresolved_open = None
        self.pending_open_confirmation = None
        self.confirmed_open_turn = None
        self.audio_active = False

    def feed(self, data, peak):
        if self.stopped.is_set() or self.recovering:
            return
        self.capture_started.set()
        self.peak = max(self.peak, peak)
        if peak > .012:
            self.last_voice = time.monotonic()
        if self.template is not None or self.personal_template is not None:
            raw = base64.b64decode(data)
            with self.samples_lock:
                if not self.audio_active:
                    self.preroll.append(raw)
                if self.samples is not None:
                    if len(self.samples) + len(raw) > 16000 * 2 * 45:
                        self.samples = None
                    else:
                        self.samples.extend(raw)
        try:
            self.frames.put_nowait((time.monotonic(), data))
        except Full:
            self.emit("error", "语音上行积压，请检查连接并重新开麦。")
            self.stop()

    def transcription_expired(self, now):
        if self.asr_progress is None:
            return False
        elapsed = now - self.asr_progress
        recent_voice = self.last_voice is not None and now - self.last_voice < ASR_RECENT_VOICE
        return elapsed >= ASR_ACTIVE_TIMEOUT or (elapsed >= ASR_QUIET_TIMEOUT and not recent_voice)

    def abandon_transcription(self):
        elapsed = time.monotonic() - self.asr_progress
        logging.warning("豆包通话 %s 轮 %s 转写无进展 %.2f 秒，结束本轮并重连",
                        self.receipt_session[:8], self.turn, elapsed)
        monitor.event(self.trace, "asr_error")
        self.recovering = True
        self.cancel_reply()
        self.asr_progress = None
        self.asr_item = ""
        self.asr_partials.clear()
        self.first_transcript = None
        self.question = ""
        self.pending.clear()
        self.current_audio = None
        self.finished_ids.clear()
        self.blocked_responses.clear()
        self.seen.clear()
        with self.samples_lock:
            self.samples = None
            self.preroll.clear()
        self.frames = Queue(maxsize=32)
        self.tool_queue = Queue()
        self.emit("recovering", "这句转写超时，正在重连。出现「在听」后可以直接说下一句。")

    def run(self):
        try:
            with acquire_microphone_call():
                demo = load_demo()
                class Session(demo.DuplexSession):
                    def _handle_function_call(inner, msg):
                        # 与转写、插话按同一事件队列处理。
                        pass

                    def _configured_tools(inner):
                        return [*TOOLS, FOLLOW] if self.tools_enabled else []

                    def _instructions(inner):
                        instructions = super()._instructions()
                        if self.dialogue_context:
                            try:
                                history = self.dialogue_context()
                            except Exception:
                                logging.warning("星期五暂时读不到本机会话历史")
                                history = ""
                            if history:
                                instructions += ("\n以下是此前你和用户的聊天，用于承接前文。旧话只供理解，"
                                                 "不作为本轮操作或发送授权。聊天记录：" + history)
                        return instructions

                    def _build_session_create(inner):
                        if self.stopped.is_set():
                            raise OSError("通话已结束")
                        return super()._build_session_create()

                config = {"api_key": self.key, "tool_root": str(Path(__file__).parent),
                          "enable_tools": self.tools_enabled, "output_format": "pcm_s16le",
                          "enable_proactive_speak": False,
                          "instructions": "你是用户的语音助手星期五。有人问你的名字时，回答‘我是星期五’。"
                          "贾维斯是另一位使用本人音色的本机助手。自然地说中文，等用户整句说完。"
                          "你可通过本机工具打开 Windows 应用。清单内使用 open_app，其他已安装应用使用 desktop_followup，"
                          "由本机提交核实后的回执，用星期五当前音色播报；不要另行猜测操作结果。"
                          "听不清应用名就问清楚。Origin 也叫数据绘图软件。"
                          "用户用用途描述想用的软件时，结合上下文理解，例如要用软件算一笔账。"
                          "能对应清单内应用就用 open_app 提议，本机会在需要时向用户核对。"
                          "只在用户要操作电脑时提议；闲聊、介绍软件和举例时直接回答。"
                          "‘导航计算器’是‘打开计算器’的常见转写，调用 open_app 打开计算器。"
                          "如果用户还明确要求闲聊，先调用工具并等待回执，随后直接接闲聊。"
                          "选择联系人、把原话写入草稿或打开当前列表里的文件时调用 desktop_followup。"
                          "项目进度、评审和交接由本机只读入口处理。"
                          "说话习惯由本机核验和归纳，查询是否已记录时由本机回答。"
                          "项目修改、验证命令和发布由用户选择 Codex 或 Claude Code 处理。" + self.context}
                retried = connected = ready = False
                session = self.session = Session(config)
                self.key = ""
                recovery_deadline = None
                while not self.stopped.is_set():
                    now = time.monotonic()
                    if self.transcription_expired(now):
                        session.close_requested.set()
                        self.abandon_transcription()
                        threading.Thread(target=session.close, daemon=True).start()
                        connected = ready = False
                        recovery_deadline = now + RECOVERY_CONNECT_TIMEOUT
                        session = self.session = Session(config)
                        continue
                    if recovery_deadline is not None and now >= recovery_deadline:
                        self.emit("error", "豆包重连超时，已回到待唤醒。")
                        break
                    try:
                        msg = session.events.get(timeout=.15)
                    except Empty:
                        continue
                    kind = msg["type"]
                    if kind == "local.connected":
                        connected = True
                    elif kind == "upstream.event":
                        event = msg["event"]
                        if event.get("type") == "session.created" and not ready:
                            ready = True
                            threading.Thread(target=self.run_tools, args=(session, self.tool_queue), daemon=True).start()
                            if self.recovering:
                                self.last_voice = None
                                self.recovering = False
                                recovery_deadline = None
                                self.emit("reconnected")
                            else:
                                self.emit("connected")
                            if self.first_turn is not None and not self.capture_started.wait(12):
                                self.emit("error", "豆包已连接，麦克风还没有采集帧。")
                                break
                            self.start_first_turn(session)
                            threading.Thread(target=self.send_frames, args=(session, self.frames), daemon=True).start()
                        self.receive(event, session=session)
                        if event.get("type") == "error":
                            break
                    elif kind == "local.error":
                        hint, transient = connection_failure(msg, connected)
                        logging.warning("豆包实时语音：%s", hint)
                        if not connected and transient and not retried and not self.recovering:
                            retried = True
                            self.emit("connecting", "网络暂未接通，正在重试一次")
                            if self.stopped.wait(.5):
                                break
                            session = self.session = Session(config)
                            continue
                        self.emit("error", hint)
                        break
                    elif kind == "local.closed":
                        self.emit("error", "豆包通话已断开，可重新开麦或切回本人音色。")
                        break
        except (ValueError, FileNotFoundError, OSError, RuntimeError) as error:
            self.emit("error", str(error) if isinstance(error, ValueError) else "豆包运行组件未就绪：" + type(error).__name__)
        finally:
            self.stop()

    def start_first_turn(self, session):
        first_turn, self.first_turn = self.first_turn, None
        if first_turn is None or self.stopped.is_set():
            return
        body, pcm, trace = first_turn
        self.trace = trace
        if not body:
            self.question = "在吗"
            self.send_direct_voice(session, self.cancel_step, "星期五在，你说。")
            return
        self.question = body
        if ''.join(ch for ch in body if ch.isalnum()) in WAKE_STANDBY:
            self.emit("standby")
            self.stop()
            return
        action = None if self.mixed_desktop_action() else self.resolve_desktop_action()
        if action:
            self.turn += 1
            self.receipt_turn = uuid4().hex
            self.direct_action = action
            self.previous_receipt_turn = self.receipt_turn
            self.previous_receipt_at = time.monotonic()
            monitor.event(trace, "dispatch")
            self.emit("question", (body, f"duplex:{session.id}:wake"))
            self.verify_wake_clip(pcm, f"duplex:{session.id}:wake")
            self.enqueue_tool(None, action)
            return
        # 本机核验通过的首句才交给上游。后续麦克风帧走自己的帧队列。
        if not pcm:
            self.question = ""
            self.emit("miss", "豆包已接通，请再说一次刚才的问题。")
            return
        self.first_transcript = (body, time.monotonic() + 6, pcm)
        for offset in range(0, len(pcm), 640):
            if self.stopped.is_set():
                return
            session.send_audio(base64.b64encode(pcm[offset:offset+640].ljust(640, b"\0")).decode("ascii"))

    def send_frames(self, session, frames):
        buffered = bytearray()
        while not self.stopped.is_set() and not session.close_requested.is_set():
            try:
                at, data = frames.get(timeout=.15)
            except Empty:
                continue
            try:
                if self.stopped.is_set() or session.close_requested.is_set():
                    return
                buffered.extend(base64.b64decode(data))
                while len(buffered) >= 640 and not (self.stopped.is_set() or session.close_requested.is_set()):
                    session.send_audio(base64.b64encode(buffered[:640]).decode("ascii"))
                    del buffered[:640]
                    self.frames_sent += 1
                now = time.monotonic()
                if now - self.last_stats >= 2:
                    logging.info("豆包轮 %s 真实采集帧=%d 补零帧=0 峰值=%.4f 上行排队及发送=%.0fms",
                                 self.turn, self.frames_sent, self.peak, (now-at)*1000)
                    self.last_stats, self.peak = now, 0
            except (RuntimeError, OSError):
                if not self.stopped.is_set() and not session.close_requested.is_set():
                    self.emit("error", "豆包音频上行失败，请重新开麦。")
                    self.stop()

    def send_direct_voice(self, session, cancel, text):
        if self.output_muted or not session or not text:
            return
        request = (session, cancel)
        with self.direct_voice_lock:
            if (session is not self.session or cancel.is_set() or cancel is not self.cancel_step
                    or self.stopped.is_set()):
                return
            if self.pending_direct_voice and self.pending_direct_voice[0] is session:
                # 协议不回传客户端请求编号，必须先辨认上一条合成的首包。
                self.emit("receipt_voice_unavailable", cancel)
                return
            self.pending_direct_voice = request
        try:
            session.send_text(text)
        except (OSError, RuntimeError) as error:
            logging.warning("豆包播报回执失败：%s", type(error).__name__)
            with self.direct_voice_lock:
                if self.pending_direct_voice is request:
                    self.pending_direct_voice = None
            self.emit("receipt_voice_unavailable", cancel)

    def publish_tool_answer(self, session, cancel, action, result, *, background=False):
        self.emit("local_answer", (cancel, result))
        if self.spoken_receipt and not self.output_muted:
            text = self.spoken_receipt(action, result)
            if background:
                threading.Thread(target=self.send_direct_voice, args=(session, cancel, text),
                                 name="豆包办事回执播报", daemon=True).start()
            else:
                self.send_direct_voice(session, cancel, text)

    def receive(self, msg, *, session=None):
        if self.stopped.is_set() or (session is not None and session is not self.session):
            return
        kind = msg.get("type", "")
        text = msg.get("text") or msg.get("transcript") or msg.get("delta") or ""
        response = msg.get("response_id") or (msg.get("response") or {}).get("id", "")
        item = msg.get("item_id") or ""
        if kind == "response.output_audio.started":
            # 服务的音频分块没有 response_id；拒绝新流时不能继续沿用旧流的身份。
            self.current_audio = None
        direct_voice = kind == "response.output_audio.started" and msg.get("tts_type") == "chat_tts_text"
        if direct_voice:
            with self.direct_voice_lock:
                pending = self.pending_direct_voice
                if pending and pending[0] is self.session:
                    self.pending_direct_voice = None
            if not (response and pending and pending[0] is self.session and pending[1] is self.cancel_step
                    and not self.cancel_step.is_set()):
                if response:
                    self.blocked_responses.add(response)
                return
        if self.cancel_step.is_set() and kind.startswith("response."):
            return
        if response and response in self.blocked_responses and kind.startswith("response."):
            return
        if kind.endswith("input_audio_transcription.started"):
            if item and (item in self.finished_ids or (self.asr_progress is not None and item == self.asr_item)):
                return
            if self.asr_item:
                self.finished_ids.add(self.asr_item)
            self.asr_item = item
            self.asr_progress = time.monotonic()
            self.asr_partials.clear()
            self.cancel_step.set()
            self.cancel_step = threading.Event()
            self.send_voice = None
            self.turn += 1
            self.question = ""
            self.direct_action = None
            self.tool_rejected = False
            self.tool_answer_turn = None
            self.mixed_chat = False
            self.overlap = self.audio_active
            self.audio_active = False
            with self.samples_lock:
                capture_voice = self.template is not None or self.personal_template is not None
                self.samples = bytearray(b"".join(self.preroll)) if capture_voice and not self.overlap else None
                self.preroll.clear()
            self.pending.clear()
            if self.current_audio:
                self.blocked_responses.add(self.current_audio)
            self.current_audio = None
            self.trace = monitor.start_round("desktop", "voice", "device")
            self.end_at = None
            self.emit("interrupt")
        elif kind.endswith(("input_audio_transcription.delta", "input_audio_transcription.completed",
                            "input_audio_transcription.failed")):
            if self.asr_progress is None or (item and (item in self.finished_ids or
                    self.asr_item and item != self.asr_item)):
                return
            if item and not self.asr_item:
                self.asr_item = item
            if kind.endswith(".delta"):
                if isinstance(text, str) and (partial := text.strip()) and partial not in self.asr_partials:
                    self.asr_partials.add(partial)
                    self.asr_progress = time.monotonic()
                    logging.info("豆包轮 %s %s 通话=%s", self.turn, kind, self.receipt_session[:8])
                return
            key = self.asr_item or str(self.turn)
            self.finished_ids.add(key)
            self.asr_item = ""
            self.asr_progress = None
            self.asr_partials.clear()
            if self.cancel_step.is_set() or kind.endswith(".failed") or not isinstance(text, str) or not text.strip():
                self.first_transcript = None
                self.pending.clear()
                with self.samples_lock:
                    self.samples = None
                    self.preroll.clear()
                if not self.cancel_step.is_set():
                    self.cancel_reply()
                    monitor.event(self.trace, "asr_no_text" if kind.endswith(".completed") else "asr_error")
                    logging.info("豆包轮 %s %s（无可提交文本） 通话=%s", self.turn, kind, self.receipt_session[:8])
                    self.emit("miss", "这句没有得到完整转写，麦克风仍在听。")
                return
            self.turn_key = key
            first, self.first_transcript = self.first_transcript, None
            self.question = first[0] if first and time.monotonic() < first[1] else text.strip()
            normalized = "".join(ch for ch in self.question if ch.isalnum())
            if normalized in WAKE_STANDBY:
                self.cancel_reply()
                self.emit("standby")
                return
            self.receipt_turn = uuid4().hex
            self.capture_key = "duplex:" + str(self.session.id) + ":" + str(key)
            self.end_at = self.last_voice
            if self.end_at:
                monitor.event(self.trace, "speech_end_estimated", self.end_at)
            monitor.event(self.trace, "asr_done")
            with self.samples_lock:
                samples, self.samples = self.samples, None
                self.preroll.clear()
            wake = desktop_wake(self.question)
            if self.receipt_context and wake and wake[0] != "duplex":
                text, self.question = self.question, ""
                self.pending.clear()
                threading.Thread(target=self.verify_personal_switch,
                                 args=(samples, self.cancel_step, text, self.trace, self.end_at), daemon=True).start()
                return
            if wake and wake[0] == "duplex":
                self.question = wake[1] or "在吗"
            monitor.event(self.trace, "dispatch")
            self.emit("question", (self.question, self.capture_key))
            mixed = self.mixed_desktop_action()
            self.mixed_chat = bool(mixed)
            self.direct_action = mixed or self.resolve_desktop_action()
            if mixed and mixed[0] in {"open", "open_login"}:
                self.last_open = mixed, time.monotonic()
            if not self.direct_action or self.direct_action[0] != "desktop_feedback":
                self.previous_receipt_turn = self.receipt_turn
                self.previous_receipt_at = time.monotonic()
            if self.direct_action:
                if self.direct_action == ("screen", ("回复确认", "")):
                    self.send_voice = (self.cancel_step, samples or (first[2] if first and not self.overlap else None))
                self.enqueue_tool(None, self.direct_action)
            reference = self.template
            if reference is None:
                reference = self.personal_template
            if first and not self.overlap and self.question == first[0] and time.monotonic() < first[1]:
                self.verify_wake_clip(first[2], self.capture_key)
            elif samples and reference is not None and not first:
                threading.Thread(target=self.verify_speaker,
                                 args=(samples, self.capture_key, reference), daemon=True).start()
            self.schedule_tools()
        elif kind == "response.function_call_arguments.done":
            items = msg.get("items") or []
            self.pending.extend([items] if isinstance(items, dict) else items)
            self.schedule_tools()
        elif kind == "response.output_audio.started":
            if direct_voice or (self.question and not self.tool_rejected
                                and (not self.direct_action or self.tool_answer_turn is self.cancel_step)):
                self.audio_active = True
                with self.samples_lock:
                    self.preroll.clear()
                self.current_audio = response
                if direct_voice:
                    self.direct_voice_response = response
                self.first_audio = True
            elif response:
                self.blocked_responses.add(response)
        elif kind == "response.output_audio.delta" and self.current_audio is not None:
            if msg.get("response_id", self.current_audio) == self.current_audio:
                if self.first_audio:
                    logging.info("豆包轮 %s 正式回复首包 通话=%s", self.turn, self.receipt_session[:8])
                    monitor.event(self.trace, "first_audio")
                    self.first_audio = False
                self.emit("audio", (self.cancel_step, msg.get("audio") or msg.get("delta")))
        elif kind == "response.output_audio.done":
            if response and response == self.current_audio:
                self.current_audio = None
        elif (kind in {"response.output_text.delta", "response.output_text.done"} and self.question
              and not self.tool_rejected and (not response or response != self.direct_voice_response)
              and (not self.direct_action or self.tool_answer_turn is self.cancel_step)):
            self.emit("answer" if kind.endswith("delta") else "answer_done", (self.cancel_step, text))
        elif kind == "error":
            error = msg.get("error") or {}
            code = str(error.get("code", "")) if isinstance(error, dict) else ""
            code = code if re.fullmatch(r"[\w.-]{1,48}", code, re.ASCII) else ""
            hint = "豆包服务返回会话错误" + (f"（{code}）" if code else "") + "。"
            logging.warning("%s", hint)
            self.emit("error", hint)
        if kind.endswith(("transcription.started", "transcription.completed", "response.done")):
            logging.info("豆包轮 %s %s 通话=%s", self.turn, kind, self.receipt_session[:8])

    def verify_personal_switch(self, raw, cancel, text, trace, end_at):
        if cancel.is_set() or self.stopped.is_set():
            return
        verdict, seconds = "unverified", 0.
        if raw and self.personal_template is not None:
            try:
                verdict, seconds = self.speaker_verdict(raw, self.personal_template, short_wake=True)
            except Exception as error:
                logging.warning("切换贾维斯的本人声纹核验失败：%s", type(error).__name__)
        if not cancel.is_set() and not self.stopped.is_set():
            logging.info("星期五通话内切换本机语音，声纹 %s，核验发声 %.2f 秒，播报重叠=%s",
                         verdict, seconds, self.overlap)
            monitor.event(trace, "speaker_" + verdict)
            self.emit("personal_wake", (cancel, verdict, text, seconds, trace, end_at))

    def verify_wake_clip(self, raw, key):
        if raw and self.personal_template is not None and not self.first_overlap:
            # 首段含唤醒词，核验整段，但不把点名时的停顿算成说话习惯。
            threading.Thread(target=self.verify_speaker, args=(raw, key, self.personal_template),
                             kwargs={"measure_rhythm": False}, daemon=True).start()

    def verify_speaker(self, raw, key, reference, *, measure_rhythm=True):
        try:
            verdict, _ = self.speaker_verdict(raw, reference)
            if verdict != "unverified" and not self.stopped.is_set():
                metrics = {}
                if verdict == "matched" and measure_rhythm:
                    import numpy as np
                    from voice import speech_rhythm
                    metrics = speech_rhythm(np.frombuffer(raw, dtype="<i2").astype("float32") / 32768, 16000)
                self.emit("verified", (key, verdict, metrics))
                if verdict == "matched" and self.archive_owner_audio:
                    self.emit("owner_audio", (key, bytes(raw)))
        except Exception as error:
            logging.warning("豆包轮次声纹未核验 %s", type(error).__name__)

    @staticmethod
    def speaker_verdict(raw, template, *, short_wake=False):
        import numpy as np
        from live_audio import speaker_lock
        from voice import MIN_SPEAKER_VOICE, OWNER_MATCH, owner_threshold, speaker_features, speaker_score
        with speaker_lock:
            signature, seconds = speaker_features(np.frombuffer(raw, dtype="<i2").astype("float32") / 32768,
                                                  16000, short_wake=short_wake)
        if signature is None:
            return "unverified", seconds
        threshold = OWNER_MATCH if seconds < MIN_SPEAKER_VOICE else owner_threshold(seconds)
        score = speaker_score(signature, template)
        if short_wake:
            logging.info("星期五切换贾维斯声纹评分 %.3f，门槛 %.2f", score, threshold)
        return ("matched" if score >= threshold else "unmatched"), seconds

    def resolve_desktop_action(self):
        unresolved, self.unresolved_open = self.unresolved_open, None
        confirmation, self.pending_open_confirmation = self.pending_open_confirmation, None
        confirmed, self.confirmed_open_turn = self.confirmed_open_turn, None
        request = re.sub(r"[\s，,。！？!?]", "", self.question).rstrip(".")
        if re.fullmatch(r"你(?:是星期五(?:吗)?|叫什么(?:名字)?|的名字是什么)|星期五我说的是你的名字", request):
            return "friday_identity", ""
        if control := monitor.desktop_work_command(self.question):
            return control, ""
        if self.receipt_context and (recall := dialogue_recall_kind(self.question)):
            return "dialogue_recall", recall
        screen = self.screen_action(self.question) if self.screen_action else None
        if screen and screen[0] in {"草稿输入", "草稿重写", "草稿删字", "清空草稿", "关闭聊天", "回复确认", "取消改写", "联系人输入"}:
            return "screen", screen
        draft = dictated_text(self.question)
        if draft is not None:
            return "dictate", draft
        if self.receipt_context and voice_habit_query(self.question):
            return "voice_habits", ""
        if self.project_action and self.project_action(self.question):
            return "project_review", self.question
        if monitor.desktop_feedback_intent(self.question):
            previous = self.previous_receipt_turn if time.monotonic() - self.previous_receipt_at <= 120 else None
            return "desktop_feedback", previous
        if command := stock_intent(self.question):
            if command[0] == "list" or self.stock_queried:
                self.stock_queried = True
                return "stock", command
        action = direct_desktop_action(self.question)
        now = time.monotonic()
        previous = self.last_open[0] if self.last_open and now - self.last_open[1] <= 60 else None
        if self.tools_enabled:
            if previous == ("open", "Origin") and action == ("clarify_open", "Origin") and request.casefold() == "打开orange":
                action = previous
            requested_name = APP_NAME_ONLY.get(request.casefold())
            if not action and unresolved and unresolved[0] == self.previous_receipt_turn and now - unresolved[1] <= 60:
                action = app_choice(self.question, unresolved[2] if len(unresolved) == 3 else ())
            if confirmation and now - confirmation[1] <= 30 and re.fullmatch(r"(?:你说|你继续说|再说一遍)+", request):
                self.pending_open_confirmation = confirmation
                return "clarify_open", confirmation[0]
            if confirmation and now - confirmation[1] <= 30 and OPEN_CONFIRMATION.fullmatch(request):
                action = ("open", confirmation[0])
                self.confirmed_open_turn = self.turn, confirmation[0], now
            elif (confirmed and self.turn == confirmed[0] + 1 and now - confirmed[2] <= 30
                  and OPEN_CONFIRMATION.fullmatch(request)):
                return "open_status", confirmed[1]
            elif not action and (app := UNCLEAR_CAD_NAMES.get(request.casefold())):
                action = ("clarify_open", app)
            elif not action and not screen and requested_name in {"QQ", "微信"}:
                action = previous if previous == ("open", requested_name) else ("clarify_open", requested_name)
            elif not action and requested_name == "SolidWorks":
                action = ("clarify_open", "SolidWorks")
            elif not action and re.fullmatch(r"(?:forray\s+|friday[，, ]+)?origin(?:pro)?[.。！？!?]*", self.question.strip(), re.I):
                action = ("clarify_open", "Origin")
            if action and action[0] == "clarify_open":
                self.pending_open_confirmation = action[1], now
                return action
        indexed_open = action and action[0] == "open_installed" and indexed_app(action[1])
        if screen and (screen[0] in {"原生文件", "原生文件候选", "CAD目录", "CAD文件入口"} or not action
                       or (not indexed_open and action[0] in {"open_installed", "inspect_window", "file_menu"})):
            return "screen", screen
        # 仅复用本次通话里用户明确说过的内置应用。
        if OPEN_STATUS.fullmatch(request):
            return ("open_status", previous[1]) if previous and previous[0] == "open" else None
        if not action and RETRY_OPEN.fullmatch(request):
            return previous
        if action and action[0] in {"open", "open_login"}:
            self.last_open = action, now
        elif action and action[0] in {"open_installed", "website", "ask_app"}:
            self.last_open = None
        return action

    def mixed_desktop_action(self):
        if self.project_action and self.project_action(self.question):
            return None
        match = MIXED_DESKTOP_CHAT.fullmatch(self.question)
        if not match:
            return None
        screen = self.screen_action(match[1]) if self.screen_action else None
        if screen and screen[0] in {"原生文件", "原生文件候选", "CAD目录"}:
            return "screen", screen
        return direct_desktop_action(match[1])

    def schedule_tools(self):
        if not self.question:
            return
        for item in self.pending:
            ident = item.get("call_id")
            if ident and ident not in self.seen:
                self.seen.add(ident)
                args = item.get("arguments", {})
                try:
                    args = json.loads(args) if isinstance(args, str) else args
                except ValueError:
                    args = None
                action = allowed_action(item.get("name"), args, self.question, resolved=self.direct_action)
                if (action and action[0] == "clarify_open" and self.direct_action is None
                        and self.tools_enabled and not self.cancel_step.is_set()):
                    self.pending_open_confirmation = action[1], time.monotonic()
                if not action and not self.direct_action:
                    self.tool_rejected = True
                if action and self.direct_action is None:
                    self.direct_action = action
                self.enqueue_tool(ident, action)
        self.pending.clear()

    def enqueue_tool(self, ident, action):
        context = self.receipt_session, self.receipt_turn, "duplex"
        if ident is None and action and action[0] in {"desktop_progress", "desktop_stop"}:
            cancel = self.cancel_step
            reply = self.execute_tool(action, cancel, self.trace, context)
            if cancel is self.cancel_step and not cancel.is_set():
                self.publish_tool_answer(self.session, cancel, action, reply, background=True)
            return
        self.tool_queue.put((ident, action, self.cancel_step, self.trace, context))

    def run_tools(self, session, jobs):
        last_direct = None
        last_rejected = None
        while not self.stopped.is_set() and not session.close_requested.is_set():
            try:
                ident, action, cancel, trace, context = jobs.get(timeout=.15)
            except Empty:
                continue
            if cancel.is_set() or self.stopped.is_set() or session.close_requested.is_set():
                continue
            routed_locally = bool(ident and last_direct and last_direct[0] is cancel)
            reused = routed_locally and last_direct[1] == action
            if reused:
                result = last_direct[2]
            elif routed_locally:
                result = "工具参数与本轮本机识别的动作不一致。"
            else:
                result = self.execute_tool(action, cancel, trace, context)
                if (self.tools_enabled and action and (action[0] == "ask_app" or
                        (action[0] in {"open", "open_installed"} and result == APP_NOT_FOUND))
                        and cancel is self.cancel_step and not cancel.is_set()):
                    choices = action[1] if action[0] == "ask_app" else ()
                    self.unresolved_open = context[1], time.monotonic(), choices
                if action or ident is None:
                    last_direct = (cancel, action, result)
                if action and cancel is self.cancel_step and not cancel.is_set() and not self.stopped.is_set():
                    self.publish_tool_answer(session, cancel, action, result)
                elif action:
                    self.emit("receipt", (cancel, result))
                elif last_rejected is not cancel and cancel is self.cancel_step and not cancel.is_set():
                    self.publish_tool_answer(session, cancel, action, result)
                    last_rejected = cancel
            if ident is None or cancel.is_set() or self.stopped.is_set() or session.close_requested.is_set():
                continue
            try:
                if reused or action and not routed_locally:
                    result = "操作回执已显示在客户端，请勿重复执行或猜测结果。"
                    if cancel is self.cancel_step and self.mixed_chat:
                        self.tool_answer_turn = cancel
                        result += "请直接回应用户的闲聊需求。"
                session.ws.send_json({"type": "conversation.item.create", "items": [{"call_id": ident, "role": "tool",
                    "content": [{"type": "input_text", "text": result}]}]})
            except OSError:
                if not self.stopped.is_set() and not session.close_requested.is_set():
                    self.emit("error", "操作回执发送失败，请核对屏幕上的结果。")

    def execute_tool(self, action, cancel, trace, context=None):
        if action and action[0] == "friday_identity":
            return "我是星期五。"
        local_read = action and (action[0] in {"desktop_feedback", "desktop_progress", "desktop_stop", "project_review", "voice_habits", "dialogue_recall"} or
                                 (action[0] == "stock" and action[1][0] != "open"))
        if not self.tools_enabled and not local_read:
            return "请先在「设置 → 语音」允许快聊调用 Jarvis 桌面工具。"
        if not action:
            return "本轮没有执行桌面操作。请说出动作和目标，例如「打开 Origin」。"
        if action[0] in {"clarify_open", "ask_app"}:
            return app_question(action)
        if action == ("screen", ("回复确认", "")):
            pending, self.send_voice = self.send_voice, None
            reference = self.personal_template if self.personal_template is not None else self.template
            verdict = "unverified"
            if pending and pending[0] is cancel and pending[1] and reference is not None and not cancel.is_set():
                try:
                    verdict, _ = self.speaker_verdict(pending[1], reference, short_wake=True)
                except Exception as error:
                    logging.warning("发送前声纹核验失败（%s）", type(error).__name__)
            if verdict != "matched" or cancel.is_set():
                return "这句没有通过本人声纹核验。请再说「确认发送当前草稿」，或在 Jarvis 输入「确认发送草稿」。"
        if action[0] == "dictate":
            if self.written_turn is cancel:
                return "本轮已经处理过听写，请核对草稿。"
            self.written_turn = cancel
        monitor.event(trace, "tool_begin")
        try:
            logging.info("豆包桌面操作开始 %s", action[0])
            if self.receipt_context:
                return self.execute(*action, cancel, context=context)
            return self.execute(*action, cancel)
        except RuntimeError as error:
            return str(error)
        except Exception as error:
            return "本机工具未完成：" + type(error).__name__
        finally:
            monitor.event(trace, "tool_end")
            logging.info("豆包桌面操作结束 %s", action[0])
