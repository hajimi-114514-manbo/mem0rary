# diag.py - capture startup errors from the GUI when there is no console
#
# pythonw has no stdout, so an import error or Qt platform failure vanishes
# silently. This runs the app in-process with a log file and reports what broke.
import os
import sys
import traceback

ROOT = r"D:\Tools\bonsai-agent"
LOGP = os.path.join(ROOT, "logs", "ui-startup.log")
os.makedirs(os.path.dirname(LOGP), exist_ok=True)

for sub in ("ui", "core", "memory", "tools"):
    p = os.path.join(ROOT, "src", sub)
    if p not in sys.path:
        sys.path.insert(0, p)


def log(msg):
    with open(LOGP, "a", encoding="utf-8") as f:
        f.write(msg + "\n")
    try:
        print(msg)
    except Exception:
        pass


def main():
    open(LOGP, "w", encoding="utf-8").close()
    log("=== startup ===")
    log("python: %s" % sys.executable)

    try:
        from PySide6.QtWidgets import QApplication
        log("PySide6 import OK")
    except Exception:
        log(traceback.format_exc())
        return 1

    try:
        import theme
        log("theme OK")
    except Exception:
        log(traceback.format_exc())
        return 1

    try:
        import app as appmod
        log("app module OK")
    except Exception:
        log(traceback.format_exc())
        return 1

    try:
        from PySide6.QtCore import QTimer, Qt
        QApplication.setHighDpiScaleFactorRoundingPolicy(
            Qt.HighDpiScaleFactorRoundingPolicy.PassThrough)
        qapp = QApplication(sys.argv)
        qapp.setStyleSheet(theme.qss())
        log("QApplication OK")

        w = appmod.HarnessWindow(autostart_model=False)
        log("window constructed: %dx%d" % (w.width(), w.height()))
        w.show()
        log("window shown")

        def finish():
            log("closing")
            qapp.quit()

        QTimer.singleShot(2500, finish)
        code = qapp.exec()
        log("exec returned %s" % code)
        return code
    except Exception:
        log(traceback.format_exc())
        return 1


if __name__ == "__main__":
    code = main()
    log("exit %s" % code)
    sys.exit(code)
