import faulthandler
import ctypes
from collections import deque
from datetime import datetime
import json
import queue
import re
import logging
import os
from logging.handlers import RotatingFileHandler
from desktop_runtime import APP_FILES as RESOURCE_ROOT
from pathlib import Path
import sys
from subprocess import TimeoutExpired
import threading
import time
from uuid import uuid4

from audio_devices import preferred_audio_devices
from PySide6.QtMultimedia import QMediaDevices
from PySide6.QtGui import QColor, QDesktopServices, QPalette
from PySide6.QtCore import QObject, QSignalBlocker, Qt, QTimer, QUrl, Signal
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFileDialog, QFormLayout, QInputDialog, QLineEdit,
    QHBoxLayout, QLabel, QListWidget, QListWidgetItem, QMainWindow, QMenu, QMessageBox, QProgressBar,
    QPushButton, QStackedWidget, QStyle, QSystemTrayIcon, QTabWidget, QTextEdit, QToolButton, QVBoxLayout, QWidget
)

from core import (PROMPT, ROOT, Store, memory_candidate, memory_topic, speech_pace,
                  client, task_state)
from clone_speech import CloneSpeech, prepare_clone_playback, prepare_clone_chunk
import monitor
import project_review
from dialogue import MODEL_PRESETS, approved_style_prompt, completion_text, fast_options, reply_mood
from tools import memory_intent, memory_result, select_tool
from dot_panel import DotPanel
from pcm_player import PcmPlayer
from live_audio import LiveAudio, preload_recognition, preload_speech_vad, preload_wake
from realtime_voice import OPEN_CONFIRMATION, OPEN_STATUS, RealtimeCall, app_choice, app_question, direct_desktop_action
from stock_lookup import spoken_stock_result, stock_intent, stock_reply
from origin_control import ACTIONS, ORIGIN_INTENT, OriginProcess, direct_origin_actions
from desktop import (APP_ALIASES, activate_choice, app_windows, desktop_command, desktop_receipt_app, dictated_text, indexed_app, open_desktop_app,
                     operate_desktop, refresh_launch_index, launch_target, site_url)
from core import LOCAL_MODEL, dialogue_recall_kind, observe_expression, protect_voiceprint, voice_habit_query
from floating_ball import FloatingBall, update_call_button
from voice import (MODEL_DIR, PERSONAL_VOICE_ROUTES, SPEAKER_MODEL, SPEAKER_MODEL_ID, average_speaker,
                   desktop_wake, digital_wake, listen, speaker_score, wake_command, WAKE_STANDBY)


LOG = ROOT / "jarvis.log"
VOICE_PROMPT = (RESOURCE_ROOT / "assets/prompts/voice_prompt.txt").read_text(encoding="utf-8")
CRASH = ROOT / "crash.log"
crash_stream = None
TASK_ACK = "收到。"
CAD_PROGRESS = "正在打开。"
GREETING_LINES = ("早上好。", "下午好。", "晚上好。")


def mic_greeting(now=None):
    hour = (now or datetime.now()).hour
    if hour < 12:
        return GREETING_LINES[0]
    if hour < 18:
        return GREETING_LINES[1]
    return GREETING_LINES[2]


DRAFT_FILLED = "草稿填好了。"
DRAFT_CLEARED = "草稿清空了。"
SHORT_VOICE_LINES = (TASK_ACK, "我在，你说。", *GREETING_LINES, DRAFT_FILLED, DRAFT_CLEARED)
CLONE_WARMUP_TIMEOUT = 30
ORIGIN_STEPS = {"open": "打开工程", "switch": "确认切换工程", "list": "列出工作表",
                "select": "切换工作表", "plot": "绘制散点图"}
DESKTOP_STEPS = {"open": "打开应用", "open_login": "打开登录窗口", "open_installed": "打开已安装应用",
                 "open_status": "核对应用窗口",
                 "inspect": "查看按钮", "click": "点击按钮",
                 "calculate": "计算"}
VOICE_ENROLLMENT = (
    "贾维斯，请记住我平时说话的声音。",
    "今天我想做一个简单的小练习。",
    "先说最重要的事，再慢慢讲细节。",
    "帮我看一下这个项目做到哪里了。",
    "我们准备好了，现在可以开始。",
    "这次先听清楚，再接着往下说。",
    "贾维斯，听得到我说话吗？",
    "Javis，我在这儿。",
)


def spoken_phrase_end(text, first, cloning):
    sentence_end = r"(?:[。！？!?]|\.(?=\s))"
    if not cloning:
        match = re.match(rf"[\s\S]*?(?:{sentence_end}|(?<=[\s\S]{{{6 if first else 28}}})[，；：,;:\n])", text)
        return match.end() if match else 0
    for match in re.finditer(rf"{sentence_end}|[，；：,;:\n]", text):
        phrase = text[:match.start()].strip()
        if first and re.fullmatch(r"(?:好|好的|嗯|对|行|可以|没问题|当然|是的)", phrase):
            continue
        if len(phrase) >= (6 if first else 20) or (first and len(phrase) >= 2 and re.fullmatch(sentence_end, match[0])):
            return match.end()
    return 72 if len(text) >= 72 else 0


def recent_dialogue(db, path, turn_id):
    rows = db.execute("""SELECT question,reply FROM turns WHERE project=? AND id<? AND corrected=0
        AND route IN ('chat','friday_chat','desktop','origin','memory','greeting') ORDER BY id DESC LIMIT 10""",
        (path or "", turn_id)).fetchall()
    history, remaining = [], 4600
    for question, reply in rows:
        question = question[:600]
        if not remaining or len(question) >= remaining:
            break
        reply = (reply or "（上一轮未完成，没有可确认的结果。）")[:min(1200, remaining-len(question))]
        history.append((question, reply))
        remaining -= len(question) + len(reply)
    return history


def setup_runtime():
    global crash_stream
    ROOT.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(LOG, maxBytes=2_000_000, backupCount=3, encoding="utf-8")
    logging.basicConfig(level=logging.INFO, handlers=[handler],
                        format="%(asctime)s %(levelname)s %(threadName)s %(message)s")
    crash_stream = open(CRASH, "a", buffering=1, encoding="utf-8")
    faulthandler.enable(file=crash_stream, all_threads=True)

    def hook(kind, value, trace):
        logging.error("未捕获异常", exc_info=(kind, value, trace))

    def thread_hook(args):
        logging.error("线程异常 %s", getattr(args.thread, "name", "?"),
                      exc_info=(args.exc_type, args.exc_value, args.exc_traceback))

    sys.excepthook = hook
    threading.excepthook = thread_hook


class Watchdog(threading.Thread):
    def __init__(self, beat):
        super().__init__(name="watchdog", daemon=True)
        self.beat = beat
        self.reported = 0.0

    def run(self):
        while True:
            time.sleep(5)
            now = time.monotonic()
            if now - self.beat() <= 45:
                self.reported = 0.0
            elif now - self.reported > 120:
                self.reported = now
                logging.warning("界面超过 45 秒无响应，记录线程栈")
                faulthandler.dump_traceback(file=crash_stream, all_threads=True)


class Events(QObject):
    mobile_usb = Signal(int, object, str)
    cad_progress = Signal(object, object, int)
    mobile_sync = Signal(int, str, bool)
    message = Signal(str)
    finished = Signal(object)
    transcript = Signal(str)
    speech_preview = Signal(bytes)
    mic = Signal(str)
    utterance = Signal(str)
    voice_failed = Signal(str)
    live_audio = Signal(int, bytes, bool, str, str)
    operation = Signal(object, str)
    clone_ui = Signal(object)
    clone_state = Signal(int, str)
    project_notice = Signal(str)


class Window(QMainWindow):
    def __init__(self):
        super().__init__()
        self.store = Store()
        project_review.initialize(self.store)
        if not self.store.get("fast_chat_v1"):
            self.store.set("clear_live_voice", False)
            self.store.set("fast_chat_v1", True)
        startup_settings = self.store.settings()

        def setting(name, default=None):
            return json.loads(startup_settings[name]) if name in startup_settings else default

        self.events = Events()
        self.events.message.connect(self.append)
        self.events.finished.connect(self.finished)
        self.events.voice_failed.connect(self.restore_voice_request)
        self.events.utterance.connect(self.voice_turn)
        self.events.transcript.connect(lambda text: self.input.setText(text))
        self.events.speech_preview.connect(self.play_speech_preview)
        self.events.operation.connect(self.operation_progress)
        self.events.clone_ui.connect(self.run_clone_ui_callback)
        self.events.clone_state.connect(self.show_clone_state)
        self.events.project_notice.connect(self.project_notice)
        self.project_watch_stop = threading.Event()
        self.project_notices = []
        self.task_dialog = None
        self.player = None
        self.pcm_player = PcmPlayer(self)
        self.volume_percent = max(0, min(100, int(setting("output_volume_percent", 100))))
        self.pcm_player.volume = self.volume_percent / 100
        self.pcm_player.finished.connect(self.playback_finished)
        self.pcm_player.failed.connect(self.playback_failed)
        self.pcm_player.started.connect(self.output_started)
        self.pcm_player.reference.connect(monitor.audio_pcm)
        self.audio_markers = {}
        self.output_logged = set()
        self.voice_timing = {}
        self.current_output_marker = None
        self.speech_candidate = None
        self.recent_spoken = deque(maxlen=16)
        self.pending_playback = None
        self.live_playback_queue = deque()
        self.recent_reply_audio = []
        self.brief_clips = {}
        self.brief_turn = None
        self.recent_reply_revision = None
        self.recent_reply_bytes = 0
        self.waiting_capture_release = None
        self.live = None
        self.duplex = None
        self.duplex_turn_id = None
        self.duplex_reply = ""
        self.duplex_reply_route = "friday_partial"
        self.duplex_receipt_text = ""
        self.duplex_number = 0
        self.duplex_sheets = ()
        self.desktop_text_session = uuid4().hex
        self.desktop_voice_session = uuid4().hex
        self.local_app_question = None
        self.desktop_previous_turn = {}
        self.stock_selections = {}
        QApplication.instance().aboutToQuit.connect(self.close_duplex)
        self.mobile = None
        self.mobile_model = None
        self.mobile_desktop_busy = False
        self.mobile_pair_until = 0
        self.mobile_pair_code = ""
        self.mobile_usb_device = None
        self.mobile_usb_polling = False
        self.mobile_syncing = False
        self.mobile_sync_generation = 0
        self.events.mobile_usb.connect(self.show_mobile_usb)
        self.events.mobile_sync.connect(self.show_mobile_sync)
        self.voice_revision = 0
        self.call_state = "idle"
        self.call_timeout = QTimer(self, singleShot=True, interval=48000)
        self.call_timeout.timeout.connect(self.call_connection_timeout)
        self.enrollment_samples = None
        self.enrollment_timer = QTimer(self, singleShot=True, interval=60000)
        self.enrollment_timer.timeout.connect(self.enrollment_timeout)
        try:
            self.speaker_template = self.store.speaker_template(SPEAKER_MODEL_ID)
        except (OSError, ValueError, TypeError):
            logging.exception("无法读取本机声纹，请重新录入")
            self.speaker_template = None
        try:
            self.personal_wake = self.store.personal_wake()
        except (OSError, ValueError, TypeError):
            logging.exception("无法读取本人唤醒词，请重新校准")
            self.personal_wake = []
        self.live_speech_lock = threading.Lock()
        self.local_short_audio = {}
        self.voice_route = None
        self.pending_personal_wake = None
        self.voice_person_before_call = None
        self.personal_text_only = False
        self.fixed_clone_lines = {}
        self.launch_choices = ()
        self.desktop_session = {}
        self.desktop_step_lock = threading.RLock()
        self.desktop_work = None
        self.reply_preview = None
        self.draft_target = None
        self.spoken_draft_target = None
        from screen_steps import remember_draft
        draft_shutdown = threading.Event()
        QApplication.instance().aboutToQuit.connect(draft_shutdown.set)
        threading.Thread(target=remember_draft, args=(self, draft_shutdown), daemon=True).start()
        self.voice_person = self.store.get("active_voice_person", "")
        self.last_live_capture_key = None
        self.person_style = {}
        try:
            self.clone_profile, self.clone_enabled = self.store.clone_profile()
            self.person_style = self.store.voice_person_style(self.voice_person)
        except (OSError, ValueError, KeyError, TypeError):
            logging.exception("无法读取本机克隆音色")
            self.clone_profile, self.clone_enabled = None, False
        self.restore_person_cache()
        self.clone_engine = None
        self.clone_short_audio = {}
        self.clone_warmup_thread = None
        self.clone_failed_revision = None
        self.clone_rendering = False
        self.clone_preview_callback = None
        # 只有同样本计时和本人试听均通过后才启用。
        self.clone_streaming = setting("clone_streaming_accepted", False)
        self.noise_reduction_enabled = setting("speech_noise_reduction", True)
        self.mic_device_preference = setting("live_mic_device", "")
        self.available_mic_devices = []
        self.preferred_audio = None
        self.live_audio_route = None
        self.origin = OriginProcess()
        self.solidworks = OriginProcess("SolidWorks")
        self.events.cad_progress.connect(self.play_cad_progress)
        self.events.live_audio.connect(self.play_live_audio)
        QApplication.instance().aboutToQuit.connect(self.origin.close)
        QApplication.instance().aboutToQuit.connect(self.solidworks.close)
        self.cancel = threading.Event()
        self.busy = False
        self.replaceable_worker = False
        self.listening = False
        self.queued = None
        self.discard_recording = False
        self.wake_idle = False
        self.conversing = False
        self.voice_submission = False
        self.last_utterance = ""
        self.live_heard_at = None
        self.last_voice_seconds = 0
        self.last_voice_turn_id = None
        self.correction_turn_id = None
        self.speech_styles = {}
        self.playing = False
        self.speech_failure_revision = None
        self.direct_voice = bool(self.store.get("direct_voice", True))
        self.friday_open_wake = any(flag in sys.argv for flag in ("--friday-open-wake", "--skip-voiceprint"))
        if self.friday_open_wake:
            logging.info("桌面语音测试模式：星期五可免声纹唤醒，贾维斯仍核验本人声纹")
        self.last_playback_content = None
        self.playback_guard = QTimer(self)
        self.playback_guard.setSingleShot(True)
        self.playback_guard.timeout.connect(self.playback_timeout)
        self.activity = ""
        self.mic_status = "未通话"
        self.voice_warmup_thread = None
        self.setWindowTitle("Jarvis")
        self.resize(490, 520)
        self.setMinimumSize(375, 330)
        # Windows 浅色主题的原生控件和滚动视口也要继承同一套底色。
        palette = QApplication.palette()
        for role, color in {
            "Window": "#191b1d", "WindowText": "#ebedee", "Base": "#242729",
            "AlternateBase": "#292c2f", "Text": "#ebedee", "Button": "#292c2f",
            "ButtonText": "#ebedee", "ToolTipBase": "#242729", "ToolTipText": "#ebedee",
            "Highlight": "#37645a", "HighlightedText": "#ffffff",
        }.items():
            palette.setColor(QPalette.ColorRole[role], QColor(color))
        QApplication.setPalette(palette)
        self.setStyleSheet("""
            QMainWindow, QDialog, QWidget#chatPanel { background: #191b1d; }
            QWidget { color: #ebedee; font-size: 14px; }
            QLabel#status { color: #b4babf; }
            QLineEdit, QTextEdit, QComboBox, QComboBox QAbstractItemView, QListWidget {
                background: #242729; selection-background-color: #37645a;
            }
            QListWidget { border: 1px solid #3c4145; padding: 4px; color: #ebedee; }
            QListWidget::item { padding: 6px; }
            QListWidget::item:selected { background: #37645a; color: #ffffff; }
            QTabWidget::pane, QTabWidget QStackedWidget { background: #191b1d; }
            QScrollBar:vertical, QScrollBar:horizontal { background: #242729; border: 0; }
            QScrollBar::handle { background: #52595b; border-radius: 4px; min-height: 16px; min-width: 16px; }
            QScrollBar::add-page, QScrollBar::sub-page { background: transparent; }
            QSlider::groove:horizontal { height: 4px; border-radius: 2px; background: #40474a; }
            QSlider::sub-page:horizontal { background: #74c9b6; border-radius: 2px; }
            QSlider::handle:horizontal { background: #92dfcc; width: 14px; margin: -5px 0; border-radius: 7px; }
            QTextEdit, QLineEdit, QComboBox, QPushButton, QToolButton {
                border: 1px solid #3c4145; border-radius: 7px; padding: 7px 10px;
            }
            QTextEdit { border-color: #2b2f32; padding: 10px; }
            QPushButton, QToolButton { background: #292c2f; }
            QPushButton:hover, QToolButton:hover { background: #353a3d; }
            QPushButton:disabled { color: #92989c; }
            QPushButton:focus, QToolButton:focus, QLineEdit:focus { border-color: #74c9b6; }
            QPushButton#phone { background: #79d5ae; border-color: #79d5ae; color: #17352a; }
            QPushButton#phone:hover { background: #97e4c3; }
            QPushButton#phone:checked { background: #a93440; border-color: #c94752; color: #fcf7f7; }
            QPushButton#phone:checked:hover { background: #bf424e; }
            QPushButton#send {
                background: #74c9b6; border-color: #74c9b6; color: #15241f;
            }
            QPushButton#send:hover { background: #8ed4c4; }
            QToolButton#more { font-size: 19px; padding: 1px 8px; }
            QToolButton#more::menu-indicator { image: none; }
            QMenu { background: #242729; border: 1px solid #3c4145; padding: 4px; }
            QMenu::item { padding: 7px 24px 7px 26px; }
            QMenu::item:selected { background: #353a3d; }
            QMenu::item:disabled { color: #8b9094; }
            QTabWidget::pane { border: 1px solid #3c4145; }
            QTabBar::tab { background: #242729; padding: 8px 12px; }
            QTabBar::tab:selected { border-bottom: 2px solid #74c9b6; }
            QProgressBar { background: #242729; border: 1px solid #3c4145; border-radius: 4px; }
            QProgressBar::chunk { background: #74c9b6; }
        """)
        panel = QWidget()
        panel.setObjectName("chatPanel")
        self.setCentralWidget(panel)
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(14, 12, 14, 14)
        layout.setSpacing(10)
        header = QHBoxLayout()
        self.mic_label = QLabel()
        self.mic_label.setObjectName("status")
        self.mic_label.setTextFormat(Qt.TextFormat.PlainText)
        self.mic_label.setWordWrap(True)
        header.addWidget(self.mic_label, 1)
        self.stop_button = QPushButton("停止回答")
        self.stop_button.setToolTip("停止当前回复；后台项目任务可在 ⋯ 中单独暂停")
        self.stop_button.clicked.connect(self.stop)
        self.stop_button.hide()
        header.addWidget(self.stop_button)
        more = QToolButton()
        more.setObjectName("more")
        more.setText("⋯")
        more.setAccessibleName("更多")
        more.setToolTip("更多")
        more.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        menu = QMenu(more)
        more.setMenu(menu)
        header.addWidget(more)
        layout.addLayout(header)
        self.panel_action = menu.addAction("运行面板")
        self.panel_action.setCheckable(True)
        self.voice = menu.addAction("语音播报")
        self.voice.setCheckable(True)
        self.voice.setChecked(setting("speak", False))
        self.voice.toggled.connect(self.voice_changed)
        replay = menu.addAction("重播最近回复", self.replay_recent_reply)
        menu.aboutToShow.connect(lambda: replay.setVisible(
            bool(self.recent_reply_audio) and self.call_state == "idle" and self.enrollment_samples is None))
        self.correct_action = menu.addAction("纠正上一句", self.correct_last_utterance)
        self.correct_action.setVisible(False)
        menu.addSeparator()
        menu.addAction("项目评审记录", self.approval)
        menu.addAction("添加项目…", self.add_project)
        menu.addAction("配置对话模型…", lambda: self.settings())
        menu.addAction("设置", self.show_preferences)

        self.log = QTextEdit(readOnly=True, acceptRichText=False)
        self.log.setAccessibleName("对话")
        self.pages = QStackedWidget()
        layout.addWidget(self.pages, 1)
        chat_page = QWidget()
        chat_layout = QVBoxLayout(chat_page)
        chat_layout.setContentsMargins(0, 0, 0, 0)
        chat_layout.addWidget(self.log, 1)
        self.pages.addWidget(chat_page)
        self.dot_background = "正在读取状态"
        self.dot = DotPanel(self, self.volume_percent)
        self.pages.addWidget(self.dot)
        self.panel_action.toggled.connect(self.toggle_runtime_panel)
        composer = QHBoxLayout()
        shortcuts = QToolButton()
        shortcuts.setText("快捷")
        shortcuts.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        quick_menu = QMenu(shortcuts)
        shortcuts.setMenu(quick_menu)
        composer.addWidget(shortcuts)
        self.quick_controls = {}
        self.active_quick_prompt = None
        prompts = [("项目进度", "我的项目现在进展怎么样？"),
                   ("陪我聊聊", "陪我聊会儿。"),
                   ("查看记忆", "查看我的记忆")]
        for title, question in prompts:
            action = quick_menu.addAction(title)
            action.setCheckable(True)
            action.triggered.connect(lambda checked=False, text=question: self.fill_question(text, shortcut=True))
            self.quick_controls[question] = action
        self.input = QLineEdit(placeholderText="聊天、安排项目或发桌面指令")
        self.input.textChanged.connect(self.update_quick_questions)
        self.input.setAccessibleName("消息")
        self.input.returnPressed.connect(self.chat)
        composer.addWidget(self.input, 1)
        self.mic_button = QPushButton()
        self.mic_button.setObjectName("phone")
        self.mic_button.setCheckable(True)
        self.mic_button.clicked.connect(self.press_mic)
        composer.addWidget(self.mic_button)
        send = self.button(composer, "发送", self.chat)
        send.setObjectName("send")
        layout.addLayout(composer)
        self.events.mic.connect(self.set_mic_state)

        self.preferences = QDialog(self)
        self.preferences.setWindowTitle("Jarvis 设置")
        self.preferences.setWindowModality(Qt.WindowModality.WindowModal)
        self.preferences.resize(480, 365)
        preferences_layout = QVBoxLayout(self.preferences)
        tabs = QTabWidget()
        preferences_layout.addWidget(tabs, 1)
        voice_page = QWidget()
        voice_layout = QVBoxLayout(voice_page)
        devices = QFormLayout()
        voice_layout.addLayout(devices)
        devices.addRow("语音唤醒", QLabel("星期五 · 豆包　贾维斯 / 数字生命 · 本人音色"))
        duplex_actions = QHBoxLayout()
        self.button(duplex_actions, "设置豆包语音 API Key", lambda: self.configure_duplex_key(self.preferences))
        self.button(duplex_actions, "豆包语音控制台", lambda: QDesktopServices.openUrl(
            QUrl("https://console.volcengine.com/speech/new/setting/apikeys?projectName=default")))
        devices.addRow(duplex_actions)
        self.duplex_tools = QCheckBox("允许快聊调用 Jarvis 桌面工具")
        self.duplex_tools.setChecked(setting("duplex_tools_enabled", True))
        self.duplex_tools.toggled.connect(self.change_duplex_tools)
        devices.addRow("", self.duplex_tools)
        self.auto_audio_devices = QCheckBox("自动跟随耳机")
        self.auto_audio_devices.setChecked(setting("auto_audio_devices", True))
        self.auto_audio_devices.toggled.connect(self.change_auto_audio_devices)
        devices.addRow("", self.auto_audio_devices)
        self.mic_device = QComboBox()
        self.mic_device.setAccessibleName("麦克风设备")
        self.mic_device.addItem("系统默认", "")
        if self.mic_device_preference:
            self.mic_device.addItem("上次选择的麦克风", self.mic_device_preference)
            self.mic_device.setCurrentIndex(1)
        self.mic_device.currentIndexChanged.connect(self.change_mic_device)
        devices.addRow("输入设备", self.mic_device)
        self.speaker_device = QComboBox()
        self.speaker_device.setAccessibleName("播报输出设备")
        self.speaker_device.currentIndexChanged.connect(self.change_audio_output)
        devices.addRow("输出设备", self.speaker_device)
        self.input_meter = QProgressBar()
        self.input_meter.setAccessibleName("麦克风输入音量")
        self.input_meter.setToolTip("打开麦克风后显示输入音量")
        self.input_meter.setTextVisible(False)
        self.input_meter.setFixedHeight(10)
        self.input_meter.setValue(0)
        devices.addRow("输入音量", self.input_meter)
        advanced = QWidget()
        advanced_layout = QVBoxLayout(advanced)
        advanced_layout.setContentsMargins(0, 0, 0, 0)
        self.clear_voice = QCheckBox("清晰播报 · 播放时暂停麦克风")
        self.clear_voice.setChecked(setting("clear_live_voice", False))
        self.clear_voice.toggled.connect(self.set_clear_voice)
        advanced_layout.addWidget(self.clear_voice)
        noise_reduction = QCheckBox("播报降噪 · 限峰、削弱轰鸣和嘶声")
        noise_reduction.setChecked(self.noise_reduction_enabled)
        noise_reduction.toggled.connect(self.set_noise_reduction)
        advanced_layout.addWidget(noise_reduction)
        fast_clone = QCheckBox("克隆音色 · 快速分块播报")
        fast_clone.setToolTip("试用后可以随时切回整句合成")
        fast_clone.setChecked(self.clone_streaming)
        fast_clone.toggled.connect(self.set_clone_streaming)
        advanced_layout.addWidget(fast_clone)
        self.continuous = QCheckBox("连续语音对话 · 停顿后自动发送")
        self.continuous.setChecked(setting("continuous_voice", True))
        self.continuous.toggled.connect(self.change_voice_mode)
        advanced_layout.addWidget(self.continuous)
        voice_actions = QHBoxLayout()
        self.button(voice_actions, "录入声纹", self.start_enrollment)
        self.button(voice_actions, "试听播报", self.preview_speech)
        voice_layout.addLayout(voice_actions)
        clone_actions = QHBoxLayout()
        self.button(clone_actions, "人物与音色…", self.manage_clone_voice)
        clone_actions.addStretch()
        voice_layout.addLayout(clone_actions)
        advanced_toggle = QToolButton()
        advanced_toggle.setText("高级语音设置")
        advanced_toggle.setCheckable(True)
        advanced_toggle.toggled.connect(advanced.setVisible)
        voice_layout.addWidget(advanced_toggle)
        advanced_actions = QHBoxLayout()
        self.button(advanced_actions, "转写与声纹管理", lambda: self.settings("语音"))
        self.button(advanced_actions, "本机组件…", self.manage_desktop_components)
        self.button(advanced_actions, "本机录音管理", self.manage_recordings)
        advanced_layout.addLayout(advanced_actions)
        voice_layout.addWidget(advanced)
        advanced.hide()
        voice_layout.addStretch()
        tabs.addTab(voice_page, "语音")

        project_page = QWidget()
        project_layout = QVBoxLayout(project_page)
        self.model = QComboBox(self.preferences)
        self.project = QComboBox(project_page)
        self.selected_project_path = ""
        self.project.currentIndexChanged.connect(self.update_project_selection)
        self.project.activated.connect(lambda: self.store.set("selected_project_path", self.selected_project_path))
        self.model.hide()
        self.model.currentIndexChanged.connect(self.sync_mobile_model)
        project_form = QFormLayout()
        project_form.addRow("项目", self.project)
        project_layout.addLayout(project_form)
        project_layout.addStretch()
        tabs.addTab(project_page, "项目")

        mobile_page = QWidget()
        mobile_layout = QVBoxLayout(mobile_page)
        self.mobile_toggle = QCheckBox("允许手机访问（手机与电脑连同一个 Wi-Fi）")
        self.mobile_toggle.setChecked(bool(self.store.get("mobile_enabled", False)))
        self.mobile_toggle.toggled.connect(self.toggle_mobile)
        mobile_layout.addWidget(self.mobile_toggle)
        self.mobile_https = QCheckBox("使用 HTTPS（手机需先安装证书；一般用 USB adb reverse 更方便）")
        self.mobile_https.setChecked(bool(self.store.get("mobile_https", False)))
        self.mobile_https.toggled.connect(self.change_mobile_https)
        mobile_layout.addWidget(self.mobile_https)
        self.mobile_address = QLabel("手机访问：未启动")
        self.mobile_address.setWordWrap(True)
        self.mobile_address.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        mobile_layout.addWidget(self.mobile_address)
        pair_actions = QHBoxLayout()
        self.button(pair_actions, "生成配对码", self.new_mobile_pairing)
        self.mobile_code = QLabel("配对码：—")
        pair_actions.addWidget(self.mobile_code)
        self.mobile_sync_button = self.button(pair_actions, "同步更新", self.sync_mobile_usb)
        self.mobile_sync_button.setEnabled(False)
        pair_actions.addStretch()
        mobile_layout.addLayout(pair_actions)
        self.mobile_sync_status = QLabel("正在检查 USB 手机…")
        self.mobile_sync_status.setWordWrap(True)
        mobile_layout.addWidget(self.mobile_sync_status)
        self.mobile_qr = QLabel("生成配对码后显示二维码")
        self.mobile_qr.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.mobile_qr.setMinimumHeight(180)
        mobile_layout.addWidget(self.mobile_qr)
        self.mobile_devices = QListWidget()
        self.mobile_devices.setMaximumHeight(110)
        mobile_layout.addWidget(self.mobile_devices)
        device_actions = QHBoxLayout()
        self.button(device_actions, "刷新设备", self.refresh_mobile_devices)
        self.button(device_actions, "吊销所选设备", self.revoke_mobile_device)
        device_actions.addStretch()
        mobile_layout.addLayout(device_actions)
        mobile_layout.addStretch()
        tabs.addTab(mobile_page, "手机")
        from plugin_ui import PluginPanel
        self.plugin_panel = PluginPanel(self)
        tabs.addTab(self.plugin_panel, "插件接入")
        QApplication.instance().aboutToQuit.connect(self.plugin_panel.service.stop)
        self.mobile_page = mobile_page
        self.mobile_usb_timer = QTimer(self)
        self.mobile_usb_timer.timeout.connect(self.refresh_mobile_usb)
        self.mobile_usb_timer.start(2500)
        self.mobile_pair_timer = QTimer(self)
        self.mobile_pair_timer.timeout.connect(self.update_mobile_pairing)

        close = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        close.button(QDialogButtonBox.StandardButton.Close).setText("关闭")
        close.rejected.connect(self.preferences.close)
        preferences_layout.addWidget(close)
        if sys.platform == "win32":
            dark = ctypes.c_int(1)
            for window in (self, self.preferences):
                ctypes.windll.dwmapi.DwmSetWindowAttribute(
                    ctypes.c_void_p(int(window.winId())), 20, ctypes.byref(dark), ctypes.sizeof(dark))
        self.output_devices = QMediaDevices(self)
        self.audio_route_timer = QTimer(self)
        self.audio_route_timer.setSingleShot(True)
        self.audio_route_timer.setInterval(350)
        self.audio_route_timer.timeout.connect(self.refresh_audio_outputs)
        self.output_devices.audioInputsChanged.connect(lambda: self.audio_route_timer.start())
        self.output_devices.audioOutputsChanged.connect(lambda: self.audio_route_timer.start())
        QTimer.singleShot(0, self.refresh_audio_outputs)
        self.reload()
        self.ball = FloatingBall((RESOURCE_ROOT / "assets") / "basketball-pet.webp", self.store)
        self.ball.clicked.connect(self.show_panel)
        self.ball.call_clicked.connect(self.mic_button.click)
        self.sync_call_controls("idle")
        self.ball.show()
        self.heartbeat = time.monotonic()
        self.monitor_writer = None
        self.beat_timer = QTimer(self)
        self.beat_timer.timeout.connect(self.beat)
        self.beat_timer.start(2000)
        self.set_mic_state("未通话")
        icon = self.style().standardIcon(QStyle.StandardPixmap.SP_ComputerIcon)
        self.tray = QSystemTrayIcon(icon, self)
        menu = QMenu(self)
        menu.addAction("打开 Jarvis", self.showNormal)
        menu.addAction("退出", QApplication.instance().quit)
        self.tray.setContextMenu(menu)
        self.tray.activated.connect(lambda _: self.showNormal())
        self.tray.show()
        QApplication.instance().aboutToQuit.connect(self.end_call)
        QApplication.instance().aboutToQuit.connect(self.stop)
        QApplication.instance().aboutToQuit.connect(self.project_watch_stop.set)
        threading.Thread(target=project_review.watch, args=(self.store, self.project_watch_stop,
                         self.events.project_notice.emit), daemon=True, name="只读项目巡检").start()
        QApplication.instance().aboutToQuit.connect(self.pause_clone_engine)
        QApplication.instance().aboutToQuit.connect(lambda: self.live.toggle(False) if self.live else None)
        QApplication.instance().aboutToQuit.connect(lambda: self.mobile.stop() if self.mobile else None)
        self.restore_clone_engine()
        QTimer.singleShot(1500, self.restore_mobile_server)
        threading.Thread(target=monitor.serve_audio_meter, name="jarvis-audio-meter", daemon=True).start()
        self.beat()

    def beat(self):
        self.heartbeat = time.monotonic()
        if self.monitor_writer and self.monitor_writer.is_alive():
            return
        mic = self.mic_status
        if not self.mic_button.isChecked() and not self.listening:
            mic_state = "off"
        elif self.live and self.live.decoding:
            mic_state = "transcribing"
        elif mic == "录音中":
            mic_state = "recording"
        elif "失败" in mic or "断开" in mic:
            mic_state = "error"
        elif self.call_state == "dialing" or mic.startswith(("正在连接", "正在加载语音模型", "正在释放麦克风")):
            mic_state = "preparing"
        else:
            mic_state = "listening"
        if self.playing and self.speech_candidate is None:
            activity = "playing"
        elif self.speech_candidate is not None:
            activity = "interrupting"
        elif self.clone_rendering:
            activity = "synthesizing"
        elif self.mobile_desktop_busy or (self.busy and self.activity
                and "模型回复" not in self.activity and self.activity not in {"正在回答", "正在播报唤醒回应"}):
            activity = "operating"
        elif self.busy:
            activity = "answering"
        else:
            activity = "idle"
        clone = "off"
        if self.clone_enabled:
            engine = self.clone_engine
            process = engine.process if engine else None
            alive = bool(process and process.poll() is None)
            if engine and engine.generated and alive:
                clone = "ready"
            elif self.clone_failed_revision == self.voice_revision or (process and not alive):
                clone = "error"
            else:
                clone = "preparing"
        state = {"at": monitor.utc_now(), "mic": mic_state, "activity": activity, "clone": clone,
                 "voiceprintEnrolled": self.speaker_template is not None,
                 "mobileServing": bool(self.mobile and self.mobile.running),
                 "mobileSessions": self.mobile.monitor_sessions if self.mobile else 0}
        clone_label = {"off": "关闭", "error": "异常", "ready": "就绪", "preparing": "准备中"}[clone]
        mobile_label = f"已连接 {state['mobileSessions']} 个会话" if state["mobileServing"] else "关闭"
        self.dot_background = f"音色克隆 · {clone_label}\n手机服务 · {mobile_label}\n项目巡检 · 按登记目录读取"
        self.monitor_writer = threading.Thread(target=monitor.publish, args=(self.store.root, state),
                                               name="jarvis-monitor", daemon=True)
        self.monitor_writer.start()

    def toggle_panel(self):
        if self.isVisible() and not self.isMinimized():
            self.preferences.hide()
            self.hide()
            return
        self.show_panel()

    def show_panel(self):
        screen = QApplication.screenAt(self.ball.geometry().center()) or QApplication.primaryScreen()
        area = screen.availableGeometry()
        left = self.ball.x() - self.width() - 12
        right = self.ball.geometry().right() + 13
        preferred = left if left >= area.left() else right
        x = max(area.left(), min(preferred, area.right() - self.width() + 1))
        y = max(area.top(), min(self.ball.y() + self.ball.height() - self.height(),
                                area.bottom() - self.height() + 1))
        self.move(x, y)
        self.showNormal()
        self.raise_()
        self.activateWindow()
        self.input.setFocus()

    def show_preferences(self):
        self.preferences.show()
        self.preferences.raise_()
        self.preferences.activateWindow()

    def sync_mobile_model(self):
        self.mobile_model = self.model.currentData() or None

    def restore_mobile_server(self):
        if self.store.get("mobile_enabled"):
            self.start_mobile_server()

    def toggle_mobile(self, enabled):
        self.store.set("mobile_enabled", bool(enabled))
        if enabled:
            self.start_mobile_server()
        else:
            self.stop_mobile_server()

    def change_mobile_https(self, enabled):
        self.store.set("mobile_https", bool(enabled))
        if self.mobile and self.mobile.running:
            self.stop_mobile_server()
            self.start_mobile_server()

    def start_mobile_server(self):
        from mobile_server import MobileServer

        if not self.mobile:
            self.mobile = MobileServer(self.store, lambda: self.mobile_model,
                                       lambda: self.store.get("models", {}).get(self.store.get("fallback")),
                                       speak_provider=self.synthesize_mobile_reply)
            self.mobile.desktop_requested.connect(self.dispatch_mobile_desktop)
        self.sync_mobile_model()
        cert = key = None
        if self.store.get("mobile_https"):
            try:
                from mobile_server import ensure_certificate

                cert, key = ensure_certificate()
            except Exception:
                logging.warning("手机 HTTPS 证书不可用，改用 HTTP", exc_info=True)
        if not self.mobile.start(tls_cert=cert, tls_key=key):
            self.mobile_toggle.setChecked(False)
            self.mobile_address.setText("手机访问：启动失败，请检查 uvicorn 是否安装")
            return
        self.refresh_mobile_address()
        self.refresh_mobile_devices()

    def synthesize_mobile_reply(self, text, cancel, mood="自然", pace=1.0):
        from voice import speech_wav

        if not self.clone_enabled:
            return speech_wav(text, mood, pace=pace, cancelled=cancel.is_set)
        engine = self.clone_engine
        if engine is None:
            raise RuntimeError("本人音色正在准备")
        def cancelled():
            return cancel.is_set() or engine is not self.clone_engine
        if not engine.prepare(cancelled):
            return b""
        audio = engine.wav(text, mood, cancelled, pace=pace)
        if not audio or cancelled():
            return b""
        return prepare_clone_playback(audio, text, noise_reduction=self.noise_reduction_enabled)

    def stop_mobile_server(self):
        if self.mobile:
            self.mobile.stop()
        if hasattr(self, "mobile_address"):
            self.mobile_address.setText("手机访问：未启动")

    def refresh_mobile_address(self):
        if not self.mobile or not self.mobile.running:
            self.mobile_address.setText("手机访问：未启动")
            return
        from mobile_server import lan_address

        scheme = "https" if self.store.get("mobile_https") else "http"
        self.mobile_address.setText(
            f"手机访问：{scheme}://{lan_address()}:{self.mobile.port}\n"
            "USB 调试：adb reverse tcp:18765 tcp:18765 后打开 http://localhost:18765（这样麦克风可用）")

    def new_mobile_pairing(self):
        if not self.mobile or not self.mobile.running:
            self.mobile_toggle.setChecked(True)
            if not self.mobile or not self.mobile.running:
                return
        code, ttl = self.mobile.create_pairing()
        self.mobile_pair_code = code
        self.mobile_pair_until = time.time() + ttl
        self.mobile_code.setText(f"配对码：{code}，剩余 {ttl} 秒")
        self.mobile_pair_timer.start(500)
        from mobile_server import lan_address

        scheme = "https" if self.store.get("mobile_https") else "http"
        target = f"{scheme}://{lan_address()}:{self.mobile.port}/?pair={code}"
        try:
            import io

            import segno
            from PySide6.QtGui import QPixmap

            png = io.BytesIO()
            segno.make(target, micro=False).save(png, kind="png", scale=5, border=2)
            pixmap = QPixmap()
            pixmap.loadFromData(png.getvalue(), "PNG")
            self.mobile_qr.setPixmap(pixmap)
        except Exception:
            logging.warning("手机配对二维码生成失败", exc_info=True)
            self.mobile_qr.setText(target)

    def update_mobile_pairing(self):
        remaining = int(self.mobile_pair_until - time.time())
        if remaining <= 0:
            self.mobile_pair_timer.stop()
            self.mobile_code.setText("配对码已过期，请重新生成")
            return
        self.mobile_code.setText(f"配对码：{self.mobile_pair_code}，剩余 {remaining} 秒")

    def refresh_mobile_devices(self):
        if not hasattr(self, "mobile_devices"):
            return
        self.mobile_devices.clear()
        if not self.mobile:
            return
        for device in self.mobile.devices():
            created = datetime.fromtimestamp(device.get("created", 0)).strftime("%m-%d %H:%M")
            item = QListWidgetItem(f"{device.get('label') or '手机'} · 配对于 {created}")
            item.setData(Qt.ItemDataRole.UserRole, device["id"])
            self.mobile_devices.addItem(item)

    def refresh_mobile_usb(self):
        if not self.mobile_page.isVisible() or self.mobile_usb_polling or self.mobile_syncing:
            return
        self.mobile_usb_polling = True
        generation = self.mobile_sync_generation

        def detect():
            from mobile_sync import usb_device

            try:
                self.events.mobile_usb.emit(generation, usb_device(), "USB 手机已连接")
            except (OSError, RuntimeError) as error:
                self.events.mobile_usb.emit(generation, None, str(error))

        threading.Thread(target=detect, name="检查USB手机", daemon=True).start()

    def show_mobile_usb(self, generation, device, status):
        self.mobile_usb_polling = False
        if generation != self.mobile_sync_generation or self.mobile_syncing:
            return
        previous = self.mobile_usb_device
        self.mobile_usb_device = device
        self.mobile_sync_button.setEnabled(device is not None)
        if device is None or device != previous:
            self.mobile_sync_status.setText(status)

    def sync_mobile_usb(self):
        if self.mobile_syncing or not self.mobile_usb_device:
            return
        if self.mobile_https.isChecked():
            self.mobile_sync_status.setText("USB 同步请先关闭此页的 HTTPS")
            return
        if not self.mobile_toggle.isChecked():
            self.mobile_toggle.setChecked(True)
        if not self.mobile or not self.mobile.running:
            self.mobile_sync_status.setText("电脑端手机访问未启动")
            return
        server = self.mobile
        device = self.mobile_usb_device
        self.mobile_syncing = True
        self.mobile_sync_generation += 1
        generation = self.mobile_sync_generation
        self.mobile_sync_button.setEnabled(False)

        def report(status, done=False):
            self.events.mobile_sync.emit(generation, status, done)

        def sync():
            from mobile_sync import PACKAGE, phone_command, update_apk, usb_device

            app_status = ""
            sync_id = uuid4().hex
            try:
                report("正在恢复 USB 连接…")
                if usb_device() != device:
                    raise RuntimeError("USB 手机已更换，请刷新后重试")
                port = f"tcp:{server.port}"
                phone_command(device, "reverse", port, port)
                app_status = update_apk(device, report)
                # Android 可能在更新期间重置 USB 转发，重新建立后再启动 App。
                phone_command(device, "reverse", port, port)
                report(app_status + " · 正在同步人设…")
                pending = {"ready": threading.Event(), "until": time.monotonic() + 25}
                with server.profile_sync_lock:
                    server.profile_sync[sync_id] = pending
                phone_command(device, "shell", "am", "start", "-n", f"{PACKAGE}/.MainActivity",
                              "--es", "jarvis_sync", sync_id)
                if not pending["ready"].wait(24):
                    raise RuntimeError("手机未回报人设保存结果，请确认手机已解锁并配对，连接 USB 后重试")
                if not pending.get("saved"):
                    raise RuntimeError("手机未能保存人设，请重试")
                report(app_status + " · 人设已同步", True)
            except (OSError, RuntimeError, ValueError) as error:
                logging.warning("手机同步未完成：%s", error)
                report((app_status + " · " if app_status else "") + str(error), True)
            finally:
                with server.profile_sync_lock:
                    server.profile_sync.pop(sync_id, None)

        threading.Thread(target=sync, name="手机同步更新", daemon=True).start()

    def show_mobile_sync(self, generation, status, done):
        if generation != self.mobile_sync_generation:
            return
        self.mobile_sync_status.setText(status)
        if done:
            self.mobile_syncing = False
            self.mobile_sync_button.setEnabled(self.mobile_usb_device is not None)
            self.refresh_mobile_devices()
            self.refresh_mobile_usb()

    def revoke_mobile_device(self):
        item = self.mobile_devices.currentItem()
        if not item or not self.mobile:
            return
        answer = QMessageBox.question(self, "吊销设备", "吊销后这台手机会立即断开，需要重新配对。")
        if answer != QMessageBox.StandardButton.Yes:
            return
        self.mobile.revoke(item.data(Qt.ItemDataRole.UserRole))
        self.refresh_mobile_devices()

    def dispatch_mobile_desktop(self):
        if self.mobile_desktop_busy:
            return
        self.mobile_desktop_busy = True

        def run():
            try:
                while True:
                    try:
                        command, cancel, box, done = self.mobile.desktop_jobs.get_nowait()
                    except queue.Empty:
                        return
                    try:
                        box["reply"] = self.run_desktop_step(command, cancel)
                    except Exception as error:
                        logging.warning("手机桌面操作失败", exc_info=True)
                        box["error"] = str(error)[:300]
                    finally:
                        done.set()
            finally:
                self.mobile_desktop_busy = False

        threading.Thread(target=run, name="mobile-desktop", daemon=True).start()

    def manage_clone_voice(self):
        from clone_dialog import show_clone_dialog

        show_clone_dialog(self)

    def set_clone_streaming(self, enabled):
        self.interrupt_live_voice()
        self.clone_streaming = enabled
        self.store.set("clone_streaming_accepted", enabled)

    def manage_desktop_components(self):
        from desktop_components_dialog import show_components

        show_components(self)

    def manage_recordings(self):
        dialog = QDialog(self.preferences)
        dialog.setWindowTitle("本机录音管理")
        dialog.resize(490, 340)
        layout = QVBoxLayout(dialog)
        archive = QCheckBox("在线时，将通过本人声纹核验的发言加密存入本机")
        archive.setChecked(self.store.get("archive_owner_audio", False))
        layout.addWidget(archive)
        materials = QListWidget()
        layout.addWidget(materials)
        page = QComboBox()

        def load_page():
            materials.clear()
            for key, at, source, text, used in self.store.recent_owner_clips(offset=50 * max(0, page.currentIndex())):
                item = QListWidgetItem(f"{at[:10]} · {'导入' if source == 'import' else '在线'} · {text}")
                item.setData(Qt.ItemDataRole.UserRole, key)
                materials.addItem(item)

        def refresh_pages():
            with self.store.db() as db:
                total = db.execute("SELECT count(*) FROM digital_clips").fetchone()[0]
            current = page.currentIndex()
            page.blockSignals(True)
            page.clear()
            page.addItems([f"第 {index+1} 页" for index in range(max(1, (total + 49) // 50))])
            page.setCurrentIndex(max(0, min(page.count()-1, current)))
            page.setVisible(page.count() > 1)
            page.blockSignals(False)
            load_page()

        def remove_clip():
            item = materials.currentItem()
            if not item or QMessageBox.question(dialog, "删除素材", "删除本机保存的这一段语音和素材引用？") != QMessageBox.StandardButton.Yes:
                return
            key = item.data(Qt.ItemDataRole.UserRole)
            with self.store.db() as db:
                db.execute("DELETE FROM expression_evidence WHERE capture_key=(SELECT capture_key FROM digital_clips WHERE id=?)", (key,))
                db.execute("DELETE FROM digital_clips WHERE id=?", (key,))
            refresh_pages()

        material_actions = QHBoxLayout()
        material_actions.addWidget(page)
        self.button(material_actions, "删除所选片段", remove_clip)
        layout.addLayout(material_actions)
        page.currentIndexChanged.connect(load_page)
        refresh_pages()
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        buttons.button(QDialogButtonBox.StandardButton.Save).setText("保存")
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        if dialog.exec():
            self.store.set("archive_owner_audio", archive.isChecked())
            if self.live:
                self.live.archive_owner_audio = archive.isChecked()
            if self.duplex:
                self.duplex.archive_owner_audio = archive.isChecked()
        dialog.deleteLater()

    def run_clone_ui_callback(self, callback):
        callback()

    def pause_clone_engine(self):
        if self.clone_engine is not None:
            self.clone_engine.close()
        self.clone_engine = None
        self.clone_warmup_thread = None
        self.clone_short_audio = {}

    def restore_clone_engine(self):
        if self.clone_enabled and self.clone_profile and self.clone_engine is None:
            self.clone_engine = CloneSpeech(*self.clone_profile)
            self.start_clone_warmup()

    def restore_person_cache(self):
        try:
            self.voice_sample_digest, self.fixed_clone_lines = self.store.voice_person_cache(self.voice_person)
        except (OSError, TypeError, ValueError):
            logging.warning("音色短句缓存无法读取，将重新生成")
            self.voice_sample_digest, self.fixed_clone_lines = None, {}

    def apply_voice_person(self, person_id, profile=None, style=None, prepared=None, *, announce=True):
        self.interrupt_live_voice()
        self.recent_reply_audio.clear()
        self.brief_clips.clear()
        self.recent_spoken.clear()
        self.recent_reply_bytes = 0
        self.recent_reply_revision = None
        self.pause_clone_engine()
        self.voice_person = person_id
        self.person_style = style or {}
        self.clone_profile, self.clone_enabled = profile, bool(person_id and profile)
        self.restore_person_cache()
        self.local_short_audio.clear()
        self.clone_engine = prepared if self.clone_enabled else None
        self.restore_clone_engine()
        if self.clone_engine is not None:
            self.start_clone_warmup()
        if announce:
            self.append("\n已切换人物音色。\n" if self.clone_enabled else "\n播报已切回 v101。\n")

    def play_clone_preview(self, content, completed, *, device=None):
        if self.mic_button.isChecked():
            completed(False)
            return
        self.clear_voice_playback()
        self.clone_preview_callback = completed
        self.play_audio(content, preview=True, device=device)

    def finish_clone_preview(self, success):
        callback, self.clone_preview_callback = self.clone_preview_callback, None
        if callback is not None:
            callback(success)

    def show_clone_state(self, revision, state):
        if revision != self.voice_revision:
            return
        self.clone_rendering = state == "working"
        self.pcm_player.hold_open = self.clone_streaming and self.clone_rendering
        if state == "failed":
            self.clear_voice_playback()
            self.append("\n克隆音色暂不可用，本轮继续显示文字。\n")
            if self.clone_engine is not None and not self.clone_engine.ready:
                self.start_clone_warmup()
        self.refresh_status()

    def set_mic_state(self, state):
        if self.live and self.live.enabled:
            if state in {"在听", "录音中", "识别中"} and self.enrollment_samples is not None:
                state = f"声纹录入 {len(self.enrollment_samples) + 1}/{len(VOICE_ENROLLMENT)}"
        if self.call_state == "active" and state in {"在听", "就绪"}:
            state = "通话中 · 在听"
        elif self.call_state == "idle" and state in {"就绪", "未配置", "在听"} and self.enrollment_samples is None:
            state = "未通话"
        self.mic_status = state
        self.refresh_status()

    def operation_progress(self, cancel, text):
        if cancel is self.cancel and self.busy and not cancel.is_set():
            self.activity = text
            self.refresh_status()

    def refresh_status(self):
        stopping = self.busy and self.cancel.is_set()
        voice_status = self.mic_status
        if self.playing and voice_status not in {"正在释放麦克风", "正在播报 · 麦克风暂停"}:
            voice_status = "正在播报"
        status = self.activity or voice_status
        if self.clone_rendering and not self.playing and not self.activity:
            status = "正在合成克隆音色"
        if stopping:
            status = "正在停止"
        if self.mic_label.text() != status:
            self.mic_label.setText(status)
        self.stop_button.setVisible((self.busy and not stopping) or self.playing or self.clone_rendering)
        if self.duplex and voice_status in {"正在播报", "正在回答"}:
            self.stop_button.setVisible(True)

    def append(self, text):
        scrollbar = self.log.verticalScrollBar()
        follow = scrollbar.value() >= scrollbar.maximum() - 2
        cursor = self.log.textCursor()
        cursor.movePosition(cursor.MoveOperation.End)
        cursor.insertText(text)
        if follow:
            scrollbar.setValue(scrollbar.maximum())

    def button(self, layout, title, callback):
        button = QPushButton(title)
        button.clicked.connect(lambda: callback())
        layout.addWidget(button)
        return button

    def toggle_runtime_panel(self, opened):
        self.pages.setCurrentIndex(int(opened))
        self.panel_action.setText("返回聊天" if opened else "运行面板")

    def fill_question(self, text, *, shortcut=False):
        current = self.input.text()
        if current and not (shortcut and current == self.active_quick_prompt):
            return
        if shortcut:
            self.panel_action.setChecked(False)
            self.active_quick_prompt = text
            self.quick_controls[text].setChecked(True)
        self.input.setText(text)
        self.input.setFocus()
        self.input.setCursorPosition(len(text))

    def update_quick_questions(self, text):
        if text != self.active_quick_prompt:
            self.active_quick_prompt = None
        for prompt, control in self.quick_controls.items():
            control.setEnabled(not text or self.active_quick_prompt is not None)
            control.setChecked(prompt == self.active_quick_prompt)

    def project_notice(self, text):
        self.project_notices.append(f"\n项目提醒 · {text}\n")
        self.flush_project_notices()
        if not self.isVisible() and not self.duplex:
            self.tray.showMessage("项目评审", text)

    def flush_project_notices(self):
        if self.busy or self.duplex:
            return
        for notice in self.project_notices:
            self.append(notice)
        self.project_notices.clear()

    def manager_reply(self, question, reply, turn_id, *, route="plan", while_busy=False):
        with self.store.db() as db:
            db.execute("UPDATE turns SET reply=?,route=?,voice_style=0,observation_state='done' WHERE id=?", (reply, route, turn_id))
        self.append(f"\n你 · {question}\nJarvis · {reply}\n")
        self.input.clear()
        if (self.voice_submission or self.voice.isChecked()) and (while_busy or not self.busy):
            self.speak_detached(reply.splitlines()[0][:100], "自然", self.voice_revision, threading.Event(),
                                live=bool(self.live and self.live.enabled), cloning=False)

    def project_command(self, question, turn_id, planning=False):
        if not project_review.matches(self.store, question, planning):
            return False
        selected = self.selected_project_path
        revision = self.voice_revision
        spoken = self.voice_submission or self.voice.isChecked()
        live = bool(self.live and self.live.enabled)
        speaker = "javis" if self.voice_submission else "Jarvis"

        def action(cancel):
            reply = project_review.respond(self.store, question, cancel, selected=selected, planning=planning)
            if cancel.is_set() or reply is None:
                return
            with self.store.db() as db:
                db.execute("UPDATE turns SET reply=?,route='plan',voice_style=0,observation_state='done' WHERE id=?",
                           (reply, turn_id))
            self.events.message.emit(f"\n你 · {question}\n{speaker} · {reply}\n")
            if spoken:
                self.speak_task_result(project_review.spoken_summary(reply), "自然", revision, cancel, live=live, cloning=False)

        if self.worker(action, cancellable=True, status="正在核对项目"):
            self.input.clear()
        return True

    def reload(self):
        self.model.clear()
        self.model.addItem(LOCAL_MODEL["name"], LOCAL_MODEL)
        for name, profile in self.store.get("models", {}).items():
            self.model.addItem(name, profile)
        saved_choice = self.store.get("model_choice", "")
        if self.model.findText(saved_choice) >= 0:
            self.model.setCurrentText(saved_choice)

        self.reload_projects()
        self.sync_mobile_model()

    def update_project_selection(self):
        self.selected_project_path = self.project.currentData() or ""
        self.project.setToolTip(self.selected_project_path)

    def reload_projects(self):
        selected = self.store.get("selected_project_path", "")
        with QSignalBlocker(self.project):
            self.project.clear()
            self.project.addItem("无项目", "")
            for name, project in self.store.projects().items():
                self.project.addItem(name, project["path"])
            self.project.setCurrentIndex(max(0, self.project.findData(selected)))
        self.update_project_selection()

    def add_project(self):
        directory = QFileDialog.getExistingDirectory(
            self.preferences, "选择要管理的项目目录", self.selected_project_path or str(Path.home()))
        if not directory:
            return
        try:
            path = Path(directory).resolve()
            name, ok = self.ask("项目名称", path.name or path.anchor)
            if not ok or not name.strip():
                return
            if any(Path(item["path"]) == path for item in self.store.projects().values()):
                raise ValueError("这个目录已经登记，请在「设置 → 项目」中选择。")
            self.store.save_project({"name": name, "path": str(path)})
        except (OSError, ValueError) as error:
            QMessageBox.warning(self.preferences, "添加项目", str(error))
            return
        self.store.set("selected_project_path", str(path))
        self.reload_projects()

    def ask(self, title, value="", secret=False):
        parent = self.preferences if self.preferences.isVisible() else self
        return QInputDialog.getText(parent, "Jarvis", title,
                                    QLineEdit.EchoMode.Password if secret else QLineEdit.EchoMode.Normal,
                                    text=value)

    def settings(self, section="模型"):
        parent = self.preferences if self.preferences.isVisible() else self
        role = "对话"
        if section == "语音":
            options = ["本地转写", "转写", "取消声纹录入", "删除声纹", "查看语音习惯", "清除语音习惯"]
            role, ok = QInputDialog.getItem(parent, "语音设置", "选择设置项", options, editable=False)
            if not ok:
                return
        if role == "取消声纹录入":
            self.cancel_enrollment()
            return
        if role == "删除声纹":
            answer = QMessageBox.question(self.preferences, "删除声纹", "删除本机声纹？再次语音唤醒需要重新录入。")
            if answer == QMessageBox.StandardButton.Yes:
                self.store.delete_speaker_template()
                self.speaker_template = None
                self.personal_wake = []
                if self.live:
                    self.live.personal_wake = []
                if self.live and self.live.enabled:
                    self.interrupt_live_voice()
                self.cancel_enrollment()
                if self.live:
                    self.live.configure_speaker(None)
                self.append("\n已删除本机声纹。\n")
            return
        if role == "查看语音习惯":
            QMessageBox.information(self.preferences, "语音习惯", self.store.voice_habit_status())
            return
        if role == "清除语音习惯":
            answer = QMessageBox.question(self.preferences, "清除语音习惯", "清除已统计的语音习惯？")
            if answer == QMessageBox.StandardButton.Yes:
                self.store.delete_voice_habits()
                self.append("\n已清除语音习惯统计。\n")
            return
        if role == "本地转写":
            self.store.set("转写", {"local": True})
            if not self.listening:
                self.set_mic_state("就绪" if self.asr_profile() else "未配置")
            return
        preset = ""
        if role == "对话":
            preset, ok = QInputDialog.getItem(parent, "对话模型", "选择服务商预设",
                                             [*MODEL_PRESETS, "自定义或编辑已有配置"], editable=False)
            if not ok:
                return
        name, ok = self.ask("配置名称", preset if preset in MODEL_PRESETS else ("" if role == "对话" else role))
        if not ok or not name.strip():
            return
        name = name.strip()
        if role == "对话" and name == LOCAL_MODEL["name"]:
            QMessageBox.warning(parent, "添加模型", "请给在线模型取一个不同于「本机离线」的名称。")
            return
        profiles = self.store.get("models", {})
        old = profiles.get(name, {}) if role == "对话" else self.store.get(role, {})
        default_url, default_model = (MODEL_PRESETS.get(preset, MODEL_PRESETS["OpenAI"]) if role == "对话"
                                      else ("wss://api.openai.com/v1/realtime?intent=transcription", "gpt-4o-mini-transcribe"))
        url, ok = self.ask("接口地址", old.get("url", default_url))
        if not ok:
            return
        model, ok = self.ask("模型名", old.get("model", default_model))
        if not ok or not model.strip():
            return
        key, ok = self.ask("API Key，留空保留已有凭据", secret=True)
        if not ok:
            return
        if role == "对话" and not old and not key.strip():
            QMessageBox.warning(parent, "添加模型", "新模型需要填写 API Key。")
            return
        profile = {"name": name, "url": url.strip(), "model": model.strip()}
        if old.get("url") == profile["url"] and old.get("model") == profile["model"] and old.get("native_tools"):
            profile["native_tools"] = True
        if old and old.get("url") != url.strip() and not key.strip():
            self.append("\n接口地址已变更，请重新输入该服务商的 Key。\n")
            return
        if key.strip():
            import keyring

            keyring.set_password("JarvisPublic", f"{role}:{name}", key.strip())
        profile["name"] = f"{role}:{name}"
        if role == "对话":
            profiles[name] = profile
            self.store.set("models", profiles)
            self.store.set("model_choice", name)
        else:
            self.store.set(role, profile)
            if role == "转写" and not self.listening:
                self.set_mic_state("就绪")
        self.reload()
        if role == "对话":
            self.append(f"\n{name} 已保存并设为对话模型。\n")

    def worker(self, action, retry_text="", *, cancellable=False, replaceable=False, status="正在处理"):
        if self.busy and not (self.replaceable_worker and self.cancel.is_set()):
            if self.wake_idle:
                self.queued = lambda: self.worker(action, retry_text, cancellable=cancellable,
                                                  replaceable=replaceable, status=status)
                self.cancel.set()
                return True
            self.append("\n请先结束当前任务。\n")
            return False
        self.busy = True
        self.replaceable_worker = replaceable
        self.cancel = threading.Event()
        cancel = self.cancel
        self.activity = status
        self.refresh_status()

        def run():
            try:
                if cancellable:
                    action(cancel)
                else:
                    action()
            except Exception as error:
                if cancel.is_set():
                    return
                self.events.voice_failed.emit(retry_text)
                status = getattr(error, "status_code", None)
                if status:
                    hint = {401: "请检查 API Key", 403: "请检查模型权限", 404: "请检查接口与模型名",
                            429: "请检查额度与限流"}.get(status, "请检查服务商状态")
                    self.events.message.emit(f"\n服务请求失败 HTTP {status}，{hint}。\n")
                else:
                    detail = str(error).strip()[:200]
                    self.events.message.emit(f"\n操作失败 · {detail or type(error).__name__}\n")
            finally:
                self.events.finished.emit(cancel)

        threading.Thread(target=run, daemon=True).start()
        return True

    def finished(self, cancel):
        if cancel is not self.cancel:
            return
        self.busy = False
        self.activity = ""
        self.replaceable_worker = False
        self.listening = False
        self.wake_idle = False
        if self.live and self.live.enabled:
            self.set_mic_state("录音中" if self.live.stream is not None else "在听")
        elif self.call_state == "idle" and not self.playing:
            self.set_mic_state("就绪" if self.asr_profile() else "未配置")
        self.refresh_status()
        if self.queued:
            action, self.queued = self.queued, None
            action()
            return
        self.resume_voice()
        self.flush_project_notices()

    def asr_profile(self):
        profile = self.store.get("转写")
        if profile and not profile.get("local") and self.model.currentData() != LOCAL_MODEL:
            return profile
        required = ("tokens.txt", "encoder-epoch-99-avg-1.int8.onnx",
                    "decoder-epoch-99-avg-1.onnx", "joiner-epoch-99-avg-1.int8.onnx")
        return {"local": True} if all((MODEL_DIR / name).is_file() for name in required) else None

    def voice_changed(self, enabled):
        self.store.set("speak", enabled)
        if self.duplex:
            self.duplex_muted = self.duplex.output_muted = not enabled
            if not enabled:
                self.live.page.runJavaScript("clearDuplex()")
        if not enabled:
            if self.clone_enabled or (self.live and self.live.enabled):
                self.interrupt_live_voice()
            self.conversing = False
            self.playing = False
            self.pcm_player.stop()
            if self.player:
                self.player.stop()
            if not self.busy:
                self.set_mic_state("在听" if self.live and self.live.enabled else "就绪")

    def change_voice_mode(self, enabled):
        self.store.set("continuous_voice", enabled)
        if not enabled:
            self.conversing = False

    def resume_voice(self):
        if (self.live and self.live.enabled) or self.busy or self.playing:
            return
        if self.conversing:
            self.record(False)

    def arm_playback_guard(self, content):
        self.playback_guard.stop()
        if self.clone_streaming and self.clone_rendering:
            return
        self.last_playback_content = content
        import io
        import wave

        try:
            with wave.open(io.BytesIO(content)) as wav:
                rate = wav.getframerate()
                duration = wav.getnframes() / rate if rate else 0.0
        except (wave.Error, EOFError, ValueError, TypeError):
            duration = 0.0
        self.playback_guard.start(max(8000, int((duration + 5) * 1000)))

    def playback_timeout(self):
        if not self.playing:
            return
        logging.warning("播报结束信号超时 %.1f 秒，已强制结束本轮播报",
                        self.playback_guard.interval() / 1000)
        if self.live:
            self.live.stop_output()
            self.live.set_output_playing(False)
            self.live.resume_capture()
        self.pcm_player.stop()
        if self.player:
            self.player.stop()
        self.finish_clone_preview(False)
        self.playback_finished()

    def playback_finished(self):
        if not self.playing:
            return
        monitor.clear_audio_level("output")
        self.playing = False
        self.playback_guard.stop()
        self.finish_clone_preview(True)
        if self.live_playback_queue:
            live = bool(self.live and self.live.enabled)
            self.play_audio(self.live_playback_queue.popleft(), live=live, preview=not live)
            return
        if self.live and self.live.enabled:
            suspended = self.live.capture_suspended
            self.live.set_output_playing(False)
            self.live.resume_capture()
            self.set_mic_state("正在连接" if suspended else "在听")
            return
        self.set_mic_state("就绪")
        QTimer.singleShot(250, self.resume_voice)

    def playback_failed(self):
        if not self.playing:
            return
        self.playback_guard.stop()
        self.finish_clone_preview(False)
        self.append("\n音频播放失败。\n")
        self.live_playback_queue.clear()
        self.playback_finished()

    def live_output_failed(self, error):
        self.append(f"\n语音播放失败：{error}。本轮保留文字。\n")
        self.clone_failed_revision = self.voice_revision
        self.playback_failed()

    def ensure_live_audio(self):
        if self.live is None:
            self.live = LiveAudio(self)
            self.live.realtime_samples.connect(self.feed_duplex)
            self.live.realtime_playing.connect(self.duplex_played)
            self.live.realtime_idle.connect(self.duplex_idle)
            self.pcm_player.reference.connect(self.live.remember_output)
            self.update_live_audio_route()
            self.live.personal_wake = self.personal_wake
            self.live.configure_speaker(self.speaker_template)
            self.live.friday_open_wake = self.friday_open_wake
            self.live.voiceprint_required = not self.direct_voice
            self.live.interrupted.connect(self.live_speech_started)
            self.live.output_started.connect(self.output_started)
            self.live.output_finished.connect(self.playback_finished)
            self.live.output_failed.connect(self.live_output_failed)
            self.live.rejected.connect(self.resume_after_rejected_speech)
            self.live.heard.connect(self.live_utterance)
            self.live.voice_sample.connect(self.enrollment_sample)
            self.live.state.connect(self.capture_state)
            self.live.capture_ready.connect(self.call_capture_ready)
            self.live.input_level.connect(self.input_meter.setValue)
            self.live.input_devices.connect(self.show_mic_devices)
            self.live.device_fell_back.connect(self.clear_mic_device_preference)
            self.live.capture_released.connect(self.start_paused_playback)
            self.live.capture_release_failed.connect(self.clear_voice_failed)

    def press_mic(self):
        if self.call_state != "idle":
            self.end_call()
            return
        self.cancel_enrollment()
        self.sync_call_controls("dialing")
        self.set_mic_state("正在接通")
        if self.playing:
            self.interrupt_live_voice()
        try:
            self.ensure_live_audio()
            if self.listening:
                self.discard_recording = True
                self.cancel.set()
                self.queued = self.enable_live
            else:
                self.enable_live()
        except Exception as error:
            self.end_call(f"接通失败：{error}")

    def end_call(self, status="已挂断"):
        self.local_app_question = None
        if self.call_state == "idle":
            return
        self.call_timeout.stop()
        self.voice_route = None
        self.pending_personal_wake = None
        self.desktop_session.pop("contact_choices", None)
        self.desktop_session.pop("project_choices", None)
        self.desktop_session.pop("cad_choices", None)
        self.desktop_previous_turn.pop(self.desktop_voice_session, None)
        self.stock_selections.pop(self.desktop_voice_session, None)
        self.desktop_voice_session = uuid4().hex
        self.sync_call_controls("idle")
        self.close_duplex()
        self.interrupt_live_voice()
        self.conversing = False
        if self.live and self.live.enabled:
            self.live.toggle(False)
        self.restore_call_voice_person()
        self.set_mic_state(status)
        if status not in {"已挂断", "已取消拨号"}:
            self.append("\n" + status + "\n")

    def change_dot_volume(self, percent):
        self.volume_percent = percent
        gain = percent / 100
        self.pcm_player.volume = gain
        if self.pcm_player.sink:
            self.pcm_player.sink.setVolume(gain)
        if self.player:
            self.audio_output.setVolume(gain)
        if self.live and self.live.is_loaded:
            self.live.page.runJavaScript(f"setOutputVolume({gain})")
        if not self.dot.volume.isSliderDown():
            self.store.set("output_volume_percent", percent)

    def call_connection_timeout(self):
        if self.voice_route == "duplex":
            self.append("\n豆包接通超时。可以说「星期五」重试，或说「贾维斯」或「桌面备用」。\n")
            self.return_to_wake()
        else:
            self.end_call("本机麦克风接通超时，请重新拨打。")

    def select_call_voice_person(self):
        if self.voice_person == "owner" and self.clone_enabled:
            return
        try:
            profile, _ = self.store.clone_profile("owner")
            style = self.store.voice_person_style("owner") if profile else {}
        except (OSError, ValueError, TypeError, KeyError):
            logging.exception("读取本人音色失败")
            profile, style = None, {}
        if not profile:
            self.personal_text_only = True
            self.append("\n本人音色不可用。本次对话将显示文字。\n")
        self.voice_person_before_call = self.voice_person, self.clone_profile, self.person_style
        self.apply_voice_person("owner", profile, style, announce=False)

    def restore_call_voice_person(self):
        saved, self.voice_person_before_call = self.voice_person_before_call, None
        self.personal_text_only = False
        if saved is not None:
            self.apply_voice_person(*saved, announce=False)

    def return_to_wake(self, personal_wake=None):
        self.stop_desktop_work(voice_only=True)
        self.local_app_question = None
        if self.call_state != "active":
            return
        was_duplex = self.duplex is not None
        self.close_duplex()
        self.interrupt_live_voice()
        self.conversing = False
        self.voice_route = None
        if not personal_wake:
            self.desktop_session.pop("contact_choices", None)
            self.desktop_session.pop("choices", None)
            self.desktop_session.pop("project_choices", None)
            self.desktop_session.pop("cad_choices", None)
        self.spoken_draft_target = None
        self.restore_call_voice_person()
        self.live.set_awaiting_wake(True)
        # 更新采集会话，丢弃待机前开始的识别和音频回调。
        self.live.toggle(True)
        self.pending_personal_wake = (self.live.session, *personal_wake) if personal_wake else None
        self.set_mic_state(self.wake_prompt())
        if was_duplex:
            logging.info("豆包已断开，麦克风回到本机待唤醒")

    def capture_state(self, state):
        if self.call_state != "idle" and state.startswith(
                ("语音模型加载失败", "麦克风故障", "音频已暂停", "麦克风没有采集数据")):
            self.end_call(state.replace("请重新开麦", "请重新拨打"))
        else:
            if self.call_state == "active" and self.voice_route is None and self.enrollment_samples is None:
                self.set_mic_state(state if state.startswith(("待唤醒", "声纹未通过")) else
                                   self.wake_prompt())
            else:
                self.set_mic_state(state)

    def wake_prompt(self):
        owner_ready = self.speaker_template is not None and SPEAKER_MODEL.is_file()
        if self.friday_open_wake:
            return ("待唤醒 · 贾维斯 / OpenClaw（本人）/ 星期五（开放）" if owner_ready
                    else "待唤醒 · 星期五（开放）/ 贾维斯需录入本人声纹")
        return "待唤醒 · 贾维斯 / 星期五 / OpenClaw" if owner_ready else "待唤醒 · 请先录入本人声纹"

    def call_capture_ready(self):
        if self.pending_personal_wake:
            (session, text, seconds, trace, end_at), self.pending_personal_wake = self.pending_personal_wake, None
            if self.call_state == "active" and self.live.session == session and self.voice_route is None:
                self.live.timing = {"monitor": trace, "voice_metrics": {"_verify": "matched"}}
                if end_at is not None:
                    self.live.timing["speech_end"] = end_at
                self.live_utterance(text, seconds)
            return
        if self.call_state != "dialing" or self.enrollment_samples is not None:
            return
        self.call_timeout.stop()
        self.sync_call_controls("active")
        self.set_mic_state(self.wake_prompt())
        if not self.friday_open_wake and (self.speaker_template is None or not SPEAKER_MODEL.is_file()):
            return
        device = self.selected_audio_output()
        label = self.web_audio_output_label(device)
        self.live.play_ready_tone(label, self.volume_percent / 100)

    def sync_call_controls(self, state):
        self.call_state = state
        update_call_button(self.mic_button, state)
        update_call_button(self.dot.call_button, state)
        self.ball.set_call_state(state)

    def show_mic_devices(self, devices):
        self.available_mic_devices = devices
        automatic = self.auto_audio_devices.isChecked()
        with QSignalBlocker(self.mic_device):
            self.mic_device.clear()
            default = next((device["label"] for device in devices if device["id"] == "default"), "")
            self.mic_device.addItem(default or "麦克风 · 系统默认", "")
            for device in devices:
                if device["id"] and device["id"] not in {"default", "communications"}:
                    self.mic_device.addItem(device["label"] or "麦克风", device["id"])
            if automatic and self.preferred_audio:
                self.mic_device.setItemText(0, f"自动（{self.preferred_audio[0].description() or '系统默认'}）")
            elif self.mic_device_preference and self.mic_device.findData(self.mic_device_preference) < 0:
                self.mic_device.addItem("上次选择的麦克风", self.mic_device_preference)
            self.mic_device.setCurrentIndex(0 if automatic else max(0, self.mic_device.findData(self.mic_device_preference)))
        self.mic_device.setEnabled(not automatic)

    def clear_mic_device_preference(self):
        if self.auto_audio_devices.isChecked():
            return
        self.mic_device_preference = ""
        self.store.set("live_mic_device", "")
        self.show_mic_devices(self.available_mic_devices)
        self.update_live_audio_route(restart=False)

    def change_mic_device(self):
        device = self.mic_device.currentData() or ""
        self.mic_device_preference = device
        self.store.set("live_mic_device", device)
        self.update_live_audio_route()

    def enable_live(self):
        if self.call_state != "dialing":
            return
        self.conversing = False
        self.voice_route = None
        self.live.desktop_wake_routing = True
        self.live.archive_owner_audio = self.store.get("archive_owner_audio", False)
        self.live.set_awaiting_wake(True)
        self.call_timeout.start()
        self.live.toggle(True)
        self.start_voice_warmup()

    def change_duplex_tools(self, enabled):
        self.store.set("duplex_tools_enabled", enabled)
        if self.duplex:
            self.end_call()

    def configure_duplex_key(self, parent=None):
        import keyring
        from duplex_desktop import usable_key
        prompt = "粘贴火山引擎豆包语音 API Key。请先开通实时语音服务。"
        while True:
            key, ok = QInputDialog.getText(parent or self, "星期五 · 豆包实时语音", prompt, QLineEdit.EchoMode.Password)
            if not ok or not key.strip():
                return ""
            if usable_key(key.strip()):
                try:
                    keyring.set_password("JarvisPublic", "doubao:realtime", key.strip())
                except keyring.errors.KeyringError:
                    QMessageBox.warning(parent or self, "豆包语音 API Key", "Windows 凭据管理器未能保存密钥，请重试。")
                    return ""
                if parent is not None:
                    QMessageBox.information(parent, "豆包语音 API Key", "已保存到 Windows 凭据管理器。下次连线时生效。")
                return key.strip()
            prompt = "刚才的内容含中文、空格或控制字符。请粘贴「API Key」框中的密钥值。"

    def open_duplex(self, body, pcm, trace):
        import keyring
        if not self.store.get("duplex_cloud_notice", False):
            if QMessageBox.question(self, "豆包在线快聊", "开启后，麦克风声音会发送给豆包。每次接通最多附带三项本机表达特点和四轮此前的普通快聊。启用桌面工具时，"
                                    "执行结果也会返回豆包。现在使用在线快聊？") != QMessageBox.StandardButton.Yes:
                self.return_to_wake()
                return
            self.store.set("duplex_cloud_notice", True)
        from duplex_desktop import usable_key
        key = keyring.get_password("JarvisPublic", "doubao:realtime")
        if not usable_key(key):
            key = os.environ.get("JARVIS_DOUBAO_API_KEY")
        if not usable_key(key):
            key = self.configure_duplex_key()
        if not key:
            self.append("\n请在语音设置中填写豆包密钥。也可以说「贾维斯」。\n")
            self.return_to_wake()
            return
        first_overlap = bool(self.live.timing.get("playback_overlap"))
        self.live.toggle(False)
        self.live.set_awaiting_wake(False)
        self.live.realtime = True
        self.duplex_muted = False
        self.live.realtime_output = self.web_audio_output_label(self.selected_audio_output())
        self.duplex_number = 0
        context = ""
        if self.duplex_tools.isChecked() and self.desktop_session.get("app"):
            context = " 最近操作的应用：" + self.desktop_session["app"][:60]
        context += approved_style_prompt(self.store.digital_style(traits_only=True))
        self.duplex = RealtimeCall(key, self.duplex_tools.isChecked(), context, self.execute_duplex_tool,
                                   None if self.friday_open_wake else self.speaker_template,
                                   receipt_context=True, first_turn=(body, pcm, trace),
                                   screen_action=self.voice_screen_action, personal_template=self.speaker_template,
                                   first_overlap=first_overlap, project_action=self.voice_project_action,
                                   spoken_receipt=self.duplex_spoken_receipt,
                                   dialogue_context=lambda project=self.project.currentData(): self.duplex_history(project))
        self.duplex.archive_owner_audio = self.store.get("archive_owner_audio", False)
        self.duplex.event.connect(self.duplex_event)
        self.set_mic_state("正在连接豆包 · 星期五")
        self.call_timeout.start()
        self.duplex.start()

    def dial_friday(self):
        if self.duplex is not None:
            self.append("\n星期五已经在通话中。\n")
            return
        if self.call_state == "dialing" or self.listening or self.enrollment_samples is not None:
            self.append("\n麦克风正在接通或录音，请完成后再拨打星期五。\n")
            return
        self.sync_call_controls("active")
        try:
            self.ensure_live_audio()
            self.pending_personal_wake = None
            self.interrupt_live_voice()
            self.restore_call_voice_person()
            self.conversing = False
            self.live.desktop_wake_routing = True
            self.live.archive_owner_audio = self.store.get("archive_owner_audio", False)
            self.voice_route = "duplex"
            logging.info("从文字命令拨打星期五")
            self.open_duplex("", b"", None)
        except Exception:
            logging.exception("文字拨打星期五失败")
            self.end_call("星期五接通失败，可以重新拨打。")

    def feed_duplex(self, data, peak):
        if self.duplex:
            if not self.duplex.capture_started.is_set():
                self.call_timeout.stop()
                self.set_mic_state("在听 · 星期五")
            self.duplex.feed(data, peak)

    def duplex_played(self, turn):
        if self.duplex and self.duplex_number == turn:
            logging.info("豆包轮 %s 正式回复播放器开始 通话=%s", turn, self.duplex.receipt_session[:8])
            monitor.event(self.duplex.trace, "playback_started")
            if self.duplex.end_at:
                monitor.timing(self.duplex.trace, "reply_ms", (time.monotonic()-self.duplex.end_at)*1000)
            self.set_mic_state("正在播报")

    def duplex_idle(self, turn):
        if self.duplex and self.duplex_number == turn:
            self.duplex.audio_active = False
            self.set_mic_state("在听")

    def duplex_history(self, project):
        with self.store.db() as db:
            rows = db.execute("""SELECT question,reply FROM turns WHERE project=? AND route='friday_chat'
                AND corrected=0 AND reply IS NOT NULL AND reply<>'' ORDER BY id DESC LIMIT 4""", (project or "",)).fetchall()
        return json.dumps([(q[:140], reply[:250]) for q, reply in reversed(rows)], ensure_ascii=False) if rows else ""

    def recall_recent_dialogue(self, kind, *, duplex=False, before=None):
        routes = ("friday_chat", "friday_chat" if duplex else "chat")
        with self.store.db() as db:
            rows = db.execute("""SELECT question,reply FROM turns WHERE project=? AND id<? AND corrected=0
                AND route IN (?,?) AND reply<>'' ORDER BY id DESC LIMIT 12""",
                (self.project.currentData() or "", before or 2**63-1, *routes)).fetchall()
        for question, reply in rows:
            text = question.strip(" \t，,。！？!?")
            if not text or text in {"嗯", "对", "哦", "好", "可以", "你好", "在吗", "你在吗"} or dialogue_recall_kind(text):
                continue
            if kind == "code":
                if match := re.search(r"(?:测试)?代号\s*(?:叫|是|为|[：:])\s*([^，,。！？!?；;]{1,32})", text):
                    return f"你说的代号是「{match[1].strip(' 「」“”')}」。"
                if re.fullmatch(r"[\w\u4e00-\u9fff -]{1,14}(?:[0-9]+|[零一二三四五六七八九十]+)\s*号", text):
                    return f"我查到你刚才说的是「{text}」。"
            else:
                return f"刚才你说「{text[:95]}」。我当时回的是「{reply.splitlines()[0][:95]}」。"
        return "这次在同一项目最近的对话里没有找到代号。" if kind == "code" else "这个项目下还没有可接续的聊天。"

    def save_duplex_reply(self):
        if self.duplex_turn_id and self.duplex_reply:
            with self.store.db() as db:
                db.execute("UPDATE turns SET reply=?,route=? WHERE id=?",
                           (self.duplex_reply, self.duplex_reply_route, self.duplex_turn_id))

    @staticmethod
    def duplex_spoken_receipt(action, result):
        if action and action[0] == "project_review":
            return project_review.spoken_summary(result)
        if action and action[0] == "stock":
            return spoken_stock_result(result)
        if action and action[0] == "screen":
            step = action[1][0]
            if step == "回复预览":
                return "草稿结果在面板里。"
            if step == "CAD目录" and result.startswith("已进入："):
                return "目录已打开。再告诉我文件名，或者要进入哪个文件夹。"
            if step.startswith("原生文件") or step in {"可见文件", "找文件", "文件"}:
                if result.startswith("已打开文件"):
                    return "文件已打开，名称在面板里。"
                if result.startswith("找到多个文件"):
                    return "找到多个文件，请从面板选一个。"
        first_line = result.strip().split("\n", 1)[0]
        if first_line.startswith("已填好「"):
            return DRAFT_FILLED
        if first_line == "已核对草稿已清空。":
            return DRAFT_CLEARED
        if re.search(r"(?<![\w])[a-zA-Z]:[\\/]|\\\\", first_line):
            return "操作结果在面板里。"
        return first_line[:100] or "操作结果在面板里。"

    def play_duplex_audio(self, data):
        self.live.page.runJavaScript(f"playDuplex({self.live.session},{self.duplex_number},{json.dumps(data)},{self.volume_percent/100})")

    def close_duplex(self):
        call = self.duplex
        if call is None:
            return
        self.duplex = None
        self.duplex_receipt_text = ""
        call.stop()
        self.flush_project_notices()
        self.stock_selections.pop(call.receipt_session, None)
        self.save_duplex_reply()
        self.duplex_turn_id, self.duplex_reply = None, ""
        if self.live:
            self.live.realtime = False
            if self.live.enabled:
                self.live.toggle(False)

    def duplex_event(self, call, kind, value):
        if kind == "receipt":
            cancel, result = value
            current = call is self.duplex and cancel is call.cancel_step and not cancel.is_set()
            self.append(("\n本机回执：" if current else "\n上一轮本机回执：") + result + "\n")
            if current:
                self.set_mic_state("在听")
            return
        if call is not self.duplex:
            return
        if kind == "local_answer":
            cancel, result = value
            if cancel is not call.cancel_step or cancel.is_set():
                return
            self.duplex_receipt_text = result
            self.duplex_reply = result
            self.duplex_reply_route = "desktop"
            self.save_duplex_reply()
            self.append("\n星期五：" + result + "\n")
            self.set_mic_state("在听" if self.duplex_muted else "等候播报 · 星期五")
        elif kind == "receipt_voice_unavailable":
            if value is call.cancel_step and not value.is_set():
                self.set_mic_state("播报未接通 · 结果已显示")
        elif kind == "connecting":
            self.set_mic_state(value)
        elif kind == "connected":
            self.live.toggle(True)
            self.set_mic_state("正在连接麦克风 · 星期五")
        elif kind == "recovering":
            self.append("\n" + value + "\n")
            self.set_mic_state("正在重连 · 星期五")
        elif kind == "reconnected":
            self.set_mic_state("在听 · 星期五")
        elif kind == "standby":
            self.return_to_wake()
        elif kind == "personal_wake":
            cancel, verdict, text, seconds, trace, end_at = value
            if cancel is not call.cancel_step or cancel.is_set():
                return
            mode = desktop_wake(text)
            keyword = {"openclaw": "桌面备用", "personal_offline": "离线数字生命"}.get(
                mode[0] if mode else "", "数字生命" if digital_wake(text) else "贾维斯")
            if verdict == "matched":
                self.return_to_wake((text, seconds, trace, end_at))
            elif verdict == "unverified" and call.overlap:
                self.set_mic_state(f"请等播报结束，再说「{keyword}」")
            else:
                self.set_mic_state("在听 · 星期五")
                hint = ("请先在语音设置中录入本人声纹。" if self.speaker_template is None else
                        f"这次声纹未通过。可以再说一次「{keyword}」，或继续让星期五办事。")
                self.append("\n" + hint + "\n")
        elif kind == "interrupt":
            self.duplex_receipt_text = ""
            self.interrupt_live_voice()
            self.spoken_draft_target = self.draft_target
            self.duplex_number += 1
            self.live.page.runJavaScript("clearDuplex()")
            self.save_duplex_reply()
            self.duplex_turn_id, self.duplex_reply = None, ""
            self.set_mic_state("正在听你说")
        elif kind == "question":
            text, capture_key = value
            self.append("\n你：" + text + "\n")
            self.duplex_reply_route = "friday_partial"
            self.duplex_turn_id = self.store.record_turn(self.project.currentData(), text, scope="通用",
                input_kind="voice", voice_device="desktop", capture_key=capture_key, learn_voice=False)
            self.last_voice_turn_id = self.duplex_turn_id
            self.last_utterance = text
            self.correct_action.setVisible(True)
            self.set_mic_state("正在回答")
        elif kind == "verified":
            capture_key, verdict, metrics = value
            with self.store.db() as db:
                row = db.execute("""UPDATE turns SET speaker_check=?,voice_metrics=?
                    WHERE capture_key=? AND corrected=0 AND voice_device='desktop' AND voice_style>=0
                    RETURNING question""", (verdict, json.dumps(metrics), capture_key)).fetchone()
                if row and verdict == "matched":
                    observe_expression(db, capture_key, row[0], metrics)
        elif kind == "owner_audio":
            capture_key, pcm = value
            self.archive_online_speech(capture_key, pcm, 16000)
        elif kind == "miss":
            self.set_mic_state(value)
        elif kind in ("answer", "answer_done"):
            cancel, value = value
            if cancel is not call.cancel_step or cancel.is_set() or not isinstance(value, str):
                return
            first_answer = self.duplex_reply == self.duplex_receipt_text
            if value and (kind == "answer" or first_answer):
                self.append(("星期五：" if first_answer else "") + value)
                self.duplex_reply += ("\n" if first_answer and self.duplex_receipt_text else "") + value
            if kind == "answer_done":
                if not self.duplex_receipt_text:
                    self.duplex_reply_route = "friday_chat"
                if value:
                    self.duplex_reply = "\n".join(part for part in (self.duplex_receipt_text, value) if part)
                self.save_duplex_reply()
        elif kind == "audio":
            cancel, value = value
            if cancel is not call.cancel_step or cancel.is_set() or self.duplex_muted or not isinstance(value, str):
                return
            self.play_duplex_audio(value)
        elif kind == "error":
            self.append("\n" + value + "\n")
            self.return_to_wake()

    def archive_online_speech(self, key, pcm, rate):
        def save():
            try:
                self.store.save_online_clip(key, pcm, rate)
            except Exception as error:
                logging.warning("本人语音片段未保存（%s）", type(error).__name__)
        threading.Thread(target=save, name="保存本人语音", daemon=True).start()

    def voice_project_action(self, text):
        return project_review.matches(self.store, text)

    def voice_screen_action(self, text):
        from screen_steps import screen_command
        return screen_command(text, self.desktop_session.copy())

    def execute_duplex_tool(self, action, target, cancel, *, context=None):
        if action == "dialogue_recall" and not cancel.is_set():
            return self.recall_recent_dialogue(target, duplex=True)
        if action == "desktop_progress" and not cancel.is_set():
            return self.current_desktop_work()
        if action == "desktop_stop" and not cancel.is_set():
            return self.stop_desktop_work()
        if action == "voice_habits" and not cancel.is_set():
            # 星期五可以开放唤醒，语音只说明记录条件，个人统计交给本机文字查询。
            return ("本人声纹核验通过后，我会在本机积累你的说话习惯。\n"
                    "要核对具体记录，在聊天框输入「最近学到了什么」。")
        from duplex_desktop import inventory_projects, open_known_app, origin_windows
        from screen_steps import bind_app, guarded_window, screen_step
        if action == "project_review":
            return project_review.respond(self.store, target, cancel, selected=self.selected_project_path) or "请说出要查看的项目和目标。"
        if action == "desktop_feedback" and context and not cancel.is_set():
            return monitor.desktop_feedback(self.store, context, target)
        if action == "stock" and context and not cancel.is_set():
            return self.run_stock_lookup(target, context[0], cancel)
        cad_open = action == "sheets" or action == "screen" and target[0].startswith("原生文件")
        if cancel.is_set() or self.busy or self.mobile_desktop_busy or (self.origin.pending and not cad_open):
            if context and action in {"open", "open_login", "open_installed"}:
                monitor.record_desktop(self.store, context, desktop_receipt_app(target),
                                       action, "recognized", "cancelled" if cancel.is_set() else "busy")
            return "桌面任务仍在运行或本轮已取消，请稍后再试。"
        if action == "dictate":
            return self.run_desktop_step(("dictate", self.spoken_draft_target, target), cancel, context=context)
        if action == "screen":
            return self.run_desktop_step(("screen", *target), cancel, context=context)
        if action == "desktop_step":
            return self.run_desktop_step(target, cancel, context=context)
        if action == "website":
            return self.run_desktop_step(desktop_command(target), cancel)
        if action == "open_status":
            return self.run_desktop_step(("open_status", target, ""), cancel)
        if action in {"open_login", "open_installed"}:
            return self.run_desktop_step((action, target, ""), cancel, context=context)
        if action == "inspect_window":
            return self.run_desktop_step(("screen", "观察", ""), cancel)
        if action == "file_menu":
            if not self.desktop_session.get("root"):
                return "请先说「查看当前窗口」或打开目标应用，我再点文件菜单。"
            return self.run_desktop_step(("screen", "点击", "文件"), cancel)
        if action == "open" and target.casefold() in APP_ALIASES:
            self.duplex_sheets = ()
            return self.run_desktop_step(("open", target, ""), cancel, context=context)
        if action == "open":
            result = open_known_app(target)
            if result.startswith(("已请求打开", "Origin 已打开", "已找到多个 Origin", "Origin 正在启动")) or result.endswith("已在前台。"):
                bind_app(self.desktop_session, target)
                self.duplex_sheets = ()
            return result
        if action == "inventory":
            return json.dumps(inventory_projects(), ensure_ascii=False)
        if action == "project_status":
            return project_review.respond(self.store, "项目进度", cancel, selected=self.selected_project_path)
        if action == "pick" and self.desktop_session.get("window_choices"):
            return self.run_desktop_step(("screen", "点击", target), cancel)
        if action == "pick" and not self.duplex_sheets:
            return screen_step(self.desktop_session, "点击", target, cancel, lambda _: None)
        if action == "sheets":
            reply = self.run_desktop_step(("origin_sheets", "", ""), cancel, context=context)
            self.duplex_sheets = tuple(reply.removeprefix("工作表有 ").split("、")) if reply.startswith("工作表有 ") else ()
            return reply
        if self.desktop_session.get("app", "").casefold() != "origin":
            return "请先打开 Origin，再查看当前工程。"
        guarded_window(self.desktop_session, cancel)
        sheets = self.origin.call({"action": "list"}, cancel)
        names = tuple(sheets.removeprefix("工作表有 ").split("、")) if sheets.startswith("工作表有 ") else ()
        if action == "pick":
            char = target[1]
            index = int(char)-1 if char.isdigit() else "一二三四五六七八九".index(char)
            if names != self.duplex_sheets or not 0 <= index < len(names):
                self.duplex_sheets = ()
                return "工作表候选已变化，请重新列出工作表。"
            guarded_window(self.desktop_session, cancel)
            return self.origin.call({"action": "select", "sheet": names[index]}, cancel)
        return "请在 Jarvis 桌面审批后继续。"

    def start_enrollment(self):
        self.preferences.hide()
        if self.busy or self.playing:
            self.append("\n请先结束当前任务或播报，再录入声纹。\n")
            return
        if not SPEAKER_MODEL.is_file():
            self.append("\n缺少本机声纹模型，无法录入。\n")
            return
        self.end_call()
        self.ensure_live_audio()
        self.enrollment_samples = []
        self.live.configure_speaker(self.speaker_template, enrolling=True)
        self.live.set_awaiting_wake(False)
        self.live.toggle(True)
        self.append(f"\n开始录入，共 {len(VOICE_ENROLLMENT)} 句。请按平常的语速读，每句采集约 7 秒。"
                    "读完等下一句。录入完成后会保存加密声纹。\n")
        self.show_enrollment_phrase()

    def show_enrollment_phrase(self):
        index = len(self.enrollment_samples)
        self.append(f"\n第 {index + 1}/{len(VOICE_ENROLLMENT)} 句 · {VOICE_ENROLLMENT[index]}\n")
        self.enrollment_timer.start()
        self.set_mic_state("在听")
        self.live.request_enrollment_sample()

    def enrollment_sample(self, signature, seconds):
        if self.enrollment_samples is None:
            return
        if signature is None:
            logging.info("声纹录入有效发声 %.2f 秒，未生成样本", seconds)
            self.append("\n这句采到的声音太短或不清楚。请靠近麦克风，读完整句后等进度更新。\n")
            self.show_enrollment_phrase()
            return
        if self.enrollment_samples and speaker_score(signature, average_speaker(self.enrollment_samples)) < .50:
            logging.info("声纹录入有效发声 %.2f 秒，与已录样本不一致", seconds)
            self.append("\n这句和前面录到的音色差别较大。请用同一只麦克风、按平常的语速重读。\n")
            self.show_enrollment_phrase()
            return
        self.enrollment_samples.append(signature)
        logging.info("声纹录入 %d/%d，有效发声 %.2f 秒", len(self.enrollment_samples),
                     len(VOICE_ENROLLMENT), seconds)
        if len(self.enrollment_samples) < len(VOICE_ENROLLMENT):
            self.show_enrollment_phrase()
            return
        try:
            template = average_speaker(self.enrollment_samples)
            self.store.save_speaker_template(SPEAKER_MODEL_ID, template)
            self.speaker_template = tuple(template)
        except (OSError, ValueError):
            logging.exception("本机声纹保存失败")
            self.cancel_enrollment()
            self.append("\n声纹保存失败，请重新录入。\n")
            return
        self.cancel_enrollment()
        logging.info("本机声纹已录入")
        self.append("\n声纹录入完成。可以拨打电话试一试。\n")

    def cancel_enrollment(self):
        if self.enrollment_samples is not None:
            self.enrollment_samples = None
            self.enrollment_timer.stop()
            self.live.toggle(False)
            self.live.configure_speaker(self.speaker_template)
            self.set_mic_state("未通话")

    def enrollment_timeout(self):
        if self.enrollment_samples is not None:
            self.cancel_enrollment()
            self.append("\n声纹录入已超时。\n")

    def live_speech_started(self):
        self.spoken_draft_target = self.draft_target
        # 尚未出声时无需暂停播放器。真正的新指令通过核验后仍会取消旧请求。
        if not self.playing:
            return
        if self.speech_candidate is None:
            revision, session, capture = self.voice_revision, self.live.session, self.live.capture_id
            voiced_ms = self.live.vad_consecutive * 30
            trace = self.voice_timing.get("monitor")
            candidate = self.speech_candidate = (revision, session, capture, trace, voiced_ms, 0.0)
            started = time.monotonic()
            self.playback_guard.stop()
            self.pcm_player.pause()
            monitor.clear_audio_level("output")
            if self.live:
                self.live.pause_output()
            if self.player:
                self.player.pause()
            if self.live:
                self.live.set_output_playing(False)
            submit_ms = (time.monotonic() - started) * 1000
            if self.speech_candidate is candidate:
                self.speech_candidate = (*candidate[:-1], submit_ms)
            monitor.timing(trace, "stop_submit_ms", submit_ms)
            logging.info("语音轮次 %s 疑似插话，已提交暂停请求 %.0f ms，保留旧回答待核验",
                         self.voice_timing.get("id", self.voice_revision), submit_ms)

    def resume_after_rejected_speech(self, session=None, capture=None):
        candidate = self.speech_candidate
        if candidate is None:
            return
        revision, source_session, source_capture, *_ = candidate
        if session is not None and (session, capture) != (source_session, source_capture):
            return
        self.speech_candidate = None
        if (revision != self.voice_revision or not self.live or not self.live.enabled):
            return
        logging.info("语音轮次 %s 新片段未通过核验，恢复原回答",
                     self.voice_timing.get("id", revision))
        if self.playing:
            self.live.set_output_playing(True)
            self.pcm_player.resume()
            self.live.resume_output()
            if not self.live.playback_active and self.pcm_player.sink is None and self.player:
                self.player.play()
            self.set_mic_state("正在播报")
            if getattr(self, "last_playback_content", None):
                self.arm_playback_guard(self.last_playback_content)
        elif self.live_playback_queue:
            self.play_audio(self.live_playback_queue.popleft(), live=True)
        else:
            self.refresh_status()

    def interrupt_live_voice(self):
        stop_started = time.monotonic()
        was_playing = self.playing
        if self.playing:
            logging.info("语音轮次 %s 插话/停止已请求", self.voice_timing.get("id", self.voice_revision))
        self.voice_revision += 1
        self.speech_candidate = None
        self.audio_markers.clear()
        self.output_logged.clear()
        self.clone_rendering = False
        self.queued = None
        if self.conversing or self.listening:
            self.cancel.set()
        self.clear_voice_playback()
        if was_playing:
            monitor.event(self.voice_timing.get("monitor"), "stop_submitted")
            logging.info("语音轮次 %s 停播已提交 %.0f ms", self.voice_timing.get("id", self.voice_revision - 1),
                         (time.monotonic() - stop_started) * 1000)

    def clear_voice_playback(self):
        monitor.clear_audio_level("output")
        self.speech_candidate = None
        self.playback_guard.stop()
        was_playing = self.playing
        self.finish_clone_preview(False)
        self.live_playback_queue.clear()
        self.waiting_capture_release = None
        self.pending_playback = None
        if self.live:
            self.live.stop_output()
            self.live.set_output_playing(False)
            self.live.resume_capture()
        self.playing = False
        self.pcm_player.stop()
        if self.player:
            self.player.stop()
        if was_playing:
            self.set_mic_state("在听" if self.live and self.live.enabled else "就绪")
        else:
            self.refresh_status()

    def live_utterance(self, text, seconds):
        if self.call_state != "active":
            return
        capture_key = self.live.timing.get("monitor")
        if capture_key and capture_key == self.last_live_capture_key:
            return
        if self.live.timing.get("playback_overlap") and self.matches_recent_playback(text):
            logging.info("语音轮次 %s 转写与刚播出的内容重复，已阻止回声进入对话和习惯记忆",
                         self.live.timing.get("id", "未知"))
            self.resume_after_rejected_speech(self.live.session, self.live.timing.get("capture"))
            return
        self.live_heard_at = getattr(self.live, "heard_at", None)
        if self.voice_route == "duplex":
            return
        archive = self.live.timing.pop("archive_pcm", None)
        verified = self.live.timing.get("voice_metrics", {}).get("_verify") == "matched"
        if (self.voice_route in PERSONAL_VOICE_ROUTES and not verified
                and (self.live.timing.get("speech_detected") is False or self.live.timing.get("playback_overlap"))):
            logging.info("贾维斯丢弃未核验的低置信度片段，保留当前回复")
            monitor.event(capture_key, "input_rejected")
            self.resume_after_rejected_speech(self.live.session, self.live.timing.get("capture"))
            return
        if digital_wake(text) and self.live.timing.get("playback_overlap"):
            return
        command = None
        wake = desktop_wake(text)
        if wake or self.voice_route is None:
            pcm = self.live.timing.pop("wake_pcm", b"")
            if not wake:
                return
            open_wake = wake[0] == "duplex" and self.friday_open_wake
            if not (verified or open_wake):
                return
            previous_route = self.voice_route
            if wake[0] != previous_route:
                self.local_app_question = None
            if previous_route in PERSONAL_VOICE_ROUTES and wake[0] in {"duplex", "openclaw"}:
                self.interrupt_live_voice()
                self.conversing = False
                self.restore_call_voice_person()
            self.voice_route, command = wake
            self.spoken_draft_target = self.draft_target
            self.last_live_capture_key = capture_key
            logging.info("桌面唤醒匹配，模式 %s，声纹 %s", self.voice_route,
                         "已通过" if verified else "星期五测试放行")
            if self.voice_route == "duplex":
                try:
                    self.open_duplex(command, pcm, capture_key)
                except Exception:
                    logging.exception("豆包接通失败")
                    self.append("\n豆包接通失败，可重试或说「贾维斯」或「桌面备用」。\n")
                    self.return_to_wake()
                return
            if self.voice_route in PERSONAL_VOICE_ROUTES and previous_route not in PERSONAL_VOICE_ROUTES:
                self.select_call_voice_person()
                device = self.selected_audio_output()
                logging.info("贾维斯通话跟随系统默认输出：%s", device.description())
                self.append(f"\n贾维斯已接通 · 播报设备：{device.description() or '暂无输出设备'}\n")
            if self.voice_route == "personal_offline" and previous_route != self.voice_route:
                self.append("\n贾维斯 · 本机离线模式。\n")
            if self.voice_route == "openclaw" and previous_route != "openclaw":
                self.append("\nOpenClaw 已接通 · 本机桌面语音\n")
            self.live.set_awaiting_wake(False)
        if self.voice_route == "openclaw" and not verified:
            monitor.event(capture_key, "input_rejected")
            self.resume_after_rejected_speech(self.live.session, self.live.timing.get("capture"))
            return
        self.last_live_capture_key = capture_key
        if self.speech_candidate:
            revision, session, capture, trace, voiced_ms, submit_ms = self.speech_candidate
            if ((revision, session, capture) == (self.voice_revision, self.live.session, self.live.timing.get("capture"))
                    and voiced_ms >= 90):
                monitor.timing(trace, "interrupt_ms", voiced_ms + submit_ms)
        if self.playing:
            self.recent_reply_audio.clear()
            self.recent_reply_bytes = 0
            self.recent_reply_revision = None
        self.interrupt_live_voice()
        self.voice_timing = dict(getattr(self.live, "timing", {}))
        self.voice_timing["accepted"] = time.monotonic()
        self.voice_timing["revision"] = self.voice_revision
        self.last_voice_seconds = seconds
        body = text if command is None else command
        normalized = "".join(ch for ch in body if ch.isalnum()).casefold()
        control = normalized in {"", "是我", "itsme", "停止播报", "停一下", "先停一下", "等一下", "等会儿", "等等", "别说了", "停下",
                                 "停止", "不用", "不用了", "不用了谢谢", "不需要", "不需要了", "待机",
                                 "先到这吧", "先到这里", "结束对话", "停止对话", "下次再聊", "再见"}
        work_control = monitor.desktop_work_command(body)
        control = control or normalized in WAKE_STANDBY or work_control == "desktop_stop"
        metrics = dict(self.voice_timing.get("voice_metrics") or {})
        speaker_check = metrics.pop("_verify", "unverified")
        turn_id = self.store.record_turn(
            self.project.currentData(), body, seconds=seconds, input_kind="voice",
            scope="通用", metrics=metrics, speaker_check=speaker_check,
            voice_device="desktop" if not control and self.voice_route != "openclaw" else "desktop_control",
            capture_key=capture_key)
        if turn_id is None:
            return
        if (archive and verified and not control and not metrics.get("playback_overlap")
                and self.voice_route == "personal" and self.model.currentData()
                and self.model.currentData() != LOCAL_MODEL):
            self.archive_online_speech(capture_key, *archive)
        self.last_voice_turn_id = turn_id
        self.last_utterance = body
        self.correct_action.setVisible(bool(body))
        if work_control == "desktop_stop":
            self.local_app_question = None
            self.append("\nJarvis · " + self.stop_desktop_work() + "\n")
            self.set_mic_state("在听")
            return
        if normalized in {"停止播报", "停一下", "先停一下", "等一下", "等会儿", "等等", "别说了", "停下", "停止"}:
            self.local_app_question = None
            self.set_mic_state("在听")
            return
        if normalized in WAKE_STANDBY | {"不用", "不用了", "不用了谢谢", "不需要", "不需要了"}:
            with self.store.db() as db:
                db.execute("UPDATE turns SET route='standby',observation_state='done' WHERE id=?", (self.last_voice_turn_id,))
            self.return_to_wake()
            return
        if self.voice_route == "openclaw":
            if not normalized:
                self.set_mic_state("在听 · OpenClaw")
                self.speak_detached("我在，你说。", "自然", self.voice_revision, threading.Event(),
                                    live=True, cloning=False)
                return
            from screen_steps import screen_command

            request = re.sub(r"^(?:(?:请帮我|请|帮我|再|继续)\s*)+", "", body)
            if (direct_desktop_action(request) in {("open", "QQ"), ("open", "微信")}
                    or dictated_text(request) is not None
                    or ((follow := self.voice_screen_action(request)) and follow[0] in {
                        "联系人", "联系人输入", "会话列表", "回复预览", "回复确认",
                        "草稿输入", "草稿重写", "草稿删字", "清空草稿", "关闭聊天", "取消改写"
                    })):
                body = request
            else:
                text = "用 OpenClaw " + request
                if not screen_command(text, {}):
                    self.set_mic_state("在听 · OpenClaw")
                    self.append("\nOpenClaw：可以说「打开 QQ」「打开微信」「查看当前窗口」或「点帮助菜单」。\n")
                    return
                body = text
        greeting = command is not None and normalized.casefold() in {"", "是我", "itsme"}
        if greeting:
            text = "在吗"
        else:
            text = body
        self.last_utterance = text
        self.correct_action.setVisible(True)
        self.input.setText(text)
        if self.busy and not work_control and not (self.replaceable_worker and self.cancel.is_set()):
            self.queued = self.start_voice_chat
        else:
            self.start_voice_chat()
        # 核验上一句时可能已经开始采集下一段，先保留回答，等下一段的真实结果。
        if ((self.live.stream is not None or bool(self.live.pending_decodes))
                and self.live.speech_detected):
            self.live_speech_started()

    def matches_recent_playback(self, text):
        def normalized(value):
            value = value.casefold().translate(str.maketrans("0123456789", "零一二三四五六七八九"))
            return "".join(ch for ch in value if ch.isalnum())

        heard = normalized(text)
        if len(heard) < 2:
            return False
        # 直接停止/纠正指令优先，不能被播报中同样出现的字挡住。
        if heard in {"停止", "停一下", "先停一下", "等一下", "等会儿", "别说了", "停下", "等等", "短一点", "不对", "stop"}:
            return False
        now = time.monotonic()
        spoken = "".join(normalized(value) for at, value in self.recent_spoken if now - at <= 25)
        if not spoken:
            return False
        if heard in spoken:
            return True
        if len(heard) < 6:
            return False
        # 与“某一小段播报”比较，允许局部错字；不能从多句话里零散拼出一次匹配。
        previous = [0] * (len(spoken) + 1)
        for row, char in enumerate(heard, 1):
            current = [row]
            for column, other in enumerate(spoken, 1):
                current.append(min(current[-1] + 1, previous[column] + 1,
                                   previous[column - 1] + (char != other)))
            previous = current
        return min(previous) <= min(2, max(1, len(heard) // 6))

    def play_live_audio(self, revision, content, live, kind="回答", spoken_text=""):
        if revision != self.voice_revision:
            return
        if kind == "回答" and self.clone_enabled and revision == self.clone_failed_revision:
            return
        formal = kind in {"回答", "办事结果"}
        if formal:
            monitor.event(self.voice_timing.get("monitor"), "first_audio")
        self.audio_markers[hash(content)] = {**self.voice_timing, "revision": revision, "kind": kind,
                                           "text": spoken_text, "formal": formal}
        if not live and not self.clone_enabled and kind == "回答":
            self.play_audio(content)
            return
        if (live and self.live and self.live.enabled) or (not live and self.voice.isChecked()):
            turn_id = self.voice_timing.get("chat_turn")
            if turn_id != self.brief_turn:
                self.brief_turn = turn_id
                self.brief_clips.clear()
            phrase = spoken_text.strip()
            if (turn_id and kind == "回答" and self.clone_enabled and not self.clone_streaming
                    and 3 <= len(phrase) <= 32 and phrase.endswith(("。", "！", ".", "!"))
                    and len(self.brief_clips) < 6 and len(content) <= 768000):
                self.brief_clips[phrase] = content
            if revision != self.recent_reply_revision:
                self.recent_reply_revision = revision
                self.recent_reply_audio.clear()
                self.recent_reply_bytes = 0
            if kind in {"回答", "办事结果"} and self.recent_reply_bytes + len(content) <= 12 * 1024 * 1024:
                self.recent_reply_audio.append(content)
                self.recent_reply_bytes += len(content)
            if live and self.speech_candidate is not None:
                self.live_playback_queue.append(content)
            elif self.playing:
                if self.live_playback_queue or not self.pcm_player.enqueue(content, self.audio_markers.get(hash(content))):
                    self.live_playback_queue.append(content)
            else:
                self.play_audio(content, live=live)

    def output_started(self, marker):
        if not marker or marker["revision"] != self.voice_revision:
            return
        if marker.get("text") and not marker.get("text_logged"):
            self.recent_spoken.append((time.monotonic(), marker["text"]))
            marker["text_logged"] = True
        key = (marker["revision"], marker["kind"])
        if key in self.output_logged:
            return
        self.output_logged.add(key)
        now = time.monotonic()
        formal = marker.get("formal", marker["kind"] in {"回答", "办事结果"})
        if formal:
            monitor.event(marker.get("monitor"), "playback_started", now)
        origin = marker.get("speech_end", marker.get("accepted", now))
        monitor.timing(marker.get("monitor"), "reply_ms" if formal else "ack_ms",
                       (now - origin) * 1000)
        logging.info("语音轮次 %s %s开始输出 %.0f ms（播放时钟已推进，非耳边实测）",
                     marker.get("id", marker["revision"]), marker["kind"], (now - origin) * 1000)

    def correct_last_utterance(self):
        self.stop()
        if self.last_voice_turn_id is not None:
            self.store.invalidate_turn(self.last_voice_turn_id)
            self.correction_turn_id = self.last_voice_turn_id
            self.last_voice_turn_id = None
        self.input.setText(self.last_utterance)
        self.input.setFocus()
        self.input.selectAll()
        self.append("\n改好后按回车发送。\n")

    def voice_turn(self, text):
        if not text:
            self.conversing = False
            return
        self.last_utterance = text
        # 旧按键转写没有本人声纹证明，保留转写，但不冒充本人声学样本。
        self.last_voice_turn_id = self.store.record_turn(self.project.currentData(), text,
                                                       scope="通用", input_kind="dictation")
        self.last_voice_seconds = 0
        self.correct_action.setVisible(True)
        self.input.setText(text)
        if not self.continuous.isChecked():
            return
        normalized = "".join(ch for ch in text if ch.isalnum()).lower()
        if normalized in {"先到这吧", "先到这里", "结束对话", "停止对话", "下次再聊", "再见"}:
            self.conversing = False
            self.input.clear()
            self.append("\n语音对话已结束。\n")
            return
        if not (self.local_app_question or self.model.currentData() or direct_desktop_action(text) or desktop_command(text)
                or self.voice_screen_action(text) or dictated_text(text)
                or stock_intent(text) or monitor.desktop_feedback_intent(text) or monitor.desktop_work_command(text)
                or self.voice_project_action(text)):
            self.conversing = False
            self.showNormal()
            self.append("\n语音已转写。添加对话模型后即可自动接话。\n")
            return
        self.queued = lambda: self.start_voice_chat()

    def start_voice_chat(self):
        self.conversing = True
        self.set_mic_state("正在回答")
        self.voice_submission = True
        try:
            monitor.event(self.voice_timing.get("monitor"), "dispatch")
            self.chat()
        finally:
            self.voice_submission = False
        if not self.busy:
            self.conversing = False
            self.set_mic_state("就绪")
            self.resume_voice()

    def restore_voice_request(self, text):
        self.end_voice()
        if text:
            if not self.input.text().strip():
                self.input.setText(text)
            self.showNormal()
            self.append("\n这句已经听到了。可以检查输入框后重新发送。\n")

    def end_voice(self):
        self.conversing = False

    def stop(self):
        self.local_app_question = None
        self.stop_desktop_work()
        if self.duplex:
            self.duplex.cancel_reply()
            self.interrupt_live_voice()
            self.live.page.runJavaScript("clearDuplex()")
            self.set_mic_state("在听")
            return
        self.interrupt_live_voice()
        self.cancel_enrollment()
        self.end_voice()
        self.queued = None
        self.discard_recording = True
        self.cancel.set()
        if not self.busy:
            self.set_mic_state("就绪")
        self.refresh_status()

    def record(self, wake):
        self.spoken_draft_target = self.draft_target
        if self.live and self.live.enabled:
            return
        if self.listening:
            if not wake:
                if self.wake_idle:
                    self.queued = lambda: self.record(False)
                else:
                    self.set_mic_state("识别中")
                self.cancel.set()
            return
        profile = self.asr_profile()
        if not profile:
            self.append("\n请先配置实时转写。\n")
            return

        def ready():
            self.wake_idle = False
            self.events.mic.emit("录音中")


        def action():
            attempts = 3 if wake else 1
            for attempt in range(attempts):
                try:
                    text = listen(profile, wake, self.cancel,
                                  ready,
                                  lambda text: None if self.discard_recording else self.events.transcript.emit(text))
                except Exception:
                    if self.cancel.is_set():
                        return
                    if attempt + 1 < attempts:
                        logging.warning("唤醒录音失败，准备第 %s 次重试", attempt + 2, exc_info=True)
                        self.cancel.wait(2 * (attempt + 1))
                        if self.cancel.is_set():
                            return
                        continue
                    logging.error("语音不可用", exc_info=True)
                    self.events.message.emit("\n语音不可用，请检查设备、唤醒模型或转写配置。\n")
                    self.events.utterance.emit("")
                    return
                if text and not self.discard_recording:
                    self.events.utterance.emit(text)
                elif not self.discard_recording:
                    self.events.utterance.emit("")
                return

        if self.busy:
            return
        self.discard_recording = False
        self.wake_idle = wake
        self.set_mic_state("唤醒待命" if wake else "正在连接")
        self.listening = self.worker(action)

    def replay_recent_reply(self):
        if self.call_state != "idle" or self.enrollment_samples is not None:
            self.append("\n请先挂断电话，再重播最近回复。\n")
            return
        if not self.recent_reply_audio:
            self.append("\n还没有可重播的语音回复。\n")
            return
        self.stop()
        first, *remaining = self.recent_reply_audio
        self.play_audio(first, preview=True)
        for content in remaining:
            if self.live_playback_queue or not self.pcm_player.enqueue(content):
                self.live_playback_queue.append(content)

    def preview_speech(self):
        if self.clone_enabled:
            self.manage_clone_voice()
            return
        self.preferences.hide()
        if self.call_state != "idle" or self.enrollment_samples is not None:
            self.append("\n请先挂断电话，再试听播报。\n")
            return

        def action():
            sample = "你好，我是贾维斯。现在这段声音来自本机。你可以听一下句子之间是否有杂音。"
            with self.live_speech_lock:
                from voice import prepare_speech_wav

                content = prepare_speech_wav(self.synthesize_live(sample, "自然"),
                                             noise_reduction=self.noise_reduction_enabled)
            if not self.cancel.is_set():
                self.events.speech_preview.emit(content)

        self.worker(action)

    def play_speech_preview(self, content):
        if self.call_state == "idle" and self.enrollment_samples is None:
            self.live_playback_queue.clear()
            self.play_audio(content, preview=True)

    def refresh_audio_outputs(self):
        automatic = self.auto_audio_devices.isChecked()
        outputs = QMediaDevices.audioOutputs()
        default_output = QMediaDevices.defaultAudioOutput()
        self.preferred_audio = (preferred_audio_devices(QMediaDevices.audioInputs(), outputs,
                                                        QMediaDevices.defaultAudioInput(), default_output)
                                if automatic else None)
        self.show_mic_devices(self.available_mic_devices)
        preferred = self.store.get("voice_output", "")
        with QSignalBlocker(self.speaker_device):
            self.speaker_device.clear()
            default = default_output.description()
            label = f"自动（{self.preferred_audio[1].description() or '系统默认'}）" if automatic else f"系统默认（{default}）"
            self.speaker_device.addItem(label, "")
            for device in outputs:
                self.speaker_device.addItem(device.description(), device.id().toHex().data().decode("ascii"))
            self.speaker_device.setCurrentIndex(0 if automatic else max(0, self.speaker_device.findData(preferred)))
        self.speaker_device.setEnabled(not automatic)
        self.apply_audio_output()
        self.update_live_audio_route()

    def change_auto_audio_devices(self, enabled):
        self.store.set("auto_audio_devices", enabled)
        self.refresh_audio_outputs()

    def change_audio_output(self):
        self.store.set("voice_output", self.speaker_device.currentData() or "")
        if self.duplex:
            self.end_call("输出设备已更换，请重新拨打")
        self.apply_audio_output()
        self.update_live_audio_route()

    def selected_audio_output(self):
        if self.preferred_audio is not None:
            return self.preferred_audio[1]
        default = QMediaDevices.defaultAudioOutput()
        if self.call_state == "active" and self.voice_route in PERSONAL_VOICE_ROUTES:
            return default
        selected = self.speaker_device.currentData()
        return next((item for item in QMediaDevices.audioOutputs()
                     if item.id().toHex().data().decode("ascii") == selected), default)

    def web_audio_output_label(self, device):
        return "" if device.id() == QMediaDevices.defaultAudioOutput().id() else device.description()

    def update_live_audio_route(self, *, restart=True):
        automatic = self.preferred_audio is not None
        mic = self.preferred_audio[0] if automatic else QMediaDevices.defaultAudioInput()
        output = self.selected_audio_output()
        mic_id = "" if automatic else self.mic_device_preference
        mic_label = mic.description() if automatic else ""
        output_label = self.web_audio_output_label(output)
        route = (automatic, mic_id or bytes(mic.id()), bytes(output.id()), mic_label, output_label)
        changed = route != self.live_audio_route
        self.live_audio_route = route
        if not self.live:
            return
        self.live.device_id = mic_id
        self.live.automatic_devices = automatic
        self.live.automatic_input_label = mic_label
        self.live.realtime_output = output_label
        if changed and restart and self.live.enabled and not self.live.capture_suspended:
            if self.playing:
                self.clear_voice_playback()
            logging.info("正在切换 Jarvis 音频设备，输入 %s，输出 %s", mic_label or "当前选定设备", output.description())
            self.live.toggle(True)
            self.set_mic_state("正在切换音频设备")

    def apply_audio_output(self, device=None):
        if not getattr(self, "audio_output", None):
            return
        if device is None:
            device = self.selected_audio_output()
        if self.audio_output.device() != device:
            self.audio_output.setDevice(device)

    def play_audio(self, content, *, preview=False, live=False, device=None):
        if not (preview or live or self.voice.isChecked() or self.conversing):
            return
        if live and self.speech_candidate is not None:
            self.live_playback_queue.append(content)
            return
        self.playing = True
        self.set_mic_state("正在播报")
        if self.live and self.live.enabled:
            self.live.set_output_playing(True)
        if live and not self.duplex:
            if self.clear_voice.isChecked() and not self.live.capture_suspended:
                self.set_mic_state("正在释放麦克风")
                revision = self.voice_revision
                self.waiting_capture_release = revision
                self.pending_playback = content
                self.live.suspend_capture()
                QTimer.singleShot(2500, lambda: self.capture_release_timeout(revision))
                return
        self.start_output(content, device=device)

    def start_output(self, content, *, device=None):
        if self.player:
            self.player.stop()
        self.pcm_player.stop()
        self.current_output_marker = self.audio_markers.get(hash(content))
        if device is None:
            device = self.selected_audio_output()
        if self.live and self.live.enabled and not self.live.capture_suspended:
            label = self.web_audio_output_label(device)
            if self.live.play_output(content, label, self.current_output_marker, self.volume_percent / 100):
                self.arm_playback_guard(content)
                return
            logging.warning("麦克风音频会话尚未就绪，改用本机播放器播报")
        if self.pcm_player.play(content, device, self.current_output_marker):
            self.pcm_player.hold_open = self.clone_streaming and self.clone_rendering
            while self.live_playback_queue and self.pcm_player.enqueue(
                    self.live_playback_queue[0], self.audio_markers.get(hash(self.live_playback_queue[0]))):
                self.live_playback_queue.popleft()
            self.arm_playback_guard(content)
            return
        from PySide6.QtCore import QBuffer, QIODevice
        from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer
        if not self.player:
            self.player = QMediaPlayer(self)
            self.player.positionChanged.connect(self.media_output_progress)
            self.audio_output = QAudioOutput(self)
            self.audio_output.setVolume(self.volume_percent / 100)
            self.player.setAudioOutput(self.audio_output)
            def media_status(status):
                if self.pcm_player.sink is not None or self.player.mediaStatus() != status:
                    return
                if status == QMediaPlayer.MediaStatus.EndOfMedia:
                    self.playback_finished()
                elif status == QMediaPlayer.MediaStatus.InvalidMedia:
                    self.playback_failed()

            self.player.mediaStatusChanged.connect(media_status, Qt.ConnectionType.QueuedConnection)
        self.apply_audio_output(device)
        previous = getattr(self, "audio_buffer", None)
        self.audio_buffer = QBuffer(self)
        self.audio_buffer.setData(content)
        self.media_reference = PcmPlayer.decode_pcm(content)
        self.media_reference_offset = 0
        self.audio_buffer.open(QIODevice.OpenModeFlag.ReadOnly)
        self.player.setSourceDevice(self.audio_buffer)
        if previous:
            previous.deleteLater()
        self.player.play()
        self.arm_playback_guard(content)

    def media_output_progress(self, position):
        if position <= 0 or self.pcm_player.sink is not None:
            return
        self.output_started(self.current_output_marker)
        pcm = getattr(self, "media_reference", b"")
        end = min(len(pcm), (position + 100) * PcmPlayer.SOURCE_RATE // 1000 * 4)
        offset = getattr(self, "media_reference_offset", 0)
        if end > offset:
            chunk = pcm[offset:end]
            monitor.audio_pcm(chunk, PcmPlayer.SOURCE_RATE)
            if self.live and self.live.enabled:
                self.live.remember_output(chunk, PcmPlayer.SOURCE_RATE)
            self.media_reference_offset = end

    def start_paused_playback(self):
        revision, self.waiting_capture_release = self.waiting_capture_release, None
        content, self.pending_playback = self.pending_playback, None
        if content and self.playing and revision == self.voice_revision:
            self.set_mic_state("正在播报 · 麦克风暂停")
            self.start_output(content)

    def capture_release_timeout(self, revision):
        if self.waiting_capture_release == revision and self.voice_revision == revision:
            self.clear_voice_failed("等待音频设备释放超时")

    def clear_voice_failed(self, error):
        if self.waiting_capture_release is not None:
            self.interrupt_live_voice()
            self.append(f"\n清晰播报未能释放麦克风：{error}。\n")

    def set_clear_voice(self, enabled):
        self.store.set("clear_live_voice", enabled)
        if self.live and self.live.enabled and self.playing:
            logging.info("清晰播报设置将在下一段音频生效")

    def memory_command(self, question, scope, turn_id):
        if voice_habit_query(question):
            return self.store.voice_habit_status()
        if re.search(r"最近.*(?:记录|记下).*(?:哪些话|什么话|语音)|最近(?:的)?语音记录", question):
            with self.store.db() as db:
                rows = db.execute("""SELECT question FROM turns WHERE input_kind='voice' AND speaker_check='matched' AND voice_style=1 AND corrected=0
                                     AND id<? ORDER BY id DESC LIMIT 3""", (turn_id,)).fetchall()
            return "最近记下了：" + "；".join(row[0][:100] for row in reversed(rows)) if rows else "还没有更早的本人语音记录。"
        explicit = re.match(r"^(?:(?:请)?记住[：:，, ]*|remember[:, ]+)(.+)", question, re.I)
        lasting = re.search(r"以后|今后|我现在更喜欢|长期都|一直都|\b(?:from now on|always)\b", question, re.I)
        pace = speech_pace(question)
        temporary = re.search(r"这次|这回|本次|这一轮|今天|\b(?:this time|today|for now)\b", question, re.I)
        if (explicit and not temporary) or (lasting and memory_candidate(question) and (pace is not None or re.search(
                r"更喜欢|习惯|回答.*(?:简短|详细)|(?:都|总是|每次).*(?:说|讲|做|学)|"
                r"(?:以后|今后)(?:都)?(?:请)?(?:先|直接|用短句|少说|多讲)", question))):
            note = (explicit.group(1) if explicit else question).strip()[:160]
            saved = self.store.remember("通用" if pace is not None else scope, note, "explicit", True,
                                        topic="说话节奏" if pace is not None else None, turn_id=turn_id)
            self.store.invalidate_voice_styles()
            return "记住了，以后就这样。" if saved else "这次没有核验为本人，请用文字设置这条偏好。"
        if re.search(r"为什么.*(?:这样|这么).*(?:安排|回答|讲)|参考了.*(?:偏好|习惯|记忆)", question):
            with self.store.db() as db:
                row = db.execute("SELECT used_memories,used_voice_style FROM turns WHERE project=? AND reply<>'' AND corrected=0 ORDER BY id DESC LIMIT 1",
                                 (self.project.currentData() or "",)).fetchone()
            memories = json.loads(row[0]) if row else []
            style = json.loads(row[1]) if row else {}
            examples = style.get("language_samples", [])
            style_reason = ("提供了这些本人表达作句式参考：" + "；".join(
                f"#{item['turn']}「{item['text']}」" for item in examples[:3]) + "。") if examples else ""
            if style.get("person_traits"):
                style_reason += "说法参考了当前人物已确认的风格：" + "、".join(style["person_traits"]) + "。"
            pace_source = style.get("pace_source", {})
            if pace_source.get("kind") == "current":
                style_reason += "播报语速按你上一轮当下提出的要求调整。"
            elif pace_source:
                style_reason += f"播报语速参考了对话 #{pace_source['turn']} 的偏好：{pace_source['note']}。"
            if not memories and not style_reason:
                return "上一轮没有提供长期习惯作为依据，是按你当时的话和对话上下文回答的。"
            return ("上一轮参考的偏好资料有：" + "；".join(
                f"{item[1]}（{'你明确要求' if item[2]=='explicit' else '多次选择'}，来源对话 #{item[6]}）"
                for item in memories) + "。" if memories else "") + style_reason + "这些是提供给模型的依据，不代表每条都实际影响了回答。"
        if not re.search(r"别记|不要记|不再记|忘掉|删除.*记忆", question):
            return None
        with self.store.db() as db:
            turn = db.execute("SELECT input_kind,speaker_check FROM turns WHERE id=?", (turn_id,)).fetchone()
            rows = db.execute("SELECT scope,note,topic FROM memory WHERE scope IN (?, '通用') AND state<>'superseded' ORDER BY updated DESC,note",
                              (scope,)).fetchall()
        if turn and turn[0] in {"voice", "dictation"} and turn[1] != "matched":
            return "这次没有核验为本人，请用文字删除这条偏好。"
        for pattern, topic in ((r"口头禅|表达用词|我的措辞", "表达用词"),
                               (r"说话节奏|播报语速|我的语速|停顿习惯", "说话节奏"),
                               (r"表达长短|说话长短", "表达长短")):
            if re.search(pattern, question):
                self.store.block_voice_style(scope, topic)
                return "已停止使用这类习惯。你明确要求重新记住后才会再用。"
        if not rows:
            return "目前没有这类长期记忆。"
        numbered = re.search(r"删除第?(\d+)条?记忆", question)
        matches = [item for item in rows if item[1] in question or item[2] in question]
        if not matches and re.search(r"语速|说话节奏|播报速度", question):
            matches = [item for item in rows if item[2] == "说话节奏"]
        if numbered and 1 <= int(numbered[1]) <= len(rows):
            matches = [rows[int(numbered[1]) - 1]]
        if not matches and len(rows) == 1:
            matches = rows
        if len(matches) != 1:
            return "请说要删除哪条，例如「删除第1条记忆」：" + "；".join(
                f"{index}. {item[1]}" for index, item in enumerate(rows, 1))
        self.store.forget(matches[0][0], matches[0][1])
        return "这条已经删掉，同类习惯不会再自动记入；你明确让我重新记住时才恢复。"

    def chat(self, planning=False):
        self.panel_action.setChecked(False)
        question = self.input.text().strip()
        if not question:
            return
        if not planning and not self.voice_submission and question.rstrip("。！？!?") in {"拨打星期五", "接通星期五", "连接星期五"}:
            self.input.clear()
            self.dial_friday()
            return
        pending_app, self.local_app_question = self.local_app_question, None
        draft = None if planning else dictated_text(question)
        draft_target = self.spoken_draft_target if self.voice_submission else self.draft_target
        if question.rstrip("。") in self.launch_choices:
            question = "打开" + question.rstrip("。")
        self.launch_choices = ()
        alias = re.fullmatch(r"把\s*(.+?)\s*(?:记为|记成|叫作)\s*[「“]?([^」”]+)[」”]?", question)
        if alias and not planning:
            target, name = (part.strip() for part in alias.groups())
            if site_url(target) or (Path(target).is_absolute() and not target.startswith("\\\\")
                                    and Path(target).suffix.lower() == ".exe" and Path(target).is_file()):
                self.store.set("launch_aliases", {**self.store.get("launch_aliases", {}), name.casefold(): target})
                self.append(f"\nJarvis · 记好了，下次说“打开{name}”就行。\n")
                self.input.clear()
                return
        scope = "项目" if planning else "通用"
        turn_id = self.last_voice_turn_id if self.voice_submission else None
        if turn_id is None:
            turn_id = self.store.record_turn(self.project.currentData(), question, scope=scope)
        if self.voice_submission or self.correction_turn_id is not None:
            self.last_voice_turn_id = turn_id
            self.correction_turn_id = None
        session = self.desktop_voice_session if self.voice_submission else self.desktop_text_session
        entry = "local_voice" if self.voice_submission else "text"
        context = session, str(turn_id), entry
        previous_turn, previous_at = self.desktop_previous_turn.get(session, (None, 0))
        if time.monotonic() - previous_at > 120:
            previous_turn = None
        if not planning and draft is None and (control := monitor.desktop_work_command(question)):
            reply = self.current_desktop_work() if control == "desktop_progress" else self.stop_desktop_work()
            if control == "desktop_stop":
                self.interrupt_live_voice()
            self.manager_reply(question, reply, turn_id, route="desktop", while_busy=True)
            return
        screen = None if planning else self.voice_screen_action(question)
        draft_operation = screen and screen[0] in {"草稿输入", "草稿重写", "草稿删字", "清空草稿",
                                                   "关闭聊天", "回复确认", "取消改写", "联系人输入"}
        if not planning and draft is None and (recall := dialogue_recall_kind(question)):
            self.manager_reply(question, self.recall_recent_dialogue(recall, before=turn_id), turn_id, route="dialogue_recall")
            return
        if draft is None and not draft_operation and self.project_command(question, turn_id, planning):
            monitor.event(self.voice_timing.get("monitor") if self.voice_submission else None, "route_project")
            return
        if not planning and draft is None and monitor.desktop_feedback_intent(question):
            self.manager_reply(question, monitor.desktop_feedback(self.store, context, previous_turn), turn_id)
            return
        self.desktop_previous_turn[session] = str(turn_id), time.monotonic()
        voice_style = {}
        current_pace = speech_pace(question)
        if current_pace is not None:
            voice_style.update(pace_factor=current_pace, pace_source={"kind": "current"})
        else:
            for _, note, source, _, _, topic, source_turn in self.store.memories(scope):
                if source == "explicit" and topic == "说话节奏" and (pace := speech_pace(note)) is not None:
                    voice_style.update(pace_factor=pace, pace_source={"kind": source, "note": note, "turn": source_turn})
                    break
        digital_local = self.voice_submission and self.voice_route == "personal_offline"
        chat_model = LOCAL_MODEL if digital_local else self.model.currentData()
        if self.clone_enabled and not self.busy:
            self.interrupt_live_voice()
        self.speech_styles[self.voice_revision] = voice_style
        self.speech_styles = {key: value for key, value in self.speech_styles.items() if key >= self.voice_revision - 4}
        cloning = self.clone_enabled
        stock_command = stock_intent(question) if not planning and draft is None and not draft_operation else None
        if stock_command and (stock_command[0] == "list" or session in self.stock_selections):
            spoken = self.voice_submission or self.voice.isChecked()
            live = bool(self.live and self.live.enabled)
            revision = self.voice_revision

            def run_stock(cancel):
                reply = self.run_stock_lookup(stock_command, session, cancel)
                if cancel.is_set():
                    return
                with self.store.db() as db:
                    db.execute("UPDATE turns SET reply=?,route='stock',observation_state='done' WHERE id=?",
                               (reply, turn_id))
                self.events.message.emit(f"\n你 · {question}\nJarvis · {reply}\n")
                if spoken:
                    self.speak_detached(spoken_stock_result(reply), "自然", revision, cancel, live=live,
                                        cloning=False, split=True)

            if self.worker(run_stock, cancellable=True, status="正在查盘后预警"):
                self.input.clear()
            return
        memory_tool = memory_intent(question) if not planning and draft is None and not draft_operation else None
        if memory_tool:
            trace = self.voice_timing.get("monitor") if self.voice_submission else None
            revision, profile = self.voice_revision, chat_model
            spoken, live = self.conversing or self.voice.isChecked(), bool(self.live and self.live.enabled)

            def run_memory(cancel):
                monitor.event(trace, "route_memory")
                native = select_tool(self.store, profile, question, memory_tool, cancel)
                if cancel.is_set():
                    return
                logging.info("记忆工具使用%s路径", "原生" if native else "本地")
                monitor.event(trace, "tool_begin")
                try:
                    reply = memory_result(self.store, scope, memory_tool, turn_id)
                finally:
                    monitor.event(trace, "tool_end")
                with self.store.db() as db:
                    db.execute("UPDATE turns SET reply=?,route='memory',observation_state='done' WHERE id=?", (reply, turn_id))
                self.events.message.emit(f"\n你 · {question}\nJarvis · {reply}\n")
                if spoken and not cancel.is_set():
                    self.speak_task_result(reply, "自然", revision, cancel, live=live, cloning=False)

            if self.worker(run_memory, cancellable=True, status="正在处理记忆"):
                self.input.clear()
            return
        if not planning and draft is None and not draft_operation:
            memory_reply = self.memory_command(question, scope, turn_id)
            if memory_reply is not None:
                monitor.event(self.voice_timing.get("monitor") if self.voice_submission else None, "route_memory")
                with self.store.db() as db:
                    db.execute("UPDATE turns SET reply=?,used_voice_style=?,route='memory',observation_state='done' WHERE id=?",
                               (memory_reply, json.dumps(self.speech_styles[self.voice_revision], ensure_ascii=False), turn_id))
                self.append(f"\n你 · {question}\nJarvis · {memory_reply}\n")
                self.input.clear()
                if self.conversing or self.voice.isChecked():
                    self.speak_detached(memory_reply, "自然", self.voice_revision, threading.Event(),
                                        live=bool(self.live and self.live.enabled), cloning=False)
                return
        original_question = question
        mixed_chat = None
        if not planning and draft is None and not draft_operation:
            mixed = re.fullmatch(r"(.+?)[，,；;。\s]*?(?:然后|接着|再)\s*(陪我聊.*|随便聊.*)", question)
            if mixed and desktop_command(mixed[1]):
                question, mixed_chat = mixed.groups()
                screen = self.voice_screen_action(question)
        origin_actions = direct_origin_actions(question) if not planning else None
        spoken_action = None
        if self.voice_submission and not planning and draft is None and not draft_operation:
            spoken_action = direct_desktop_action(question)
            if not spoken_action and pending_app and time.monotonic() < pending_app[1]:
                kind, target = pending_app[0]
                answer = re.sub(r"[\s，,。！？!?]", "", question).rstrip(".")
                if kind == "clarify_open" and OPEN_CONFIRMATION.fullmatch(answer):
                    spoken_action = ("open", target)
                elif kind == "ask_app":
                    spoken_action = app_choice(question, target)
                if not spoken_action and answer in {"取消", "算了", "不要", "不用", "不打开", "不对", "不是"}:
                    self.manager_reply(question, "好，这次不开。", turn_id, route="desktop")
                    return
            if spoken_action and spoken_action[0] in {"clarify_open", "ask_app"}:
                self.local_app_question = spoken_action, time.monotonic() + 30
                self.manager_reply(question, app_question(spoken_action), turn_id, route="desktop")
                return
        explicit_open = desktop_command(question)
        if spoken_action and spoken_action[0] == "website":
            explicit_open = desktop_command(spoken_action[1])
        if self.voice_submission and not planning and draft is None and OPEN_STATUS.fullmatch(
                re.sub(r"[\s，,。！？!?]", "", question)):
            with self.store.db() as db:
                recent = db.execute("SELECT app FROM desktop_receipts WHERE session=? AND turn=? "
                                    "AND action IN ('open','open_login','open_installed')",
                                    (session, previous_turn)).fetchone()
            explicit_open = ("open_status", recent[0] if recent else "", "")
        if spoken_action and spoken_action[0] in {"open", "open_login"}:
            explicit_open = (*spoken_action, "")
        if (spoken_action and spoken_action[0] == "open_installed" and indexed_app(spoken_action[1])
                and spoken_action[1].casefold() not in self.store.get("launch_aliases", {})):
            explicit_open = (*spoken_action, "")
        if not planning and re.fullmatch(r"(?:请|帮我)?(?:再|重新)?(?:打开|启动|切回)(?:它|刚才那个(?:应用|网站)?)?[。！ ]*", question) and re.search(r"它|刚才那个|切回", question):
            with self.store.db() as db:
                previous = db.execute("""SELECT question,reply,route FROM turns WHERE project=? AND id<?
                    AND corrected=0 AND route IN ('desktop','origin','chat') ORDER BY id DESC LIMIT 8""",
                    (self.project.currentData() or "", turn_id)).fetchall()
            explicit_open = None
            for original, result, route in previous:
                if route == "chat":
                    continue
                if route != "desktop" or not result or not (result.startswith(("已请求打开", "网址已交给")) or result.endswith("已在前台。")):
                    break
                if re.search(r"(?:打开|启动|切回)(?:它|刚才那个(?:应用|网站)?)?[。！ ]*$", original):
                    continue
                prior = desktop_command(original)
                if prior and prior[0] == "open":
                    explicit_open = prior
                break
            if not explicit_open:
                self.manager_reply(question, "你想打开哪个应用或网站？", turn_id)
                return
        literal_target = explicit_open and explicit_open[0] == "open" and (
            explicit_open[1].lower() == "origin" or site_url(explicit_open[1]) or explicit_open[1].lower().endswith(".exe"))
        origin_request = not planning and not literal_target and bool(origin_actions or ORIGIN_INTENT.search(question))
        if (screen and screen[0] == "回复确认" and self.voice_submission
                and self.voice_timing.get("voice_metrics", {}).get("_verify") != "matched"):
            self.manager_reply(question, "这句没有通过本人声纹核验。可以在 Jarvis 聊天框输入「确认发送草稿」。",
                               turn_id, route="desktop")
            return
        native_file = screen and screen[0] in {"原生文件", "原生文件候选", "CAD目录", "CAD文件入口"}
        if not native_file and not draft_operation and explicit_open and (explicit_open[0] in {"open_login", "open_installed", "open_status"} or
                (explicit_open[0] == "open" and (explicit_open[2] or site_url(explicit_open[1])
                 or explicit_open[1].casefold() in {*APP_ALIASES, "github", "百度"}))):
            screen = None
            origin_request = False
        if screen:
            origin_request = False
        command = ("screen", *screen) if screen else explicit_open if not (planning or origin_request) else None
        if not planning and not command and origin_actions == [{"action": "list"}]:
            command = ("origin_sheets", question, "")
            origin_request = False
        if draft is not None and not (screen and screen[0] in {"回复确认", "草稿输入", "草稿重写", "草稿删字", "清空草稿",
                                                                  "关闭聊天", "取消改写", "联系人输入"}):
            command = ("dictate", draft_target, draft)
            origin_request = False
        route = "desktop" if command else "origin" if origin_request else "chat"
        trace = self.voice_timing.get("monitor") if self.voice_submission else None
        monitor.event(trace, f"route_{route}")
        logging.info("对话 #%s 路由 %s", turn_id, route)
        greeting = self.conversing and not planning and question.strip("。！？?！ ") in {"在吗", "你在吗", "你好"}
        with self.store.db() as db:
            db.execute("UPDATE turns SET route=?,used_voice_style=? WHERE id=?",
                       ("plan" if planning else "origin" if origin_request else "desktop" if command else "greeting" if greeting else "chat",
                        json.dumps(voice_style, ensure_ascii=False), turn_id))
        if (command or greeting) and not mixed_chat:
            spoken = self.voice_submission or self.conversing or self.voice.isChecked()
            cloning = cloning and (greeting or self.voice_submission and self.voice_route in PERSONAL_VOICE_ROUTES)
            speaker = ("OpenClaw" if self.voice_submission and self.voice_route == "openclaw"
                       else "javis" if spoken and cloning else "Jarvis")
            live = spoken and self.live and self.live.enabled
            revision = self.voice_revision
            def run_desktop(cancel):
                self.events.message.emit(f"\n你 · {question}\n")
                if greeting:
                    reply = "我在，你说。"
                else:
                    if spoken and command[0] not in ("open", "open_login", "open_installed", "open_status", "screen", "dictate", "origin_sheets") and not self.acknowledge_task(revision, cancel):
                        return
                    monitor.event(trace, "tool_begin")
                    try:
                        reply = self.run_desktop_step(command, cancel, trace, context=context)
                    finally:
                        monitor.event(trace, "tool_end")
                    if reply.startswith("找到多个目标，请指定完整名称、网址或路径："):
                        self.launch_choices = tuple(reply.split("：", 1)[1].split("、"))
                self.events.message.emit(f"{speaker} · {reply}\n")
                with self.store.db() as db:
                    db.execute("UPDATE turns SET reply=? WHERE id=?", (reply, turn_id))
                if spoken and not cancel.is_set():
                    speech = (self.duplex_spoken_receipt(("screen", command[1:]), reply)
                              if command and command[0] == "screen" else reply)
                    self.speak_task_result(speech, "自然", revision, cancel, live=bool(live), cloning=cloning)

            if self.worker(run_desktop, retry_text=question if spoken else "", cancellable=True,
                           status="正在操作" if command else "正在播报唤醒回应"):
                self.input.clear()
            return
        profile = chat_model
        if not profile and not origin_actions:
            self.append("\n请在「⋯ → 设置 → 模型」添加对话模型。\n")
            return
        path = self.project.currentData()
        scope = "项目" if planning else "通用"
        fallback = self.store.get("models", {}).get(self.store.get("fallback"))
        if profile == LOCAL_MODEL:
            fallback = None
        disclosure = profile["url"] if profile else ""
        allowed = self.store.get("approved_endpoints", [])
        if profile != LOCAL_MODEL and not origin_actions and disclosure not in allowed:
            self.showNormal()
            answer = QMessageBox.question(self, "发送给模型服务商",
                f"向 {disclosure} 发送本次消息、近期对话和相关习惯？"
                + (" 项目方案还会发送相关 Git 文件内容。" if planning else ""),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No)
            if answer != QMessageBox.StandardButton.Yes:
                return
            self.store.set("approved_endpoints", [*allowed, disclosure])
        voice_chat = self.voice_submission
        live_voice = self.live and self.live.enabled and (self.voice.isChecked() or voice_chat)
        revision = self.voice_revision
        speak_enabled = self.voice.isChecked() or voice_chat
        personal_chat = not planning and (not origin_request or mixed_chat is not None)
        cloning = cloning and personal_chat
        person_traits = self.person_style.get("traits", [])[:3] if cloning and profile == LOCAL_MODEL else []
        if person_traits:
            voice_style["person_traits"] = person_traits
            with self.store.db() as db:
                db.execute("UPDATE turns SET used_voice_style=? WHERE id=?",
                           (json.dumps(voice_style, ensure_ascii=False), turn_id))
        if profile == LOCAL_MODEL and personal_chat:
            approved_style = self.store.digital_style()
        elif personal_chat:
            approved_style = self.store.digital_style(traits_only=True)
        else:
            approved_style = {}
        speaker = "javis" if speak_enabled and cloning else "Jarvis"
        mood = reply_mood(mixed_chat or question)
        if not voice_chat:
            self.voice_timing = {"id": f"文字:{turn_id}", "accepted": time.monotonic(), "revision": revision,
                                 "monitor": monitor.start_round("desktop", "text", "device")}
        trace_id = self.voice_timing.get("id", str(revision)) if voice_chat else f"文字:{turn_id}"
        monitor_round = self.voice_timing.get("monitor")
        self.voice_timing["chat_turn"] = turn_id
        shorten = live_voice and voice_chat and cloning and not mixed_chat and re.fullmatch(
            r"(?:嗯[，, ]*)?(?:请)?(?:说)?(?:短一点|简短点|简短一点|说重点)[。！! ]*", question)
        brief_turn, brief_clips = self.brief_turn, self.brief_clips.copy() if shorten else {}

        def action(cancel):
            receipt = ""
            if mixed_chat:
                self.events.message.emit(f"\n你 · {original_question}\n")
                monitor.event(monitor_round, "tool_begin")
                try:
                    if origin_request:
                        receipt, _ = self.run_origin(profile, question, cancel, origin_actions, monitor_round)
                    else:
                        receipt = self.run_desktop_step(command, cancel, monitor_round, context=context)
                finally:
                    monitor.event(monitor_round, "tool_end")
                self.events.message.emit(f"Jarvis · {receipt}\n")
                with self.store.db() as db:
                    db.execute("UPDATE turns SET reply=? WHERE id=?", (receipt, turn_id))
                if speak_enabled and not cancel.is_set():
                    speech = self.cad_spoken_reply(receipt) if command and command[0] == "screen" and command[1].startswith("原生文件") else receipt
                    self.speak_task_result(speech, "自然", revision, cancel, live=bool(live_voice), cloning=False)
                if cancel.is_set() or revision != self.voice_revision:
                    return
            elif origin_request:
                self.events.message.emit(f"\n你 · {question}\n")
                if speak_enabled and not self.acknowledge_task(revision, cancel):
                    return
                reply, spoken_reply = self.run_origin(profile, question, cancel, origin_actions, monitor_round)
                with self.store.db() as db:
                    db.execute("UPDATE turns SET reply=? WHERE id=?", (reply, turn_id))
                self.events.message.emit(f"{speaker} · {reply}\n")
                if speak_enabled and spoken_reply and not cancel.is_set():
                    self.speak_task_result(spoken_reply, mood, revision, cancel, live=bool(live_voice), cloning=False)
                return
            self.events.message.emit(f"{speaker} · " if mixed_chat else f"\n你 · {question}\n{speaker} · ")
            with self.store.db() as db:
                history = recent_dialogue(db, path, turn_id)
            memories = [row for row in self.store.memories(scope) if row[2] == "explicit"][:5]
            if turn_id is not None:
                with self.store.db() as db:
                    db.execute("UPDATE turns SET used_memories=? WHERE id=?", (json.dumps(memories, ensure_ascii=False), turn_id))
            everyday = not planning and not path and scope != "项目"
            rules = (VOICE_PROMPT if everyday else PROMPT) + "\n当前场景 " + scope + "。当前表达风格 " + mood
            if self.desktop_session and re.search(r"窗口|刚才.*点|桌面|菜单|屏幕", question):
                rules += "\n" + Path(__file__).with_name("desktop_prompt.txt").read_text(encoding="utf-8")
                rules += "\n最近核对：" + self.desktop_session.get("last","暂无点击证据")
            rules += "\n紧接最近一轮理解指代：‘它’‘那然后呢’‘举个例子’‘短一点’默认延续上一件事。目标明确就直接接着答；换了话题就跟着换。操作回执只证明当时报告的结果，不代表你看到了实时屏幕。"
            if live_voice:
                rules += ("\n当前能力事实：常开语音在本机转写和核验声纹，所选克隆音色在本机合成；"
                          "当前对话服务只收到选取的文字上下文和偏好，不接收麦克风录音。"
                          "日常转写与习惯保存在本机 SQLite，克隆样本加密保存在当前配置的本机目录。"
                          "没有查看计时或错误记录时，不猜测延迟或费用来自录音上传、模型大小等具体原因。")
            if not everyday:
                rules += "\n项目顾问只读，能整理交接、复核本地证据和报告进度。项目修改交由用户选择的编码工具。"
            rules += "\n相关记忆（偏好资料）\n" + json.dumps(memories, ensure_ascii=False)
            with self.store.db() as db:
                forgotten = [row[0] for row in db.execute("SELECT topic FROM memory_blocks WHERE scope IN (?, '通用')", (scope,))]
            if forgotten:
                rules += "\n用户已删除以下主题的长期偏好，不得从历史对话重新归纳或引用，只按本轮明确要求处理：" + "、".join(forgotten)
            if mood == "温和":
                rules += "\n简短回应用户明确表达的感受，不猜测未说出的情绪原因。没有请求建议时，不主动安排练习或待办。"
            elif mood == "简洁":
                rules += "\n第一句直接给结论。"
            if voice_chat:
                rules += (
                    "\n这是实时语音对话。按用户本轮主要使用的语言口语化回答，保留英文术语。默认一两句，首句直接给有效内容。省去单独的‘好’‘可以’和占位应声。用完整短句和自然标点，让播报按意思停顿。"
                    "先辨认这一句话的全部要求，逐项处理。第一句给第一个有用结果，以句号收尾。后续短句处理剩余要求，不用空泛应声。"
                    "语音转写可能缺标点或有同音字。结合上下文理解，"
                    "只有听错会改变答案时，才简短确认那个词。"
                )
            if cloning and speak_enabled:
                rules += "\n播报时用自然的完整话轮。该停顿就用逗号或句号，真正问对方时用问号。不为了分段加一句客套，不用连续感叹号。"
            rules += approved_style_prompt(approved_style)
            if person_traits:
                rules += ("\n当前人物的已确认措辞和句式为 " + json.dumps(person_traits, ensure_ascii=False)
                          + "。只用来调整表达。遵从用户本轮要求和做事偏好。保持 Jarvis 身份，勿虚构该人物经历或意见。")
            messages = [{"role": "system", "content": rules}]
            for old_question, old_reply in reversed(history):
                messages.extend([{"role": "user", "content": old_question},
                                 {"role": "assistant", "content": old_reply}])
            task = mixed_chat or question
            messages.append({"role": "user", "content": task})
            if shorten and history:
                # 只允许复用紧邻的同项目聊天，且摘要必须比原回答短。
                with self.store.db() as db:
                    previous = db.execute("SELECT id,route,reply,corrected FROM turns WHERE project=? AND id<? ORDER BY id DESC LIMIT 1",
                                          (path or "", turn_id)).fetchone()
                clips = [line for line in brief_clips if previous and previous[0] == brief_turn
                         and previous[1] == "chat" and not previous[3] and line in previous[2]
                         and len(line) < len(previous[2].strip())]
                # 改口指向上轮；不要让更早的话题或普通聊天的语气指令干扰选句。
                messages = [{"role": "system", "content": "把已有回答说短一点，保留关键限定，使用相同语言。"},
                            {"role": "user", "content": json.dumps({"原问题": history[0][0], "原回答": history[0][1],
                                                                   "本次要求": question}, ensure_ascii=False)}]
                if clips:
                    # 只有上轮自己明确标成结论的完整句才可跳过模型；条件与转折仍由模型概括。
                    previous_reply = previous[2].strip()
                    if not re.search(r"但|然而|除非|不过|只有|前提|例外|如果|否则|注意|条件", previous_reply):
                        for line in clips:
                            if (re.match(r"^(?:一句话|简而言之|简单说|结论是|最重要的是)[，：,: ]*", line)
                                    and (previous_reply.startswith(line) or previous_reply.endswith(line))):
                                if cancel.is_set() or revision != self.voice_revision:
                                    return
                                with self.store.db() as db:
                                    db.execute("UPDATE turns SET reply=? WHERE id=?", (line, turn_id))
                                self.events.message.emit(line)
                                self.events.live_audio.emit(revision, brief_clips[line], True, "回答", line)
                                logging.info("语音轮次 %s 直接播出上轮标明的结论", trace_id)
                                return
                    messages[0]["content"] += ("先从这些原句里选一句能独立回答的。选中时只输出 @ 和序号，不要改写或加标点。"
                                               "没有合适的句子时直接写一句新回答，不能漏掉必要条件。候选句："
                                               + json.dumps(dict(enumerate(clips, 1)), ensure_ascii=False))
            else:
                clips = []
            parts = []
            speech_queue = None
            if speak_enabled:
                import queue
                speech_queue = queue.Queue()

                def read_sentences():
                    for sentence in iter(speech_queue.get, None):
                        if not cancel.is_set() and revision == self.voice_revision:
                            line = sentence.strip()
                            if line in clips:
                                logging.info("语音轮次 %s 精简回复复用上轮本人音频", trace_id)
                                self.events.live_audio.emit(revision, brief_clips[line], True, "回答", line)
                            else:
                                self.render_live(sentence, mood, revision, cancel, live=bool(live_voice), cloning=cloning,
                                                 kind="回答" if personal_chat else "办事结果")

                threading.Thread(target=read_sentences, daemon=True).start()
            sentence = ""
            first_spoken_phrase = True

            def stream(selected):
                nonlocal sentence, first_spoken_phrase
                started = time.monotonic()
                selection = ""
                with client(selected) as api:
                    options = fast_options(selected) if voice_chat else {}
                    monitor.event(monitor_round, "model_request")
                    with api.chat.completions.create(
                        model=selected["model"], messages=messages, stream=True, **options
                    ) as result:
                        for piece in completion_text(result, selected, cancel):
                            if cancel.is_set():
                                return
                            if clips and not parts and (selection or piece.lstrip().startswith("@")):
                                selection += piece
                                continue
                            if not parts:
                                monitor.event(monitor_round, "model_first_text")
                                first_ms = (time.monotonic() - started) * 1000
                                monitor.timing(monitor_round, "model_ms", first_ms)
                                if live_voice:
                                    logging.info("语音轮次 %s 模型首字 %.0f ms", trace_id, first_ms)
                            parts.append(piece)
                            self.events.message.emit(piece)
                            if speech_queue is not None:
                                sentence += piece
                                while True:
                                    end = spoken_phrase_end(sentence, first_spoken_phrase, cloning)
                                    if not end:
                                        break
                                    if first_spoken_phrase:
                                        monitor.event(monitor_round, "tts_submit")
                                        logging.info("语音轮次 %s 首句提交合成 %.0f ms，%s 字", trace_id,
                                                     (time.monotonic() - started) * 1000, end)
                                    speech_queue.put(sentence[:end])
                                    sentence = sentence[end:]
                                    first_spoken_phrase = False
                        if selection and not cancel.is_set():
                            index = re.fullmatch(r"\s*@(\d{1,2})[。.!！]?\s*", selection)
                            if index and 1 <= int(index[1]) <= len(clips):
                                line = clips[int(index[1]) - 1]
                                parts.append(line)
                                self.events.message.emit(line)
                                speech_queue.put(line)
                            else:
                                # 模型没有按约定选择，就按正常摘要请求重答一次。
                                clips.clear()
                                messages[0]["content"] = rules + "\n请用一句短句概括上一轮回答。"
                                stream(selected)

            try:
                stream(profile)
            except Exception:
                monitor.event(monitor_round, "model_error")
                if planning or path or parts or not fallback or fallback == profile or cancel.is_set():
                    raise
                self.events.message.emit("\n主模型不可用，正在使用已授权的备用模型。\n")
                stream(fallback)
            finally:
                monitor.event(monitor_round, "model_done")
                if cancel.is_set() and parts:
                    with self.store.db() as db:
                        db.execute("UPDATE turns SET reply=? WHERE id=? AND corrected=0",
                                   ((receipt + "\n" if receipt else "") + "".join(parts) + "（回答被打断）", turn_id))
                if speech_queue is not None:
                    if sentence.strip():
                        if first_spoken_phrase:
                            monitor.event(monitor_round, "tts_submit")
                        speech_queue.put(sentence)
                    speech_queue.put(None)
            if cancel.is_set():
                return
            if not parts:
                raise RuntimeError("模型返回空回复")
            reply = (receipt + "\n" if receipt else "") + "".join(parts)
            with self.store.db() as db:
                db.execute("UPDATE turns SET reply=? WHERE id=?", (reply, turn_id))
            if speak_enabled and speech_queue is None:
                self.render_live(reply, mood, revision, cancel, live=False, cloning=cloning)

        if self.listening:
            if self.wake_idle:
                self.queued = lambda: self.chat(planning)
                self.cancel.set()
                return
            self.append("\n请先结束录音，等文字识别完成。\n")
            return
        if self.worker(action, retry_text=question if voice_chat and not mixed_chat else "", cancellable=True,
                       replaceable=bool(live_voice and not (origin_request or planning or mixed_chat)),
                       status="正在操作" if origin_request else "已听到 · 正在等模型回复" if voice_chat else "正在回答"):
            self.input.clear()

    def set_noise_reduction(self, enabled):
        self.noise_reduction_enabled = enabled
        self.store.set("speech_noise_reduction", enabled)
        if self.clone_enabled:
            self.start_clone_warmup()
        elif self.live and self.live.enabled:
            self.start_voice_warmup()

    def start_clone_warmup(self):
        engine = self.clone_engine
        if engine is None or (self.clone_warmup_thread and self.clone_warmup_thread.is_alive()):
            return
        cache = self.clone_short_audio
        person_id, digest = self.voice_person, self.voice_sample_digest
        fixed_lines = self.fixed_clone_lines

        def warm():
            try:
                started = time.monotonic()
                was_ready = engine.ready
                noise = self.noise_reduction_enabled
                for sentence, audio in fixed_lines.copy().items():
                    if engine is not self.clone_engine:
                        return
                    if (sentence, noise) not in cache:
                        cache[sentence, noise] = prepare_clone_playback(audio, sentence, noise_reduction=noise)
                if not engine.prepare():
                    return
                logging.info("克隆音色已准备 %.0f ms", (time.monotonic() - started) * 1000)
                def foreground_needs_engine():
                    return self.busy or self.clone_rendering or engine is not self.clone_engine

                if not was_ready and all((line, noise) in cache for line in SHORT_VOICE_LINES):
                    # 有持久化短句时 prepare 只加载模型，还没跑过一次真实的语音推理。
                    if engine.wav("明白。", "自然", cancelled=foreground_needs_engine, timeout=CLONE_WARMUP_TIMEOUT):
                        logging.info("克隆音色首轮推理已预热")
                for sentence in SHORT_VOICE_LINES:
                    if foreground_needs_engine():
                        break
                    noise = self.noise_reduction_enabled
                    key = (sentence, noise)
                    if key not in cache:
                        started = time.monotonic()
                        audio = engine.wav(sentence, "自然", cancelled=foreground_needs_engine,
                                           timeout=CLONE_WARMUP_TIMEOUT)
                        if audio:
                            cache[key] = prepare_clone_playback(audio, sentence, noise_reduction=noise)
                            if digest and engine is self.clone_engine:
                                fixed_lines[sentence] = audio
                                self.store.save_voice_person_cache(person_id, digest, fixed_lines.copy())
                            logging.info("克隆短句已缓存 %.0f ms", (time.monotonic() - started) * 1000)
            except (RuntimeError, OSError, ValueError):
                logging.warning("本机克隆音色预热失败", exc_info=True)

        self.clone_warmup_thread = threading.Thread(target=warm, daemon=True)
        self.clone_warmup_thread.start()

    def start_voice_warmup(self):
        if self.clone_enabled:
            self.start_clone_warmup()
        if self.voice_warmup_thread and self.voice_warmup_thread.is_alive():
            return
        if all((sentence, self.noise_reduction_enabled) in self.local_short_audio
               for sentence in (TASK_ACK, CAD_PROGRESS, "我在，你说。", mic_greeting())):
            return
        self.voice_warmup_thread = threading.Thread(target=self.warm_live_speech, daemon=True)
        self.voice_warmup_thread.start()

    def warm_live_speech(self):
        try:
            from voice import prepare_speech_wav

            with self.live_speech_lock:
                noise = self.noise_reduction_enabled
                for sentence in (*SHORT_VOICE_LINES, CAD_PROGRESS):
                    key = (sentence, noise)
                    if key not in self.local_short_audio:
                        content = self.synthesize_live(sentence, "自然")
                        if content:
                            self.local_short_audio[key] = prepare_speech_wav(content, noise_reduction=noise)
        except Exception:
            logging.warning("语音预加载失败", exc_info=True)

    def synthesize_live(self, sentence, mood, *, cancelled=None):
        from voice import speech_wav

        return speech_wav(sentence, mood, cancelled=cancelled)

    def speak_task_result(self, text, mood, revision, cancel, *, live, cloning):
        if cloning:
            threading.Thread(target=self.render_live, args=(text, mood, revision, cancel),
                             kwargs={"live": live, "cloning": True}, daemon=True).start()
        else:
            self.render_live(text, mood, revision, cancel, live=live, cloning=False, kind="办事结果")

    def speak_detached(self, text, mood, revision, cancel, *, live, cloning, split=False):
        # 主线程入口专用：在后台按顺序合成，沿用短句切分和轮次取消。
        def render():
            remaining = text
            first = True
            while remaining.strip() and not cancel.is_set() and revision == self.voice_revision:
                end = (spoken_phrase_end(remaining, first, cloning) if split else 0) or len(remaining)
                phrase, remaining = remaining[:end], remaining[end:]
                if not self.render_live(phrase, mood, revision, cancel, live=live, cloning=cloning,
                                        kind="回答" if cloning else "办事结果"):
                    return
                first = False

        threading.Thread(target=render, daemon=True).start()

    def render_cloned(self, sentence, mood, revision, cancelled, live):
        if revision == self.clone_failed_revision:
            return False
        trace = self.voice_timing.get("monitor") if self.voice_timing.get("revision") == revision else None
        engine = self.clone_engine
        noise = self.noise_reduction_enabled
        style = dict(self.speech_styles.get(revision, {}))
        pace = 1.0
        if "pace_factor" in style:
            pace = min(1.1, max(.9, style["pace_factor"]))
        elif self.voice_person == "owner" and engine and style.get("pace") and engine.reference_pace:
            pace = min(1.1, max(.9, style["pace"] / engine.reference_pace))
        content = self.clone_short_audio.get((sentence, noise)) if mood == "自然" else None
        started = time.monotonic()
        if not content:
            self.events.clone_state.emit(revision, "working")
            try:
                if engine is None:
                    raise RuntimeError("本机克隆音色正在准备")
                if self.clone_streaming and live:
                    state = {}
                    first = True
                    def emit_chunk(chunk, final):
                        nonlocal first
                        if cancelled():
                            return
                        audio = prepare_clone_chunk(chunk, state, final=final, text=sentence, noise_reduction=noise)
                        if audio:
                            if first:
                                monitor.timing(trace, "tts_ms", (time.monotonic() - started) * 1000)
                                logging.info("语音轮次 %s 克隆首块 %.0f ms", self.voice_timing.get("id", revision),
                                             (time.monotonic() - started) * 1000)
                                first = False
                            self.events.live_audio.emit(revision, audio, live, "回答", sentence)
                    engine.wav(sentence, mood, cancelled, on_chunk=emit_chunk)
                    if first and not cancelled():
                        raise RuntimeError("克隆音色未生成音频")
                    return not cancelled()
                content = engine.wav(sentence, mood, cancelled, pace=pace)
                if cancelled():
                    return False
                if not content:
                    raise RuntimeError("克隆音色未生成音频")
                content = prepare_clone_playback(content, sentence, noise_reduction=noise,
                                                 pause_ms=style.get("pause_ms"))
                if pace != 1.0 or style.get("pause_ms") or style.get("pace_source"):
                    logging.info("语音轮次 %s 沿用本人音色，语速系数 %.2f，习惯停顿 %s ms",
                                 self.voice_timing.get("id", revision), pace, style.get("pause_ms", "沿用"))
            except (OSError, ValueError, RuntimeError) as error:
                if not cancelled():
                    self.clone_failed_revision = revision
                    logging.warning("克隆语音本轮中止（%s）", type(error).__name__)
                    self.events.clone_state.emit(revision, "failed")
                return False
            finally:
                if not cancelled():
                    self.events.clone_state.emit(revision, "finished")
        if cancelled():
            return False
        monitor.timing(trace, "tts_ms", (time.monotonic() - started) * 1000)
        logging.info("语音轮次 %s 克隆语音合成 %.0f ms", self.voice_timing.get("id", revision), (time.monotonic() - started) * 1000)
        self.events.live_audio.emit(revision, content, live, "回答", sentence)
        return True

    def render_live(self, sentence, mood, revision, cancel, *, live=True, cloning, kind="回答"):
        from voice import prepare_speech_wav

        trace = self.voice_timing.get("monitor") if self.voice_timing.get("revision") == revision else None
        def cancelled():
            return cancel.is_set() or revision != self.voice_revision

        if (live and self.personal_text_only and kind == "回答") or cancelled() or not any(ch.isalnum() for ch in sentence):
            return
        if cloning:
            return self.render_cloned(sentence, mood, revision, cancelled, live)
        try:
            with self.live_speech_lock:
                if cancelled():
                    return
                started = time.monotonic()
                key = (sentence, self.noise_reduction_enabled)
                if mood == "自然" and key in self.local_short_audio:
                    content = self.local_short_audio[key]
                else:
                    content = self.synthesize_live(sentence, mood, cancelled=cancelled)
                    if cancelled():
                        return
                    if not content:
                        logging.warning("v101 未生成可播报音频，已跳过该片段")
                        return
                    content = prepare_speech_wav(content, noise_reduction=key[1])
                logging.info("语音合成 %.0f ms", (time.monotonic() - started) * 1000)
                if kind in {"回答", "办事结果"}:
                    monitor.timing(trace, "tts_ms", (time.monotonic() - started) * 1000)
        except Exception:
            logging.exception("本机 v101 播报失败")
            if not cancelled():
                self.events.mic.emit("播报失败")
                if self.speech_failure_revision != revision:
                    self.speech_failure_revision = revision
                    self.events.message.emit("\n语音合成失败，本轮仅保留文字。\n")
            return
        if not cancelled():
            self.events.live_audio.emit(revision, content, live, kind, sentence)
            return True
        return False

    def acknowledge_task(self, revision, cancel):
        if cancel.is_set() or revision != self.voice_revision:
            return False
        self.events.message.emit(f"Jarvis · {TASK_ACK}\n")
        live = bool(self.live and self.live.enabled)
        if content := self.local_short_audio.get((TASK_ACK, self.noise_reduction_enabled)):
            self.events.live_audio.emit(revision, content, live, "操作确认", TASK_ACK)
        return True

    def run_stock_lookup(self, command, session, cancel):
        previous = self.stock_selections.get(session)
        reply, selected = stock_reply(command, previous, cancel)
        if not cancel.is_set():
            self.stock_selections[session] = selected
        return reply

    def current_desktop_work(self):
        if work := self.desktop_work:
            _, target, cancel = work
            return (f"正在停止「{target}」，已发出的动作仍需核对。" if cancel.is_set()
                    else f"正在处理「{target}」，还没有最终结果。")
        return monitor.desktop_work_status(self.store)

    def stop_desktop_work(self, *, voice_only=False):
        self.reply_preview = None
        self.desktop_session.pop("draft_prompt", None)
        self.desktop_session.pop("cad_choices", None)
        if work := self.desktop_work:
            context, target, cancel = work
            if not voice_only or context[2] != "text":
                cancel.set()
                return f"已停止继续执行「{target}」。已发给软件的动作请看实际结果。"
        return "现在没有在执行的桌面操作。"

    def run_desktop_step(self, command, cancel, trace=None, *, context=None):
        action, target, browser = command
        tracked = (context and action in {"open", "open_login", "open_installed"}
                   and not browser and (action != "open" or not site_url(target)))
        stage, result = "recognized", "unverified"

        def observe(new_stage, new_result):
            nonlocal stage, result
            stage = new_stage or stage
            result = new_result

        if not self.desktop_step_lock.acquire(blocking=False):
            if tracked:
                monitor.record_desktop(self.store, context, desktop_receipt_app(target), action, stage, "busy")
            return "上一条桌面操作还在执行，请稍后再试。"
        owned = None
        reply = "操作结果尚待核对。"
        work_cancel = cancel
        try:
            if cancel.is_set():
                observe(None, "cancelled")
                return "已取消，未发送桌面操作。"
            if context and action != "open_status":
                target_name = {"origin_sheets": "Origin 工作表", "dictate": "在当前输入框写草稿",
                               "send_draft": "发送已确认的草稿"}.get(action, "")
                if action == "screen" and target == "原生文件":
                    target_name = f"{browser[0]} 打开 {Path(browser[1]).name}"
                elif action == "screen":
                    target_name = {"回复预览": "准备消息草稿", "回复确认": "发送已确认的草稿",
                                   "原生文件候选": "打开选定的 CAD 文件"}.get(target, f"桌面{target}")
                target_name = (target_name or f"桌面操作 {target}")[:150]
                if (prior := monitor.claim_desktop_work(self.store, context, target_name)) is not None:
                    return prior
                # 停播与执行分开。要求明确停止，才撤销已经开始等待的 CAD 或应用启动。
                continues = action in {"open", "open_installed", "origin_sheets"} or (
                    action == "screen" and target in {"原生文件", "原生文件候选"})
                work_cancel = threading.Event() if continues else cancel
                owned = self.desktop_work = (context, target_name, work_cancel)
                if cancel.is_set():
                    work_cancel.set()
            import pythoncom
            pythoncom.CoInitialize()
            try:
                reply = self._run_desktop_step(command, work_cancel, trace, observe if tracked else None,
                                               context=context, response_cancel=cancel)
                return reply
            finally:
                pythoncom.CoUninitialize()
        finally:
            try:
                if owned:
                    receipt = reply.splitlines()[0] if action == "screen" and target == "回复预览" and reply else reply
                    monitor.finish_desktop_work(self.store, context, receipt, cancelled=work_cancel.is_set())
            finally:
                if owned:
                    self.desktop_work = None
                self.desktop_step_lock.release()
            if tracked and result != "website":
                monitor.record_desktop(self.store, context, desktop_receipt_app(target), action, stage, result)

    @staticmethod
    def cad_spoken_reply(reply):
        if reply.startswith("找到多个文件"):
            return "找到多个文件，请从面板选一个。"
        if reply.startswith("已打开文件") and len(reply) > 34:
            return "文件已打开，详情在面板。"
        return reply.splitlines()[0][:100] if reply else "操作结果在面板。"

    def play_cad_progress(self, cancel, finished, revision):
        if cancel.is_set() or finished.is_set() or revision != self.voice_revision:
            return
        if self.duplex:
            return
        if not self.live or not self.live.enabled:
            return
        if content := self.local_short_audio.get((CAD_PROGRESS, self.noise_reduction_enabled)):
            self.play_live_audio(revision, content, True, "操作确认", CAD_PROGRESS)

    def run_cad_file(self, action, target, cancel, context, response_cancel=None):
        from cad_files import find_cad_files
        from pywinauto import Desktop
        from screen_steps import bind_app, bring_forward, dialog_address, dialog_folder, owned_open_dialog, screen_step

        state = self.desktop_session
        pending = state.pop("cad_choices", None)
        if action == "原生文件候选":
            if not pending or time.monotonic() - pending[4] > 45:
                return "文件候选已过期，请重新说文件名。"
            app, name, old_roots, old_paths, _ = pending
        else:
            app, name = target

        pids, windows = app_windows(app)
        hwnd = windows[0][0] if len(pids) == len(windows) == 1 else None
        dialog = owned_open_dialog(hwnd) if hwnd else None
        current = dialog_folder(dialog_address(Desktop(backend="uia").window(handle=dialog).wrapper_object())) if dialog else (
            state.get("cad_directory") if state.get("app") == app else None)
        roots = ((current, False), (self.selected_project_path, True))
        if pending and action == "原生文件候选" and old_roots != roots:
            return "搜索目录已变，请重新说文件名。"
        try:
            paths = find_cad_files(app, name, roots, cancel)
        except (ValueError, InterruptedError) as error:
            return str(error)
        if not paths:
            return f"没在授权目录找到「{name}」。可以提供完整路径。"
        if action == "原生文件候选":
            if paths != old_paths:
                return "文件列表已变，请重新说文件名。"
            if target > min(len(paths), 9):
                state["cad_choices"] = pending
                return "这个编号不在当前文件候选中。"
            path = paths[target - 1]
        elif len(paths) > 1:
            state["cad_choices"] = (app, name, roots, paths, time.monotonic())
            return "找到多个文件，请选：\n" + "\n".join(
                f"{index}. {path.name} · {path.parent}" for index, path in enumerate(paths[:9], 1))
        else:
            path = paths[0]

        if cancel.is_set():
            return "已取消，未发送打开请求。"
        process = self.origin if app == "Origin" else self.solidworks
        request = {"action": "open", "path": str(path), "safe_only": True}
        if process.pending:
            previous = process.pending
            result = process.receive(timeout=0)
            if result is None:
                return f"{app} 上一次打开还在等待核对。"
            if previous == request:
                return result
            self.events.message.emit(f"\n上一步结果 · {result}\n")
        if len(pids) > 1 or len(windows) > 1:
            return f"发现多个 {app} 窗口或进程，请保留目标实例后重试。"

        self.events.operation.emit(cancel, f"正在打开 {path.name}")
        finished = threading.Event()
        timer = None
        if context and context[2] in {"local_voice", "duplex"}:
            timer = threading.Timer(.9, self.events.cad_progress.emit,
                                    (response_cancel or cancel, finished, self.voice_revision))
            timer.daemon = True
            timer.start()
        try:
            if not hwnd:
                open_desktop_app(app, state, cancel, lambda status: self.events.operation.emit(cancel, status))
                pids, windows = app_windows(app)
                if len(pids) != 1 or len(windows) != 1:
                    return f"{app} 主窗口尚未就绪，请稍后再打开文件。"
                hwnd = windows[0][0]
            if cancel.is_set():
                return "已取消，未发送打开请求。"

            import win32gui
            dialog = owned_open_dialog(hwnd)
            if state.get("app") != app:
                bind_app(state, app)
            state["root"] = hwnd

            def progress(status):
                self.events.operation.emit(cancel, status)

            if app == "SolidWorks":
                from pywintypes import com_error
                from win32com.client import GetActiveObject

                try:
                    GetActiveObject("SldWorks.Application")
                except com_error as error:
                    if error.hresult & 0xffffffff != 0x800401e3:
                        return "SolidWorks 自动化接口暂未就绪，请核对当前窗口。"
                    # 没有已注册的自动化对象，先切回本轮核对过的同一个 SW 窗口。
                    if cancel.is_set() or not bring_forward(dialog or hwnd):
                        return "请把刚才的 SolidWorks 窗口放到前台，再说一次文件名。"
                    if not dialog:
                        opened = screen_step(state, "点击", "打开", cancel, progress)
                        if not state.get("dialog"):
                            return opened
                    return screen_step(state, "文件", str(path), cancel, progress)
                if dialog:
                    if cancel.is_set() or not bring_forward(dialog):
                        return "请切回 SolidWorks 的文件选择框后再试。"
                    closed = screen_step(state, "关闭文件选择", dialog, cancel, progress)
                    if closed != "文件选择框已关闭。":
                        return closed
            elif dialog:
                if not current or path.parent != Path(current).resolve():
                    moved = screen_step(state, "目录", str(path.parent), cancel, progress)
                    if not moved.startswith("已进入："):
                        return moved
                return screen_step(state, "可见文件", path.name, cancel, progress)
            popup = ctypes.windll.user32.GetLastActivePopup(hwnd)
            if not win32gui.IsWindowEnabled(hwnd) or (popup != hwnd and win32gui.IsWindowVisible(popup)
                                                       and win32gui.GetClassName(popup) == "#32770"):
                return f"{app} 正在等待弹窗处理，请先核对窗口。"
            # 路径已经唯一核对，工作进程检查打开文档是否确实来自该路径。
            return process.call(request, cancel)
        finally:
            finished.set()
            if timer:
                timer.cancel()

    def preview_message_reply(self, target, cancel):
        import win32gui
        from screen_steps import focused_draft, insert_draft, select_contact, verified_composer

        self.reply_preview = None
        app, recipient, content = target
        body = content.strip()
        if len(body) > 400 or any(not char.isprintable() for char in body):
            return "请提供 400 字以内的单行回复。"
        if cancel.is_set():
            return "已取消准备草稿。"
        selection = select_contact(self.desktop_session, app, recipient, cancel)
        if cancel.is_set() or not selection.endswith("加上正文。"):
            return selection
        hwnd = win32gui.GetForegroundWindow()
        found = focused_draft(hwnd)
        if not found or not found[0][3] or found[0][3][0].casefold() != recipient.casefold():
            return "未核对到指定联系人的输入框，草稿保存在面板预览。\n" + body
        identity = self.desktop_session["chat_target"] = self.draft_target = found[0]
        if not body:
            self.desktop_session["draft_prompt_mode"] = "input"
            self.desktop_session["draft_prompt"] = time.monotonic() + 60
            return f"已打开「{recipient}」的会话。你想写什么？"
        self.desktop_session.pop("draft_prompt", None)
        _, existing = verified_composer(identity)
        if existing != "":
            return "输入框已有草稿或暂时无法读取，先把这条草稿留在面板。\n" + body
        receipt = insert_draft(identity, body, cancel)
        if not cancel.is_set() and verified_composer(identity)[1] == body:
            self.reply_preview = (app, recipient, identity, body, time.monotonic())
            return (f"已核对草稿，收件人「{recipient}」。\n{body}\n"
                    "核对后说「确认发送草稿」，也可以在 Jarvis 聊天框输入这句。")
        return f"{receipt}\n回复预览：{body}"

    def confirm_message_reply(self, cancel, context):
        import win32gui
        import win32process
        from desktop import bring_forward
        from screen_steps import send_previewed_reply

        if not context or context[2] not in {"text", "local_voice", "duplex"}:
            return "请检查草稿，再明确说「确认发送草稿」。"
        preview, self.reply_preview = self.reply_preview, None
        self.desktop_session.pop("draft_prompt", None)
        if preview is None or time.monotonic() - preview[4] > 120:
            return "没有有效的待确认草稿。"
        _, _, identity, content, _ = preview
        hwnd = identity[0]
        current = win32gui.GetForegroundWindow()
        if cancel.is_set() or not current:
            return "发送已取消。"
        if current != hwnd and (win32process.GetWindowThreadProcessId(current)[1] != os.getpid()
                                or not bring_forward(hwnd)):
            return "窗口已变化，发送已停止。"
        return send_previewed_reply(identity, content, cancel)

    def edit_chat_draft(self, operation, text, cancel, target=None):
        import win32gui
        import win32process
        from desktop import bring_forward
        from screen_steps import close_chat, insert_draft, verified_composer

        state = self.desktop_session
        if operation == "取消改写":
            state.pop("draft_prompt", None)
            return "已取消改写，草稿保持原样。"
        identity = target or state.get("chat_target") or self.draft_target
        if not identity or not identity[3]:
            if operation == "dictate":
                return insert_draft(target, text, cancel)
            if operation == "草稿输入":
                state["chat_target_prompt"] = time.monotonic() + 60
                return "你要打开哪一个聊天？请说联系人网名或左列第几行。"
            return "请先打开要操作的 QQ 或微信会话。"
        hwnd = identity[0]
        current = win32gui.GetForegroundWindow()
        if cancel.is_set() or not current:
            return "本轮已取消。"
        if current != hwnd and (win32process.GetWindowThreadProcessId(current)[1] != os.getpid()
                                or not bring_forward(hwnd)):
            return "窗口已变，请切回刚才的聊天会话。"
        if operation == "关闭聊天":
            state.pop("draft_prompt", None)
            result = close_chat(identity, cancel)
            if result.startswith("已关闭"):
                state.pop("chat_target", None)
                self.draft_target = self.spoken_draft_target = self.reply_preview = None
            return result
        editor, before = verified_composer(identity)
        if editor is None:
            return "刚才的会话或输入框已变化，请重新选中。"
        if operation in {"草稿输入", "草稿重写"} and not text:
            state["chat_target"] = identity
            state["draft_prompt"] = time.monotonic() + 60
            state["draft_prompt_mode"] = "input" if operation == "草稿输入" else "rewrite"
            if operation == "草稿输入":
                return "当前会话已打开。你想写什么？直接说正文。"
            return "想改成什么？直接说新内容，我来替换这条草稿。"
        state.pop("draft_prompt", None)
        if operation == "清空草稿":
            if not before:
                self.reply_preview = None
                return "当前草稿已经是空的。"
            if cancel.is_set():
                return "已取消清空草稿。"
            self.reply_preview = None
            return insert_draft(identity, "", cancel, replace=before)
        if operation == "草稿删字":
            fragment = text if text in before else text.replace("逗号", "，")
            if not fragment or before.count(fragment) != 1:
                return "没有在草稿中唯一找到这段字，请说清要删的内容。"
            text = before.replace(fragment, "", 1).strip()
            if not text:
                return "改完会清空整条草稿，请提供要保留的内容或自行清空。"
        prior, self.reply_preview = self.reply_preview, None
        replace = before if operation in {"草稿重写", "草稿删字"} and before else None
        result = insert_draft(identity, text, cancel, replace=replace)
        if cancel.is_set() or not result.startswith("已核对输入"):
            return result
        _, after = verified_composer(identity)
        state["chat_target"] = self.draft_target = identity
        if after and (replace is not None or not before or (prior and prior[2:4] == (identity, before))):
            self.reply_preview = (identity[2], identity[3][0], identity, after, time.monotonic())
            return f"已填好「{identity[3][0]}」的草稿。可以继续改，或说「确认发送草稿」。"
        return result

    def _run_desktop_step(self, command, cancel, trace, observe=None, *, context=None, response_cancel=None):
        action = command[0]
        if action == "origin_sheets":
            from duplex_desktop import origin_windows
            origins, windows = origin_windows()
            if len(origins) != 1 or len(windows) != 1:
                return ("检测到多个 Origin 实例，请保留目标工程后再查询。" if len(origins) > 1 else
                        "请先在电脑上打开要查询的 Origin 工程。")
            if self.desktop_session.get("app") != "Origin":
                from screen_steps import bind_app
                bind_app(self.desktop_session, "Origin")
            self.desktop_session["root"] = windows[0]
            if self.origin.pending:
                self.origin.receive(timeout=0)
            return self.origin.call({"action": "list"}, cancel)
        from screen_steps import bind_app, screen_step, visible_contacts
        if action == "dictate":
            self.events.operation.emit(cancel, "正在核对输入框")
            return self.edit_chat_draft("dictate", command[2], cancel, target=command[1])
        progress = "正在观察当前窗口" if action == "screen" else f"第 1/1 步 · {DESKTOP_STEPS[action]}"
        self.events.operation.emit(cancel, progress)
        for attempt in range(2):
            if cancel.is_set():
                if observe:
                    observe(None, "cancelled")
                return "已取消，未发送桌面操作。"
            try:
                if action == "open_status":
                    name = APP_ALIASES.get(command[1].casefold())
                    if not name:
                        return "请说出要核对的应用名。"
                    pids, windows = app_windows(name)
                    if windows:
                        import win32gui
                        from desktop import cad_popup

                        if name in {"Origin", "SolidWorks"} and len(windows) == 1:
                            hwnd = windows[0][0]
                            if not win32gui.IsWindowEnabled(hwnd):
                                popup = cad_popup(hwnd)
                                title = win32gui.GetWindowText(popup).strip() if popup else ""
                                hint = f"「{title}」" if title else "一个弹窗"
                                return f"{name} 已运行，主窗口在等待{hint}。"
                        return f"{name} 已打开，主窗口可用。"
                    if pids:
                        return f"{name} 启动进程已出现，正在等主窗口。"
                    return f"还未看到 {name} 的运行进程。"
                if action == "screen":
                    if command[1] == "CAD文件入口":
                        name = command[2]
                        report = lambda status: self.events.operation.emit(cancel, status)
                        opened = open_desktop_app(name, self.desktop_session, cancel, report)
                        if self.desktop_session.get("dialog"):
                            return opened
                        if opened != name + "已在前台。" or cancel.is_set():
                            return opened
                        return screen_step(self.desktop_session, "点击", "打开", cancel, report)
                    if command[1] == "回复预览":
                        return self.preview_message_reply(command[2], cancel)
                    if command[1] == "回复确认":
                        return self.confirm_message_reply(cancel, context)
                    if command[1] in {"草稿输入", "草稿重写", "草稿删字", "清空草稿", "关闭聊天", "取消改写"}:
                        return self.edit_chat_draft(command[1], command[2], cancel)
                    if command[1] in {"原生文件", "原生文件候选"}:
                        return self.run_cad_file(command[1], command[2], cancel, context, response_cancel)
                    choices = self.desktop_session.get("window_choices", ())
                    if (choices and command[1] == "点击"
                            and (pick := re.fullmatch(r"(?:选)?第([一二三四五六七八九1-9])个", command[2]))):
                        index = int(pick[1]) if pick[1].isdigit() else "一二三四五六七八九".index(pick[1]) + 1
                        if index > len(choices):
                            return "窗口列表没有这一项，请重新选择。"
                        return activate_choice(self.desktop_session, self.desktop_session["app"], choices[index-1], cancel)
                    if command[1] == "联系人输入" and not app_windows(command[2][0])[1]:
                        name = command[2][0]
                        opened = open_desktop_app(name, self.desktop_session, cancel,
                                                  lambda text: self.events.operation.emit(cancel, text))
                        if opened != name + "已在前台。" or cancel.is_set():
                            return opened
                    continue_input = (command[1] == "联系人输入" or (
                        command[1] == "联系人" and command[2][0] == self.desktop_session.get("app")
                        and self.desktop_session.get("chat_target_prompt", 0) > time.monotonic()))
                    is_contact = command[1] in {"联系人", "联系人输入"}
                    if is_contact:
                        self.draft_target = self.reply_preview = None
                        self.desktop_session.pop("draft_prompt", None)
                        self.desktop_session.pop("chat_target", None)
                    reply = screen_step(self.desktop_session, command[1], command[2], cancel,
                                        lambda text: self.events.operation.emit(cancel, text))
                    if is_contact and not cancel.is_set() and (identity := self.desktop_session.get("chat_target")):
                        self.draft_target = identity
                        self.desktop_session.pop("chat_target_prompt", None)
                        if continue_input:
                            body = command[2][2] if len(command[2]) == 3 else ""
                            return self.edit_chat_draft("草稿输入", body, cancel)
                    return reply
                if action == "open":
                    aliases = self.store.get("launch_aliases", {})
                    name = aliases.get(command[1].casefold(), command[1])
                    if not command[2] and name.casefold() in APP_ALIASES:
                        preview = self.reply_preview
                        self.reply_preview = None
                        reply = open_desktop_app(name, self.desktop_session, cancel,
                                                 lambda msg: self.events.operation.emit(cancel, msg), observe=observe)
                        if self.desktop_session.get("app") in ("微信", "QQ") and reply.endswith("已在前台。") and not cancel.is_set():
                            try:
                                from pywinauto import Desktop
                                from screen_steps import verified_composer
                                hwnd = self.desktop_session["root"]
                                if (preview and self.desktop_session["app"] == preview[0] and hwnd == preview[2][0]
                                        and verified_composer(preview[2])[1] == preview[3]):
                                    self.reply_preview = preview
                                    self.desktop_session["chat_target"] = preview[2]
                                window = Desktop(backend="uia").window(handle=hwnd).wrapper_object()
                                rows = visible_contacts(window, self.desktop_session["app"], hwnd)
                                self.desktop_session["visible_contact_names"] = tuple(row[0].casefold() for row in rows if row[0])
                            except Exception:
                                logging.warning("会话列表暂未读清，可以说「查看联系人」重新读取")
                        return reply
                    reply = launch_target(command[1], command[2], aliases, cancel=cancel, observe=observe)
                    if reply.startswith(("已请求打开","网址已交给")) or reply.endswith("已在前台。"):
                        bind_app(self.desktop_session, aliases.get(command[1].casefold(), command[1]) if not reply.startswith("网址") else "")
                    elif self.desktop_session.get("app") and reply.startswith("没找到"):
                        return screen_step(self.desktop_session, "找文件", command[1], cancel,
                                           lambda text: self.events.operation.emit(cancel, text))
                    return reply
                if action == "open_login":
                    return open_desktop_app(command[1], self.desktop_session, cancel,
                                            lambda msg: self.events.operation.emit(cancel, msg), login=True, observe=observe)
                if action == "open_installed":
                    reply = launch_target(command[1], exact_app=True, cancel=cancel, observe=observe)
                    if reply.endswith("已在前台。"):
                        bind_app(self.desktop_session, command[1])
                    elif reply.startswith("已请求打开"):
                        self.desktop_session.clear()
                    return reply
                return operate_desktop(*command)
            except TimeoutExpired:
                monitor.event(trace, "tool_timeout")
                if action != "inspect" or attempt:
                    if observe:
                        observe(None, "timeout")
                    return "第 1 步失败：8 秒内未返回，请核对操作结果。"
                self.events.operation.emit(cancel, progress + "（重试）")
            except PermissionError:
                monitor.event(trace, "permission_denied")
                if observe:
                    observe(None, "permission_denied")
                return "第 1 步失败：当前 Windows 权限不足，无法操作这个窗口。"
            except (OSError, RuntimeError) as error:
                if observe:
                    observe(None, "failed")
                return f"第 1 步失败：{error}"

    def run_origin(self, profile, question, cancel, actions=None, trace=None):
        if not self.desktop_step_lock.acquire(blocking=False):
            reply = "上一条桌面操作还在执行，请稍后查询 Origin。"
            return reply, reply
        try:
            if actions == [{"action": "list"}] and not cancel.is_set():
                from duplex_desktop import origin_windows
                origins, windows = origin_windows()
                if len(origins) != 1 or len(windows) != 1:
                    reply = ("检测到多个 Origin 实例，请保留目标工程后再查询。" if len(origins) > 1 else
                             "请先在电脑上打开要查询的 Origin 工程。")
                    return reply, reply
            return self._run_origin(profile, question, cancel, actions, trace)
        finally:
            self.desktop_step_lock.release()

    def _run_origin(self, profile, question, cancel, actions=None, trace=None):
        if cancel.is_set():
            return "已取消，未发送 Origin 操作。", ""
        previous_action = self.origin.pending
        previous_reply = None
        if previous_action:
            previous_reply = self.origin.receive(timeout=0)
            if previous_reply is None:
                monitor.event(trace, "tool_timeout")
                reply = "Origin 上一步还在运行，暂缓发送新指令。"
                return reply, reply
            self.events.message.emit(f"\n上一步结果 · {previous_reply}\n")
            if previous_reply.startswith("Origin 操作进程退出"):
                return previous_reply, previous_reply
            if cancel.is_set():
                return "已取消，未发送新的 Origin 操作。", ""
        if actions is None:
            with client(profile) as api:
                monitor.event(trace, "model_request")
                response = api.chat.completions.create(
                    model=profile["model"], response_format={"type": "json_object"},
                    messages=[
                        {"role": "system", "content": (
                            "把用户的 Origin 指令转换成 JSON。格式为 actions 数组或 question 字符串。"
                            "动作只允许 open(path绝对路径), list, select(sheet), plot(sheet可省略,x,y)。"
                            "只用用户给的路径。路径缺失时问路径。已有工作表和轴可从状态继承。"
                            "说换成某列但没指定轴时问是X还是Y。不要编造工程、表、列或操作结果。"
                        )},
                        {"role": "user", "content": self.origin.state + "\n" + question},
                    ],
                )
                monitor.event(trace, "model_done")
            result = json.loads(response.choices[0].message.content)
            if isinstance(result.get("question"), str):
                return result["question"], result["question"]
            actions = result.get("actions", [])
        replies = []
        if not isinstance(actions, list):
            raise ValueError("Origin 动作列表无效")
        steps = actions[:5]
        for index, item in enumerate(steps, 1):
            if cancel.is_set():
                break
            kind = item.get("action") if isinstance(item, dict) else None
            if not isinstance(kind, str) or kind not in ACTIONS:
                failure = f"第 {index} 步失败：无法识别 Origin 动作。"
                return "\n".join([*replies, failure]), failure
            if kind == "switch" and direct_origin_actions(question) != [{"action": "switch"}]:
                failure = f"第 {index} 步失败：请先确认切换工程。"
                return "\n".join([*replies, failure]), failure
            if kind == "open":
                path = item.get("path", "")
                if not isinstance(path, str) or not path or path.replace("/", "\\").casefold() not in question.replace("/", "\\").casefold():
                    failure = f"第 {index} 步失败：请说出或粘贴工程的完整路径。"
                    return "\n".join([*replies, failure]), failure
            progress = f"第 {index}/{len(steps)} 步 · {ORIGIN_STEPS[kind]}"
            self.events.operation.emit(cancel, progress)
            try:
                if index == 1 and item == previous_action:
                    reply = previous_reply
                else:
                    monitor.event(trace, "tool_begin")
                    try:
                        reply = self.origin.call(item, cancel)
                        if (kind == "list" and not cancel.is_set() and not self.origin.pending
                                and reply.startswith("Origin 操作进程退出")):
                            self.events.operation.emit(cancel, progress + "（重试）")
                            reply = self.origin.call(item, cancel)
                    finally:
                        monitor.event(trace, "tool_end")
            except PermissionError:
                monitor.event(trace, "permission_denied")
                reply = "Windows 权限不足，无法调用 Origin。"
            except OSError as error:
                logging.exception("Origin 操作进程无法启动")
                reply = f"无法启动 Origin 操作进程（{error.strerror or type(error).__name__}）。"
            if self.origin.pending and not cancel.is_set():
                monitor.event(trace, "tool_timeout")
            if not cancel.is_set() and not reply.startswith(("已", "图 ", "工作表有 ")):
                failure = f"第 {index} 步失败：{reply}"
                return "\n".join([*replies, failure]), failure
            replies.append(reply)
        if cancel.is_set():
            return "\n".join(replies) or "已取消，未发送 Origin 操作。", ""
        if replies:
            return "\n".join(replies), replies[-1]
        reply = "请说明要在 Origin 打开、选择或绘制什么。"
        return reply, reply

    def approval(self):
        self.preferences.hide()
        if self.task_dialog is not None:
            self.task_dialog.raise_()
            self.task_dialog.activateWindow()
            return
        with self.store.db() as db:
            reviews = db.execute(
                "SELECT id,project,kind,report,created FROM project_reviews ORDER BY id DESC LIMIT 120").fetchall()
            history = db.execute("SELECT id,path,state FROM tasks ORDER BY id DESC LIMIT 120").fetchall()
        dialog = QDialog(self)
        dialog.setWindowTitle("项目评审记录")
        dialog.resize(720, 580)
        self.task_dialog = dialog
        layout = QVBoxLayout(dialog)
        selector = QComboBox()
        for ident, path, kind, report, created in reviews:
            label = project_review.RECORD_LABELS.get(kind, "项目记录")
            selector.addItem(f"评审 #{ident} · {Path(path).name} · {label}", (report, path, created))
        for ident, path, state in history:
            selector.addItem(f"历史任务 #{ident} · {Path(path).name} · {task_state(state)}", ident)
        layout.addWidget(selector)
        details = QTextEdit(readOnly=True, acceptRichText=False)
        layout.addWidget(details, 1)
        sources = QComboBox()
        sources.setAccessibleName("评审引用")
        layout.addWidget(sources)
        source_view = QTextEdit(readOnly=True, acceptRichText=False)
        source_view.setMaximumHeight(160)
        layout.addWidget(source_view)
        close = QPushButton("关闭")
        layout.addWidget(close)
        close.clicked.connect(dialog.close)

        def refresh():
            item = selector.currentData()
            sources.clear()
            if isinstance(item, int):
                text = self.store.task_details(item)
            elif item:
                report, path, created = item
                text = f"{path}\n{created} UTC\n\n{report}"
                refs = dict.fromkeys(re.findall(r" · ([^·\r\n]+):(\d+)$", report, re.M))
                sources.addItem("查看文件证据")
                for name, line in refs:
                    if project_review.is_source(name):
                        sources.addItem(f"{name}:{line}", (path, name, int(line)))
            else:
                text = "还没有评审记录。可以在聊天里说「看看当前项目的架构」。"
            details.setPlainText(text)
            sources.setVisible(sources.count() > 1)
            source_view.hide()

        def show_source():
            reference = sources.currentData()
            source_view.setVisible(bool(reference))
            if reference:
                source_view.setPlainText("当前工作区文件 · 行号以当前版本为准\n" +
                                         project_review.read_reference(*reference))

        def closed():
            self.task_dialog = None
            dialog.deleteLater()

        selector.currentIndexChanged.connect(refresh)
        sources.currentIndexChanged.connect(show_source)
        dialog.finished.connect(closed)
        refresh()
        dialog.show()


def can_preload_voice():
    class MemoryStatus(ctypes.Structure):
        _fields_ = [
            ("size", ctypes.c_uint32), ("load", ctypes.c_uint32),
            ("physical_total", ctypes.c_uint64), ("physical_available", ctypes.c_uint64),
            ("other", ctypes.c_uint64 * 5),
        ]

    status = MemoryStatus()
    status.size = ctypes.sizeof(status)
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
        return False
    logging.info("可用物理内存 %.0f MiB", status.physical_available / (1024 ** 2))
    return status.physical_available >= 1536 * 1024 ** 2


def main():
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateMutexW.argtypes = (ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p)
    kernel.CreateMutexW.restype = ctypes.c_void_p
    kernel.CloseHandle.argtypes = (ctypes.c_void_p,)
    kernel.CreateEventW.argtypes = (ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_wchar_p)
    kernel.CreateEventW.restype = ctypes.c_void_p
    kernel.SetEvent.argtypes = (ctypes.c_void_p,)
    kernel.WaitForSingleObject.argtypes = (ctypes.c_void_p, ctypes.c_ulong)
    verify_install = "--check-install" in sys.argv
    mutex = kernel.CreateMutexW(None, False, r"Local\JarvisPublicDesktopCheck" if verify_install else r"Local\JarvisPublicDesktopSingleton")
    error = ctypes.get_last_error()
    if not mutex:
        raise ctypes.WinError(error)
    show_event = None
    try:
        if not verify_install and "--purge-personal-data" not in sys.argv:
            show_event = kernel.CreateEventW(None, False, False, r"Local\JarvisPublicShowPanel")
        if error == 183:
            if show_event and "--tray" not in sys.argv:
                kernel.SetEvent(show_event)
            return 1 if "--purge-personal-data" in sys.argv else 0
        if "--purge-personal-data" in sys.argv:
            from desktop_runtime import purge_personal_data

            purge_personal_data()
            return 0
        setup_runtime()
        logging.info("Jarvis 启动 %s", sys.argv[1:])
        app = QApplication(sys.argv)
        app.setQuitOnLastWindowClosed(False)
        logging.info("Qt 应用就绪")
        logging.info("实例锁已获取")
        window = Window()
        if verify_install:
            from desktop_runtime import APP_FILES

            packaged = getattr(sys, "frozen", False)
            if packaged and not all((APP_FILES / name).is_file() for name in
                                     ("media/ffmpeg.exe", "media/uv.exe", "workers/clone_speech.py", "assets/audio.html")):
                logging.error("桌面安装自检：缺少安装包资源")
                return 2
            logging.info("桌面安装自检：主窗口、设置和打包资源可用")
            QTimer.singleShot(500, app.quit)
            return app.exec()
        if show_event:
            show_timer = QTimer(window)
            show_timer.timeout.connect(
                lambda: window.show_panel() if kernel.WaitForSingleObject(show_event, 0) == 0 else None)
            show_timer.start(250)
        initial_profile = window.model.currentData()
        from desktop_runtime import start_monitor

        threading.Thread(target=start_monitor, daemon=True).start()
        threading.Thread(target=refresh_launch_index, daemon=True).start()
        if initial_profile == LOCAL_MODEL:
            def warm_offline():
                try:
                    with client(LOCAL_MODEL) as api:
                        api.chat.completions.create(model=LOCAL_MODEL["model"], messages=[
                            {"role":"system","content":VOICE_PROMPT},{"role":"user","content":"你好"}], max_tokens=1)
                        logging.info("离线对话模型已就绪")
                except Exception as error:
                    logging.warning("离线模型预热失败：%s", error)
            threading.Thread(target=warm_offline, daemon=True).start()
        def warm_voice_models():
            if initial_profile and initial_profile != LOCAL_MODEL:
                try:
                    started = time.monotonic()
                    # 只加载客户端依赖及本机凭据，不发送请求、不消耗对话额度。
                    with client(initial_profile):
                        pass
                    logging.info("对话客户端预加载完成 %.0f ms", (time.monotonic() - started) * 1000)
                except Exception:
                    logging.warning("对话客户端预加载未完成，首次请求时会再次尝试")
            preload_recognition()
            preload_speech_vad()
            if not window.clone_enabled:
                window.warm_live_speech()

        if can_preload_voice():
            threading.Thread(target=warm_voice_models, daemon=True).start()
            threading.Thread(target=preload_wake, daemon=True).start()
        else:
            logging.info("低内存，语音模型延迟到开麦加载")
        Watchdog(lambda: window.heartbeat).start()
        logging.info("界面已创建，悬浮球已显示")
        if "--tray" not in sys.argv:
            window.toggle_panel()
        code = app.exec()
        logging.info("Jarvis 退出 %s", code)
        return code
    finally:
        if show_event:
            kernel.CloseHandle(show_event)
        kernel.CloseHandle(mutex)


if __name__ == "__main__":
    if "--origin-worker" in sys.argv:
        import msvcrt
        import os
        from origin_control import main as origin_worker

        get_handle = ctypes.WinDLL("kernel32").GetStdHandle
        get_handle.argtypes = (ctypes.c_ulong,)
        get_handle.restype = ctypes.c_void_p
        for name, identifier, flags, mode in (("stdin", -10, os.O_RDONLY, "r"),
                                              ("stdout", -11, os.O_WRONLY, "w")):
            if getattr(sys, name) is None:
                stream = os.fdopen(msvcrt.open_osfhandle(get_handle(identifier), flags | os.O_BINARY),
                                   mode, encoding="utf-8")
                setattr(sys, name, stream)
        origin_worker(sys.argv[sys.argv.index("--origin-worker") + 1] if len(sys.argv) > 2 else "Origin")
        sys.exit(0)
    sys.exit(main())
