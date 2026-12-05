# appmode.py - force this process into dark mode, without touching the system
#
# Why this matters: Mica and Acrylic follow the SYSTEM theme. On a light-mode
# Windows they paint a light backdrop, which is why every earlier attempt at a
# dark frosted window came out white.
#
# uxtheme.dll exposes two undocumented entry points (there are no named exports;
# they must be resolved by ordinal):
#
#   136  AllowDarkModeForApp(bool)      must be called first
#   135  SetPreferredAppMode(int)       0=Default 1=AllowDark 2=ForceDark 3=ForceLight
#
# Setting ForceDark makes the process render system effects in dark mode while the
# rest of Windows stays light. Verified on Windows 11 26200: both calls resolve and
# SetPreferredAppMode returns 1 for ForceDark.
#
# MUST be called before any window is created -- the theme is read when the first
# window initialises.
import ctypes
import sys

_mode_set = False


def _proc_by_ordinal(dll, ordinal):
    k32 = ctypes.windll.kernel32
    k32.GetProcAddress.restype = ctypes.c_void_p
    k32.GetProcAddress.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    hmod = ctypes.cast(dll._handle, ctypes.c_void_p)
    addr = k32.GetProcAddress(hmod, ctypes.c_void_p(ordinal))
    return addr or None


def force_dark():
    """Put this process in dark mode. Returns True when applied."""
    global _mode_set
    if sys.platform != "win32":
        return False
    try:
        uxtheme = ctypes.WinDLL("uxtheme.dll")

        addr = _proc_by_ordinal(uxtheme, 136)
        if addr:
            ctypes.WINFUNCTYPE(None, ctypes.c_bool)(addr)(True)

        addr = _proc_by_ordinal(uxtheme, 135)
        if addr:
            fn = ctypes.WINFUNCTYPE(ctypes.c_int, ctypes.c_int)(addr)
            fn(2)                      # 2 = ForceDark
            _mode_set = True
            return True
    except Exception:
        pass
    return False


def is_forced():
    return _mode_set


if __name__ == "__main__":
    import os
    os.environ.pop("QT_QPA_PLATFORM", None)

    ok = force_dark()
    print("force_dark():", ok)

    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QApplication, QMainWindow, QLabel
    import darktitle

    app = QApplication(sys.argv)
    w = QMainWindow()
    w.setWindowTitle("force dark + mica")
    w.resize(660, 360)
    w.setStyleSheet("QMainWindow { background-color: rgba(32,36,46,0.55); }")
    lab = QLabel("Mica + ForceDark: expect a dark frosted backdrop", w)
    lab.setStyleSheet("color:#eef2f8; font-size:15px; background: transparent;")
    lab.setGeometry(24, 150, 610, 60)
    w.show()

    def go():
        print("set_dark:", darktitle.set_dark(w, True))
        print("mica    :", darktitle.set_backdrop(w, darktitle.BACKDROP_MICA))
        print("verify  :", darktitle.verify_backdrop(w))
        QTimer.singleShot(3000, app.quit)

    QTimer.singleShot(900, go)
    sys.exit(app.exec())
