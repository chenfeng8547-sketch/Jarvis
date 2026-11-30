"""Jarvis 桌面的本地状态视图。"""
import math
import time
from datetime import datetime
from desktop_runtime import APP_FILES as RESOURCE_ROOT
from pathlib import Path

from PySide6.QtCore import Qt, QTimer, QRectF, QUrl
from PySide6.QtGui import QColor, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtWidgets import (QHBoxLayout, QLabel, QListWidget,
                               QPushButton, QSlider, QTabWidget,
                               QVBoxLayout, QWidget)
from PySide6.QtWebEngineCore import QWebEnginePage, QWebEngineProfile
from PySide6.QtWebEngineWidgets import QWebEngineView

from avatar_face import draw_avatar


class DotFace(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedSize(88, 78)
        self.avatar = QPixmap(str((RESOURCE_ROOT / "assets") / "avatar.webp"))
        self.setAccessibleName("Jarvis 头像")
        self.timer = QTimer(self, interval=50)
        self.timer.timeout.connect(self.update)

    def showEvent(self, event):
        super().showEvent(event)
        self.timer.start()

    def hideEvent(self, event):
        self.timer.stop()
        super().hideEvent(event)

    def paintEvent(self, event):
        t = time.monotonic()
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.translate(0, 2 * math.sin(t * 2.2))
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        circle = QRectF(8, 4, 70, 70)
        clip = QPainterPath()
        clip.addEllipse(circle)
        p.save()
        p.setClipPath(clip)
        if self.avatar.isNull():
            p.drawText(circle, Qt.AlignmentFlag.AlignCenter, "J")
        else:
            draw_avatar(p, circle, self.avatar, t % 3.8)
        p.restore()
        p.setPen(QPen(QColor("#74c9b6"), 1.5))
        p.drawEllipse(circle)
        p.end()


class DotPanel(QWidget):
    def __init__(self, window, volume):
        super().__init__(window)
        self.window = window
        self.started = time.monotonic()
        self.online = datetime.now().strftime("%H:%M")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(4, 0, 4, 0)
        hero = QHBoxLayout()
        layout.addLayout(hero)
        hero.addWidget(DotFace())
        title = QVBoxLayout()
        hero.addLayout(title, 1)
        name = QLabel("Jarvis")
        name.setStyleSheet("font-size: 22px; font-weight: 600")
        title.addWidget(name)
        self.clock = QLabel()
        title.addWidget(self.clock)
        self.call_button = QPushButton()
        self.call_button.setObjectName("phone")
        self.call_button.setCheckable(True)
        self.call_button.clicked.connect(lambda: window.mic_button.click())
        hero.addWidget(self.call_button)
        self.tabs = QTabWidget()
        layout.addWidget(self.tabs, 1)
        self.runtime = QWidget()
        runtime_layout = QVBoxLayout(self.runtime)
        runtime_layout.setContentsMargins(0, 8, 0, 0)
        row = QHBoxLayout()
        self.volume = QSlider(Qt.Orientation.Horizontal)
        self.volume.setAccessibleName("Jarvis 输出音量")
        self.volume.setRange(0, 100)
        self.volume.setValue(volume)
        percent = QLabel(f"{volume}%")
        self.volume.valueChanged.connect(lambda n: percent.setText(f"{n}%"))
        self.volume.valueChanged.connect(window.change_dot_volume)
        self.volume.sliderReleased.connect(lambda: window.store.set("output_volume_percent", self.volume.value()))
        row.addWidget(self.volume)
        row.addWidget(percent)
        volume_controls = QWidget()
        row.setContentsMargins(0, 0, 0, 0)
        volume_controls.setLayout(row)
        volume_button = QPushButton("播报音量")
        volume_button.setCheckable(True)
        volume_button.setChecked(True)
        volume_button.toggled.connect(volume_controls.setVisible)
        row_container = QHBoxLayout()
        row_container.addWidget(volume_button)
        row_container.addWidget(volume_controls, 1)
        runtime_layout.addLayout(row_container)
        self.monitor_message = QLabel("打开后加载本机运行面板")
        self.monitor_message.setWordWrap(True)
        self.monitor_message.setTextFormat(Qt.TextFormat.PlainText)
        self.monitor_message.setAccessibleName("运行面板连接状态")
        runtime_layout.addWidget(self.monitor_message)
        self.monitor_view = None
        self.monitor_profile = None
        self.monitor_loading = False
        self.monitor_retry = QTimer(self, interval=2000)
        self.monitor_retry.timeout.connect(self.load_monitor)
        self.tabs.addTab(self.runtime, "运行面板")
        self.preferences = QListWidget()
        self.projects = QListWidget()
        self.tabs.addTab(self.preferences, "个人喜好")
        self.tabs.addTab(self.projects, "项目评审")
        self.tabs.currentChanged.connect(self.refresh_details)
        self.timer = QTimer(self, interval=180)
        self.timer.timeout.connect(self.refresh)
        self.project_timer = QTimer(self, interval=4000)
        self.project_timer.timeout.connect(lambda: self.refresh_details(2))
        self.tabs.currentChanged.connect(lambda index: self.project_timer.start() if index == 2 else self.project_timer.stop())

    def load_monitor(self):
        if not self.isVisible() or self.tabs.currentWidget() is not self.runtime or self.monitor_loading:
            return
        if self.monitor_view is None:
            self.monitor_view = QWebEngineView(self.runtime)
            self.monitor_view.setAccessibleName("Jarvis 本机运行面板")
            self.monitor_view.setMinimumSize(0, 180)
            # 页面只读，不共享收音页的权限，也不把网页缓存写到仓库之外。
            self.monitor_profile = QWebEngineProfile(self)
            page = QWebEnginePage(self.monitor_profile, self.monitor_view)
            page.setBackgroundColor(QColor("#0d1724"))
            page.permissionRequested.connect(lambda request: request.deny())
            self.monitor_view.setPage(page)
            self.monitor_view.loadFinished.connect(self.monitor_loaded)
            self.runtime.layout().addWidget(self.monitor_view, 1)
        self.monitor_loading = True
        self.monitor_message.setText("正在连接本机运行面板…")
        self.monitor_message.show()
        self.monitor_view.hide()
        self.monitor_view.load(QUrl("http://127.0.0.1:13107/jarvis?view=compact"))

    def monitor_loaded(self, success):
        self.monitor_loading = False
        self.monitor_view.setVisible(success)
        self.monitor_message.setVisible(not success)
        if success:
            self.monitor_retry.stop()
        else:
            self.monitor_message.setText("本机运行面板尚未连接，正在重试。聊天和麦克风仍可使用。")
            if self.isVisible() and self.tabs.currentWidget() is self.runtime:
                self.monitor_retry.start()

    def refresh_details(self, index):
        w = self.window
        if self.tabs.currentWidget() is self.runtime:
            if self.isVisible() and (self.monitor_view is None or self.monitor_message.isVisible()):
                self.load_monitor()
        elif index == 1:
            self.monitor_retry.stop()
            self.preferences.clear()
            for scope, note, *_ in w.store.memories("通用"):
                self.preferences.addItem(f"{scope}  ·  {note}")
            if not self.preferences.count():
                self.preferences.addItem("当前场景还没有已生效的喜好")
        elif index == 2:
            from project_review import summaries
            self.monitor_retry.stop()
            lines = summaries(w.store) or ["暂无已登记的项目"]
            if lines != [self.projects.item(i).text() for i in range(self.projects.count())]:
                self.projects.clear()
                self.projects.addItems(lines)

    def refresh(self):
        elapsed = int(time.monotonic() - self.started)
        self.clock.setText(f"{self.online} 上线  ·  {elapsed//3600:02}:{elapsed//60%60:02}:{elapsed%60:02}")

    def showEvent(self, event):
        super().showEvent(event)
        self.refresh_details(self.tabs.currentIndex())
        self.refresh()
        self.timer.start()
        if self.tabs.currentWidget() is self.projects:
            self.project_timer.start()

    def hideEvent(self, event):
        self.timer.stop()
        self.project_timer.stop()
        self.monitor_retry.stop()
        super().hideEvent(event)
