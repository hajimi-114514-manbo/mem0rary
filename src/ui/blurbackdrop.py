# blurbackdrop.py - real background blur without a system backdrop
#
# Why this exists: every system blur (Mica, Acrylic) follows the SYSTEM theme, so
# on a light-mode Windows they paint a light backdrop behind a dark palette. The
# only way to get a dark blurred backdrop regardless of system theme is to do it
# ourselves:
#
#   1. exclude the window from screen capture  (WDA_EXCLUDEFROMCAPTURE)
#   2. grab the pixels that are now behind it  (BitBlt from the screen DC)
#   3. blur them                               (downscale -> blur -> upscale)
#   4. paint the result as the window background
#
# Step 1 is what makes this work: without it the capture would contain the window
# itself and blur would feed back on itself.
#
# Performance note: a full-resolution Gaussian blur is too slow to run on a timer.
# Downscaling 8x first cuts the pixel count 64x, and blurring a small image then
# scaling back up is both faster and visually equivalent for a backdrop.
import ctypes
import sys
from ctypes import wintypes

from PySide6.QtCore import QPoint, QRect, QTimer, Qt
from PySide6.QtGui import QColor, QImage, QPainter, QPixmap
from PySide6.QtWidgets import QWidget

WDA_EXCLUDEFROMCAPTURE = 0x00000011
SRCCOPY = 0x00CC0020
HALFTONE = 4

_gdi = ctypes.windll.gdi32
_user = ctypes.windll.user32


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [("biSize", ctypes.c_uint32),
                ("biWidth", ctypes.c_int32),
                ("biHeight", ctypes.c_int32),
                ("biPlanes", ctypes.c_uint16),
                ("biBitCount", ctypes.c_uint16),
                ("biCompression", ctypes.c_uint32),
                ("biSizeImage", ctypes.c_uint32),
                ("biXPelsPerMeter", ctypes.c_int32),
                ("biYPelsPerMeter", ctypes.c_int32),
                ("biClrUsed", ctypes.c_uint32),
                ("biClrImportant", ctypes.c_uint32)]


def exclude_from_capture(widget):
    """Hide this window from screen capture so we can grab what is behind it.

    Tradeoff worth knowing: this also hides the window from screen-sharing and
    recording tools on this machine. It is the price of true background blur
    without a system backdrop.
    """
    if sys.platform != "win32":
        return False
    try:
        return bool(_user.SetWindowDisplayAffinity(
            wintypes.HWND(int(widget.winId())), WDA_EXCLUDEFROMCAPTURE))
    except Exception:
        return False


def capture_region(x, y, w, h, downscale=1):
    """Grab a screen region as a QImage, optionally downscaled during the copy.

    StretchBlt with HALFTONE does the averaging inside GDI, so only the small
    result is ever copied to CPU memory: at downscale=8 a 1320x860 window costs
    0.07 MB of transfer instead of 4.5 MB. The screen read itself still costs
    ~12 ms (it is a GPU->CPU readback), which is why callers must not do this on
    a timer -- see BlurBackdrop.refresh().
    """
    if w <= 0 or h <= 0:
        return QImage()

    tw = max(1, int(w // downscale))
    th = max(1, int(h // downscale))

    hdc_screen = _user.GetDC(0)
    if not hdc_screen:
        return QImage()
    hdc_mem = _gdi.CreateCompatibleDC(hdc_screen)
    hbmp = _gdi.CreateCompatibleBitmap(hdc_screen, tw, th)
    old = _gdi.SelectObject(hdc_mem, hbmp)

    try:
        if downscale > 1:
            _gdi.SetStretchBltMode(hdc_mem, HALFTONE)
        _gdi.StretchBlt(hdc_mem, 0, 0, tw, th, hdc_screen, int(x), int(y),
                        int(w), int(h), SRCCOPY)

        bmi = BITMAPINFOHEADER()
        bmi.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        bmi.biWidth = tw
        bmi.biHeight = -th
        bmi.biPlanes = 1
        bmi.biBitCount = 32
        bmi.biCompression = 0

        buf = ctypes.create_string_buffer(tw * th * 4)
        _gdi.GetDIBits(hdc_mem, hbmp, 0, th, buf, ctypes.byref(bmi), 0)

        img = QImage(buf.raw, tw, th, tw * 4, QImage.Format.Format_ARGB32)
        return img.copy()
    finally:
        _gdi.SelectObject(hdc_mem, old)
        _gdi.DeleteObject(hbmp)
        _gdi.DeleteDC(hdc_mem)
        _user.ReleaseDC(0, hdc_screen)


def blur_image(img, downscale=8, radius=6):
    """Blur by scaling down, blurring small, scaling up.

    Equivalent to a wide Gaussian on a backdrop, but ~50x cheaper than blurring at
    full resolution.
    """
    if img.isNull():
        return img

    w, h = img.width(), img.height()
    sw = max(1, w // downscale)
    sh = max(1, h // downscale)

    small = img.scaled(sw, sh, Qt.AspectRatioMode.IgnoreAspectRatio,
                       Qt.TransformationMode.SmoothTransformation)
    # Qt has no standalone blur; the smooth downscale already averages, and the
    # smooth upscale interpolates, so two passes give a usable soft result.
    for _ in range(2):
        small = small.scaled(max(1, small.width() // 2), max(1, small.height() // 2),
                             Qt.AspectRatioMode.IgnoreAspectRatio,
                             Qt.TransformationMode.SmoothTransformation)
    return small.scaled(w, h, Qt.AspectRatioMode.IgnoreAspectRatio,
                        Qt.TransformationMode.SmoothTransformation)


class BlurBackdrop(QWidget):
    """Bottom layer that paints a blurred copy of the desktop behind the window.

    Cost model, measured on this machine at 1320x860:
        StretchBlt readback  ~12 ms   (GPU framebuffer -> CPU; the floor)
        blur at 1/8 scale    ~1  ms
        QPixmap upload       ~1  ms
    A 120 ms refresh timer therefore burned ~14% of a core continuously, which is
    why this class does NOT poll. It captures only when something actually
    changed:

        * geometry changed (move/resize)
        * the window became active or was first shown
        * explicitly asked to refresh()

    A static window costs nothing. During a drag the capture is throttled by
    DRAG_INTERVAL_MS so the window still feels responsive.
    """

    DRAG_INTERVAL_MS = 180

    def __init__(self, window, tint=(18, 20, 26), tint_alpha=140, downscale=8):
        super().__init__(window)
        # `window` is the widget this backdrop is parented INTO (usually the
        # central widget, so it shares a stacking context with the panels).
        #
        # But geometry() of a child is in PARENT coordinates -- (0,0) for the
        # central widget -- while the capture needs SCREEN coordinates. Using the
        # child's rect grabbed whatever sat at the screen's top-left corner, which
        # is why the result was pure black.
        #
        # So: parent for stacking, top-level for coordinates.
        self._host = window
        self._win = window.window()
        self._tint = QColor(*tint)
        self._tint.setAlpha(tint_alpha)
        self._downscale = downscale
        self._pix = QPixmap()
        self._last_geo = QRect()
        self._last_capture = 0.0   # monotonic seconds

        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, True)
        self.setAutoFillBackground(False)

        # one-shot coalescer for move bursts, not a poll
        self._pending = QTimer(self)
        self._pending.setSingleShot(True)
        self._pending.timeout.connect(self.refresh)

    def start(self):
        exclude_from_capture(self._win)
        self.refresh()

    def stop(self):
        self._pending.stop()

    def notify_moved(self):
        """Called by the host on moveEvent/resizeEvent/showEvent."""
        if self._pending.isActive():
            return
        # throttle: a drag fires dozens of move events per second
        import time
        now = time.monotonic()
        elapsed = (now - self._last_capture) * 1000
        wait = max(0, int(self.DRAG_INTERVAL_MS - elapsed))
        self._pending.start(wait)

    def refresh(self):
        """Capture, blur, and repaint. Only called when something changed."""
        import time
        win = self._win
        if not win.isVisible():
            return
        g = win.geometry()
        if g.width() <= 0 or g.height() <= 0:
            return

        dpr = win.devicePixelRatioF() or 1.0
        # map the host's local rect to screen so the capture lines up with where
        # the blurred surface is actually drawn
        tl = self._host.mapToGlobal(self._host.rect().topLeft())
        w_px = int(self._host.width() * dpr)
        h_px = int(self._host.height() * dpr)
        img = capture_region(int(tl.x() * dpr), int(tl.y() * dpr),
                             w_px, h_px, downscale=self._downscale)
        if img.isNull():
            return

        # a light extra pass smooths the GDI averaging into a real blur
        for _ in range(2):
            img = img.scaled(max(1, img.width() // 2), max(1, img.height() // 2),
                             Qt.AspectRatioMode.IgnoreAspectRatio,
                             Qt.TransformationMode.SmoothTransformation)
        img = img.scaled(w_px, h_px,
                         Qt.AspectRatioMode.IgnoreAspectRatio,
                         Qt.TransformationMode.SmoothTransformation)
        img.setDevicePixelRatio(dpr)

        self._pix = QPixmap.fromImage(img)
        self._last_geo = g
        self._last_capture = time.monotonic()
        self.resize(self._host.size())
        self.lower()
        self.update()

    def paintEvent(self, _e):
        if self._pix.isNull():
            return
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        p.drawPixmap(self.rect(), self._pix)
        p.fillRect(self.rect(), self._tint)
        p.end()


if __name__ == "__main__":
    import os
    import time

    os.environ.pop("QT_QPA_PLATFORM", None)
    from PySide6.QtWidgets import QApplication, QLabel, QVBoxLayout

    app = QApplication(sys.argv)

    win = QWidget()
    win.setWindowTitle("背景模糊测试")
    win.resize(760, 420)
    win.setStyleSheet("background: transparent;")

    bd = BlurBackdrop(win, tint=(18, 20, 26), tint_alpha=150)
    bd.setGeometry(0, 0, 760, 420)

    lab = QLabel("这是真的背景模糊（非系统亚克力）。窗口背后内容被截取并模糊。", win)
    lab.setStyleSheet("color: #eef2f8; font-size: 15px; background: transparent;")
    lab.setGeometry(30, 180, 700, 60)
    lab.raise_()

    win.show()

    def bench():
        t0 = time.time()
        for _ in range(10):
            bd.refresh()
        dt = (time.time() - t0) / 10 * 1000
        print(f"  单次刷新耗时: {dt:.1f} ms")
        print(f"  120ms 刷新一次的 CPU 占用约: {dt/120*100:.0f}%")
        app.quit()

    from PySide6.QtCore import QTimer
    QTimer.singleShot(1200, lambda: (bd.start(), QTimer.singleShot(600, bench)))
    sys.exit(app.exec())
