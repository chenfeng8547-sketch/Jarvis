"""透明桌宠与三个入口共用的电话图标。"""
import math
import sys
import random
import time

from PySide6.QtCore import QPoint, QPointF, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QIcon, QPainter, QPainterPath, QPen, QPixmap, QRegion, QTransform
from PySide6.QtWidgets import QApplication, QWidget


LAYOUT = 5
PHONE_RECT = QRectF(124, 111, 48, 48)
PHONE_HIT = QPainterPath()
PHONE_HIT.addEllipse(PHONE_RECT)
HOOP_RIM = QPointF(151, 59)
PET_ORIGIN = QPointF(5, 18)
PET_SCALE = 140 / 339
BALL_HOME = QPointF(51, 248)
LEFT_SHOULDER = QPointF(102, 196)
PARTS = {
    "左手": (LEFT_SHOULDER, (64, 185, 60, 79), "#7195a6"),
    "右手": (QPointF(184, 196), (167, 185, 55, 79), "#7195a6"),
    "左脚": (QPointF(113, 288), (83, 273, 57, 62), "#476576"),
    "右脚": (QPointF(171, 288), (145, 273, 60, 62), "#476576"),
    "身体": (QPointF(142, 245), (98, 174, 95, 122), "#82cdc0"),
    "头": (QPointF(142, 192), (49, 42, 188, 145), "#85b6bf"),
}
FOOT_ACTIONS = ("踮脚", "踢脚", "跳跃", "小碎步", "踩节拍", "后撤步", "侧滑", "勾脚", "跨步", "滑板")
ACTIONS = {
    "头": ("拒绝", "乖巧", "侧耳", "点头", "眨眼跳", "摇头", "歪头笑", "戴墨镜", "冒问号", "星星眼", "打盹", "戴皇冠"),
    "左手": ("拍球", "抱球", "转球", "投篮", "换手运球舞", "换手运球", "抛接球", "低位运球", "背后运球", "举旗", "举奖杯"),
    "右手": ("挥手", "回摆舞步", "举手", "握拳庆祝", "敬礼", "比心", "吹哨", "鼓掌", "打气", "递棒棒糖", "摇沙锤"),
    "左脚": (*FOOT_ACTIONS, "开步跳舞", "转身收势"),
    "右脚": (*FOOT_ACTIONS, "开步跳舞", "转身收势"),
    "篮球": ("拍球", "抱球", "转球", "投篮", "背后运球", "换手运球舞"),
}
DANCE = "篮球舞"
DANCE_CLIPS = {
    "换手运球舞": (13, 18),
    "侧身舞步": (23, 28),
    "开步跳舞": (28, 35),
    "回摆舞步": (35, 41),
    "转身收势": (42, 49),
}
ACTIONS["身体"] = ("理背带", "乖巧", "鞠躬", *DANCE_CLIPS)
DURATIONS = {"侧耳": .72, "点头": .70, "眨眼跳": .68, "摇头": .78, "拍球": .95, "抱球": .62,
             "转球": .81, "投篮": 1.38, "挥手": .86, "举手": .68, "握拳庆祝": .84,
             "踮脚": .55, "踢脚": .62, "跳跃": .76, "小碎步": .76,
             "换手运球": 1.16, "抛接球": .98, "低位运球": .99, "背后运球": 1.10}
DURATIONS.update({name: end - start for name, (start, end) in DANCE_CLIPS.items()})
# 每个部位的位移和角度使用原图坐标。双脚共用动作，起步方向随被点中的脚镜像。
GESTURES = {
    "乖巧": (1.35, 1, {"头": (0, 5, 9), "左手": (0, 0, -28), "右手": (0, 0, 32)}),
    "拒绝": (1.18, 1, {"右手": (0, 0, -56)}),
    "理背带": (1.28, 2, {"左手": (0, 0, -72), "右手": (0, 0, 70), "头": (0, 4, 5)}),
    "鞠躬": (1.20, 1, {"身体": (0, 8, 9), "头": (0, 12, 7), "右手": (0, 0, 38)}),
    "歪头笑": (.82, 1, {"头": (10, 2, 15)}),
    "戴墨镜": (1.10, 1, {"头": (0, -3, -7)}),
    "冒问号": (.90, 1, {"头": (-7, -5, -16)}),
    "星星眼": (.85, 2, {"头": (0, -8, 0)}),
    "打盹": (1.12, 1, {"头": (-1, 13, 8)}),
    "戴皇冠": (1.04, 1, {"头": (0, -7, 4), "右手": (0, 0, -44)}),
    "举旗": (1.05, 2, {"左手": (0, 0, 103)}),
    "举奖杯": (1.12, 1, {"左手": (0, 0, 102), "头": (5, -7, -5)}),
    "敬礼": (.86, 1, {"右手": (0, 0, -127), "头": (0, 4, 6)}),
    "比心": (.97, 1, {"右手": (0, 0, -104), "头": (0, 3, 9)}),
    "吹哨": (.91, 2, {"右手": (-8, -4, -132)}),
    "鼓掌": (.96, 3, {"左手": (5, -2, -71), "右手": (-5, -2, 71)}),
    "打气": (.90, 3, {"右手": (0, -8, -98), "身体": (0, -7, 0)}),
    "递棒棒糖": (1.05, 1, {"右手": (0, 0, -76), "头": (4, 5, 9)}),
    "摇沙锤": (.97, 3, {"右手": (0, 0, -88)}),
    "踩节拍": (.90, 4, {"脚": (0, -16, 10)}),
    "后撤步": (.77, 1, {"脚": (19, -10, 9), "身体": (0, -3, -6)}),
    "侧滑": (.88, 1, {"脚": (27, -3, 2), "身体": (0, -2, 6)}),
    "勾脚": (.68, 1, {"脚": (4, -16, 36)}),
    "跨步": (.76, 1, {"脚": (26, -21, -15)}),
    "滑板": (1.06, 1, {"脚": (12, -19, -10), "身体": (9, -13, 6), "头": (9, -13, 6)}),
}
DURATIONS.update({name: values[0] for name, values in GESTURES.items()})

PROPS = {
    "冒问号": ("?", "#82d6db", QPointF(105, 24), 13),
    "星星眼": ("★", "#ffd367", QPointF(111, 35), 15),
    "打盹": ("Z", "#a9b7fc", QPointF(110, 29), 13),
    "戴皇冠": ("♛", "#ffda72", QPointF(63, 22), 19),
    "举旗": ("⚑", "#a5e4d9", QPointF(24, 42), 22),
    "举奖杯": ("🏆", "#ffd678", QPointF(29, 57), 22),
    "比心": ("♥", "#ff92ab", QPointF(114, 43), 21),
    "吹哨": ("♪", "#a9e3da", QPointF(114, 62), 15),
    "鼓掌": ("✦", "#ffd991", QPointF(64, 109), 14),
    "打气": ("!", "#ffc694", QPointF(115, 41), 15),
    "递棒棒糖": ("🍭", "#fdb5cd", QPointF(113, 84), 20),
    "摇沙锤": ("♫", "#95d9f2", QPointF(112, 53), 15),
    DANCE: ("♫", "#a6dfd4", QPointF(126, 34), 20),
}
CALL_LABELS = {"idle": "拨打", "dialing": "取消拨号", "active": "挂断"}
CALL_COLORS = {"idle": "#79d5ae", "dialing": "#ad4d4a", "active": "#c94752"}


def draw_phone(painter, bounds, state):
    """用同一轮廓绘制拨号与挂断听筒。"""
    painter.save()
    painter.translate(bounds.center())
    painter.scale(bounds.width() / 24, bounds.height() / 24)
    if state != "idle":
        painter.rotate(-45)
    receiver = QPainterPath()
    receiver.moveTo(-9, -9)
    receiver.quadTo(-11, -3, -5, 4)
    receiver.quadTo(1, 11, 7, 10)
    receiver.quadTo(10, 9, 10, 6)
    receiver.lineTo(6, 3)
    receiver.quadTo(5, 2, 4, 3)
    receiver.lineTo(2, 5)
    receiver.quadTo(-2, 3, -5, -2)
    receiver.lineTo(-3, -4)
    receiver.quadTo(-2, -5, -3, -6)
    receiver.lineTo(-6, -10)
    receiver.quadTo(-7, -11, -9, -9)
    receiver.closeSubpath()
    painter.fillPath(receiver, QColor("#17352a" if state == "idle" else "#fcf7f7"))
    painter.restore()


def phone_icon(state):
    image = QPixmap(44, 44)
    image.setDevicePixelRatio(2)
    image.fill(Qt.GlobalColor.transparent)
    painter = QPainter(image)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    draw_phone(painter, QRectF(0, 0, 22, 22), state)
    painter.end()
    return QIcon(image)


def make_ball_layer():
    ball = QPixmap(112, 112)
    ball.setDevicePixelRatio(2)
    ball.fill(Qt.GlobalColor.transparent)
    painter = QPainter(ball)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setPen(QPen(QColor("#201722"), 4))
    painter.setBrush(QColor("#f58e32"))
    painter.drawEllipse(QRectF(3, 3, 50, 50))
    seams = QPainterPath(QPointF(7, 16))
    seams.quadTo(23, 33, 50, 32)
    seams.moveTo(28, 4)
    seams.quadTo(10, 23, 28, 52)
    seams.moveTo(42, 8)
    seams.cubicTo(23, 24, 30, 39, 45, 47)
    painter.setPen(QPen(QColor("#201722"), 2.5))
    painter.drawPath(seams)
    painter.end()
    return ball


def draw_hoop(painter, phase):
    painter.save()
    painter.translate(HOOP_RIM)
    painter.setOpacity(min(1., phase * 12, (1 - phase) * 9))
    painter.setPen(QPen(QColor("#28232c"), 1.5))
    painter.setBrush(QColor("#f7f6ed"))
    painter.drawRoundedRect(QRectF(-3, -24, 19, 21), 3, 3)
    net = QPainterPath(QPointF(-12, 0))
    net.lineTo(-6, 15)
    net.lineTo(6, 15)
    net.lineTo(12, 0)
    net.moveTo(-6, 2)
    net.lineTo(3, 15)
    net.moveTo(6, 2)
    net.lineTo(-3, 15)
    painter.setPen(QPen(QColor("#c1bdac"), 1.3))
    painter.drawPath(net)
    painter.setPen(QPen(QColor("#28232c"), 1.5))
    painter.setBrush(QColor("#f58e32"))
    painter.drawEllipse(QRectF(-14, -2, 28, 5))
    painter.restore()


def update_call_button(button, state):
    button.setChecked(state != "idle")
    button.setText(CALL_LABELS[state])
    button.setToolTip(CALL_LABELS[state] + " Jarvis")
    button.setAccessibleName(button.toolTip())
    button.setIcon(phone_icon(state))
    button.setIconSize(PHONE_RECT.toRect().size() / 2)


class FloatingBall(QWidget):
    clicked = Signal()
    call_clicked = Signal()

    def __init__(self, _avatar, store):
        super().__init__(None, Qt.WindowType.Tool | Qt.WindowType.FramelessWindowHint |
                         Qt.WindowType.WindowStaysOnTopHint | Qt.WindowType.WindowDoesNotAcceptFocus)
        self.store = store
        self.setWindowTitle("Jarvis 篮球桌宠")
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setMouseTracking(True)
        self.setFixedSize(176, 178)
        self.ball_layer = make_ball_layer()
        self.layers = {}
        for part, (pivot, bounds, fill) in PARTS.items():
            layer = QPixmap(560, 678)
            layer.fill(Qt.GlobalColor.transparent)
            painter = QPainter(layer)
            painter.scale(2, 2)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setPen(QPen(QColor("#1a303d"), 5))
            painter.setBrush(QColor(fill))
            painter.drawRoundedRect(QRectF(*bounds), 23, 23)
            if part == "头":
                painter.setBrush(QColor("#243b48"))
                painter.drawRoundedRect(QRectF(63, 64, 160, 103), 32, 32)
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(QColor("#a5eedc"))
                for x in (111, 174):
                    painter.drawEllipse(QPointF(x, 110), 12, 14)
                painter.drawRoundedRect(QRectF(127, 141, 31, 6), 3, 3)
            elif part == "身体":
                painter.setBrush(QColor("#243b48"))
                painter.drawRoundedRect(QRectF(111, 224, 69, 38), 12, 12)
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(QColor("#a5eedc"))
                painter.drawRoundedRect(QRectF(123, 236, 45, 8), 4, 4)
            painter.end()
            self.layers[part] = (pivot, layer, layer.toImage())
        self.frame = QPixmap()
        self.region = QRegion()
        self.transforms = {}
        self.ball_bounds = QRectF()
        self.call_state = "idle"
        self.action = None
        self.last_actions = {}
        self.action_pool = {}
        self.blink_start = 0.0
        self.press = None
        self.pending_click = None
        self.double_click_handled = False
        self.dragged = False
        self.click_timer = QTimer(self, singleShot=True, timerType=Qt.TimerType.PreciseTimer)
        self.click_timer.timeout.connect(self.clear_pending_click)
        self.frame_timer = QTimer(self, interval=16, timerType=Qt.TimerType.PreciseTimer)
        self.frame_timer.timeout.connect(self.render_frame)
        self.blink_timer = QTimer(self, interval=4200)
        self.blink_timer.timeout.connect(self.animate_blink)
        self.blink_timer.start()

        primary = QApplication.primaryScreen()
        area = primary.availableGeometry()
        position = QPoint(*store.get("ball_position", [area.right() - self.width() - 11, area.bottom() - self.height() - 12]))
        screen = QApplication.screenAt(position) or primary
        self.move(self.clamp_position(position, screen))
        if store.get("ball_layout", 1) < LAYOUT:
            self.save_position()
        self.render_frame()

    def clamp_position(self, point, screen):
        area = screen.availableGeometry()
        return QPoint(max(area.left(), min(point.x(), area.right() - self.width() + 1)),
                      max(area.top(), min(point.y(), area.bottom() - self.height() + 1)))

    def save_position(self):
        self.store.set("ball_position", [self.x(), self.y()])
        self.store.set("ball_layout", LAYOUT)

    def animate_blink(self):
        if self.isVisible() and self.action is None:
            self.blink_start = time.monotonic()
            self.frame_timer.start()

    def set_call_state(self, state):
        if self.call_state != state:
            self.call_state = state
            self.render_frame()

    def play_action(self, part, now, name=None):
        if name is None:
            pool = self.action_pool.setdefault(part, [])
            if not pool:
                pool.extend(DANCE_CLIPS if part == DANCE else ACTIONS[part])
                random.shuffle(pool)
            if len(pool) > 1 and pool[-1] == self.last_actions.get(part):
                pool[-1], pool[-2] = pool[-2], pool[-1]
            name = pool.pop()
        self.last_actions[part] = name
        self.action = (part, name, now)
        self.frame_timer.start()

    def render_frame(self):
        now = time.monotonic()
        part = name = None
        phase = 0
        if self.action:
            part, name, start = self.action
            phase = (now - start) / DURATIONS[name]
            if phase >= 1:
                self.action = None
                part = name = None
                phase = 0
        blink = max(0., 1. - abs((now - self.blink_start) / .11 - 1))
        if name == "眨眼跳":
            blink = max(blink, max(0., 1. - abs(phase * 6 - 1)))
        elif name == "打盹":
            blink = min(1., phase * 6, (1 - phase) * 6)
        lift = math.sin(math.pi * phase)
        landing = max(0., 1. - abs(phase - .88) / .12)
        jumping = name in ("跳跃", "眨眼跳")
        bob = -28 * lift**2 + 8 * landing if jumping else -8 * lift if name == "踮脚" else 0
        if name == "投篮":
            bob = -34 * math.sin(math.pi * min(1., phase / .65))**2
        elif name == "握拳庆祝":
            bob = -9 * lift
        elif name == "低位运球":
            bob = 11 * lift
        head_turn = -7 if self.call_state == "active" else 0
        head_drop = 0.
        if name == "侧耳":
            head_turn -= 14 * lift
        elif name == "点头":
            head_drop = 9 * math.sin(2 * math.pi * phase)**2
        elif name in ("摇头", "拒绝"):
            head_turn += 11 * math.sin(4 * math.pi * phase) * lift
        motion = {"头": (0., bob + head_drop, head_turn), "身体": (0., bob, 0.)}
        arm_angle = 0.
        if name in ("挥手", "举手", "握拳庆祝"):
            angle = -80 * lift
            if name == "挥手":
                angle += 18 * math.sin(8 * math.pi * phase) * lift
            elif name == "握拳庆祝":
                angle -= 24 * abs(math.sin(3 * math.pi * phase)) * lift
            motion["右手"] = (0., bob, angle)
        elif name in ("拍球", "低位运球"):
            beat = 6 if name == "低位运球" else 2
            arm_angle = -12 * abs(math.sin(beat * math.pi * phase))
        elif name == "换手运球":
            arm_angle = -20 * lift
            motion["右手"] = (0., bob, -25 * lift)
        elif name == "抛接球":
            arm_angle = 44 * lift
        elif name == "背后运球":
            arm_angle = 18 * lift
            motion["身体"] = (7 * lift, bob, 7 * lift)
        elif name in ("转球", "抱球"):
            arm_angle = (23 if name == "转球" else 38) * lift
        elif name == "投篮":
            arm_angle = 122 * min(1., phase / .30, (1 - phase) / .38)
        elif name == "踢脚":
            side = -1 if part == "左脚" else 1
            motion[part] = (10 * side * lift, -18 * lift, -27 * side * lift)
        elif name == "踮脚":
            motion["左脚"] = (0., bob, -8 * lift)
            motion["右脚"] = (0., bob, 8 * lift)
        elif name == "小碎步":
            side = -1 if part == "左脚" else 1
            step = math.sin(4 * math.pi * phase) * lift * side
            motion["左脚"] = (9 * step, min(0., -18 * step), 8 * step)
            motion["右脚"] = (9 * step, min(0., 18 * step), 8 * step)
        if jumping:
            motion["左脚"] = (0., bob - 8 * landing, -7 * landing)
            motion["右脚"] = (0., bob - 8 * landing, 7 * landing)
        motion["左手"] = (0., bob, arm_angle)
        if name in GESTURES:
            self.gesture_pose(motion, name, part, phase, lift)

        dpr = max(1., self.devicePixelRatioF())
        frame = QPixmap(round(self.width() * dpr), round(self.height() * dpr))
        frame.setDevicePixelRatio(dpr)
        frame.fill(Qt.GlobalColor.transparent)
        painter = QPainter(frame)
        painter.setRenderHints(QPainter.RenderHint.Antialiasing | QPainter.RenderHint.SmoothPixmapTransform)
        if name == "投篮":
            draw_hoop(painter, phase)
        elif name == "滑板":
            self.draw_skateboard(painter, phase, part)
        if name in DANCE_CLIPS:
            beat = math.sin(phase * DURATIONS[name] * 2 * math.pi)
            bounce = abs(beat) * lift
            bob = -17 * bounce
            sway = beat * lift
            if name == "转身收势":
                sway = math.sin(phase * 4 * math.pi) * lift
            motion = {"身体": (12 * sway, bob, 8 * sway), "头": (0, bob, -10 * sway),
                      "左手": (0, bob, 44 * sway), "右手": (0, bob, 52 * sway),
                      "左脚": (8 * sway, bob, 9 * sway), "右脚": (8 * sway, bob, -9 * sway)}
        order = ["左脚", "右脚", "左手", "右手", "身体", "头"]
        for arm in ("左手", "右手"):
            if abs(motion.get(arm, (0., 0., 0.))[2]) > 55:
                order.remove(arm)
                order.append(arm)
        self.transforms = self.joint_transforms(order, motion, bob)
        if name == "背后运球":
            self.draw_ball(painter, name, phase)
        for layer_name, transform in self.transforms.items():
            layer = self.layers[layer_name][1]
            painter.setTransform(transform)
            source = QRectF(layer.rect())
            painter.drawPixmap(QRectF(0, 0, 280, 339), layer, source)
            if layer_name == "头" and blink > .05:
                self.draw_blink(painter, blink)
        painter.resetTransform()
        if name != "背后运球":
            self.draw_ball(painter, "换手运球" if name == "换手运球舞" else name, phase)
        self.draw_prop(painter, name, phase)
        # 呼吸动画只描按钮内圈，屏幕上的按钮和点击区始终同样大。
        painter.fillPath(PHONE_HIT, QColor(CALL_COLORS[self.call_state]))
        accent = QColor("#24332d" if self.call_state == "idle" else "#762931")
        painter.setPen(QPen(accent, 1.8))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawEllipse(PHONE_RECT.adjusted(1, 1, -1, -1))
        if self.call_state == "dialing":
            accent.setAlphaF(.25 + .2 * (1 + math.sin(now * 7)))
            painter.setPen(QPen(accent, 2.5))
            painter.drawEllipse(PHONE_RECT.adjusted(5, 5, -5, -5))
        draw_phone(painter, PHONE_RECT.adjusted(8, 8, -8, -8), self.call_state)
        painter.end()
        self.frame = frame
        mask = frame.scaled(self.size(), Qt.AspectRatioMode.IgnoreAspectRatio,
                            Qt.TransformationMode.SmoothTransformation).mask()
        region = QRegion(mask).united(QRegion(PHONE_RECT.toRect(), QRegion.RegionType.Ellipse))
        if region != self.region:
            # Windows 的分层窗口按像素透明度穿透。逐帧更换原生窗口区域会额外触发重绘。
            if sys.platform != "win32":
                self.setMask(region)
            self.region = region
        self.update()
        if self.action is None and blink == 0 and self.call_state != "dialing":
            self.frame_timer.stop()
        elif not self.frame_timer.isActive():
            self.frame_timer.start()

    @staticmethod
    def draw_blink(painter, amount):
        painter.save()
        painter.setOpacity(amount)
        painter.setPen(QPen(QColor("#17141a"), 4, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        painter.setBrush(QColor("#243b48"))
        for x, y in ((111, 110), (174, 110)):
            painter.drawEllipse(QRectF(x - 16, y - 12, 31, 20))
            lid = QPainterPath(QPointF(x - 12, y))
            lid.quadTo(x, y + 6, x + 12, y)
            painter.drawPath(lid)
        painter.restore()

    @staticmethod
    def gesture_pose(motion, action, clicked, phase, lift):
        _, beats, poses = GESTURES[action]
        amount = lift if beats == 1 else lift * math.sin(beats * math.pi * phase)**2
        side = -1 if clicked == "左脚" else 1
        for part, (dx, dy, angle) in poses.items():
            if part == "脚":
                part, dx, angle = clicked, dx * side, angle * side
            x, y, rotation = motion.get(part, (0., 0., 0.))
            motion[part] = (x + dx * amount, y + dy * amount, rotation + angle * amount)

    def joint_transforms(self, order, motion, bob):
        torso = self.layers["身体"][0]
        body_x, body_y, lean = motion["身体"]
        root = QTransform().translate(PET_ORIGIN.x(), PET_ORIGIN.y()).scale(PET_SCALE, PET_SCALE)
        root.translate(torso.x() + body_x, torso.y() + body_y).rotate(lean).translate(-torso.x(), -torso.y())
        transforms = {}
        for part in order:
            if part == "身体":
                transforms[part] = root
                continue
            pivot = self.layers[part][0]
            dx, dy, angle = motion.get(part, (0., bob, 0.))
            dx, dy = dx - body_x, dy - body_y
            transform = QTransform(root)
            transform.translate(pivot.x(), pivot.y())
            if part == "头":
                # 帽领下的颈部留出很小的点头行程。
                transform.translate(max(-2., min(2., dx)), max(-3., min(5., dy)))
            else:
                angle -= math.degrees(math.atan2(dx, 54.))
            transform.rotate(angle)
            if part.endswith("脚"):
                # 抬脚时只收短支点以下的腿，髋部保留在躯干上。
                transform.scale(1., 1 + max(-.16, min(0., dy / 66.)))
            transform.translate(-pivot.x(), -pivot.y())
            transforms[part] = transform
        return transforms

    @staticmethod
    def draw_skateboard(painter, phase, part):
        lift = math.sin(math.pi * phase)
        painter.save()
        painter.setOpacity(lift)
        painter.translate(64 + (10 if part == "右脚" else -10) * lift, 153)
        painter.rotate(-9 * lift)
        painter.setPen(QPen(QColor("#1e2630"), 1.6))
        painter.setBrush(QColor("#91d8c3"))
        painter.drawRoundedRect(QRectF(-27, -5, 54, 5), 3, 3)
        painter.setBrush(QColor("#edb774"))
        for x in (-17, 13):
            painter.drawEllipse(QRectF(x, -1, 5, 5))
        painter.restore()

    def draw_prop(self, painter, action, phase):
        if action in DANCE_CLIPS:
            action = DANCE
        if action != "戴墨镜" and action not in PROPS:
            return
        lift = math.sin(math.pi * phase)
        painter.save()
        painter.setOpacity(min(1., lift * 2))
        if action == "戴墨镜":
            painter.setTransform(self.transforms["头"])
            painter.setPen(QPen(QColor("#293044"), 5))
            painter.setBrush(QColor("#293044"))
            painter.drawLine(QPointF(144, 114), QPointF(166, 114))
            for x in (115, 160):
                painter.drawRoundedRect(QRectF(x, 103, 38, 25), 7, 7)
        else:
            glyph, color, anchor, size = PROPS[action]
            center = anchor - QPointF(0, 5 * lift)
            font = QFont("Segoe UI Emoji" if glyph in {"🏆", "🍭"} else "Segoe UI Symbol")
            font.setPixelSize(size)
            painter.setFont(font)
            painter.setPen(QPen(QColor("#25313b"), 1.3))
            painter.setBrush(QColor(color))
            painter.drawEllipse(center, size * .66, size * .66)
            painter.setPen(QColor("#234047"))
            painter.drawText(QRectF(center.x() - size, center.y() - size, 2 * size, 2 * size),
                             Qt.AlignmentFlag.AlignCenter, glyph)
        painter.restore()

    def draw_ball(self, painter, action, phase):
        center = self.transforms["左手"].map(BALL_HOME)
        spin, opacity = 0., 1.
        if action == "拍球":
            bounce = abs(math.sin(2 * math.pi * phase))
            center += QPointF(-3 * bounce, 27 * bounce)
            spin = 140 * phase
        elif action == "低位运球":
            bounce = abs(math.sin(6 * math.pi * phase))
            center += QPointF(0, 15 * bounce)
            spin = 240 * phase
        elif action in ("换手运球", "背后运球"):
            cross = math.sin(math.pi * phase)**2
            target = self.transforms["右手"].map(QPointF(235, 246))
            center = center * (1 - cross) + target * cross
            center += QPointF(0, 18 * math.sin(2 * math.pi * phase)**2 if action == "换手运球" else 1.)
            spin = 260 * phase
        elif action == "抛接球":
            center -= QPointF(9 * math.sin(2 * math.pi * phase), 38 * math.sin(math.pi * phase)**2)
            spin = 300 * phase
        elif action in ("举旗", "举奖杯", "鼓掌"):
            opacity = 1 - math.sin(math.pi * phase)
        elif action == "转球":
            spin = 360 * phase
        elif action == "投篮" and phase >= .30:
            if phase < .79:
                launch = QTransform().translate(LEFT_SHOULDER.x(), LEFT_SHOULDER.y()).rotate(122)
                start = PET_ORIGIN + (launch.map(BALL_HOME - LEFT_SHOULDER) - QPointF(0, 34)) * PET_SCALE
                flight = (phase - .30) / .49
                center = start * (1 - flight) + (HOOP_RIM + QPointF(0, 11)) * flight
                center -= QPointF(0, 140 * flight * (1 - flight))
                spin = 540 * flight
                opacity = min(1., (.79 - phase) / .08)
            else:
                opacity = max(0., (phase - .86) / .14)
        size = 56 * PET_SCALE
        self.ball_bounds = (QRectF() if opacity < .1 or (action == "背后运球" and .22 < phase < .78)
                            else QRectF(center.x()-size/2, center.y()-size/2, size, size))
        if opacity > 0:
            painter.save()
            painter.setOpacity(opacity)
            painter.translate(center)
            painter.rotate(spin)
            painter.drawPixmap(QRectF(-size/2, -size/2, size, size), self.ball_layer, QRectF(self.ball_layer.rect()))
            painter.restore()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_Source)
        painter.drawPixmap(0, 0, self.frame)

    def part_at(self, position):
        if PHONE_HIT.contains(position):
            return "电话"
        if self.ball_bounds.contains(position):
            ball_point = position - self.ball_bounds.center()
            if math.hypot(ball_point.x(), ball_point.y()) <= self.ball_bounds.width() / 2:
                return "篮球"
        for name, transform in reversed(self.transforms.items()):
            local = transform.inverted()[0].map(position)
            _, _, pixels = self.layers[name]
            x, y = math.floor(local.x() * 2), math.floor(local.y() * 2)
            if pixels.valid(x, y) and pixels.pixelColor(x, y).alpha() > 64:
                return name
        # 轮廓抗锯齿和绘制的道具有可见像素，但可能不属于某个关节图层。
        return "身体" if self.region.contains(position.toPoint()) else None

    def open_chat_from_double_click(self):
        self.click_timer.stop()
        if self.pending_click is not None:
            _, self.action = self.pending_click
            self.pending_click = None
            self.render_frame()
        self.press = None
        self.double_click_handled = True
        self.clicked.emit()

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            part = self.part_at(event.position())
            if part:
                self.double_click_handled = False
                if (part != "电话" and self.pending_click is not None
                        and (event.position() - self.pending_click[0]).manhattanLength() < QApplication.startDragDistance()):
                    self.open_chat_from_double_click()
                    return
                self.press = (event.globalPosition().toPoint(), self.pos(), part, self.action is not None)
                self.dragged = False

    def mouseMoveEvent(self, event):
        if self.press is None:
            part = self.part_at(event.position())
            if part == "电话":
                tip = CALL_LABELS[self.call_state] + " Jarvis"
            elif part:
                tip = ("单击停止动作" if self.action else "单击随机互动") + "，双击打开聊天"
            else:
                tip = ""
            self.setToolTip(tip)
            return
        start, origin, part, _ = self.press
        if part == "电话":
            return
        current = event.globalPosition().toPoint()
        offset = current - start
        if offset.manhattanLength() >= QApplication.startDragDistance():
            self.dragged = True
        if self.dragged:
            self.click_timer.stop()
            self.pending_click = None
            screen = QApplication.screenAt(current)
            if screen:
                self.move(self.clamp_position(origin + offset, screen))
                if self.frame.devicePixelRatio() != self.devicePixelRatioF():
                    self.render_frame()

    def mouseDoubleClickEvent(self, event):
        if self.double_click_handled:
            return
        part = self.part_at(event.position())
        if (event.button() == Qt.MouseButton.LeftButton and not self.dragged
                and part is not None and part != "电话"):
            self.open_chat_from_double_click()
        else:
            super().mouseDoubleClickEvent(event)

    def clear_pending_click(self):
        self.pending_click = None

    def mouseReleaseEvent(self, event):
        if self.double_click_handled:
            self.double_click_handled = False
            return
        if event.button() != Qt.MouseButton.LeftButton or self.press is None:
            return
        _, _, part, stop = self.press
        self.press = None
        if self.dragged:
            self.save_position()
        elif part == "电话":
            if self.part_at(event.position()) == "电话":
                self.call_clicked.emit()
        else:
            # 先响应单击，在系统双击间隔内保留点击前的动作。
            self.pending_click = (event.position(), self.action)
            if stop:
                self.action = None
                self.render_frame()
            else:
                self.play_action(part, time.monotonic())
            self.click_timer.start(QApplication.doubleClickInterval())
