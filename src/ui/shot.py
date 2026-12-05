# shot.py - render the window to a PNG for visual review
#
# Uses grab() rather than a screen capture so it works even when the window is
# behind others, and so the output is deterministic in size.
import os
import sys

os.environ.setdefault("QT_QPA_PLATFORM", "windows")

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
    out = sys.argv[1] if len(sys.argv) > 1 else os.path.join(
        os.path.dirname(os.path.dirname(HERE)), "docs", "screenshot.png")

    QApplication.setHighDpiScaleFactorRoundingPolicy(
        Qt.HighDpiScaleFactorRoundingPolicy.PassThrough)
    a = QApplication(sys.argv)
    a.setStyleSheet(theme.qss())

    w = appmod.HarnessWindow()
    w.resize(1320, 820)

    # put representative content in the transcript so the shot shows the design
    w.chat.add("sys", "已连接到 http://127.0.0.1:8090/v1")
    w.chat.add("user", "统计 src 目录下有多少个 .py 文件")
    w.chat.add_tool("run_cmd", '{"cmd": "Get-ChildItem -Recurse -Filter *.py"}',
                    "9")
    w.chat.add("agent", "src 目录下共有 9 个 .py 文件。")
    w.chat.add("ok", "9 个 .py 文件")
    w.status_label.setText("完成")

    w.show()

    def grab():
        os.makedirs(os.path.dirname(out), exist_ok=True)
        pm = w.grab()
        pm.save(out, "PNG")
        print("saved:", out, pm.width(), "x", pm.height())
        a.quit()

    QTimer.singleShot(600, grab)
    return a.exec()


if __name__ == "__main__":
    sys.exit(main())
