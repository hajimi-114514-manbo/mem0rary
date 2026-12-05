# icons.py - monochrome vector icons drawn with QPainter
#
# Why not text glyphs:
#   U+1F5C4 / U+1F5D1 etc. are emoji codepoints. Windows resolves them through
#   the colour emoji font, so they arrive tinted (the archive glyph came out
#   purple) and cannot be recoloured by the stylesheet. Even "monochrome" arrows
#   like U+21BB depend on which font wins the fallback.
#
# Drawing them removes both problems: the stroke colour is ours, the weight
# matches the 13 px UI text, and a checked state is just a second colour.
import math

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QIcon, QPainter, QPainterPath, QPen, QPixmap


def _canvas(size, scale=2):
    """Render at 2x and let Qt downscale, so strokes stay crisp."""
    pm = QPixmap(size * scale, size * scale)
    pm.fill(Qt.GlobalColor.transparent)
    pm.setDevicePixelRatio(scale)
    return pm


def _pen(color, width=1.5):
    p = QPen(color)
    p.setWidthF(width)
    p.setCapStyle(Qt.PenCapStyle.RoundCap)
    p.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    return p


def trash(color, size=16):
    """Archive/bin outline: lid, body, two ribs."""
    pm = _canvas(size)
    pt = QPainter(pm)
    pt.setRenderHint(QPainter.RenderHint.Antialiasing)
    pt.setPen(_pen(color, 1.4))
    pt.setBrush(Qt.BrushStyle.NoBrush)

    s = size
    m = s * 0.18                       # side margin
    top = s * 0.27                     # body top
    bottom = s * 0.84

    # lid
    pt.drawLine(QPointF(m, top), QPointF(s - m, top))
    # handle
    pt.drawLine(QPointF(s * 0.36, top), QPointF(s * 0.36, s * 0.17))
    pt.drawLine(QPointF(s * 0.64, top), QPointF(s * 0.64, s * 0.17))
    pt.drawLine(QPointF(s * 0.36, s * 0.17), QPointF(s * 0.64, s * 0.17))

    # body (slightly tapered)
    path = QPainterPath()
    path.moveTo(QPointF(m + s * 0.03, top))
    path.lineTo(QPointF(m + s * 0.08, bottom))
    path.lineTo(QPointF(s - m - s * 0.08, bottom))
    path.lineTo(QPointF(s - m - s * 0.03, top))
    pt.drawPath(path)

    # ribs
    for fx in (0.40, 0.60):
        pt.drawLine(QPointF(s * fx, top + s * 0.12),
                    QPointF(s * fx, bottom - s * 0.10))

    pt.end()
    return pm


def refresh(color, size=16):
    """Circular arrow, gap at the top-right, arrowhead on the end."""
    pm = _canvas(size)
    pt = QPainter(pm)
    pt.setRenderHint(QPainter.RenderHint.Antialiasing)
    pt.setPen(_pen(color, 1.4))
    pt.setBrush(Qt.BrushStyle.NoBrush)

    s = size
    r = s * 0.31
    c = QPointF(s / 2.0, s / 2.0)
    rect = QRectF(c.x() - r, c.y() - r, r * 2, r * 2)

    # arc from 55 deg to 370 deg (Qt angles are 1/16 deg, CCW from 3 o'clock)
    pt.drawArc(rect, int(55 * 16), int(300 * 16))

    # arrowhead at the arc start
    a = math.radians(55)
    tip = QPointF(c.x() + r * math.cos(a), c.y() - r * math.sin(a))
    h = s * 0.13
    pt.drawLine(tip, QPointF(tip.x() - h, tip.y() - h * 0.15))
    pt.drawLine(tip, QPointF(tip.x() + h * 0.35, tip.y() - h * 0.95))

    pt.end()
    return pm


def plus(color, size=16):
    """Plus sign, for the new-session affordance."""
    pm = _canvas(size)
    pt = QPainter(pm)
    pt.setRenderHint(QPainter.RenderHint.Antialiasing)
    pt.setPen(_pen(color, 1.6))
    s = size
    m = s * 0.24
    pt.drawLine(QPointF(m, s / 2), QPointF(s - m, s / 2))
    pt.drawLine(QPointF(s / 2, m), QPointF(s / 2, s - m))
    pt.end()
    return pm


def as_icon(painter, color, size=16):
    """Wrap a painter function into a QIcon."""
    return QIcon(painter(color, size))


# name -> painter, so callers can ask by string
REGISTRY = {
    "trash": trash,
    "refresh": refresh,
    "plus": plus,
}


def make(name, color, size=16):
    fn = REGISTRY.get(name)
    if not fn:
        return QIcon()
    return QIcon(fn(color, size))


if __name__ == "__main__":
    import os
    import sys

    os.environ.pop("QT_QPA_PLATFORM", None)
    from PySide6.QtWidgets import QApplication, QLabel
    from PySide6.QtCore import QTimer

    app = QApplication(sys.argv)
    lab = QLabel()
    lab.setStyleSheet("background:#1a1d24; padding:8px;")
    # compose the three icons on one strip for a quick visual check
    strip = QPixmap(200, 40)
    strip.fill(Qt.GlobalColor.transparent)
    x = 8
    for name in ("trash", "refresh", "plus"):
        pm = REGISTRY[name]("#c2cad6", 24)
        p = QPainter(strip)
        p.drawPixmap(x, 8, pm)
        p.end()
        x += 40
    out = os.path.join(os.path.dirname(os.path.dirname(
        os.path.dirname(os.path.abspath(__file__)))), "docs", "icons.png")
    os.makedirs(os.path.dirname(out), exist_ok=True)
    strip.save(out, "PNG")
    print("saved:", out)
