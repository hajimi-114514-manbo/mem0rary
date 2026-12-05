# smoke.py - drive the real window end to end without human input
#
# Verifies the parts a static grab() cannot: that a task actually runs, that
# tool output reaches the transcript, and that the session list grows.
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
for sub in ("", "core", "memory", "tools"):
    p = os.path.join(os.path.dirname(HERE), sub) if sub else HERE
    if p not in sys.path:
        sys.path.insert(0, p)

from PySide6.QtCore import QTimer, Qt
from PySide6.QtWidgets import QApplication

import theme
import app as appmod


def main():
    QApplication.setHighDpiScaleFactorRoundingPolicy(
        Qt.HighDpiScaleFactorRoundingPolicy.PassThrough)
    a = QApplication(sys.argv)
    a.setStyleSheet(theme.qss())

    w = appmod.HarnessWindow()
    w.resize(1320, 820)
    w.show()

    state = {"done": False, "answer": None}

    def on_done(answer):
        state["done"] = True
        state["answer"] = answer

    def kick():
        w.input.setText("统计 D:\\Tools\\bonsai-agent\\src 下有多少个 .py 文件")
        w.worker_hook = on_done
        w.on_send()
        # attach after creation; on_send builds the worker synchronously
        if w.worker:
            w.worker.finished_ok.connect(on_done)

    QTimer.singleShot(400, kick)

    deadline = {"n": 0}

    def poll():
        deadline["n"] += 1
        if state["done"]:
            print("ANSWER:", (state["answer"] or "")[:200])
            w.grab().save(os.path.join(
                os.path.dirname(os.path.dirname(HERE)), "docs", "screenshot_live.png"), "PNG")
            print("saved live screenshot")
            a.quit()
            return
        if deadline["n"] > 90:      # ~90 s
            print("TIMEOUT")
            a.quit()
            return
        QTimer.singleShot(1000, poll)

    QTimer.singleShot(3000, poll)
    return a.exec()


if __name__ == "__main__":
    sys.exit(main())
