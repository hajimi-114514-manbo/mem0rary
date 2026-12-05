# test_responsive.py - prove the window stays responsive while loading
#
# Measures the longest gap between successive UI event-loop iterations while a
# model loads. A frozen window shows up as a multi-second gap; a responsive one
# stays under a few hundred milliseconds.
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
for sub in ("", "core", "memory", "tools"):
    p = os.path.join(os.path.dirname(HERE), sub) if sub else HERE
    if p not in sys.path:
        sys.path.insert(0, p)

os.environ.pop("QT_QPA_PLATFORM", None)

from PySide6.QtCore import QTimer, Qt
from PySide6.QtWidgets import QApplication

import theme
import app as appmod
import model_manager


def main():
    QApplication.setHighDpiScaleFactorRoundingPolicy(
        Qt.HighDpiScaleFactorRoundingPolicy.PassThrough)
    a = QApplication(sys.argv)
    a.setStyleSheet(theme.qss())

    w = appmod.HarnessWindow(probe_resident_model=True)
    w.resize(1320, 840)
    w.show()

    gaps = []
    last = [time.time()]
    state = {"clicked": False, "stop": False}

    # A 10 ms heartbeat: any gap much larger than that means the loop stalled.
    hb = QTimer()
    hb.setInterval(10)

    def beat():
        now = time.time()
        gaps.append(now - last[0])
        last[0] = now

    hb.timeout.connect(beat)
    hb.start()

    def click():
        print("button before click:", w.btn_switch.text())
        state["clicked"] = True
        w.btn_switch.click()

    def finish():
        state["stop"] = True
        hb.stop()
        active = model_manager.status_snapshot().get("active")
        print("active model:", active)
        print("button after   :", w.btn_switch.text())
        print("samples        :", len(gaps))
        if gaps:
            worst = max(gaps)
            avg = sum(gaps) / len(gaps)
            print("max UI gap     : %.3f s" % worst)
            print("avg UI gap     : %.4f s" % avg)
            verdict = "RESPONSIVE" if worst < 0.6 else "FROZEN"
            print("verdict        :", verdict)
        w.grab().save(os.path.join(
            os.path.dirname(os.path.dirname(HERE)), "docs", "ui-responsive.png"), "PNG")
        a.quit()

    QTimer.singleShot(800, click)
    QTimer.singleShot(45000, finish)   # up to 45 s for a cold load
    # also stop early once the model answers
    def watch():
        if state["stop"]:
            return
        if state["clicked"] and model_manager.status_snapshot().get("active"):
            if not (w.bg and w.bg.isRunning()):
                finish()
                return
        QTimer.singleShot(500, watch)
    QTimer.singleShot(1000, watch)

    return a.exec()


if __name__ == "__main__":
    sys.exit(main())
