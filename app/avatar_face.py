"""在头像原图上绘制短暂的眨眼帧。"""
from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QColor, QPainterPath, QPen


def draw_avatar(painter, circle, image, phase):
    side = min(image.width(), image.height())
    src = QRectF((image.width()-side)/2, (image.height()-side)/2, side, side)
    painter.drawPixmap(circle, image, src)
    if not 0 <= phase < .36:
        return
    closed = min(1, phase / .12, (.36-phase) / .17)
    painter.save()
    painter.translate(circle.topLeft())
    painter.scale(circle.width()/400, circle.height()/400)
    # 轮廓以原图的 400 × 400 缩略图为坐标，避开刘海和头套。
    for left in (True, False):
        eye = QPainterPath()
        if left:
            x, width = 140, 94
            eye.moveTo(141, 207)
            eye.quadTo(174, 207, 211, 142)
            eye.cubicTo(248, 167, 242, 227, 194, 231)
            eye.quadTo(155, 232, 141, 207)
        else:
            x, width = 231, 94
            eye.moveTo(235, 181)
            eye.quadTo(236, 148, 261, 141)
            eye.quadTo(291, 185, 323, 193)
            eye.cubicTo(310, 240, 235, 246, 232, 203)
        eye.closeSubpath()
        painter.save()
        painter.setClipPath(eye, Qt.ClipOperation.IntersectClip)
        painter.fillPath(eye, QColor("#f4c85e"))
        k = side / 400
        region = QRectF(src.x()+x*k, src.y()+138*k, width*k, 98*k)
        painter.drawPixmap(QRectF(x, 138+62*closed, width, 98*(1-closed)), image, region)
        if closed > .72:
            lid = QPainterPath()
            lid.moveTo(x+4, 199)
            lid.quadTo(x+width/2, 215, x+width-5, 197)
            painter.strokePath(lid, QPen(QColor(33, 26, 24, min(255, round(255*(closed-.72)/.28))), 8))
        painter.restore()
    painter.restore()
