# darktitle.py - make the Windows title bar follow the app's dark theme
#
# The title bar is drawn by DWM, not by Qt, so a stylesheet cannot reach it.
# Three attributes are involved, and which ones actually work depends on the
# system theme:
#
#   20  DWMWA_USE_IMMERSIVE_DARK_MODE      Windows 10 20H1+ / 11
#   19  the same attribute's pre-20H1 id
#   35  DWMWA_CAPTION_COLOR                Windows 11 only
#   36  DWMWA_TEXT_COLOR                   Windows 11 only
#
# The trap: when Windows is in LIGHT mode (HKCU\...\Themes\Personalize\
# AppsUseLightTheme = 1), DWMWA_USE_IMMERSIVE_DARK_MODE is accepted but ignored,
# and 35/36 return success on write while DwmGetWindowAttribute reports
# E_INVALIDARG on read -- they were never applied. Verified on this machine.
#
# So a dark title bar requires BOTH: the immersive flag, and (when the system is
# light) an explicit caption colour. The colour path is the only one that works
# against a light system theme on Windows 11.
import sys

_DWMWA_USE_IMMERSIVE_DARK_MODE = 20
_DWMWA_USE_IMMERSIVE_DARK_MODE_OLD = 19
_DWMWA_CAPTION_COLOR = 35
_DWMWA_TEXT_COLOR = 36
_DWMWA_BORDER_COLOR = 34


def _hwnd_of(widget):
    try:
        return int(widget.winId())
    except Exception:
        return 0


def _dwm():
    import ctypes
    return ctypes.windll.dwmapi


def set_dark(widget, enabled=True):
    """Ask DWM for a dark title bar. Returns True if any call succeeded."""
    if sys.platform != "win32":
        return False
    hwnd = _hwnd_of(widget)
    if not hwnd:
        return False
    try:
        import ctypes
        from ctypes import wintypes
        dwm = _dwm()
        value = ctypes.c_int(1 if enabled else 0)
        size = ctypes.sizeof(value)
        ok = False
        for attr in (_DWMWA_USE_IMMERSIVE_DARK_MODE,
                     _DWMWA_USE_IMMERSIVE_DARK_MODE_OLD):
            r = dwm.DwmSetWindowAttribute(
                wintypes.HWND(hwnd), ctypes.c_uint(attr),
                ctypes.byref(value), ctypes.c_uint(size))
            if r == 0:
                ok = True
        return ok
    except Exception:
        return False


def _set_colorref(widget, attr, rgb):
    if sys.platform != "win32":
        return False
    hwnd = _hwnd_of(widget)
    if not hwnd:
        return False
    try:
        import ctypes
        from ctypes import wintypes
        r, g, b = rgb
        # COLORREF is 0x00BBGGRR, not RGBA
        colorref = ctypes.c_uint((b << 16) | (g << 8) | r)
        return _dwm().DwmSetWindowAttribute(
            wintypes.HWND(hwnd), ctypes.c_uint(attr),
            ctypes.byref(colorref),
            ctypes.c_uint(ctypes.sizeof(colorref))) == 0
    except Exception:
        return False


def set_caption_color(widget, rgb):
    return _set_colorref(widget, _DWMWA_CAPTION_COLOR, rgb)


def set_text_color(widget, rgb):
    return _set_colorref(widget, _DWMWA_TEXT_COLOR, rgb)


def set_border_color(widget, rgb):
    return _set_colorref(widget, _DWMWA_BORDER_COLOR, rgb)


def system_is_light():
    """Is Windows itself in light mode? That disables the immersive flag."""
    try:
        import winreg
        with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize") as k:
            v, _ = winreg.QueryValueEx(k, "AppsUseLightTheme")
            return bool(v)
    except Exception:
        return True


def verify(widget, attr=35):
    """Read an attribute back. E_INVALIDARG means it was silently rejected."""
    hwnd = _hwnd_of(widget)
    if not hwnd:
        return None
    try:
        import ctypes
        from ctypes import wintypes
        out = ctypes.c_uint(0)
        ret = _dwm().DwmGetWindowAttribute(
            wintypes.HWND(hwnd), ctypes.c_uint(attr),
            ctypes.byref(out), ctypes.c_uint(ctypes.sizeof(out)))
        return {"ok": ret == 0, "ret": ret, "value": out.value}
    except Exception:
        return None


_DWMWA_SYSTEMBACKDROP_TYPE = 38

# SYSTEMBACKDROP_TYPE values (Windows 11 22621+)
BACKDROP_AUTO = 0
BACKDROP_NONE = 1
BACKDROP_MICA = 2
BACKDROP_ACRYLIC = 3
BACKDROP_TABBED = 4


def set_backdrop(widget, kind=BACKDROP_MICA):
    """Enable a system backdrop (Mica / Acrylic).

    This is the ONLY transparency knob that actually works on this machine
    against a light system theme. Measured on Windows 11 26200:
        attr 38 (SYSTEMBACKDROP_TYPE)  write ok, read back ok   <- takes effect
        attr 35 (CAPTION_COLOR)        write ok, read E_INVALIDARG <- ignored
        attr 1029 (HOSTBACKDROPBRUSH)  write E_INVALIDARG
    so caption colouring is unavailable in light mode, but the backdrop is not.
    """
    if sys.platform != "win32":
        return False
    hwnd = _hwnd_of(widget)
    if not hwnd:
        return False
    try:
        import ctypes
        from ctypes import wintypes
        v = ctypes.c_int(kind)
        return _dwm().DwmSetWindowAttribute(
            wintypes.HWND(hwnd), ctypes.c_uint(_DWMWA_SYSTEMBACKDROP_TYPE),
            ctypes.byref(v), ctypes.c_uint(ctypes.sizeof(v))) == 0
    except Exception:
        return False


def verify_backdrop(widget):
    """Read the backdrop attribute back to confirm it stuck."""
    hwnd = _hwnd_of(widget)
    if not hwnd:
        return None
    try:
        import ctypes
        from ctypes import wintypes
        out = ctypes.c_int(-1)
        ret = _dwm().DwmGetWindowAttribute(
            wintypes.HWND(hwnd), ctypes.c_uint(_DWMWA_SYSTEMBACKDROP_TYPE),
            ctypes.byref(out), ctypes.c_uint(ctypes.sizeof(out)))
        return {"ok": ret == 0, "value": out.value}
    except Exception:
        return None


def apply_dark_theme(widget, caption_rgb=None, text_rgb=None):
    """Apply every mechanism, dark-flag first then explicit colours.

    Colours are applied unconditionally (not only when the system is light):
    they are harmless on a dark system and are the only thing that works on a
    light one. A dark system theme still needs the immersive flag for the
    minimise/maximise glyphs, which have no colour attribute.
    """
    ok = set_dark(widget, True)

    # Mica first: with a light system theme it is the only mechanism that
    # produces a dark translucent surface, since the caption colour is ignored.
    set_backdrop(widget, BACKDROP_MICA)

    if caption_rgb:
        set_caption_color(widget, caption_rgb)
        # the border is a separate 1px line; leaving it default makes a light
        # system draw a pale outline around an otherwise dark bar
        set_border_color(widget, caption_rgb)
    if text_rgb:
        set_text_color(widget, text_rgb)
    return ok


# ===================================================== acrylic / blur backdrop
#
# A different mechanism from Mica, and the only one that honours a custom tint:
#
#   Mica (attr 38)          follows the SYSTEM theme -> white on a light system
#   SetWindowCompositionAttribute + ACCENT_POLICY   applies OUR GradientColor
#
# Measured on Windows 11 26200 with AppsUseLightTheme=1: all three accent states
# return True and the tint is respected, so this is the path for a dark
# translucent window regardless of the system theme.
#
# Honest limits:
#   * the blur radius is fixed by the compositor -- no API takes a sigma, so
#     "50% blur" can only be on/off, not a percentage
#   * ACRYLICBLURBEHIND has a known Win11 bug where dragging artifacts appear;
#     HOSTBACKDROP is smoother but ignores the tint on some builds
import ctypes
from ctypes import wintypes

WCA_ACCENT_POLICY = 19

ACCENT_DISABLED = 0
ACCENT_ENABLE_BLURBEHIND = 3
ACCENT_ENABLE_ACRYLICBLURBEHIND = 4
ACCENT_ENABLE_HOSTBACKDROP = 5


class _ACCENT_POLICY(ctypes.Structure):
    _fields_ = [("AccentState", ctypes.c_int),
                ("AccentFlags", ctypes.c_int),
                ("GradientColor", ctypes.c_uint),
                ("AnimationId", ctypes.c_int)]


class _WCADATA(ctypes.Structure):
    _fields_ = [("Attribute", ctypes.c_int),
                ("Data", ctypes.POINTER(_ACCENT_POLICY)),
                ("SizeOfData", ctypes.c_size_t)]


def _swca():
    fn = ctypes.windll.user32.SetWindowCompositionAttribute
    fn.restype = ctypes.c_bool
    fn.argtypes = [wintypes.HWND, ctypes.POINTER(_WCADATA)]
    return fn


def _tint_colorref(rgb, alpha):
    """Pack a tint for GradientColor: 0xAABBGGRR (note the byte order)."""
    r, g, b = rgb
    a = max(0, min(255, int(round(alpha * 255))))
    return (a << 24) | (b << 16) | (g << 8) | r


def set_acrylic(widget, rgb=(18, 20, 26), alpha=0.50,
                state=ACCENT_ENABLE_ACRYLICBLURBEHIND, flags=2):
    """Darken the region behind the window and blur it.

    `alpha` here is the strength of the DARKENING tint applied to the blurred
    backdrop -- 0.50 means the backdrop is dimmed by half. It is not the window's
    own opacity; that is set on the Qt widget.
    """
    if sys.platform != "win32":
        return False
    hwnd = _hwnd_of(widget)
    if not hwnd:
        return False
    try:
        policy = _ACCENT_POLICY()
        policy.AccentState = state
        policy.AccentFlags = flags
        policy.GradientColor = _tint_colorref(rgb, alpha)
        policy.AnimationId = 0
        data = _WCADATA()
        data.Attribute = WCA_ACCENT_POLICY
        data.Data = ctypes.pointer(policy)
        data.SizeOfData = ctypes.sizeof(policy)
        return bool(_swca()(wintypes.HWND(hwnd), ctypes.byref(data)))
    except Exception:
        return False


def clear_acrylic(widget):
    return set_acrylic(widget, state=ACCENT_DISABLED, alpha=0)


if __name__ == "__main__":
    import os
    os.environ.pop("QT_QPA_PLATFORM", None)
    import time

    print("system_is_light():", system_is_light())

    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    hinst = kernel32.GetModuleHandleW(None)
    hwnd = user32.CreateWindowExW(
        0, "STATIC", "acrylic backdrop test",
        0x00C00000 | 0x10000000 | 0x02000000 | 0x04000000,
        140, 140, 620, 320, None, None, hinst, None)
    if not hwnd:
        print("create window failed")
        raise SystemExit(1)
    user32.ShowWindow(hwnd, 1)

    class _W:
        def winId(self_):
            return hwnd

    w = _W()
    print("dark flag:", set_dark(w, True))
    print("acrylic  :", set_acrylic(w, rgb=(18, 20, 26), alpha=0.50))
    print("showing 5s -- look for a blurred, darkened backdrop ...")
    time.sleep(5)
    user32.DestroyWindow(hwnd)


# ================================================================ true opacity
#
# A genuinely translucent window, with no screen capture involved.
#
# The trick is the ORDER and the API: Qt's WA_TranslucentBackground only creates a
# layered window in some configurations -- verified it left WS_EX_LAYERED unset
# (exstyle stayed 0x100), which is why the attribute did nothing and, when the
# content was made transparent, the window simply vanished.
#
# Setting WS_EX_LAYERED ourselves and then calling SetLayeredWindowAttributes
# works reliably (verified: exstyle became 0x80100 and the call returned 1).
# The compositor blends the whole window with the desktop, so there is no
# capture, no blur pass, no per-frame CPU cost.
#
# Cost: the alpha applies uniformly -- text fades along with the background.
# That is inherent to window-level alpha, not a limitation of this code.
GWL_EXSTYLE = -20
WS_EX_LAYERED = 0x00080000
LWA_ALPHA = 0x00000002


def enable_layered(widget):
    """Add WS_EX_LAYERED. Required before SetLayeredWindowAttributes works."""
    if sys.platform != "win32":
        return False
    try:
        import ctypes
        from ctypes import wintypes
        hwnd = wintypes.HWND(_hwnd_of(widget))
        user32 = ctypes.windll.user32
        ex = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
        if not (ex & WS_EX_LAYERED):
            user32.SetWindowLongW(hwnd, GWL_EXSTYLE, ex | WS_EX_LAYERED)
        return True
    except Exception:
        return False


def set_alpha(widget, alpha):
    """Blend the whole window with the desktop.

    `alpha` is 0..1 where 1.0 is opaque. Uses LWA_ALPHA, so the window is not
    click-through and keeps its normal frame.
    """
    if sys.platform != "win32":
        return False
    try:
        import ctypes
        from ctypes import wintypes
        hwnd = wintypes.HWND(_hwnd_of(widget))
        user32 = ctypes.windll.user32
        ex = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
        if not (ex & WS_EX_LAYERED):
            user32.SetWindowLongW(hwnd, GWL_EXSTYLE, ex | WS_EX_LAYERED)
        value = max(0, min(255, int(round(alpha * 255))))
        return bool(user32.SetLayeredWindowAttributes(hwnd, 0, value, LWA_ALPHA))
    except Exception:
        return False


def window_alpha(widget):
    """Read back the current window alpha (0..255) for verification."""
    if sys.platform != "win32":
        return None
    try:
        import ctypes
        from ctypes import wintypes
        hwnd = wintypes.HWND(_hwnd_of(widget))
        user32 = ctypes.windll.user32
        key = ctypes.c_uint(0)
        alpha = ctypes.c_ubyte(0)
        flags = ctypes.c_uint(0)
        ok = user32.GetLayeredWindowAttributes(
            hwnd, ctypes.byref(key), ctypes.byref(alpha), ctypes.byref(flags))
        return alpha.value if ok else None
    except Exception:
        return None
