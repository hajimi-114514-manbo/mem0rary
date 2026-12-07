# run-ui.py - bootstrap for launching the GUI under pythonw
#
# pythonw has no stdout, so any startup failure is silent. This wrapper redirects
# stderr to a log file before importing the app, which is what makes a broken
# launch diagnosable at all.
import os
import sys
import traceback

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
LOGP = os.path.join(ROOT, "logs", "ui-run.log")
os.makedirs(os.path.dirname(LOGP), exist_ok=True)

# hard requirement: the GUI must never inherit an offscreen platform from the
# parent environment, or it renders to a buffer and no window appears
os.environ.pop("QT_QPA_PLATFORM", None)
os.environ.setdefault("QT_ENABLE_HIGHDPI_SCALING", "1")

for sub in ("ui", "core", "memory", "tools"):
    p = os.path.join(ROOT, "src", sub)
    if p not in sys.path:
        sys.path.insert(0, p)


def set_app_user_model_id(app_id="Bonsai.Harness.1"):
    """Tell Windows which shortcut this process belongs to.

    Without an explicit AppUserModelID the taskbar groups pythonw.exe under
    pythonw.exe's own icon, so setWindowIcon() never reaches it. Setting the id
    makes the shell look up the matching .lnk and inherit its icon.
    Must run before any window is created.
    """
    try:
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(
            ctypes.c_wchar_p(app_id))
        return True
    except Exception:
        return False


set_app_user_model_id()


def ensure_control_api():
    """Start the control API if it is not already listening.

    The GUI is now launched directly from a .lnk rather than through the VBS
    wrapper, so the API has to be brought up here to keep both alive together.

    Returns a short status string rather than a bool. The old bool was
    ambiguous: False meant both "already running" and "failed to start", so the
    log line "control api started: False" read as "the API is not there" when it
    was in fact serving requests. Verified with a real /task round trip.

    After spawning, wait for the port to accept connections. The child binds
    asynchronously, so returning immediately leaves a window where a caller
    would get a connection refused.
    """
    import socket
    import subprocess
    import time

    port = int(os.environ.get("BONSAI_CTL_PORT", "8099"))

    def listening():
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sk:
            sk.settimeout(0.3)
            return sk.connect_ex(("127.0.0.1", port)) == 0

    if listening():
        return "already running on %d" % port

    api = os.path.join(ROOT, "src", "control_api.py")
    if not os.path.isfile(api):
        return "api file missing: %s" % api
    try:
        subprocess.Popen(
            [sys.executable.replace("python.exe", "pythonw.exe"), api],
            cwd=ROOT,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception as e:
        return "spawn failed: %r" % (e,)

    deadline = time.time() + 8.0
    while time.time() < deadline:
        if listening():
            return "started on %d" % port
        time.sleep(0.15)
    return "spawned but port %d did not open" % port


def main():
    with open(LOGP, "w", encoding="utf-8") as f:
        f.write("python: %s\n" % sys.executable)
        f.write("cwd: %s\n" % os.getcwd())
        f.write("QT_QPA_PLATFORM: %r\n" % os.environ.get("QT_QPA_PLATFORM"))

    try:
        import theme
        import app as appmod
        from PySide6.QtWidgets import QApplication
        from PySide6.QtCore import Qt
    except Exception:
        with open(LOGP, "a", encoding="utf-8") as f:
            f.write("IMPORT FAILED\n" + traceback.format_exc())
        return 1

    try:
        with open(LOGP, "a", encoding="utf-8") as f:
            f.write("imports OK\n")

        started_api = ensure_control_api()
        with open(LOGP, "a", encoding="utf-8") as f:
            f.write("control api started: %s\n" % started_api)

        # Force this process into dark mode BEFORE any window exists.
        #
        # No system backdrop is used (Mica was removed), but ForceDark still
        # matters: it makes the native window chrome -- the taskbar preview, the
        # system scrollbars Qt falls back to, and the title-bar buttons -- render
        # dark instead of following the light system theme.
        try:
            import appmode
            forced = appmode.force_dark()
            with open(LOGP, "a", encoding="utf-8") as f:
                f.write("force_dark: %s\n" % forced)
        except Exception:
            with open(LOGP, "a", encoding="utf-8") as f:
                f.write("force_dark failed\n" + traceback.format_exc())

        QApplication.setHighDpiScaleFactorRoundingPolicy(
            Qt.HighDpiScaleFactorRoundingPolicy.PassThrough)
        qapp = QApplication(sys.argv)

        # Qt's own translations, for the standard buttons in QMessageBox and
        # QInputDialog.
        #
        # Without these the buttons read "&Yes" / "&No" / "OK" / "Cancel" in
        # English regardless of the app's language: those strings come from Qt's
        # translation catalogue, not from our code. The .qm files ship with
        # PySide6, so this is a load rather than a dependency.
        try:
            from PySide6.QtCore import QLibraryInfo, QTranslator
            _tr_dir = QLibraryInfo.path(QLibraryInfo.LibraryPath.TranslationsPath)
            _translators = []
            for _name in ("qtbase_zh_CN", "qt_zh_CN"):
                _t = QTranslator(qapp)
                if _t.load(os.path.join(_tr_dir, _name + ".qm")):
                    qapp.installTranslator(_t)
                    _translators.append(_t)   # keep a reference or it is GC'd
            with open(LOGP, "a", encoding="utf-8") as _f:
                _f.write("qt translations: %d loaded\n" % len(_translators))
        except Exception as _e:
            with open(LOGP, "a", encoding="utf-8") as _f:
                _f.write("qt translations failed: %r\n" % (_e,))

        qapp.setStyleSheet(theme.qss())

        w = appmod.HarnessWindow(probe_resident_model=True)

        # Let QWebEngine finish its first render BEFORE the window is visible.
        #
        # If the engine starts its render process after the window is mapped, Qt
        # hides the top-level window and recreates its native handle: measured as
        # hideEvent at 1136 ms followed by showEvent on a NEW hwnd at 1191 ms. The
        # user sees a window flash up and disappear, then the real one appear.
        #
        # Purely pumping events does not help -- with the window never mapped the
        # engine does not render at all (measured: 4001 event rounds in 34 ms,
        # _ready still False). So the window is mapped off-screen and fully
        # transparent first, which is enough for the engine to start, then moved
        # into place and made opaque.
        try:
            from PySide6.QtCore import QElapsedTimer

            _pos = w.pos()
            w.setWindowOpacity(0.0)
            w.move(-32000, -32000)          # far off any monitor
            w.show()

            _t = QElapsedTimer()
            _t.start()
            _pumped = 0
            while not getattr(w.chat, "_ready", False) and _t.elapsed() < 1200:
                qapp.processEvents()
                _pumped += 1
                if _pumped > 20000:
                    break

            # restore before the user can see it
            w.move(_pos)
            w.setWindowOpacity(1.0)

            with open(LOGP, "a", encoding="utf-8") as f:
                f.write("prewarm: %d rounds, %d ms, ready=%s\n"
                        % (_pumped, _t.elapsed(),
                           getattr(w.chat, "_ready", None)))
        except Exception as _e:
            with open(LOGP, "a", encoding="utf-8") as f:
                f.write("prewarm failed: %r\n" % (_e,))

        w.show()

        with open(LOGP, "a", encoding="utf-8") as f:
            f.write("window shown %dx%d\n" % (w.width(), w.height()))

        code = qapp.exec()
        with open(LOGP, "a", encoding="utf-8") as f:
            f.write("exec returned %s\n" % code)
        return code
    except Exception:
        with open(LOGP, "a", encoding="utf-8") as f:
            f.write("RUNTIME FAILED\n" + traceback.format_exc())
        return 1


if __name__ == "__main__":
    sys.exit(main())
