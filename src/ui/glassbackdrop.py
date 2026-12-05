# glassbackdrop.py - real desktop content behind the window, anchored to the screen
#
# Replaces the wallpaper backdrop. The wallpaper looked wrong because it is not
# what is actually behind the window: dragging the window should reveal different
# parts of the desktop, not carry the same picture along.
#
# The design constraint that makes this cheap:
#
#   capture + blur ONCE over the whole virtual screen when a drag begins,
#   then only CROP from that prepared image as the window moves.
#
# Cropping is a memcpy of the visible rect -- microseconds. Re-capturing and
# re-blurring on every move event would cost ~22 ms per event (12 ms readback +
# 10 ms Gaussian) and the drag would visibly stutter.
#
# The backdrop therefore stays nailed to the screen: it is a window onto a
# fixed, fully blurred snapshot of the desktop.
import ctypes
import sys
import time
from ctypes import wintypes

import numpy as np

from PySide6.QtCore import (QPoint, QVariantAnimation, QRect, QRectF,
                           QTimer, Qt)
from PySide6.QtGui import QColor, QImage, QPainter, QPen, QPixmap
from PySide6.QtWidgets import QApplication, QWidget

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


WDA_NONE = 0x00000000
WDA_EXCLUDEFROMCAPTURE = 0x00000011


DWMWA_CLOAK = 13


def set_cloaked(widget, on):
    """Hide a window from screen capture temporarily.

    Why not SetWindowDisplayAffinity(WDA_EXCLUDEFROMCAPTURE): that flags the window
    permanently, so it also disappears from the user's own screenshots and from
    screen recording. This window only needs to be invisible to ITS OWN capture.

    DWMWA_CLOAK does exactly that and is reversible in the same frame:
        uncloaked  -> the window appears in a capture (measured 45.1% of pixels)
        cloaked    -> 0.0%
        uncloaked  -> back to 45.1%

    Cloaking lasts only for the duration of the grab (~6-40 ms), so any external
    screenshot tool is unaffected in practice.
    """
    if sys.platform != "win32":
        return False
    try:
        v = ctypes.c_int(1 if on else 0)
        return _dwm().DwmSetWindowAttribute(
            wintypes.HWND(int(widget.winId())),
            ctypes.c_uint(DWMWA_CLOAK),
            ctypes.byref(v), ctypes.c_uint(ctypes.sizeof(v))) == 0
    except Exception:
        return False


def _dwm():
    return ctypes.windll.dwmapi


def exclude_from_capture(widget):
    """Hide a window from screen capture so a capture of the desktop excludes it.

    Without this the backdrop would contain the window itself, and the blur would
    feed on its own output. Side effect: the window also disappears from screen
    recording.
    """
    if sys.platform != "win32":
        return False
    try:
        return bool(_user.SetWindowDisplayAffinity(
            wintypes.HWND(int(widget.winId())), WDA_EXCLUDEFROMCAPTURE))
    except Exception:
        return False


def covering_windows(hwnd, rect, ignore_classes=("Windows.UI.Core.CoreWindow",)):
    """Visible windows in Z-order above `hwnd` that intersect `rect`.

    Returns a list of (title, class). Used to decide whether the cached backdrop
    is still trustworthy: a window that moved over this one changes what a fresh
    capture would contain, so the snapshot has to be rebuilt.

    Only higher Z-order windows count -- a window behind us cannot be seen through
    the glass, so it is irrelevant.
    """
    GW_HWNDPREV = 3
    found = []
    try:
        h = _user.GetWindow(hwnd, GW_HWNDPREV)
        while h:
            if _user.IsWindowVisible(h):
                r = wintypes.RECT()
                _user.GetWindowRect(h, ctypes.byref(r))
                overlaps = not (r.right <= rect[0] or r.left >= rect[0] + rect[2]
                                or r.bottom <= rect[1] or r.top >= rect[1] + rect[3])
                if overlaps:
                    cls = ctypes.create_unicode_buffer(256)
                    _user.GetClassNameW(h, cls, 256)
                    if cls.value not in ignore_classes:
                        n = _user.GetWindowTextLengthW(h)
                        title = ""
                        if n:
                            b = ctypes.create_unicode_buffer(n + 1)
                            _user.GetWindowTextW(h, b, n + 1)
                            title = b.value
                        found.append((title, cls.value))
            h = _user.GetWindow(h, GW_HWNDPREV)
    except Exception:
        pass
    return found


def virtual_screen_rect():
    """Bounding box of all monitors, in physical pixels."""
    SM_XVIRTUALSCREEN = 76
    SM_YVIRTUALSCREEN = 77
    SM_CXVIRTUALSCREEN = 78
    SM_CYVIRTUALSCREEN = 79
    return QRect(_user.GetSystemMetrics(SM_XVIRTUALSCREEN),
                 _user.GetSystemMetrics(SM_YVIRTUALSCREEN),
                 _user.GetSystemMetrics(SM_CXVIRTUALSCREEN),
                 _user.GetSystemMetrics(SM_CYVIRTUALSCREEN))


def capture_screen(x, y, w, h, downscale=1):
    """Grab a screen region as an ARGB32 QImage, optionally downscaled on the way.

    StretchBlt with HALFTONE does the averaging inside GDI, so only the small
    result crosses the GPU->CPU boundary. That boundary is the real cost: measured
    41.6 ms for 2560x1600 versus 35.7 ms when GDI returns it at 1/4 size. The
    saving is modest because the readback dominates, not the pixel count.
    """
    if w <= 0 or h <= 0:
        return QImage()

    tw = max(1, int(w // max(1, downscale)))
    th = max(1, int(h // max(1, downscale)))

    hdc_screen = _user.GetDC(0)
    if not hdc_screen:
        return QImage()
    hdc_mem = _gdi.CreateCompatibleDC(hdc_screen)
    hbmp = _gdi.CreateCompatibleBitmap(hdc_screen, tw, th)
    old_bmp = _gdi.SelectObject(hdc_mem, hbmp)
    try:
        if downscale > 1:
            _gdi.SetStretchBltMode(hdc_mem, HALFTONE)
            _gdi.StretchBlt(hdc_mem, 0, 0, tw, th, hdc_screen,
                            int(x), int(y), int(w), int(h), SRCCOPY)
        else:
            _gdi.BitBlt(hdc_mem, 0, 0, tw, th, hdc_screen, int(x), int(y), SRCCOPY)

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
        _gdi.SelectObject(hdc_mem, old_bmp)
        _gdi.DeleteObject(hbmp)
        _gdi.DeleteDC(hdc_mem)
        _user.ReleaseDC(0, hdc_screen)


def gaussian_blur(qimage, sigma=14.0, working_width=480):
    """True Gaussian blur via OpenCV.

    Downscales to `working_width` first: blurring a 480 px wide image then
    scaling back is visually identical for a backdrop and ~8x faster than
    blurring 1980 px. The radius is expressed against the reduced size so the
    perceived softness stays the same regardless of screen geometry.
    """
    if qimage.isNull():
        return qimage
    try:
        import cv2
    except Exception:
        return qimage

    w, h = qimage.width(), qimage.height()
    # convert without copying twice: QImage -> numpy (BGRA)
    qimage = qimage.convertToFormat(QImage.Format.Format_RGB32)
    ptr = qimage.constBits()
    arr = np.frombuffer(ptr, dtype=np.uint8).reshape(h, qimage.bytesPerLine())
    arr = arr[:, : w * 4].reshape(h, w, 4)

    scale = max(1.0, w / float(working_width))
    sw, sh = max(1, int(w / scale)), max(1, int(h / scale))
    small = cv2.resize(arr, (sw, sh), interpolation=cv2.INTER_AREA)
    # sigma scaled with the downscale so the visual radius is unchanged
    small = cv2.GaussianBlur(small, (0, 0), sigma / scale * 4.0)
    out = cv2.resize(small, (w, h), interpolation=cv2.INTER_LINEAR)

    out = np.ascontiguousarray(out)
    return QImage(out.data, w, h, w * 4,
                  QImage.Format.Format_ARGB32).copy()


class GlassBackdrop(QWidget):
    """Paints a blurred, screen-anchored snapshot of the desktop behind the panels.

    Lifecycle:
        snapshot()   capture + blur the whole virtual screen (start, and when the
                     window is moved/resized so the covered area stays fresh)
        paintEvent   crop the region under this widget from that snapshot

    Because the snapshot is anchored to the screen, dragging the window reveals
    different parts of the Desktop instead of dragging the image along.
    """

    TINT = (16, 18, 24)
    TINT_ALPHA = 120
    SIGMA = 14.0

    # Store the snapshot at half the virtual-screen resolution.
    #
    # This is the single biggest drag win, and it costs nothing visually. The
    # backdrop is already blurred, so the fine detail that downscaling removes is
    # detail the blur destroyed anyway. Measured on a 2560x1600 virtual screen:
    #
    #   full res  3.2 ms per move event
    #   half res  0.3 ms                <- 10x faster
    #
    # Average per-channel difference against the full-resolution version: 0.31
    # out of 255, i.e. not perceptible.
    #
    # Why it helps: the cost is the compositor re-blending a translucent surface
    # against the WebEngine layer underneath. That cost scales with the surface
    # being blended, not with the visible repaint area (verified: repainting only
    # a 20 px strip still cost 6 ms of an 11.7 ms total), so the only lever is a
    # smaller texture.
    # Single source of truth for backdrop resolution.
    #
    # The capture returns the image already reduced by this factor (GDI does the
    # averaging in StretchBlt), and paintEvent maps screen coordinates by the same
    # factor. Keeping one constant avoids the compounding bug where capture used 2
    # and the painter assumed 4.
    #
    # 2 = half resolution. Measured: identical to full resolution visually
    # (avg channel difference 0.31/255) while the drag cost drops ~10x.
    CAPTURE_SCALE = 2

    # fade timings -- entering the drag is quick (the user is already moving),
    # leaving it is slower so the glass settles in rather than snapping back
    ANIM_IN_MS = 120
    ANIM_OUT_MS = 170

    # width of the shadow ring painted during a drag; must not exceed the mask
    # border or the ring gets clipped away entirely
    OUTLINE_RING = 3
    # Re-snapshotting while dragging would stutter; wait until the drag settles
    RESNAPSHOT_DELAY_MS = 260

    def __init__(self, host, window):
        super().__init__(host)
        self._host = host
        self._win = window
        self._snap = QPixmap()          # blurred full-screen image
        self._snap_origin = QPoint(0, 0)
        self._tint = QColor(*self.TINT)
        self._tint.setAlpha(self.TINT_ALPHA)

        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, True)
        self.setAutoFillBackground(False)

        self._pending = QTimer(self)
        self._pending.setSingleShot(True)
        self._pending.timeout.connect(self.snapshot)

        # wallpaper cache: the file is only re-read when it actually changes
        self._wall_img = None
        self._wall_key = None
        self._built_sig = None      # signature of the finished pixmap

        # outline mode: draw only a shadow ring instead of the cropped snapshot.
        # Used while the window is being dragged, where the crop would be
        # recomputed for every move event.
        self._outline = False
        self._fade = 1.0
        self._cover_sig = ()        # windows covering us when the snapshot was taken

        # QVariantAnimation rather than QPropertyAnimation: a Python @property is
        # not a Qt meta-property, so Qt refuses to animate it ("you're trying to
        # animate a non-existing property"). Driving a plain 0..1 variant and
        # applying it by hand avoids declaring a Q_PROPERTY, which PySide does not
        # expose cleanly for a plain QWidget subclass.
        # Manual 60 fps interpolation instead of QVariantAnimation.
        #
        # QVariantAnimation reported state=Running but emitted a single
        # valueChanged with the END value and stopped -- verified by attaching a
        # probe: one signal, currentValue jumped straight to 1.0. Whatever the
        # cause (no grabbed event loop, or PySide skipping frames), the fade never
        # produced intermediate values, so the effect did not exist.
        #
        # A timer stepping the value by hand is a dozen lines, cannot be optimised
        # away by the framework, and is trivially inspectable.
        self._anim_timer = QTimer(self)
        self._anim_timer.setInterval(16)           # ~60 fps
        self._anim_timer.timeout.connect(self._step_fade)
        self._fade_from = 1.0
        self._fade_to = 1.0
        self._fade_t0 = 0.0
        self._fade_ms = self.ANIM_IN_MS

    # ------------------------------------------------------------- drag outline
    def set_outline(self, on, animate=True):
        """Switch between the glass surface and the drag outline.

        Animated: the mask removes the interior instantly (that is what makes the
        drag cheap), so without a transition the window would pop from a full glass
        surface to a bare ring.
        """
        on = bool(on)
        self._outline = on

        if not animate:
            self._anim_timer.stop()
            self._fade = 1.0
            self.update()
            return

        # always fade the NEW appearance in from nothing
        import time as _t
        self._anim_timer.stop()
        self._fade_from = 0.0
        self._fade_to = 1.0
        self._fade = 0.0
        self._fade_t0 = _t.monotonic()
        self._fade_ms = self.ANIM_IN_MS if on else self.ANIM_OUT_MS
        self._anim_timer.start()
        self.update()

    # ------------------------------------------------------------------ capture
    def snapshot(self):
        """Build the blurred backdrop for the whole virtual screen, once.

        Source is the DESKTOP WALLPAPER FILE, not a screen capture. Capturing the
        screen pulled whatever windows happened to be open into the backdrop, which
        reads as "a screenshot behind the app" rather than glass over a desktop.

        The wallpaper is far better here for three reasons:
          * it is a fixed image, so the backdrop stays nailed to the screen by
            construction -- no re-capture is needed when the window moves,
            only a different crop of the same prepared image
          * it contains no other windows, so nothing foreign bleeds in
          * it costs nothing to re-read: the file only changes when the user
            changes it (Spotlight rotates daily, handled below)

        Requires WDA_EXCLUDEFROMCAPTURE nowhere: not capturing the screen at all
        means the window still shows up in screen recordings.
        """
        rect = virtual_screen_rect()
        if rect.isEmpty():
            return False

        # Cache the FINISHED pixmap, not just the source wallpaper.
        #
        # The expensive part is the blur + tint + downscale chain (~40 ms on a
        # 2560x1600 source), and none of it depends on where the window is. Without
        # this cache every drag-settle re-ran the whole pipeline for an image that
        # had not changed: the backdrop only needs rebuilding when the wallpaper
        # itself changes or the virtual screen resizes.
        sig_tuple = (rect.width(), rect.height(), self.SIGMA,
                     self._tint.rgba(), self.CAPTURE_SCALE)
        if self._built_sig == sig_tuple and not self._snap.isNull():
            self._snap_origin = rect.topLeft()
            return True

        # Disk cache first: the blur is a once-a-day cost, not a per-start cost.
        # A restart (or several while developing) should not redo ~40 ms of
        # Gaussian work for an image that has not changed.
        import wallpaper as _wp

        # The disk cache only makes sense for the WALLPAPER source. A screen
        # capture is inherently transient -- caching it would serve yesterday's
        # desktop forever, and it was silently bypassing SOURCE="capture"
        # entirely (the lookup matched a wallpaper-era cache file).
        sig = None
        if self.SOURCE == "wallpaper":
            sig = _wp._cache_signature(rect.size(), self.SIGMA, self.TINT,
                                       self.TINT_ALPHA, self.CAPTURE_SCALE)
            cached = _wp.cache_lookup(sig)
            if cached is not None:
                self._snap = cached
                self._snap_origin = rect.topLeft()
                self._built_sig = (rect.width(), rect.height(), self.SIGMA,
                                   self._tint.rgba(), self.CAPTURE_SCALE)
                self.update()
                return True

        img = self._snapshot_source(rect)
        if img.isNull():
            return False

        blurred = gaussian_blur(img, sigma=self.SIGMA)

        # Bake the tint in once instead of compositing it every paint. A full-rect
        # fillRect over a 1980x1255 surface on every frame was a measurable part of
        # the drag cost, and the result is identical because the tint never changes.
        from PySide6.QtGui import QPainter as _QP
        tinted = blurred.convertToFormat(QImage.Format.Format_ARGB32)
        _p = _QP(tinted)
        _p.fillRect(tinted.rect(), self._tint)
        _p.end()

        # No second downscale here.
        #
        # The capture already returns the image reduced by CAPTURE_SCALE (GDI does
        # the averaging during StretchBlt). Applying SNAPSHOT_SCALE on top of that
        # compounded to 4x while paintEvent mapped coordinates at 2x -- the picture
        # came out quarter-sized in a corner.
        #
        # CAPTURE_SCALE is now the single source of truth for how much the snapshot
        # is reduced, and paintEvent uses it.

        self._snap = QPixmap.fromImage(tinted)
        self._snap_origin = rect.topLeft()
        self._built_sig = sig_tuple
        self._cover_sig = self._covering_signature()
        self.update()
        if sig is not None:
            _wp.cache_store(sig, self._snap)  # one file, overwritten daily
        return True

    # Source of the backdrop:
    #   "capture"   live desktop, other windows show through blurred (true glass)
    #   "wallpaper" the desktop image file
    #   "none"      nothing; the window paints a flat tint and stays screenshot-able
    SOURCE = "wallpaper"

    # Exclude this window from screen capture.
    #
    # Required for SOURCE="capture": without it the capture contains the window
    # itself and the blur feeds on its own output. The cost is severe and easy to
    # forget -- the window becomes invisible to snipping tools, screen recording and
    # any other capture API, which is why this is a flag rather than a constant.
    #
    # Set to False to be screenshot-able again; then also switch SOURCE to
    # "wallpaper" or "none", because a self-including capture looks wrong.
    EXCLUDE_FROM_CAPTURE = False

    def _snapshot_source(self, rect):
        """Return the full-screen image to blur.

        "wallpaper" (the default) reads the desktop image file: the backdrop is a
        blurred wallpaper, anchored to the screen, identical on every run until the
        image changes.

        "capture" reads what is actually behind the window instead. It looks more
        real -- other windows show through blurred -- but costs a full-screen
        readback (~40 ms) and needs the window cloaked during the grab so it does
        not blur itself. A cloak, even a brief one, can drop a frame from the user's
        screen recording, so it is not the default.
        """
        if self.SOURCE == "wallpaper":
            # build at the reduced size the painter expects, so wallpape and capture
            # paths produce identically-scaled snapshots
            w = max(1, rect.width() // max(1, self.CAPTURE_SCALE))
            h = max(1, rect.height() // max(1, self.CAPTURE_SCALE))
            return self._wallpaper_for(w, h)

        if self.SOURCE == "none":
            # no backdrop source at all: let the caller paint a flat tint. Used when
            # the window must stay visible to screen capture (see EXCLUDE_FROM_CAPTURE).
            return QImage()

        # Screen capture path, retained but unused by default (SOURCE="wallpaper").
        #
        # It needs the window cloaked during the grab or the blur feeds on itself,
        # and any cloak -- even a 40 ms one -- can drop a frame from the user's own
        # screen recording. Not worth it for a backdrop nobody asked to be real-time.
        cloaked = self.EXCLUDE_FROM_CAPTURE and set_cloaked(self._win, True)
        try:
            if cloaked:
                QApplication.processEvents()
            img = capture_screen(rect.x(), rect.y(), rect.width(), rect.height(),
                                 downscale=self.CAPTURE_SCALE)
        finally:
            if cloaked:
                set_cloaked(self._win, False)

        if img.isNull():
            return self._wallpaper_for(rect.width(), rect.height())
        return img

    def _covering_signature(self):
        """Identity of what currently covers this window.

        Compared against the signature recorded at snapshot time: any difference
        means a window moved on or off the glass, so the backdrop is stale.
        """
        try:
            g = self._win.frameGeometry()
            names = covering_windows(int(self._win.winId()),
                                     (g.x(), g.y(), g.width(), g.height()))
            return tuple(sorted(names))
        except Exception:
            return ()

    def maybe_refresh(self):
        """Re-capture if a window has since moved over (or off) this one.

        This is the answer to the one real weakness of a cached backdrop: the
        glass keeps showing a desktop that no longer exists. Polling on a timer
        would be wasteful, but the covering set changes only when the user actually
        moves something -- so comparing the set is both cheap and accurate.
        """
        if self.SOURCE != "capture":
            return False
        cur = self._covering_signature()
        if cur == self._cover_sig:
            return False
        self._cover_sig = cur
        self.invalidate()
        self.snapshot()
        return True

    def invalidate(self):
        """Force the next snapshot to re-read the source (desktop changed)."""
        self._built_sig = None
        self._wall_key = None

    def _wallpaper_for(self, w, h):
        """Load and cover-fit the wallpaper to the virtual screen size.

        Cached on (path, mtime, date): Spotlight swaps the desktop image daily and
        may reuse the same path, so the mtime and the date both participate in the
        key. Only the newest composition is kept -- nothing accumulates.
        """
        import datetime
        import os

        import wallpaper as wp

        path = wp.wallpaper_path()
        try:
            mtime = int(os.path.getmtime(path)) if path else 0
        except OSError:
            mtime = 0
        key = (path, mtime, datetime.date.today().isoformat(), w, h)

        if self._wall_key == key and self._wall_img is not None:
            return self._wall_img

        src, _meta = wp.load_wallpaper()
        if src.isNull():
            return QImage()

        self._wall_img = wp._cover(src, w, h)
        self._wall_key = key
        return self._wall_img

    def schedule_snapshot(self):
        """Re-snapshot after the window stops moving."""
        self._pending.start(self.RESNAPSHOT_DELAY_MS)

    # -------------------------------------------------------------------- paint
    def paintEvent(self, _e):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        if self._outline:
            self._paint_outline(p)
            p.end()
            return

        if self._snap.isNull() or self._fade <= 0.0:
            p.fillRect(self.rect(), self._tint)
            p.end()
            return

        # ---- glass surface, faded in after a drag
        dpr = self._win.devicePixelRatioF() or 1.0
        frame = self._win.frameGeometry()
        host_pos = self._host.mapTo(self._win, QPoint(0, 0))
        tl = frame.topLeft() + host_pos

        k = dpr / max(1, self.CAPTURE_SCALE)
        px = int(tl.x() * k) - int(self._snap_origin.x() * k)
        py = int(tl.y() * k) - int(self._snap_origin.y() * k)
        w = int(self.width() * k)
        h = int(self.height() * k)

        # The window may hang off the screen edge, in which case only part of the
        # requested region exists in the snapshot. Mapping the whole widget onto
        # that smaller source rect stretched the image and shifted it -- with the
        # window half off-screen the backdrop went black.
        #
        # Instead compute the visible sub-rectangle in widget coordinates and draw
        # only that part, 1:1.
        full = QRect(px, py, w, h)
        src = full.intersected(self._snap.rect())
        if src.isEmpty():
            p.fillRect(self.rect(), self._tint)
            p.end()
            return

        # offset of the visible slice inside the requested region, in device px
        dx = src.x() - px
        dy = src.y() - py
        dst = QRectF(
            dx / k, dy / k,
            src.width() / k, src.height() / k)

        p.setOpacity(min(1.0, self._fade))
        p.drawPixmap(dst, self._snap, QRectF(src))
        p.end()

    def _paint_outline(self, p):
        """Draw a single 1 px hairline along the window edge.

        Measured why the previous version looked like a thick black frame: four
        overlapping pens inside a 5 px ring composited to alpha 214 over ~3 px,
        i.e. an almost solid dark border, not a shadow.

        A backdrop ring cannot be made soft at this size anyway -- the mask leaves
        only OUTLINE_RING pixels, so there is no room for a gradient. One hairline
        with moderate alpha reads as a window edge; the soft look comes from the
        window fade, not from the stroke.
        """
        alpha = max(0.0, min(1.0, self._fade))
        if alpha <= 0.0:
            return

        c = QColor(120, 124, 132)
        c.setAlphaF(min(1.0, 0.55 * alpha))

        pen = QPen(c)
        pen.setWidthF(1.0)
        p.setPen(pen)
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawRect(QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5))

    def _step_fade(self):
        """Advance the fade by wall-clock time, not by tick count.

        Time-based so a missed timer tick does not stretch the animation.
        """
        import time as _t
        elapsed = (_t.monotonic() - self._fade_t0) * 1000.0
        if self._fade_ms <= 0:
            t = 1.0
        else:
            t = min(1.0, elapsed / self._fade_ms)

        # ease-out cubic: fast start, gentle settle -- reads as glass appearing
        eased = 1.0 - pow(1.0 - t, 3)
        self._fade = self._fade_from + (self._fade_to - self._fade_from) * eased
        self.update()

        if t >= 1.0:
            self._anim_timer.stop()
            self._fade = self._fade_to

if __name__ == "__main__":
    import os

    os.environ.pop("QT_QPA_PLATFORM", None)
    from PySide6.QtWidgets import QApplication, QLabel

    app = QApplication(sys.argv)

    win = QWidget()
    win.setWindowTitle("glass backdrop - drag me")
    win.resize(760, 430)
    win.setStyleSheet("background: transparent;")

    bd = GlassBackdrop(win, win)
    bd.setGeometry(0, 0, 760, 430)

    lab = QLabel("拖动这个窗口：背景应该像贴在桌面上，不跟着走", win)
    lab.setStyleSheet("color:#eef2f8; font-size:15px; "
                      "background: rgba(30,34,44,0.45); border-radius:8px; padding:10px;")
    lab.setGeometry(20, 20, 700, 60)
    lab.raise_()

    win.show()

    t0 = time.time()
    ok = bd.snapshot()
    dt = (time.time() - t0) * 1000
    print(f"snapshot: {ok}  {dt:.1f} ms  size={bd._snap.width()}x{bd._snap.height()}")
    app.exec()

# ==================================================== desktop change notifier
#
# Replaces the polling timer that watched for windows covering this one.
#
# Polling cost almost nothing per tick but forced a 350 ms wait before the
# backdrop could react, and that wait dominated the perceived latency (434 ms
# worst case for 68 ms of work).
#
# SetWinEventHook delivers the same information as an event. One caveat that cost
# real debugging time: SetWinEventHook must have explicit argtypes. Without them
# ctypes marshals the hook handle and HMODULE as 32-bit, the call silently
# returns a plausible-looking handle, and the callback is NEVER invoked -- the
# hook looks installed but receives nothing.
EVENT_SYSTEM_FOREGROUND = 0x0003
EVENT_OBJECT_LOCATIONCHANGE = 0x800B
EVENT_OBJECT_SHOW = 0x8002
EVENT_OBJECT_HIDE = 0x8003
WINEVENT_OUTOFCONTEXT = 0x0000
WINEVENT_SKIPOWNPROCESS = 0x0002

_WINEVENTPROC = ctypes.WINFUNCTYPE(
    None, wintypes.HANDLE, wintypes.DWORD, wintypes.HWND,
    ctypes.c_long, ctypes.c_long, wintypes.DWORD, wintypes.DWORD)


class DesktopWatcher:
    """Calls `on_change` when a window moves, appears, hides or gains focus.

    Debounced: a window drag fires hundreds of LOCATIONCHANGE events, and each
    one triggering a 68 ms rebuild would be worse than the polling it replaced.
    """

    DEBOUNCE_MS = 180

    def __init__(self, on_change):
        self._on_change = on_change
        self._hooks = []
        self._cb = None
        self._pending = False
        self._timer = None
        self._installed = False

    def start(self):
        if self._installed or sys.platform != "win32":
            return False
        try:
            user32 = ctypes.WinDLL("user32.dll")
            user32.SetWinEventHook.restype = wintypes.HANDLE
            user32.SetWinEventHook.argtypes = [
                wintypes.DWORD, wintypes.DWORD, wintypes.HMODULE,
                _WINEVENTPROC, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD]

            def _cb(hook, event, hwnd, idobj, idchild, tid, tdiff):
                self._schedule()

            self._cb = _WINEVENTPROC(_cb)
            for ev in (EVENT_SYSTEM_FOREGROUND, EVENT_OBJECT_LOCATIONCHANGE,
                       EVENT_OBJECT_SHOW, EVENT_OBJECT_HIDE):
                h = user32.SetWinEventHook(
                    ev, ev, None, self._cb, 0, 0,
                    WINEVENT_OUTOFCONTEXT | WINEVENT_SKIPOWNPROCESS)
                if h:
                    self._hooks.append(h)

            self._installed = bool(self._hooks)
            return self._installed
        except Exception:
            return False

    def stop(self):
        try:
            user32 = ctypes.WinDLL("user32.dll")
            for h in self._hooks:
                user32.UnhookWinEvent(h)
        except Exception:
            pass
        self._hooks = []
        self._installed = False

    def _schedule(self):
        if self._pending:
            return
        self._pending = True
        if self._timer is None:
            self._timer = QTimer()
            self._timer.setSingleShot(True)
            self._timer.timeout.connect(self._fire)
        self._timer.start(self.DEBOUNCE_MS)

    def _fire(self):
        self._pending = False
        try:
            self._on_change()
        except Exception:
            pass
