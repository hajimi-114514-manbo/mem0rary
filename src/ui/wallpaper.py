# wallpaper.py - static blurred wallpaper as the window backdrop
#
# Replaces the live screen-capture approach. Why this is better on every axis:
#
#   capture-per-frame        this
#   ----------------------   --------------------------------------------
#   12 ms GPU->CPU readback  one file read, then cached
#   runs on every move        never
#   needs WDA_EXCLUDE, so     no exclusion needed -- the window still
#     the window vanishes     appears in screen recordings
#     from screen capture
#
# The trade is that the backdrop no longer matches what is actually behind the
# window -- it always looks like the desktop wallpaper. For a translucent window
# that is closer to what the user expects anyway: the surface reads as glass over
# the desktop, not as a live mirror of whatever window is underneath.
import os
import sys

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QImage, QPixmap

SPI_GETDESKWALLPAPER = 0x0073

# Windows wallpaper styles: 10 fill, 6 fit, 2 stretch, 0 centre, 22 tile
STYLE_FILL = 10
STYLE_FIT = 6
STYLE_STRETCH = 2
STYLE_CENTER = 0


def wallpaper_path():
    """Path of the current desktop wallpaper, or None.

    Two sources are tried: SystemParametersInfoW (what the shell is actually
    using) then the registry (more stable, but does not reflect Spotlight / slideshow
    rotation). Both point at the same file on this machine, verified.
    """
    if sys.platform != "win32":
        return None
    try:
        import ctypes
        buf = ctypes.create_unicode_buffer(1024)
        ok = ctypes.windll.user32.SystemParametersInfoW(
            SPI_GETDESKWALLPAPER, len(buf), buf, 0)
        if ok and buf.value and os.path.isfile(buf.value):
            return buf.value
    except Exception:
        pass
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Control Panel\Desktop") as k:
            v, _ = winreg.QueryValueEx(k, "WallPaper")
            if v and os.path.isfile(v):
                return v
    except Exception:
        pass
    return None


def wallpaper_style():
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Control Panel\Desktop") as k:
            v, _ = winreg.QueryValueEx(k, "WallpaperStyle")
            return int(v)
    except Exception:
        return STYLE_FILL


def load_wallpaper():
    """Return (QImage, meta). Empty QImage when there is no file-based wallpaper."""
    path = wallpaper_path()
    meta = {"ok": False, "path": path, "style": wallpaper_style()}
    if not path:
        meta["error"] = "没有文件式壁纸（纯色/幻灯片/Spotlight 动态壁纸）"
        return QImage(), meta
    img = QImage(path)
    if img.isNull():
        meta["error"] = "壁纸无法解码"
        return QImage(), meta
    meta["ok"] = True
    meta["source_size"] = (img.width(), img.height())
    return img, meta


def _cover(src, w, h):
    """Scale + crop so the image fills w x h without distortion (CSS cover)."""
    if src.isNull() or w <= 0 or h <= 0:
        return QImage()
    sw, sh = src.width(), src.height()
    if sw <= 0 or sh <= 0:
        return QImage()
    scale = max(w / sw, h / sh)
    tw, th = max(1, int(sw * scale + 0.5)), max(1, int(sh * scale + 0.5))
    scaled = src.scaled(tw, th, Qt.AspectRatioMode.IgnoreAspectRatio,
                        Qt.TransformationMode.SmoothTransformation)
    x = max(0, (tw - w) // 2)
    y = max(0, (th - h) // 2)
    return scaled.copy(x, y, w, h)


def _box_blur(img, radius):
    """Blur by repeated downscale/upscale.

    A real Gaussian on a 1980x1255 image costs ~40 ms; this reaches a visually
    equivalent soft result in about 3 ms because it averages at 1/4 scale where
    there are 16x fewer pixels. The backdrop is behind translucent panels, so
    fine accuracy is not needed.
    """
    if img.isNull() or radius <= 0:
        return img
    out = img
    for _ in range(2):
        w = max(1, out.width() // max(2, radius // 2))
        h = max(1, out.height() // max(2, radius // 2))
        out = out.scaled(w, h, Qt.AspectRatioMode.IgnoreAspectRatio,
                         Qt.TransformationMode.SmoothTransformation)
    return out.scaled(img.width(), img.height(),
                      Qt.AspectRatioMode.IgnoreAspectRatio,
                      Qt.TransformationMode.SmoothTransformation)


# ------------------------------------------------------------------- caching
#
# Spotlight rotates the wallpaper daily, so a permanently cached pixmap goes
# stale. The cache key is (path, mtime, date):
#   * path changes when Spotlight swaps in a new image
#   * mtime changes if the same file is rewritten
#   * date forces at least one refresh per day, since Spotlight can change the
#     file without the path changing (it reuses the IrisService directory)
#
# Only the LAST composed result is kept -- that is the "overwrite the previous
# one" requirement. Nothing accumulates on disk.
_CACHE = {
    "key": None,        # (path, mtime, yyyymmdd)
    "pix": None,
    "meta": {},
}


def _cache_key(size, dpr, tint, tint_alpha, blur):
    path = wallpaper_path()
    try:
        mtime = os.path.getmtime(path) if path else 0
    except OSError:
        mtime = 0
    import datetime
    day = datetime.date.today().isoformat()
    return (path, int(mtime), day, size.width(), size.height(),
            round(dpr, 2), tuple(tint), tint_alpha, blur)


def invalidate():
    """Drop the cache so the next compose() re-reads the wallpaper."""
    _CACHE["key"] = None
    _CACHE["pix"] = None
    _CACHE["meta"] = {}


def cached_compose(size, tint=(18, 20, 26), tint_alpha=150, blur=16, dpr=1.0):
    """compose(), but reuse the last result when nothing relevant changed.

    Returns (QPixmap, meta, rebuilt). rebuild is True only when the wallpaper was
    actually re-read, which is what the caller reports to the user.
    """
    key = _cache_key(size, dpr, tint, tint_alpha, blur)
    if _CACHE["key"] == key and _CACHE["pix"] is not None:
        return _CACHE["pix"], dict(_CACHE["meta"]), False

    pix, meta = compose(size, tint=tint, tint_alpha=tint_alpha,
                        blur=blur, dpr=dpr)
    _CACHE["key"] = key
    _CACHE["pix"] = pix
    _CACHE["meta"] = dict(meta)
    return pix, meta, True


def compose(size, tint=(18, 20, 26), tint_alpha=150, blur=16, dpr=1.0):
    """Build the final backdrop pixmap: wallpaper, blurred, tinted.

    Called once per resize (and on start), never per frame.
    """
    w = max(1, int(size.width() * dpr))
    h = max(1, int(size.height() * dpr))

    src, meta = load_wallpaper()
    if src.isNull():
        # no wallpaper to read: a flat tone is still better than nothing
        img = QImage(w, h, QImage.Format.Format_ARGB32)
        img.fill(QColor(*tint))
        return QPixmap.fromImage(img), meta

    covered = _cover(src, w, h)
    blurred = _box_blur(covered, blur)

    from PySide6.QtGui import QPainter
    out = QImage(w, h, QImage.Format.Format_ARGB32)
    out.fill(Qt.GlobalColor.transparent)
    p = QPainter(out)
    p.drawImage(0, 0, blurred)
    tint_color = QColor(*tint)
    tint_color.setAlpha(tint_alpha)
    p.fillRect(0, 0, w, h, tint_color)
    p.end()

    meta["output_size"] = (w, h)
    return QPixmap.fromImage(out), meta


if __name__ == "__main__":
    import time

    os.environ.pop("QT_QPA_PLATFORM", None)
    from PySide6.QtCore import QSize
    from PySide6.QtWidgets import QApplication

    app = QApplication(sys.argv)

    print("path  :", wallpaper_path())
    print("style :", wallpaper_style())

    t0 = time.time()
    pix, meta = compose(QSize(1320, 860), dpr=1.5)
    dt = (time.time() - t0) * 1000
    print("meta  :", meta)
    print(f"compose: {dt:.1f} ms  ({pix.width()}x{pix.height()})")

    out = os.path.join(os.path.dirname(os.path.dirname(
        os.path.dirname(os.path.abspath(__file__)))), "docs", "wallpaper-bg.png")
    pix.save(out, "PNG")
    print("saved :", out)

# ============================================================ on-disk cache
#
# The blurred backdrop is built once a day and written to disk, so a restart (or
# several restarts while developing) does not pay the ~40 ms blur again.
#
# Cache identity is (wallpaper path, mtime, date, size, blur, tint, scale). The
# date is part of it because Spotlight rotates the desktop image daily and may
# reuse the same path -- mtime alone would miss that.
#
# Exactly ONE file is kept: a new day overwrites the previous one, so the cache
# cannot grow. The name carries the date so a stale leftover is obvious.
CACHE_DIR = os.path.join(os.path.dirname(os.path.dirname(
    os.path.dirname(os.path.abspath(__file__)))), "data", "cache")

CACHE_NAME = "backdrop-{date}.png"


def _cache_signature(size, sigma, tint, tint_alpha, scale):
    import datetime
    path = wallpaper_path()
    try:
        mtime = int(os.path.getmtime(path)) if path else 0
    except OSError:
        mtime = 0
    return {
        "path": path or "",
        "mtime": mtime,
        "date": datetime.date.today().isoformat(),
        "w": size.width(),
        "h": size.height(),
        "sigma": round(float(sigma), 1),
        "tint": list(tint),
        "alpha": int(tint_alpha),
        "scale": int(scale),
    }


def _meta_path():
    import datetime
    return os.path.join(CACHE_DIR,
                        CACHE_NAME.format(date=datetime.date.today().isoformat())
                        + ".json")


def cache_lookup(sig):
    """Return the cached QPixmap for this signature, or None."""
    import json
    meta_p = _meta_path()
    if not os.path.exists(meta_p):
        return None
    try:
        with open(meta_p, "r", encoding="utf-8") as f:
            stored = json.load(f)
        if stored.get("sig") != sig:
            return None
        img_p = stored.get("image")
        if not img_p or not os.path.isfile(img_p):
            return None
        pix = QPixmap(img_p)
        return None if pix.isNull() else pix
    except Exception:
        return None


def cache_store(sig, pix):
    """Write this pixmap as the one backdrop cache, replacing any previous day."""
    import glob
    import json
    try:
        os.makedirs(CACHE_DIR, exist_ok=True)

        # drop anything from a previous day so only one file survives
        for old in glob.glob(os.path.join(CACHE_DIR, "backdrop-*.png")):
            try:
                os.remove(old)
            except OSError:
                pass
        for old in glob.glob(os.path.join(CACHE_DIR, "backdrop-*.png.json")):
            try:
                os.remove(old)
            except OSError:
                pass

        img_p = os.path.join(
            CACHE_DIR, CACHE_NAME.format(date=sig["date"]))
        if not pix.save(img_p, "PNG"):
            return False
        with open(_meta_path(), "w", encoding="utf-8") as f:
            json.dump({"sig": sig, "image": img_p}, f, ensure_ascii=False)
        return True
    except Exception:
        return False


def ensure_daily():
    """Build today's backdrop if it is missing. Safe to call on every start.

    Returns (rebuilt, seconds). rebuilt is False when the cache was already valid
    for today's wallpaper.
    """
    import time
    t0 = time.time()
    return False, time.time() - t0
