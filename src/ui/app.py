# app.py - GUI harness for Bonsai 27B
#
# Visual language copied from 木偶工作室 (D:\work\puppet\muppet_studio): the same
# dark palette, flat panels, one accent colour. Built on PySide6 alone -- the
# studio pins qfluentwidgets 1.11.3 and patches its private internals, which
# would tie this app to one library version.
#
# Startup order matters: the window is shown immediately and model loading runs
# on a background thread, so the user never stares at a black console while
# 5.6 GB of weights page in.
import json
import os
import sys
import time

from PySide6.QtCore import Qt, QTimer, QThread, Signal, QSize
from PySide6.QtGui import (QIcon, QFont, QAction, QImage, QPixmap, QColor, QPainter, QRegion,
                           QKeySequence, QGuiApplication, QShortcut)
from PySide6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout, QSplitter,
    QLabel, QPushButton, QLineEdit, QTextEdit, QListWidget, QListWidgetItem,
    QComboBox, QFrame, QStatusBar, QMessageBox, QMenu, QToolButton, QFileDialog,
    QCheckBox, QInputDialog, QDialog,
)

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.dirname(HERE)
for sub in ("core", "memory", "tools"):
    p = os.path.join(SRC, sub)
    if p not in sys.path:
        sys.path.insert(0, p)

import theme
import windowchrome
import idlemanager                    # noqa: E402
import icons                    # noqa: E402
import ocr                      # noqa: E402
import markdown as md_render    # noqa: E402
from chatview import ChatView   # noqa: E402
import profiles as profl        # noqa: E402

from PySide6.QtWebEngineWidgets import QWebEngineView       # noqa: E402
from PySide6.QtWebEngineCore import QWebEngineSettings      # noqa: E402
from PySide6.QtCore import QUrl                             # noqa: E402
import darktitle                # noqa: E402
import glassbackdrop            # noqa: E402
import session as sess_mod      # noqa: E402
import memory_store as mstore   # noqa: E402
import model_manager
import steps            # noqa: E402
from worker import TaskWorker   # noqa: E402


# --------------------------------------------------------------- bg helpers
class BgWorker(QThread):
    """Run an arbitrary long callable off the GUI thread.

    Used for model loading and dream passes, both of which take tens of seconds
    and would otherwise freeze the window.
    """
    done = Signal(object)
    failed = Signal(str)

    def __init__(self, fn, parent=None):
        super().__init__(parent)
        self.fn = fn

    def run(self):
        try:
            self.done.emit(self.fn())
        except Exception as e:
            self.failed.emit(repr(e))


def themed_input(parent, title, label, initial=""):
    """Ask for one line of text in a dialog that follows the app theme.

    QInputDialog.getText() is a static convenience that builds the dialog with the
    platform style, so neither the QSS nor the dark palette reaches it: the title
    bar came out white and the buttons read "OK"/"Cancel" in the system language.

    Constructing a QDialog parented to the window is what makes the stylesheet
    apply at all. The button labels are set explicitly because Qt's standard
    buttons pick their text from Qt's own translations, not from ours.

    Returns (text, accepted).
    """
    dlg = QDialog(parent)
    dlg.setWindowTitle(title)
    dlg.setMinimumWidth(360)

    lay = QVBoxLayout(dlg)
    lay.setContentsMargins(18, 16, 18, 14)
    lay.setSpacing(10)

    lab = QLabel(label)
    lab.setWordWrap(True)
    lay.addWidget(lab)

    ed = QLineEdit(initial)
    ed.selectAll()
    lay.addWidget(ed)

    row = QHBoxLayout()
    row.addStretch(1)
    b_ok = QPushButton("确定")
    b_ok.setObjectName("accent")
    b_cancel = QPushButton("取消")
    row.addWidget(b_ok)
    row.addWidget(b_cancel)
    lay.addLayout(row)

    out = {"text": None}

    def accept():
        out["text"] = ed.text()
        dlg.accept()

    b_ok.clicked.connect(accept)
    b_cancel.clicked.connect(dlg.reject)
    ed.returnPressed.connect(accept)

    if dlg.exec() == QDialog.DialogCode.Accepted:
        return out["text"] or "", True
    return "", False


# --------------------------------------------------------------------- pieces
class Panel(QFrame):
    def __init__(self, title=None, parent=None):
        super().__init__(parent)
        self.setObjectName("panel")
        lay = QVBoxLayout(self)
        lay.setContentsMargins(12, 10, 12, 12)
        lay.setSpacing(8)
        if title:
            row = QHBoxLayout()
            head = QLabel(title)
            head.setObjectName("title")
            row.addWidget(head)
            row.addStretch(1)
            self.head_row = row
            lay.addLayout(row)
        else:
            self.head_row = None
        self.body = lay

    def add(self, w):
        self.body.addWidget(w)
        return w


def icon_button(glyph, tooltip, slot, parent=None, size=24, icon_name=None):
    """Small round button for panel headers.

    Round rather than square: a circle reads as an affordance attached to the
    title, while a square button competes with the panel edges.

    `glyph` renders a text character; `icon_name` instead paints a vector icon
    from icons.py, which is what keeps it monochrome -- emoji codepoints are
    resolved through the colour emoji font and cannot be recoloured.
    """
    b = QToolButton(parent)
    if icon_name:
        b.setIcon(icons.make(icon_name, theme.qcolor("text_dim"), size=size - 6))
        b.setIconSize(QSize(size - 6, size - 6))
    else:
        b.setText(glyph)
    b.setToolTip(tooltip)
    b.setFixedSize(size, size)
    b.setCursor(Qt.CursorShape.PointingHandCursor)
    b.clicked.connect(slot)
    b.setObjectName("iconRound")
    return b


class ImageLineEdit(QLineEdit):
    """Single-line task input that accepts a pasted image.

    A pasted image cannot live in a text field, so it is held as an attachment
    and shown as a chip below the input. Pasting is refused when the active
    model has no vision projector: the request would otherwise fail server-side
    after a 20-second model swap.
    """

    imagePasted = Signal(bool)

    def __init__(self, accepted_check, parent=None):
        super().__init__(parent)
        self._check = accepted_check      # () -> (bool, reason)
        self.image_path = None
        self.setAcceptDrops(True)

    # --- clipboard
    #
    # QLineEdit.paste() does NOT route through insertFromMimeData() -- it reads
    # the clipboard internally and only calls that hook for *text*. So a plain
    # override never sees an image, and Ctrl+V silently did nothing (verified:
    # clipboard had an image, ctrl+V left image_path at None).
    #
    # override paste() itself to intercept the image, and keep
    # insertFromMimeData() for drag-and-drop and programmatic paths.

    def keyPressEvent(self, e):
        """Intercept Ctrl+V before Qt's own handler runs.

        QApplication's standard key handling for QLineEdit resolves Paste to
        QLineEdit::paste() through a shortcut, and that path ignores anything
        that is not text. Overriding paste() alone was not enough -- verified:
        paste() worked, Ctrl+V still left image_path at None. Catching the key
        here is what actually makes the keystroke work.
        """
        if e.matches(QKeySequence.StandardKey.Paste) or (
                e.key() == Qt.Key.Key_V
                and e.modifiers() & Qt.KeyboardModifier.ControlModifier):
            md = QApplication.clipboard().mimeData()
            if self._try_take_from_mime(md):
                e.accept()
                return
        super().keyPressEvent(e)

    def paste(self):
        md = QApplication.clipboard().mimeData()
        if self._try_take_from_mime(md):
            return
        super().paste()

    def _try_take_from_mime(self, source):
        """Take an image/file from mime data. True when consumed."""
        if source is None:
            return False
        if source.hasImage():
            img = QImage(source.imageData())
            if not img.isNull():
                self._take_image(source.imageData())
                return True
        if source.hasUrls():
            for u in source.urls():
                if u.isLocalFile():
                    path = u.toLocalFile()
                    if path.lower().endswith(
                            (".png", ".jpg", ".jpeg", ".bmp", ".webp")):
                        self._take_image_path(path)
                        return True
        return False

    def canInsertFromMimeData(self, source):
        if source.hasImage():
            return True
        return super().canInsertFromMimeData(source)

    def insertFromMimeData(self, source):
        if self._try_take_from_mime(source):
            return
        super().insertFromMimeData(source)

    # --- drag and drop
    def dragEnterEvent(self, e):
        if e.mimeData().hasImage() or e.mimeData().hasUrls():
            e.acceptProposedAction()
        else:
            super().dragEnterEvent(e)

    def dropEvent(self, e):
        md = e.mimeData()
        if md.hasImage():
            self._take_image(md.imageData())
            e.acceptProposedAction()
            return
        if md.hasUrls():
            for u in md.urls():
                if u.isLocalFile():
                    path = u.toLocalFile()
                    if path.lower().endswith((".png", ".jpg", ".jpeg", ".bmp", ".webp")):
                        self._take_image_path(path)
                        e.acceptProposedAction()
                        return
        super().dropEvent(e)

    # --- internals
    def _take_image(self, image_data):
        ok, reason = self._check()
        if not ok:
            self.setPlaceholderText(reason)
            QTimer.singleShot(2600, lambda: self.setPlaceholderText(
                "描述任务，Enter 发送…（可粘贴图片）"))
            return
        img = QImage(image_data)
        if img.isNull():
            return
        self._save(img)

    def _take_image_path(self, path):
        ok, reason = self._check()
        if not ok:
            self.setPlaceholderText(reason)
            QTimer.singleShot(2600, lambda: self.setPlaceholderText(
                "描述任务，Enter 发送…（可粘贴图片）"))
            return
        self.image_path = path
        self.imagePasted.emit(True)

    def _save(self, img):
        import datetime
        d = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(
            os.path.abspath(__file__)))), "data", "pasted")
        os.makedirs(d, exist_ok=True)
        name = "paste-%s.png" % datetime.datetime.now().strftime("%Y%m%d-%H%M%S-%f")[:-3]
        path = os.path.join(d, name)
        img.save(path, "PNG")
        self.image_path = path
        self.imagePasted.emit(True)

    def clear_image(self):
        self.image_path = None
        self.imagePasted.emit(False)


def _qpoint(x, y):
    from PySide6.QtCore import QPoint
    return QPoint(x, y)


class HarnessWindow(QMainWindow):
    # Hide the body and show a thin outline while the mouse holds the title bar.
    #
    # Even at 2.7 ms per move event the frosted backdrop is visibly behind during
    # a fast drag. Hiding the body removes the work entirely: Windows' drag loop
    # moves a small frame, and the expensive surface is not composited at all.
    # This is the Windows 7 style of dragging (outline only, then snap into place).
    OUTLINE_DRAG = True
    # Must be >= GlassBackdrop.OUTLINE_RING, otherwise the shadow ring is
    # clipped away and only a hard 1px line remains.
    # opacity the window settles at while being dragged
    DRAG_OPACITY = 0.50

    # Not applied. Window-level alpha (LWA_ALPHA) requires a layered window, and
    # a layered window cannot have a dark title bar on a light system theme.
    # The dark title bar won; translucency is provided by the backdrop widget.
    WINDOW_ALPHA = 1.0
    def __init__(self, probe_resident_model=True):
        super().__init__()
        self.setWindowTitle("Bonsai")
        self.resize(1320, 840)
        self.setMinimumSize(1040, 660)

        ico = os.path.join(os.path.dirname(SRC), "bonsai.ico")
        if os.path.exists(ico):
            self.setWindowIcon(QIcon(ico))

        self.worker = None
        self.bg = None
        self._snap_worker = None
        self._snap_timer = None
        self.session_id = None
        self._model_ready = False
        self._titlebar_done = False
        self._stream_started = False
        self._attached_text = ""

        root = QWidget()
        self.setCentralWidget(root)
        outer = QHBoxLayout(root)
        outer.setContentsMargins(10, 10, 10, 6)
        outer.setSpacing(10)

        split = QSplitter(Qt.Orientation.Horizontal)
        outer.addWidget(split)

        # ---------------- left
        left = QWidget()
        self._reveal_left = left
        left.setMinimumWidth(300)
        left.setMaximumWidth(420)
        llay = QVBoxLayout(left)
        llay.setContentsMargins(0, 0, 0, 0)
        llay.setSpacing(10)

        mp = Panel("模型")
        _init_key = model_manager.active_model() or model_manager.DEFAULT_KEY
        _init_spec = model_manager.MODELS.get(_init_key, {})
        self.lbl_model_name = QLabel(_init_spec.get("label", "Bonsai 27B"))
        self.lbl_model_name.setObjectName("title")
        mp.add(self.lbl_model_name)
        row = QHBoxLayout()
        row.setSpacing(6)
        # one model only, so the button just toggles resident state
        # model selector: the harness can hold only ONE model at a time, so this
        # is the single place the choice is made. Switching evicts first.
        row_model = QHBoxLayout()
        lbl_m = QLabel("模型")
        lbl_m.setObjectName("mute")
        row_model.addWidget(lbl_m)
        self.combo_model = QComboBox()
        for _k, _spec in model_manager.MODELS.items():
            self.combo_model.addItem(_spec["label"], _k)
        _cur = model_manager.active_model()
        if _cur:
            _i = self.combo_model.findData(_cur)
            if _i >= 0:
                self.combo_model.setCurrentIndex(_i)
        self.combo_model.setToolTip(
            "同一时间只能加载一个模型。切换会先卸载当前的。")
        # Picking a different model must re-filter the session list immediately.
        # Without this the header kept the old model name and the list kept
        # showing sessions whose memory the new model cannot read.
        self.combo_model.currentIndexChanged.connect(self.on_model_selected)
        row_model.addWidget(self.combo_model, 1)
        mp.body.addLayout(row_model)

        self.btn_switch = QPushButton("加载")
        self.btn_switch.setObjectName("accent")
        self.btn_switch.clicked.connect(self.on_switch_model)
        self.btn_unload = QPushButton("卸载")
        self.btn_unload.clicked.connect(self.on_unload_model)
        self.btn_unload.setEnabled(False)
        row.addWidget(self.btn_switch)
        row.addWidget(self.btn_unload)
        mp.body.addLayout(row)
        self.lbl_vram = QLabel("显存 —")
        self.lbl_vram.setObjectName("mute")
        mp.add(self.lbl_vram)

        # thinking: three discrete states, not a slider. `low` is listed by the
        # template but does not act as a cheaper tier on this model, and
        # everything else is rejected outright, so a dropdown is honest and a
        # slider would not be.
        tr = QHBoxLayout()
        tr.setSpacing(6)
        # The thinking and step controls used to sit here. They moved to the
        # bottom action row: they apply per task, not per session, so they belong
        # next to SEND rather than above the session list.




        # new-session used to be a wide button under the list; it lives here now,
        # where the removed apply button was, so the session list gets the height
        nr = QHBoxLayout()
        nr.setContentsMargins(0, 2, 0, 0)
        nr.setSpacing(6)
        self.btn_new_session = QPushButton(" 新建会话")
        self.btn_new_session.setIcon(
            icons.make("plus", theme.qcolor("text"), size=14))
        self.btn_new_session.clicked.connect(self.on_new_session)
        nr.addWidget(self.btn_new_session)
        mp.body.addLayout(nr)

        llay.addWidget(mp)

        sp = Panel("会话")
        self.session_list = QListWidget()
        self.session_list.setMinimumHeight(180)
        # roomier rows, closer to DSH's conversation list
        self.session_list.setSpacing(2)
        # no horizontal scrollbar: long titles are elided instead. A bar here
        # made every row resizable by scroll position and looked like a layout
        # bug at the bottom of the list.
        self.session_list.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.session_list.setTextElideMode(Qt.TextElideMode.ElideRight)
        self.session_list.setWordWrap(False)
        # two-line rows need explicit height, otherwise Qt clips the second line
        self.session_list.setStyleSheet(
            "QListWidget::item { padding: 8px 12px; }")
        # Single click, not double. The list is the only route to a
        # conversation, and a double-click also fires while the user is on their
        # way to a rename. itemClicked passes the same item argument.
        self.session_list.itemClicked.connect(self.on_open_session)
        sp.add(self.session_list)
        # refresh lives in the panel header as a round icon; new-session moves
        # down to where the removed apply button was
        sp.head_row.addWidget(icon_button(
            None, "刷新会话列表", self.refresh_sessions, self,
            icon_name="refresh"))

        # archive toggle as a checkable round icon next to refresh. Checked state
        # is the source of truth now, so refresh_sessions reads it from here.
        self.btn_show_archived = icon_button(
            None, "显示已归档会话", self._on_toggle_archived, self,
            icon_name="trash")
        self.btn_show_archived.setCheckable(True)
        sp.head_row.addWidget(self.btn_show_archived)



        # right-click menu: rename / archive / delete
        self.session_list.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.session_list.customContextMenuRequested.connect(self.on_session_menu)
        llay.addWidget(sp)

        # The memory panel is built but not mounted: refresh_memory() still
        # targets it, so re-adding `llay.addWidget(memp)` is all it takes to
        # bring the panel back once the layout is decided.
        memp = Panel("记忆")
        self.lbl_state = QLabel("—")
        self.lbl_state.setWordWrap(True)
        self.lbl_state.setObjectName("dim")
        memp.add(self.lbl_state)
        self.decision_list = QListWidget()
        self.decision_list.setMinimumHeight(110)
        memp.add(self.decision_list)
        self.mem_panel = memp

        # the session list takes whatever height is left; no trailing stretch,
        # so resizing the window grows the list instead of empty space
        llay.addWidget(sp, 1)
        split.addWidget(left)

        # ---------------- centre
        centre = QWidget()
        self._reveal_centre = centre
        clay = QVBoxLayout(centre)
        # right margin matters: with 0 the input row overflows by a few pixels
        # and Qt answers with a horizontal scrollbar along the whole column
        clay.setContentsMargins(0, 0, 6, 0)
        clay.setSpacing(8)

        # no section title here: the window is already labelled "Bonsai", and a
        # second heading above a chat area only adds vertical noise
        head = QHBoxLayout()
        head.setContentsMargins(4, 2, 4, 0)
        head.addStretch(1)
        self.lbl_session = QLabel("新会话")
        self.lbl_session.setObjectName("mute")
        head.addWidget(self.lbl_session)
        clay.addLayout(head)

        # Markdown transcript in a web view: real CSS and JS, which is what
        # makes highlighted code with per-block copy buttons possible
        self.chat = ChatView()
        self.chat.setMinimumHeight(200)
        clay.addWidget(self.chat, 1)

        # attachment chip row, hidden until an image is pasted
        self.attach_row = QWidget()
        alay = QHBoxLayout(self.attach_row)
        alay.setContentsMargins(4, 0, 4, 0)
        alay.setSpacing(8)
        self.attach_thumb = QLabel()
        self.attach_thumb.setFixedSize(54, 54)
        self.attach_thumb.setScaledContents(True)
        alay.addWidget(self.attach_thumb)
        self.attach_name = QLabel("")
        self.attach_name.setObjectName("dim")
        alay.addWidget(self.attach_name)
        self.btn_attach_clear = QPushButton("移除")
        self.btn_attach_clear.clicked.connect(self.on_clear_attachment)
        alay.addWidget(self.btn_attach_clear)
        alay.addStretch(1)
        self.attach_row.setVisible(False)
        clay.addWidget(self.attach_row)

        # maintenance actions sit just above the input, where they read as
        # "things you occasionally do" rather than primary actions
        tools_row = QHBoxLayout()
        tools_row.setContentsMargins(4, 0, 4, 0)
        tools_row.setSpacing(2)

        self.btn_dream = QToolButton()
        self.btn_dream.setText("整理")
        self.btn_dream.setToolTip("Dream：把新事件整理进决策库")
        self.btn_dream.clicked.connect(self.on_dream)
        tools_row.addWidget(self.btn_dream)

        self.btn_reviews = QToolButton()
        self.btn_reviews.setText("待审")
        self.btn_reviews.setToolTip("查看被拒绝的自动写入")
        self.btn_reviews.clicked.connect(self.on_reviews)
        tools_row.addWidget(self.btn_reviews)

        self.btn_doctor = QToolButton()
        self.btn_doctor.setText("诊断")
        self.btn_doctor.setToolTip("完整状态：模型 / 记忆 / 会话 / 工具输出")
        self.btn_doctor.clicked.connect(self.on_doctor)
        tools_row.addWidget(self.btn_doctor)

        # Global preferences need a way in that does not depend on dream guessing
        # them from conversation. Until now data/memory/global/ stayed empty simply
        # because nothing could write to it directly.
        self.btn_hints = QToolButton()
        self.btn_hints.setText("线索")
        self.btn_hints.setToolTip("为记忆添加「用户可能这样问」的说法，改善 paraphrase 召回")
        self.btn_hints.clicked.connect(self.on_hints)
        tools_row.addWidget(self.btn_hints)

        self.btn_pref = QToolButton()
        self.btn_pref.setText("偏好")
        self.btn_pref.setToolTip("管理跨会话的长期偏好（Global Memory）")
        self.btn_pref.clicked.connect(self.on_preferences)
        tools_row.addWidget(self.btn_pref)

        # Per-task controls live beside SEND, not in the side panel.
        #
        # Both apply to the NEXT task (the step budget) or to each request (the
        # thinking mode), so they read as part of "how to run this", which is
        # what the input row is. Keeping them in the model panel implied they
        # were session-level model settings.
        tools_row.addStretch(1)

        self.combo_reason = QComboBox()
        self.combo_reason.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToContents)
        self.combo_reason.setMinimumWidth(78)
        self.combo_reason.setMaximumWidth(96)
        self.combo_reason.setToolTip("思考等级：off 最快，xhigh 最准但占输出预算")
        tools_row.addWidget(self.combo_reason)

        self.combo_steps = QComboBox()
        self.combo_steps.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToContents)
        self.combo_steps.setMinimumWidth(72)
        self.combo_steps.setMaximumWidth(92)
        self.combo_steps.setToolTip(
            "一个任务最多走多少步。每步约 9-20 秒，调高会让卡住的任务跑更久。"
            "这不是 token 限制：短输出时 8K 窗口能撑 100 多步。")
        tools_row.addWidget(self.combo_steps)

        self.combo_reason.currentIndexChanged.connect(self.on_reason_changed)
        self.combo_steps.currentIndexChanged.connect(self.on_steps_changed)
        self._populate_reason_modes()
        self._populate_steps()

        clay.addLayout(tools_row)

        inp = QHBoxLayout()
        inp.setSpacing(8)
        inp.setContentsMargins(4, 0, 0, 4)
        self.input = ImageLineEdit(self._image_accept_reason)
        self.input.setPlaceholderText("描述任务，Enter 发送…")
        self.input.returnPressed.connect(self.on_send)
        self.input.textEdited.connect(self.note_activity)
        self.input.imagePasted.connect(self.on_image_pasted)
        inp.addWidget(self.input, 1)
        self.btn_send = QPushButton("发送")
        self.btn_send.setObjectName("accent")
        self.btn_send.clicked.connect(self.on_send)
        inp.addWidget(self.btn_send)
        self.btn_stop = QPushButton("停止")
        self.btn_stop.setEnabled(False)
        self.btn_stop.clicked.connect(self.on_stop)
        inp.addWidget(self.btn_stop)
        clay.addLayout(inp)

        split.addWidget(centre)
        split.setStretchFactor(0, 0)
        split.setStretchFactor(1, 1)

        sb = QStatusBar()
        self.setStatusBar(sb)
        self.status_label = QLabel("就绪")
        sb.addWidget(self.status_label)
        self.model_label = QLabel("")
        sb.addPermanentWidget(self.model_label)

        # paint the window with data first; the model is deliberately NOT loaded
        self.load_settings_into_ui()
        self.refresh_lists()
        self.update_model_view()
        self.chat.add("sys", "就绪。模型未加载，点左侧「加载」开始（约 10-20 秒）。")

        self.start_snapshot_refresh()

        if probe_resident_model:
            QTimer.singleShot(120, self.probe_resident_model)

    # ------------------------------------------------------- snapshot refresh
    def start_snapshot_refresh(self):
        """Poll residency in the background on a timer.

        A QTimer on the UI thread would still block when it fires, so the probe
        itself runs in a short-lived QThread and only the cached result is read
        by update_model_view().
        """
        self._snap_timer = QTimer(self)
        self._snap_timer.setInterval(4000)
        self._snap_timer.timeout.connect(self._kick_snapshot)
        self._snap_timer.start()

        # ---- idle auto-unload
        #
        # A loaded model holds ~5.6 GB of VRAM indefinitely. If the user walks
        # away, that is memory other applications cannot use -- and on an 8 GB
        # card it is the difference between a game running and not.
        #
        # Activity is inferred rather than observed: every user action that means
        # "someone is here" calls note_activity(). A task in flight also counts,
        # so a long generation is never mistaken for idleness.
        self._last_backdrop_paint = 0.0
        # idle-unload policy lives in its own object; see idlemanager.py
        self.idle = idlemanager.IdleManager(
            self,
            is_busy=lambda: bool(
                (self.worker and self.worker.isRunning())
                or (self.bg and self.bg.isRunning())),
            on_unload=self.on_unload_model,
            notify=lambda status, msg: (
                self.set_status(status), self.chat.add("sys", msg)),
            seconds=self.IDLE_UNLOAD_SECONDS,
        )
        self.idle.start()
        # drag-time appearance lives in its own object; see windowchrome.py
        self.chrome = windowchrome.WindowChrome(
            self, backdrop_getter=lambda: getattr(self, "_backdrop", None))
        self.chrome.OUTLINE_DRAG = self.OUTLINE_DRAG
        self.chrome.DRAG_OPACITY = self.DRAG_OPACITY

        self._resize_debounce = QTimer(self)
        self._resize_debounce.setSingleShot(True)
        self._resize_debounce.timeout.connect(self._rebuild_backdrop)

        # Cover watch: if another window slides over this one, a fresh capture
        # would contain it, so the cached backdrop has to be rebuilt. Polling the
        # Z-order is cheap (enumeration only, no pixels), and the check itself
        # short-circuits unless the covering set actually changed.
        # Resolve the layout before the window is shown.
        #
        # Qt does not lay out invisible widgets. Without this, QSplitter reports
        # sizes() == (0, 0) until the first frame after show(), at which point it
        # snaps to (300, 1001) -- the left column appears to pop into existence
        # and everything shifts. Forcing the geometry pass here means the very
        # first painted frame is already the final one.
        #
        # setSizes is explicit rather than relying on minimumWidth: the splitter
        # has no stored sizes, so activation alone would still leave the split
        # position to be decided at show time.
        try:
            self._resolve_layout_early()
        except Exception:
            pass

        # Install the fade effect BEFORE the first paint. If it is installed
        # inside showEvent, the window already painted one fully-opaque frame and
        # then snapped to 0 -- a visible flash, and the same class of bug as the
        # position jump that made the window look like it opened twice.
        self._reveal_preinstall()

        self._kick_snapshot()

    def _resolve_layout_early(self):
        """Force the layout pass that Qt defers until the widget is visible."""
        # Two passes. The first sizes the central widget; the second is needed
        # because the centre column contains a QWebEngineView whose height feeds
        # back into the splitter -- one activate() left the split at (300, 321)
        # instead of its final (300, 1001), which is still a visible jump.
        # adjustSize() gives the window its final geometry first so the numbers
        # the splitter computes are the ones it will keep.
        cw = self.centralWidget()
        if cw is not None:
            cw.resize(self.size())

        for _ in range(2):
            lay = self.centralWidget().layout()
            if lay is not None:
                lay.activate()
            split = self.findChild(QSplitter)
            if split is not None:
                total = max(600, self.width() - 20)   # outer margins are 10+10
                left_w = 300                           # left's minimumWidth
                split.setSizes([left_w, max(1, total - left_w)])
                sl = split.layout()
                if sl is not None:
                    sl.activate()

    def _start_page_then_reveal(self):
        """Play the reveal. The transcript page is already loading (see
        ChatView.__init__: starting it late is what made the window recreate)."""
        self._reveal_sequence()

    def _reveal_preinstall(self):
        """Set the side column's opacity to 0 before the window is first painted.

        The fade is started later (in showEvent); only the initial transparent
        state is established here. Splitting the two matters: installing the
        effect after show() paints one opaque frame first, and that first frame
        being different from the second is exactly what makes an opening look
        like it stutters.
        """
        from PySide6.QtWidgets import QGraphicsOpacityEffect

        col = getattr(self, "_reveal_left", None)
        if col is None:
            return
        try:
            eff = QGraphicsOpacityEffect(col)
            eff.setOpacity(0.0)
            col.setGraphicsEffect(eff)
            self._reveal_eff = eff
        except Exception:
            self._reveal_eff = None

    def _reveal_sequence(self):
        """Fade the side column in once the window is on screen.

        Opacity only, deliberately. The columns live inside a QSplitter, which
        owns their geometry and re-applies it on every layout pass -- animating
        `pos` there fights the layout, and the visible result was the window
        appearing, the column jumping down, then rising back: it read as the
        window opening twice.

        Only the side column fades. The transcript holds a QWebEngineView, and an
        opacity effect puts a widget on an offscreen pixmap; a web view behind one
        can paint a blank first frame and then flash, which is worse than no
        animation at all.

        The effect is removed when the animation ends: an installed opacity effect
        keeps every descendant rendering through an offscreen surface for as long
        as it stays on.
        """
        from PySide6.QtCore import QEasingCurve, QPropertyAnimation, QTimer
        from PySide6.QtWidgets import QGraphicsOpacityEffect

        col = getattr(self, "_reveal_left", None)
        if col is None:
            return

        # reuse the effect installed before the first paint; installing a new one
        # here would discard the opacity-0 state and show an opaque frame first
        eff = getattr(self, "_reveal_eff", None)
        if eff is None:
            eff = QGraphicsOpacityEffect(col)
            eff.setOpacity(0.0)
            col.setGraphicsEffect(eff)

        anim = QPropertyAnimation(eff, b"opacity", self)
        anim.setDuration(220)
        anim.setStartValue(0.0)
        anim.setEndValue(1.0)
        anim.setEasingCurve(QEasingCurve.Type.OutCubic)

        # keep references or both are collected mid-flight
        self._reveal_eff = eff
        self._reveal_anim = anim

        anim.start()

        def cleanup():
            try:
                col.setGraphicsEffect(None)
            except Exception:
                pass
            self._reveal_eff = None
            self._reveal_anim = None

        QTimer.singleShot(280, cleanup)

    def _kick_snapshot(self):
        # Do not start a refresh while the window is closing: model_manager.status()
        # costs ~1.7 s here (PowerShell spawn + a port probe that times out when no
        # model is loaded), and a refresh begun during shutdown would just delay it.
        if getattr(self, "_closing", False):
            return
        if self._snap_worker and self._snap_worker.isRunning():
            return
        self._snap_worker = BgWorker(model_manager.publish_snapshot, self)
        self._snap_worker.done.connect(self._on_snapshot)
        self._snap_worker.start()

    def _on_snapshot(self, _st):
        self.update_model_view()

    # ---------------------------------------------------------- model loading
    def probe_resident_model(self):
        """Report current residency; never load on its own.

        Loading is now an explicit user action. A previously resident model is
        still detected and reused, so restarting the window does not force a
        reload, but a cold start stays cold until 「加载」is pressed.
        """
        self._model_ready = bool(model_manager.status_snapshot().get("active"))
        self.set_status("模型已就绪" if self._model_ready
                        else "模型未加载，点「加载」开始")
        self.update_model_view()

    def _on_model_loaded(self, result):
        ok, lines = result if isinstance(result, tuple) else (False, [str(result)])
        self._model_ready = bool(ok)
        for ln in lines:
            self.chat.add("sys", ln)
        self.set_status("模型就绪" if ok else "模型加载失败")
        model_manager.publish_snapshot()
        self.update_model_view()

    def on_model_selected(self, _index=None):
        """React to the model dropdown without loading anything.

        Selecting is not loading: the user may be browsing which model a
        conversation belongs to. Only the label and the list follow the choice.
        """
        key = self.combo_model.currentData()
        spec = model_manager.MODELS.get(key)
        if spec:
            # the panel heading follows the SELECTION (it labels the list below)
            self.lbl_model_name.setText(spec["label"])
            # the status bar is about residency and is refreshed by the snapshot
            # timer; writing the selection into it made it read "未加载" after a
            # round trip through another model
        # the thinking dropdown lists per-model tiers: Qwen4 has no "medium"
        self._populate_reason_modes()
        self.refresh_sessions()

    def on_switch_model(self):
        self.note_activity()
        if self.bg and self.bg.isRunning():
            return
        # load whichever model the selector shows, not a hardcoded default.
        # Switching goes through model_manager.switch(), which evicts the resident
        # model first and refuses to load while anything still holds the port --
        # on an 8 GB card two loaded models is an OOM, not a slow start.
        key = self.combo_model.currentData() or model_manager.DEFAULT_KEY
        spec = model_manager.MODELS.get(key)
        if not spec:
            self.set_status("未知模型: %s" % key)
            return
        self.btn_switch.setEnabled(False)
        self.set_status("正在切换到 %s（Qwen4 首次加载可能几分钟）…" % spec["label"])

        def job():
            return model_manager.switch(key)

        self.bg = BgWorker(job, self)
        self.bg.done.connect(self._on_model_loaded)
        self.bg.failed.connect(lambda e: self.set_status("切换失败: %s" % e))
        self.bg.start()

    # idle limit before the model is released, in seconds
    IDLE_UNLOAD_SECONDS = 300

    def note_activity(self):
        """Mark the user as present. Called from every interaction entry point.

        Guarded because widget signals can fire during __init__ (the reasoning
        combo box emits currentTextChanged while the layout is still being built),
        at which point self.idle does not exist yet. Observed: on_reason_changed
        fired from load_settings_into_ui and raised AttributeError.
        """
        idle = getattr(self, "idle", None)
        if idle is not None:
            idle.note_activity()

    def on_unload_model(self):
        """Unload in the background.

        The previous version called unload_all() inline: it spawns taskkill and
        polls ports, so the window froze for seconds, and the panel then painted
        from a snapshot that had not been refreshed yet, which made the button
        look like it did nothing.
        """
        if self.bg and self.bg.isRunning():
            return
        self.btn_unload.setEnabled(False)
        self.btn_switch.setEnabled(False)
        self.set_status("正在卸载模型…")

        def job():
            stopped = model_manager.unload_all()
            # force a fresh snapshot so the panel never shows stale residency
            model_manager.publish_snapshot()
            return stopped

        self.bg = BgWorker(job, self)
        self.bg.done.connect(self._on_unloaded)
        self.bg.failed.connect(self._on_unload_failed)
        self.bg.start()

    def _on_unloaded(self, stopped):
        self._model_ready = False
        names = ", ".join(model_manager.MODELS[k]["label"] for k in stopped if k in model_manager.MODELS)
        self.chat.add("sys", "已卸载: %s" % (names if names else "(没有正在运行的模型)"))
        self.set_status("已卸载")
        self.update_model_view()
        self._kick_snapshot()

    def _on_unload_failed(self, err):
        self.chat.add("err", "卸载失败: %s" % err)
        self.set_status("卸载失败")
        self.update_model_view()

    def load_settings_into_ui(self):
        s = model_manager.load_settings()
        j = self.combo_reason.findData(s.get("reasoning_mode", "off"))
        if j >= 0:
            self.combo_reason.setCurrentIndex(j)


    # Harness mode -> visible label, per model.
    #
    # The stored value is always the harness key (off/medium/xhigh) so
    # settings.json keeps one vocabulary across models. What differs is the label
    # and, in model_manager.thinking_payload, the wire value: Qwen4 has no
    # "medium" tier, and calling it "medium" in the UI while sending "high" would
    # be dishonest.
    REASON_LABELS = {
        "bonsai": (("off", "关闭"), ("medium", "medium"), ("xhigh", "xhigh")),
        "qwen4":  (("off", "关闭"), ("medium", "high"), ("xhigh", "xhigh")),
    }

    def _populate_reason_modes(self):
        """Refill the thinking dropdown for the currently selected model."""
        combo = getattr(self, "combo_reason", None)
        if combo is None:
            return
        key = self.combo_model.currentData() if hasattr(self, "combo_model") else None
        pairs = self.REASON_LABELS.get(key, self.REASON_LABELS["bonsai"])

        prev = combo.currentData()
        combo.blockSignals(True)
        combo.clear()
        for mode, label in pairs:
            combo.addItem(label, mode)
        # keep the user's choice if the new model still offers it
        idx = combo.findData(prev if prev else "off")
        combo.setCurrentIndex(idx if idx >= 0 else 0)
        combo.blockSignals(False)

        if key == "qwen4":
            combo.setToolTip("Qwen4 没有 medium 档；medium 映射为 high。")
        else:
            combo.setToolTip("")

    # Step budgets offered in the UI. 10 is the default; the larger ones exist
    # for tasks that legitimately need many tool calls (a batch of edits, a
    # multi-file refactor). 60 is the hard ceiling in core/steps.py.
    STEP_CHOICES = (10, 15, 20, 30, 40, 60)

    def _task_steps(self):
        """Step budget for the next task: the saved setting, else the default."""
        try:
            saved = model_manager.load_settings().get("max_steps") or 0
            if saved:
                return steps.resolve(int(saved))
        except Exception:
            pass
        return steps.resolve()

    def _populate_steps(self):
        """Fill the step dropdown from the saved setting."""
        combo = getattr(self, "combo_steps", None)
        if combo is None:
            return
        cur = self._task_steps()
        combo.blockSignals(True)
        combo.clear()
        for n in self.STEP_CHOICES:
            combo.addItem("%d 步" % n, n)
        idx = combo.findData(cur)
        if idx < 0:
            # a saved value outside the offered set: show it rather than
            # silently changing what the user configured
            combo.addItem("%d 步" % cur, cur)
            idx = combo.count() - 1
        combo.setCurrentIndex(idx)
        combo.blockSignals(False)

    def on_steps_changed(self, _index=None):
        """Persist the step budget as soon as it is picked."""
        self.note_activity()
        combo = getattr(self, "combo_steps", None)
        if combo is None:
            return
        n = combo.currentData()
        if not n:
            return
        try:
            model_manager.save_settings(max_steps=int(n))
        except Exception:
            pass
        self.set_status("步数上限: %d（下个任务生效）" % int(n))

    def on_reason_changed(self, _index=None):
        """Persist the thinking mode as soon as it is picked."""
        self.note_activity()
        mode = self.combo_reason.currentData()
        if not mode:
            return
        model_manager.save_settings(reasoning_mode=mode)
        hint = {"off": "关闭 · 最快",
                "medium": "medium · 平衡",
                "xhigh": "xhigh · 最准但占输出预算"}.get(mode, mode)
        self.set_status("思考等级: %s（下个任务生效）" % hint)

    def update_model_view(self):
        """Repaint the model panel from the cached snapshot.

        Never probes the network or spawns nvidia-smi: those calls block for up
        to 15 s while a model is loading, which froze the whole window. The
        snapshot is refreshed by a background worker instead.
        """
        st = model_manager.status_snapshot()
        if st["vram_used_mib"] is not None:
            self.lbl_vram.setText("显存 %d / 8188 MiB" % st["vram_used_mib"])
        active = st["active"]
        busy = bool(self.bg and self.bg.isRunning())
        if active:
            self.model_label.setText("模型: %s" % model_manager.MODELS[active]["label"])
            if hasattr(self, "lbl_model_name"):
                self.lbl_model_name.setText(model_manager.MODELS[active]["label"])
            self.btn_switch.setText("切换")
            self.btn_switch.setEnabled(not busy)
            self.btn_unload.setEnabled(not busy)
        else:
            self.model_label.setText("模型: 未加载")
            self.btn_switch.setText("加载")
            self.btn_switch.setEnabled(not busy)
            self.btn_unload.setEnabled(False)

    # ---------------------------------------------------------- image attach
    def _image_accept_reason(self):
        """Pasted images are accepted and run through OCR.

        Bonsai has no vision projector, so the image itself is useless to it --
        but the text inside is not, and OCR turns one into the other. The check
        now only fails when OCR is genuinely unavailable.
        """
        if not ocr.available():
            return False, "OCR 不可用（未安装 rapidocr-onnxruntime）"
        return True, ""

    def on_image_pasted(self, has_image):
        """OCR the pasted image and show the extracted text as a chip.

        The model cannot see images, so the image is converted to text up front
        rather than at send time -- the user gets to read what was recognised
        before it becomes part of the prompt.
        """
        self.note_activity()
        if not has_image:
            self.attach_row.setVisible(False)
            self._attached_text = ""
            return

        path = self.input.image_path
        if not path or not os.path.isfile(path):
            self.attach_row.setVisible(False)
            return

        pm = QPixmap(path)
        if not pm.isNull():
            self.attach_thumb.setPixmap(
                pm.scaled(QSize(54, 54), Qt.AspectRatioMode.KeepAspectRatio,
                          Qt.TransformationMode.SmoothTransformation))
        self.attach_name.setText(os.path.basename(path))
        self.attach_row.setVisible(True)
        self._attached_text = ""
        self.set_status("正在识别图片文字…")

        # OCR takes 0.8-3 s and must not block the UI thread
        self.bg = BgWorker(lambda: ocr.describe(path), self)
        self.bg.done.connect(self._on_ocr_done)
        self.bg.failed.connect(lambda e: self.set_status("OCR 失败: %s" % e))
        self.bg.start()

    def _on_ocr_done(self, result):
        text, meta = result if isinstance(result, tuple) else ("", {})
        self._attached_text = text or ""
        if not meta.get("ok"):
            self.set_status(meta.get("summary") or "识别失败")
            self.attach_name.setText("%s · 识别失败"
                                     % os.path.basename(self.input.image_path or ""))
            return

        if not text:
            self.attach_name.setText("%s · 无文字"
                                     % os.path.basename(self.input.image_path or ""))
            self.set_status("图中未识别到文字")
            return

        preview = text.replace("\n", " ")[:40]
        self.attach_name.setText("%s · %d 字：%s…"
                                 % (os.path.basename(self.input.image_path or ""),
                                    len(text), preview))
        self.set_status(meta.get("summary", "识别完成"))

    def on_clear_attachment(self):
        self._attached_text = ""
        self.input.clear_image()

    # ------------------------------------------------------------ four actions
    def on_dream(self):
        self.note_activity()
        self.set_status("正在整理记忆…")

        def job():
            import io
            import contextlib
            import dream
            buf = io.StringIO()
            # dream reads and writes the ACTIVE session's memory. Without the same
            # lock TaskWorker holds, a dream pass could rebind or half-write while
            # a task is running -- exactly the race the lock was added for.
            with mstore._SESSION_LOCK:
                with contextlib.redirect_stdout(buf):
                    code = dream.run_dream(force=False, quiet=False)
            return code, buf.getvalue()

        self.bg = BgWorker(job, self)
        self.bg.done.connect(self._on_dream_done)
        self.bg.failed.connect(lambda e: self.set_status("整理失败: %s" % e))
        self.bg.start()

    def _on_dream_done(self, result):
        code, out = result if isinstance(result, tuple) else (0, str(result))
        self.chat.add("sys", out.strip() or "(没有需要整理的内容)")
        self.set_status("整理完成")
        self.refresh_lists()
        self.update_model_view()

    def on_reviews(self):
        """Review queue as an interactive list.

        The queue exists so a questionable write is neither applied nor lost.
        Showing it as transcript text made it read-only, which turned every
        parked entry into permanent litter; each item now offers approve (after
        fixing the key) or reject.
        """
        self.note_activity()
        import write_guard as wg

        q = wg.list_reviews()
        if not q:
            self.chat.add("sys", "待审队列为空")
            self.set_status("无待审项")
            return

        dlg = QDialog(self)
        dlg.setWindowTitle("待审队列（%d 条）" % len(q))
        dlg.resize(620, 420)
        lay = QVBoxLayout(dlg)
        lay.setContentsMargins(14, 12, 14, 12)
        lay.setSpacing(8)

        hint = QLabel("这些写入被 guard 拒绝，尚未生效。补一个合规的 key 后可批准，或直接驳回。")
        hint.setObjectName("dim")
        hint.setWordWrap(True)
        lay.addWidget(hint)

        lst = QListWidget()
        for i, r in enumerate(q):
            item = QListWidgetItem(
                "[%d] %s = %s\n    %s" % (
                    i, r.get("topic_key") or "(空)",
                    r.get("value"),
                    "; ".join(r.get("reasons") or [])))
            item.setData(Qt.ItemDataRole.UserRole, i)
            lst.addItem(item)
        lay.addWidget(lst, 1)

        row = QHBoxLayout()
        row.setSpacing(8)

        def approve():
            item = lst.currentItem()
            if not item:
                return
            idx = item.data(Qt.ItemDataRole.UserRole)
            rec = wg.list_reviews()[idx]
            cur_key = rec.get("topic_key") or ""

            key, ok = themed_input(
                dlg, "批准写入",
                "topic_key（格式 主语.维度，如 projectA.budget）：",
                cur_key)
            if not ok:
                return
            res, err = wg.approve_review(idx, topic_key=key)
            if err:
                QMessageBox.warning(dlg, "批准失败", err)
                return
            self.chat.add("sys", "已批准并写入：%s → %s（key=%s）"
                          % (rec.get("value"), res["id"], res["key"]))
            dlg.accept()

        def reject():
            item = lst.currentItem()
            if not item:
                return
            idx = item.data(Qt.ItemDataRole.UserRole)
            rec = wg.list_reviews()[idx]
            r = QMessageBox.question(
                dlg, "驳回", "确定丢弃「%s = %s」？" % (
                    rec.get("topic_key") or "(空)", rec.get("value")),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No)
            if r != QMessageBox.StandardButton.Yes:
                return
            wg.clear_review(idx)
            self.chat.add("sys", "已驳回：%s = %s"
                          % (rec.get("topic_key") or "(空)", rec.get("value")))
            dlg.accept()

        b_ok = QPushButton("批准…")
        b_ok.setObjectName("accent")
        b_ok.clicked.connect(approve)
        b_no = QPushButton("驳回")
        b_no.clicked.connect(reject)
        b_close = QPushButton("关闭")
        b_close.clicked.connect(dlg.reject)
        row.addWidget(b_ok)
        row.addWidget(b_no)
        row.addStretch(1)
        row.addWidget(b_close)
        lay.addLayout(row)

        dlg.exec()
        self.refresh_lists()
        self.set_status("待审队列已更新")

    def on_hints(self):
        """Add "someone might ask it this way" phrasings to a memory.

        Why the user and not the model: dream already generates hints, and the
        benchmark measured the result -- 5/5 on phrasings it was told about,
        0/2 on phrasings it was not. The person who will ask the question knows
        what they will say; the model can only guess. This input therefore beats
        generation on exactly the cases generation cannot reach.

        Hints never become facts. They are index entries pointing at a decision;
        only the decision's own text is ever injected.
        """
        import memory_store as mstore
        import hints as hmod

        sid = self.session_id or sess_mod.latest_session()
        dlg = QDialog(self)
        dlg.setWindowTitle("检索线索（这次会话）")
        dlg.resize(700, 520)
        lay = QVBoxLayout(dlg)
        lay.setContentsMargins(16, 14, 16, 14)
        lay.setSpacing(10)

        tip = QLabel(
            "线索是「我可能怎么问」的说法。检索时命中线索会带出它指向的记忆。\n"
            "例：记忆「只部署到内网」，线索「能不能上线到公网」。\n"
            "线索只用于找到记忆，本身不会出现在回答的依据里。")
        tip.setObjectName("dim")
        tip.setWordWrap(True)
        lay.addWidget(tip)

        # ---- pick the memory
        pick_row = QHBoxLayout()
        lab = QLabel("记忆")
        lab.setObjectName("mute")
        pick_row.addWidget(lab)
        cmb = QComboBox()
        rows = []
        if sid:
            store = mstore.get_store("session", sid)
            if store.exists():
                with store.activate():
                    rows = mstore.active_decisions()
        for did, row in rows:
            cmb.addItem("%s  %s = %s" % (did, row.get("topic", ""),
                                         str(row.get("value", ""))[:40]), did)
        pick_row.addWidget(cmb, 1)
        lay.addLayout(pick_row)

        # ---- existing hints
        lst = QListWidget()
        lst.setMinimumHeight(150)

        def refresh():
            lst.clear()
            if not sid:
                return
            store = mstore.get_store("session", sid)
            if not store.exists():
                return
            with store.activate():
                hmod.set_session(sid)
                allh = hmod.active_all()
            for hid, x in sorted(allh.items()):
                src = x.get("source_id", "")
                item = QListWidgetItem("%s ← %s" % (x.get("text", ""), src))
                item.setData(Qt.ItemDataRole.UserRole, hid)
                item.setToolTip("命中 %d 次  by %s"
                                % (x.get("hit_count", 0),
                                   x.get("generated_by", "?")))
                lst.addItem(item)

        refresh()
        lay.addWidget(lst, 1)

        # ---- add / delete
        form = QHBoxLayout()
        ed = QLineEdit()
        ed.setPlaceholderText("我可能会这样问，例如「能不能上线到公网」")
        form.addWidget(ed, 1)
        lay.addLayout(form)

        def add():
            text = ed.text().strip()
            did = cmb.currentData()
            if not text:
                QMessageBox.information(dlg, "提示", "先写一句问法。")
                return
            if not did:
                QMessageBox.information(dlg, "提示", "这条会话还没有记忆可挂。")
                return
            store = mstore.get_store("session", sid)
            try:
                with store.activate():
                    hmod.set_session(sid)
                    hid = hmod.add(did, text, generated_by="manual",
                                   confidence=0.9)
            except Exception as e:
                QMessageBox.warning(dlg, "写入失败", repr(e))
                return
            if not hid:
                QMessageBox.information(dlg, "提示", "没有写入（内容为空或重复）。")
                return
            ed.clear()
            refresh()
            self.chat.add("sys", "已添加线索：%s → %s" % (text, did))

        def remove():
            item = lst.currentItem()
            if not item:
                QMessageBox.information(dlg, "提示", "先选一条。")
                return
            hid = item.data(Qt.ItemDataRole.UserRole)
            store = mstore.get_store("session", sid)
            try:
                with store.activate():
                    hmod.set_session(sid)
                    hmod.set_status(hid, "rejected", "用户在界面删除")
            except Exception as e:
                QMessageBox.warning(dlg, "删除失败", repr(e))
                return
            refresh()
            self.chat.add("sys", "已删除线索：%s" % item.text())

        row = QHBoxLayout()
        b_add = QPushButton("添加")
        b_add.setObjectName("accent")
        b_add.clicked.connect(add)
        b_del = QPushButton("删除")
        b_del.clicked.connect(remove)
        b_close = QPushButton("关闭")
        b_close.clicked.connect(dlg.reject)
        row.addWidget(b_add)
        row.addWidget(b_del)
        row.addStretch(1)
        row.addWidget(b_close)
        lay.addLayout(row)
        ed.returnPressed.connect(add)

        if not rows:
            ed.setEnabled(False)
            b_add.setEnabled(False)
            self.chat.add("sys", "这条会话还没有记忆可以挂线索。先聊点内容再试。")

        dlg.exec()

    def on_preferences(self):
        """Manage Global preferences -- the cross-session layer.

        This exists because Global memory had no way in. dream only derives values
        from conversation, and the review queue only handles rejections, so
        data/memory/global/ could stay empty forever no matter how much the user
        wanted persistent preferences.

        Global is for things that are true across every session: answer language,
        verbosity, environment. Project-specific decisions belong elsewhere and
        are deliberately not offered here.
        """
        import memory_store as mstore

        dlg = QDialog(self)
        dlg.setWindowTitle("长期偏好（Global）")
        dlg.resize(640, 460)
        lay = QVBoxLayout(dlg)
        lay.setContentsMargins(16, 14, 16, 14)
        lay.setSpacing(10)

        hint = QLabel(
            "这些偏好对所有会话生效。适合放：回答语言、详细程度、常用环境。\n"
            "不适合放：某个项目的具体决定（那属于项目记忆，尚未实现）。")
        hint.setObjectName("dim")
        hint.setWordWrap(True)
        lay.addWidget(hint)

        # ---- existing preferences
        lst = QListWidget()
        lst.setMinimumHeight(180)

        def refresh():
            lst.clear()
            store = mstore.get_store("global")
            if not store.exists():
                return
            with store.activate():
                rows = mstore.active_decisions()
            for did, v in rows:
                item = QListWidgetItem(
                    "%s = %s" % (v.get("topic", ""), v.get("value", "")))
                item.setData(Qt.ItemDataRole.UserRole, did)
                item.setToolTip("key: %s" % v.get("topic_key", "-"))
                lst.addItem(item)

        refresh()
        lay.addWidget(lst, 1)

        # ---- add / edit row
        form = QHBoxLayout()
        form.setSpacing(6)
        lbl_name = QLabel("名称")
        lbl_name.setObjectName("mute")
        form.addWidget(lbl_name)
        ed_name = QLineEdit()
        ed_name.setPlaceholderText("如 回答语言")
        form.addWidget(ed_name, 1)
        lbl_val = QLabel("值")
        lbl_val.setObjectName("mute")
        form.addWidget(lbl_val)
        ed_val = QLineEdit()
        ed_val.setPlaceholderText("如 默认中文")
        form.addWidget(ed_val, 2)
        lay.addLayout(form)

        # key is derived from the name so the user never has to know the a.b rule;
        # it still has to pass write_guard, which will complain if it is unusable
        def derive_key(name):
            import re as _re
            base = _re.sub(r"\s+", "", (name or "").strip())
            if not base:
                return ""
            return "user.pref." + base[:24]

        def add():
            name = ed_name.text().strip()
            val = ed_val.text().strip()
            if not name or not val:
                QMessageBox.information(dlg, "提示", "名称和值都要填。")
                return
            key = derive_key(name)
            store = mstore.get_store("global")
            try:
                with store.activate():
                    mstore.write_decision(
                        name, val, topic_key=key,
                        source_type="explicit_user",
                        memory_type=mstore.TYPE_PREFERENCE,
                        evidence="用户手动添加于偏好面板")
            except Exception as e:
                QMessageBox.warning(dlg, "写入失败", repr(e))
                return
            ed_name.clear()
            ed_val.clear()
            refresh()
            self.chat.add("sys", "已添加长期偏好：%s = %s" % (name, val))

        def remove():
            item = lst.currentItem()
            if not item:
                QMessageBox.information(dlg, "提示", "先选一条。")
                return
            text = item.text()
            if QMessageBox.question(
                    dlg, "删除",
                    "删除偏好「%s」？\n（会标记为 reverted，可从历史恢复）" % text,
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.No) != QMessageBox.StandardButton.Yes:
                return
            did = item.data(Qt.ItemDataRole.UserRole)
            store = mstore.get_store("global")
            try:
                with store.activate():
                    mstore.revert_decision(did, "用户在偏好面板删除")
            except Exception as e:
                QMessageBox.warning(dlg, "删除失败", repr(e))
                return
            refresh()
            self.chat.add("sys", "已删除长期偏好：%s" % text)

        row = QHBoxLayout()
        b_add = QPushButton("添加")
        b_add.setObjectName("accent")
        b_add.clicked.connect(add)
        b_del = QPushButton("删除")
        b_del.clicked.connect(remove)
        b_close = QPushButton("关闭")
        b_close.clicked.connect(dlg.reject)
        row.addWidget(b_add)
        row.addWidget(b_del)
        row.addStretch(1)
        row.addWidget(b_close)
        lay.addLayout(row)

        ed_val.returnPressed.connect(add)
        dlg.exec()
        self.set_status("长期偏好已更新")

    def on_doctor(self):
        self.note_activity()
        lines = []
        st = mstore.parse_state()
        lines.append("状态卡：TASK=%s | DONE=%s" % (st["task"][:40], st["done"][:40]))

        ps = model_manager.status()
        lines.append("活动模型：%s" % (ps["active"] or "无"))
        if ps["vram_used_mib"] is not None:
            lines.append("显存：%d / 8188 MiB" % ps["vram_used_mib"])

        import pruner
        s = pruner.stats()
        lines.append("工具输出：%d 个原始文件，%.1f KB"
                     % (s["raw_files"], s["raw_bytes"] / 1024))

        rows = sess_mod.list_sessions(limit=5)
        lines.append("会话：共 %d 个（最近 %d）" % (len(sess_mod.list_sessions(limit=999)), len(rows)))

        ds = mstore.active_decisions()
        lines.append("决策：%d 条生效" % len(ds))

        import write_guard as wg
        lines.append("待审：%d 条" % len(wg.list_reviews()))
        lines.append("工具：%s" % ", ".join(
            x["function"]["name"] for x in __import__("tool_registry").schemas()))

        self.chat.add("sys", "\n".join(lines))
        self.set_status("诊断完成")

    # ------------------------------------------------------------ lists
    def refresh_lists(self):
        self.refresh_sessions()
        self.refresh_memory()

    # characters that fit on one line in a 268 px sidebar at 13 px
    SESSION_LABEL_CHARS = 22

    @staticmethod
    def _elide_px(text, fm, width):
        """Truncate to fit `width` pixels, with a real ellipsis.

        The character-count version overflowed on CJK (wider glyphs) and wasted
        room on a narrow column: the same 30 characters are ~240 px in Chinese
        and ~200 px in English. Binary search on the font metric keeps the row
        exactly inside the viewport without guessing.
        """
        t = (text or "").strip().replace("\n", " ")
        if not t:
            return t
        if fm.horizontalAdvance(t) <= width:
            return t
        ell = "…"
        ell_w = fm.horizontalAdvance(ell)
        lo, hi = 0, len(t)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if fm.horizontalAdvance(t[:mid]) + ell_w <= width:
                lo = mid
            else:
                hi = mid - 1
        return (t[:lo] + ell) if lo > 0 else ell

    def _elide(text, limit):
        """Truncate with a real ellipsis.

        Qt's setTextElideMode would work on a QListView with a delegate, but this
        list holds plain strings, so the cut is done here to keep the row height
        predictable and the archive marker visible.
        """
        t = (text or "").strip().replace("\n", " ")
        if len(t) <= limit:
            return t
        return t[: max(1, limit - 1)] + "…"

    def _on_toggle_archived(self, checked=None):
        """Show or hide archived sessions via the header icon.

        The glyph itself carries the state (filled = showing), so the control
        reads correctly even at 24 px without relying on a background tint.
        """
        on = self.btn_show_archived.isChecked()
        col = theme.qcolor("accent" if on else "text_dim")
        self.btn_show_archived.setIcon(icons.make("trash", col, size=18))
        self.btn_show_archived.setToolTip(
            "隐藏已归档会话" if on else "显示已归档会话")
        self.refresh_sessions()
        self.set_status("已显示归档会话" if on else "已隐藏归档会话")

    def refresh_sessions(self):
        self.session_list.clear()
        show_archived = bool(self.btn_show_archived.isChecked())

        # Filter by the model chosen above the list. Memory is partitioned per
        # model, so a Qwen4 session opened while Bonsai is selected resolves to a
        # memory tree the model cannot see -- the conversation would appear to
        # have lost its decisions and facts.
        #
        # Sessions written before partitioning have no model recorded. They are
        # shown under Bonsai, which was the only model then, rather than being
        # hidden where the user would think they were deleted.
        want = self.combo_model.currentData() if hasattr(self, "combo_model") else None

        def belongs(rec):
            owner = (rec.get("model") or "").strip().lower()
            if not owner:
                return want in (None, "bonsai")
            return want is None or owner == want

        rows = [r for r in sess_mod.list_sessions(limit=100,
                                                  include_archived=show_archived)
                if belongs(r)]
        if not rows:
            hint = "该模型还没有会话"
            it = QListWidgetItem(hint)
            it.setFlags(Qt.ItemFlag.NoItemFlags)
            it.setForeground(QColor(theme.t("text_mute")))
            self.session_list.addItem(it)
            return

        for r in rows:
            # two-line row like DSH: title on top, metadata beneath
            # Elide by available pixels rather than a fixed character count.
            avail = max(120, self.session_list.viewport().width() - 30)
            fm = self.session_list.fontMetrics()
            title = self._elide_px(r["title"], fm, avail)
            if r["archived"]:
                title = "[归档] " + title
            stamp = r["when"][5:]           # drop the year, keep MM-DD HH:MM
            label = "%s\n%s · %d 事件" % (title, stamp, r["events"])
            item = QListWidgetItem(label)
            item.setData(Qt.ItemDataRole.UserRole, r["id"])
            item.setToolTip("%s\n%s · %d 事件\n\n单击打开，右键重命名/归档"
                            % (r["title"], r["when"], r["events"]))
            if r["archived"]:
                item.setForeground(QColor(theme.t("text_mute")))
            self.session_list.addItem(item)

    def refresh_memory(self):
        st = mstore.parse_state()
        self.lbl_state.setText("任务: %s\n完成: %s"
                               % (st["task"][:38] or "空闲", st["done"][:38] or "—"))
        self.decision_list.clear()
        for k, v in mstore.active_decisions():
            item = QListWidgetItem("%s: %s" % (v["topic"], v["value"]))
            item.setToolTip("%s | key=%s" % (k, v.get("topic_key", "-")))
            self.decision_list.addItem(item)

    # ------------------------------------------------------------ session ops
    def on_new_session(self):
        self.note_activity()
        self.session_id = None
        self.lbl_session.setText("新会话")
        self.chat.clear()
        self.chat.add("sys", "已新建会话")

    def on_session_menu(self, pos):
        """Right-click menu for a session row: rename, archive, delete."""
        item = self.session_list.itemAt(pos)
        if not item:
            return
        sid = item.data(Qt.ItemDataRole.UserRole)
        if not sid:
            return
        s = sess_mod.Session(sid)
        archived = s.archived

        menu = QMenu(self)
        act_open = menu.addAction("打开")
        act_rename = menu.addAction("重命名…")
        act_arch = menu.addAction("取消归档" if archived else "归档")
        menu.addSeparator()
        act_del = menu.addAction("删除…")

        chosen = menu.exec(self.session_list.mapToGlobal(pos))
        if chosen is act_open:
            self.on_open_session(item)
        elif chosen is act_rename:
            self.on_rename_session(sid, s.title)
        elif chosen is act_arch:
            s.set_archived(not archived)
            self.refresh_sessions()
            self.set_status("已%s会话" % ("取消归档" if archived else "归档"))
        elif chosen is act_del:
            self.on_delete_session(sid, s.title)

    def on_rename_session(self, sid, current=""):
        text, ok = themed_input(
            self, "重命名会话", "标题（留空则恢复自动标题）：", current)
        if not ok:
            return
        s = sess_mod.Session(sid)
        new_title = s.rename(text)
        self.refresh_sessions()
        self.set_status("已重命名为「%s」" % new_title)

    def on_delete_session(self, sid, title=""):
        r = QMessageBox.question(
            self, "删除会话",
            "确定删除「%s」？\n\n会话日志文件会被移除，无法恢复。" % (title or sid[-13:]),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No)
        if r != QMessageBox.StandardButton.Yes:
            return
        try:
            p = sess_mod.path_for(sid)
            m = sess_mod.meta_for(sid)
            for f in (p, m):
                if os.path.exists(f):
                    os.remove(f)
            if self.session_id == sid:
                self.session_id = None
                self.lbl_session.setText("新会话")
                self.chat.clear()
            self.refresh_sessions()
            self.set_status("已删除会话")
        except Exception as e:
            QMessageBox.warning(self, "删除失败", repr(e))

    def on_open_session(self, item):
        self.note_activity()
        sid = item.data(Qt.ItemDataRole.UserRole)
        if not sid:
            return
        self.session_id = sid
        self.lbl_session.setText(sid[-13:])
        self.chat.clear()
        s = sess_mod.Session(sid)
        for e in s.events:
            k = e.get("kind")
            if k == "user":
                self.chat.add("user", e.get("text", ""))
            elif k == "assistant":
                self.chat.add("agent", e.get("text", ""))
            elif k == "tool":
                # Replay the stored output, not a character count.
                #
                # The event carries result=pruned_text (worker.py writes it next
                # to result_chars). Passing the count here meant reopening a
                # session replaced every tool result with "(47 字符)" and there
                # was nothing left to expand.
                body = e.get("result")
                if not body:
                    body = "(%d 字符%s)" % (e.get("result_chars", 0),
                                            ", 已裁剪" if e.get("pruned") else "")
                self.chat.add_tool(e.get("name", "?"), "", body)
        self.set_status("已打开会话 %s" % sid[-13:])

    # ------------------------------------------------------------ task flow
    def on_send(self):
        self.note_activity()
        task = self.input.text().strip()
        # an image alone is a valid send: its OCR text becomes the prompt
        if not task and not getattr(self, "_attached_text", ""):
            return
        if not task:
            task = "请解释这张图里的文字内容。"
        if self.worker and self.worker.isRunning():
            return

        # fold in any OCR'd image text: the model never sees the image, only
        # what the recogniser extracted from it
        attached = getattr(self, "_attached_text", "") or ""
        if attached:
            task_full = "%s\n\n【图片识别文字】\n%s" % (task, attached)
            label = "%s\n\n[图片] %s（已识别 %d 字）" % (
                task, os.path.basename(self.input.image_path or ""), len(attached))
        else:
            task_full = task
            label = task

        self.input.clear()
        self.on_clear_attachment()
        # Show the user's own text FIRST.
        #
        # The model-availability check below costs ~400 ms on a cold cache (it
        # probes the port and, when something is listening, spawns PowerShell to
        # identify the process). Running it before this line meant the user
        # pressed Enter and then waited, staring at an empty conversation, for a
        # question they had already typed.
        self.chat.add("user", label, animate=True)

        if not model_manager.active_model():
            self.chat.add("err", "还没有加载模型。等加载完成，或在左侧点「切换」。")
            self.set_status("未加载模型")
            return

        self._stream_started = False
        self.set_busy(True)

        self.worker = TaskWorker(task_full, session_id=self.session_id,
                                 cwd=os.getcwd(), max_steps=self._task_steps(),
                                 profile="general")
        # Bind every content signal to the session this task belongs to.
        #
        # Without this, switching sessions mid-task sent the running task's
        # deltas into whichever ChatView was now on screen: start a task in
        # session A, open session B, and A's answer appears in B. The worker kept
        # writing to the shared view because nothing recorded who the output
        # belonged to.
        #
        # Attaching the session id here means the check lives in one place
        # instead of every handler remembering to guard itself.
        self._task_session = self.session_id      # who this output belongs to
        task_session = self.session_id

        def for_this_view(fn):
            """Run fn only while its session is the one on screen."""
            def guarded(*args):
                if self.session_id != task_session:
                    return        # routed elsewhere; the log still has it
                return fn(*args)
            return guarded

        self.worker.status.connect(self.set_status)
        # status is global chrome (bottom bar), not session content
        self.worker.reasoning.connect(for_this_view(self.chat.append_thinking))
        self.worker.reasoning_done.connect(for_this_view(self.chat.end_thinking))
        self.worker.delta.connect(for_this_view(self.on_delta))
        self.worker.thought.connect(for_this_view(self.on_thought))
        self.worker.asked.connect(self.on_worker_ask)
        self.worker.tool_start.connect(
            lambda n, a: self.set_status("调用工具 %s" % n))
        self.worker.tool_done.connect(
            for_this_view(lambda n, r: self.chat.add_tool(n, "", r)))
        # completion always resets chrome, but only paints into its own view
        self.worker.finished_ok.connect(self.on_task_done)
        self.worker.failed.connect(self.on_task_failed)
        # Terminal state is the single authoritative "the task is over" signal.
        # Success and failure each had their own callback, but cancellation only
        # wrote a line to the status bar, so a cancelled task left the input
        # disabled and the busy flag set.
        self.worker.state.connect(self.on_task_state)
        self.worker.start()

    def on_delta(self, piece):
        """A streamed token chunk arrived."""
        if not self._stream_started:
            self._stream_started = True
            self.chat.begin_stream()
        self.chat.append_stream(piece)

    def on_thought(self, text):
        """Full assistant text, arriving after the stream completes.

        The deltas already painted it, so this only closes the block; when
        there was no streaming (tool-call turns have no content) it adds the
        text normally.
        """
        try:
            if self._stream_started:
                self.chat.end_stream()
                self._stream_started = False
            elif text:
                self.chat.add("agent", text)
        except Exception:
            # a rendering failure must not leave the window stuck on "waiting"
            self._stream_started = False

    def on_stop(self):
        if self.worker and self.worker.isRunning():
            self.worker.cancel()
            self.set_status("正在停止…")

    def set_busy(self, busy):
        self.btn_send.setEnabled(not busy)
        self.btn_stop.setEnabled(busy)
        self.input.setEnabled(not busy)

    def set_status(self, text):
        self.status_label.setText(text)

    def on_worker_ask(self, question, options_json, allow_free, request_id):
        """The agent needs an answer. Show a dialog and hand the reply back.

        The worker thread is blocked on an Event while this runs, so every exit
        path -- answering, cancelling, closing the dialog -- must call
        answer_question, or the agent stays stuck until its timeout.
        """
        try:
            options = json.loads(options_json) if options_json else []
        except Exception:
            options = []
        if not isinstance(options, list):
            options = []

        dlg = QDialog(self)
        dlg.setWindowTitle("模型提问")
        dlg.resize(560, 0)
        lay = QVBoxLayout(dlg)
        lay.setContentsMargins(16, 14, 16, 14)
        lay.setSpacing(10)

        q = QLabel(question)
        q.setWordWrap(True)
        q.setObjectName("title")
        lay.addWidget(q)

        chosen = {"value": ""}

        if options:
            hint = QLabel("选择一个，或直接输入：")
            hint.setObjectName("mute")
            lay.addWidget(hint)
            for opt in options[:8]:
                b = QPushButton(str(opt))
                b.setObjectName("optBtn")
                b.setStyleSheet("text-align:left; padding:8px 12px;")
                b.clicked.connect(
                    lambda _=False, v=str(opt): (chosen.__setitem__("value", v),
                                                 dlg.accept()))
                lay.addWidget(b)

        inp = None
        if allow_free or not options:
            inp = ImageLineEdit(lambda: (True, ""))
            inp.setPlaceholderText("输入回答，Enter 提交…")
            inp.returnPressed.connect(lambda: (chosen.__setitem__(
                "value", inp.text().strip()), dlg.accept()))
            lay.addWidget(inp)
            if not options:
                inp.setFocus()

        row = QHBoxLayout()
        row.addStretch(1)
        b_skip = QPushButton("跳过")
        b_skip.clicked.connect(dlg.reject)
        b_ok = QPushButton("提交")
        b_ok.setObjectName("accent")
        def submit():
            if inp is not None and inp.text().strip():
                chosen["value"] = inp.text().strip()
            dlg.accept()
        b_ok.clicked.connect(submit)
        row.addWidget(b_skip)
        row.addWidget(b_ok)
        lay.addLayout(row)

        self.set_status("等待你的回答…")
        ok = dlg.exec() == QDialog.DialogCode.Accepted
        answer = chosen["value"] if ok else ""
        self.chat.add("sys", "【提问】%s\n【回答】%s"
                      % (question, answer or "（跳过）"))
        if self.worker is not None:
            self.worker.answer_question(request_id, answer)
        self.set_status("继续执行…")

    def on_task_done(self, answer):
        # reset interactive state FIRST: if anything below raises, the input must
        # still come back, otherwise the window looks hung while the answer sits
        # in the session log unseen
        self.set_busy(False)
        self._stream_started = False

        # Do NOT render the answer here.
        #
        # on_thought() already added it as the assistant message, so painting it
        # again under a "完成" label showed the same text twice. That is what the
        # duplicate block in the screenshot was: one handler for the streamed
        # reply, another for the completion signal, both carrying the same string.
        #
        # The completion signal keeps its real job -- reset the UI, remember the
        # session id, refresh the side panels -- and stays silent about content.
        self.set_status("完成")
        # Do NOT adopt the finished task's session id here.
        #
        # This used to set self.session_id = worker.session_id, which meant a
        # task finishing while the user was looking at another session silently
        # switched the window back. The task's session is already recorded; the
        # view should stay where the user put it.
        if not self.session_id:
            self.session_id = sess_mod.latest_session()
        if self.session_id:
            self.lbl_session.setText(self.session_id[-13:])
        self.refresh_lists()
        self.update_model_view()

    def on_task_state(self, state):
        """Single exit point for task lifecycle, whatever the outcome."""
        self.set_busy(False)
        self._stream_started = False
        if state == "cancelled":
            self.set_status("已取消")
        elif state == "ok":
            self.set_status("完成")
        elif state == "failed":
            self.set_status("失败")

        # Append the request's measurements to the status line.
        #
        # The review's point was that without these numbers the optimisation
        # direction is guesswork: you cannot tell a slow model from a slow
        # injection. Showing them where the eye already is costs nothing.
        try:
            import perfmon
            rec = getattr(self.worker, "_last_perf", None)
            if rec:
                parts = []
                if rec.get("decode_tok_per_sec"):
                    parts.append("%.1f tok/s" % rec["decode_tok_per_sec"])
                if rec.get("ttft_ms") is not None:
                    parts.append("首字 %.1fs" % (rec["ttft_ms"] / 1000.0))
                if rec.get("memory_tokens"):
                    parts.append("记忆 %d/%d" % (rec["memory_tokens"],
                                                 rec.get("prompt_tokens") or 0))
                if rec.get("retrieval_ms"):
                    parts.append("检索 %.0fms" % rec["retrieval_ms"])
                if parts:
                    self.set_status(self.statusBar().currentMessage().split(" · ")[0]
                                    + " · " + " · ".join(parts))
        except Exception:
            pass

        self.refresh_lists()

    def on_task_failed(self, err):
        """Error path.

        Fold any streamed text BEFORE appending the error. Without this, a turn
        that streamed part of an answer and then failed left that text in
        `_live` -- never folded into `_items`, so it stayed in the plain-text
        <pre> block and its markdown was shown literally (`**bold**` instead of
        bold). The user saw raw asterisks above the error message.
        """
        self.set_busy(False)
        try:
            if getattr(self, "_stream_started", False):
                self.chat.end_stream()
                self._stream_started = False
        except Exception:
            self._stream_started = False
        self.chat.add("err", err)
        self.set_status("失败")

    def showEvent(self, e):
        """Paint the title bar dark once the native window exists.

        DWM reads the attribute when it draws the non-client area, so calling it
        inside __init__ is too early on some builds -- the window must have a
        native handle first.
        """
        super().showEvent(e)
        if self._titlebar_done:
            return
        self._titlebar_done = True

        # window_bg is "transparent" now (the backdrop supplies the surface), so
        # the title bar needs an explicit colour instead of a palette lookup --
        # qcolor("transparent") resolves to black, not to the intended tone.
        cap = QColor(29, 32, 40)
        txt = theme.qcolor("text_hi")

        # No Mica / no translucent client area.
        #
        # Mica follows the SYSTEM theme, not the app palette. This machine runs
        # Windows in light mode (AppsUseLightTheme=1), so enabling the backdrop
        # painted the window white behind a dark-on-dark text theme -- the labels
        # became unreadable. DWMWA_CAPTION_COLOR cannot fix that either: in light
        # mode it is accepted and silently ignored (read returns E_INVALIDARG).
        #
        # So the window keeps its own opaque dark surface. Only the immersive
        # flag is set, which at worst does nothing on a light system.
        darktitle.apply_dark_theme(
            self,
            caption_rgb=(cap.red(), cap.green(), cap.blue()),
            text_rgb=(txt.red(), txt.green(), txt.blue()))

        # Translucency WITHOUT any DWM backdrop.
        #
        # Every system backdrop (Mica, Acrylic) follows the SYSTEM theme, so on a
        # light-mode Windows they paint white behind a dark palette and the text
        # vanishes. The honest options were: opaque, or translucent-but-unblurred.
        # This takes the second -- the window is genuinely see-through, it just
        # does not frost what is behind it.
        self._enable_transparency()

        # staged reveal, once: the window is already on screen at this point, so
        # the animation decorates the arrival rather than delaying it
        if not getattr(self, "_reveal_done", False):
            self._reveal_done = True
            from PySide6.QtCore import QTimer as _QT

            # Start the web engine only now that this window exists. Doing it in
            # __init__ made Qt hide the window and recreate its native handle --
            # the visible symptom was a window flashing up, vanishing, then the
            # real one appearing. Deferred by one turn so the first frame is
            # already painted.
            _QT.singleShot(0, self._start_page_then_reveal)

    def _enable_transparency(self):
        """Make the window see-through with setWindowOpacity().

        Why not WA_TranslucentBackground: that attribute only works on a LAYERED
        window, and Qt does not set WS_EX_LAYERED for a normal top-level widget --
        verified, exstyle stayed 0x100. Without the layer flag the attribute does
        nothing; with the content fully alpha'd out the window can end up
        invisible entirely, which is exactly what happened.

        setWindowOpacity() marks the window layered (verified exstyle became
        0x80100) and keeps it visible, at the cost of being uniform: the whole
        window fades, including the text. 0.85 is the point where the desktop is
        clearly visible through it while #c2cad6 body text still reads.

        Note: no blur. Every system backdrop (Mica, Acrylic) follows the SYSTEM
        theme, so on a light-mode Windows they paint white behind a dark palette.
        """
        # Real background blur, composited inside the window.
        #
        # System backdrops (Mica, Acrylic) all follow the SYSTEM theme, so on a
        # light-mode Windows they paint a light backdrop behind a dark palette.
        # This instead captures what is behind the window and blurs it, so the
        # result is dark and themed regardless of the system setting.
        #
        # The window must be excluded from screen capture first, otherwise the
        # capture would include the window itself and the blur would feed back.
        # True window alpha -- no screen capture, no blur pass, no CPU cost.
        #
        # Two earlier attempts are worth not repeating:
        #   * WA_TranslucentBackground alone does nothing here; Qt leaves
        #     WS_EX_LAYERED unset (verified exstyle stayed 0x100), so the
        #     attribute is inert and a transparent palette makes the window vanish.
        #   * Capturing the desktop and blurring it produced a real frosted effect
        #     but cost 12 ms of GPU->CPU readback per frame; at the 120 ms refresh
        #     that was ~14% of a core just to sit still.
        #
        # SetLayeredWindowAttributes(alpha) does the blending in the compositor,
        # so the cost is zero after the one-time setup.
        # Deferred by one event-loop turn: Qt finishes its own show sequence after
        # showEvent returns and rewrites the window's ex-style, which wiped the
        # layered flag set inline here (verified: inline call left exstyle 0x100,
        # the same call a moment later gave 0x80100).
        def _apply_alpha():
            # No LWA_ALPHA.
            #
            # A layered window loses its dark title bar -- DWM ignores
            # DWMWA_USE_IMMERSIVE_DARK_MODE once WS_EX_LAYERED is set (verified:
            # exstyle 0x80100 gives a light caption, 0x100 keeps it dark). True
            # transparency was tried and rejected: the dark title bar is worth
            # more than the ~2 ms it saved.
            #
            # The frosted look comes entirely from the backdrop widget now, which
            # is composed once a day and cached on disk.
            darktitle.set_dark(self, True)

            # Frosted backdrop drawn inside an opaque window.
            #
            # The blur is built once a day and cached on disk, so startup usually
            # loads a 311 KB PNG instead of running Gaussian on a 2560x1600 image.
            #
            # The snapshot is stored at half resolution: it is already blurred, so
            # the detail lost is detail the blur destroyed anyway. Average
            # per-channel difference vs full resolution measured 0.31/255, while
            # the drag cost drops ~10x.
            #
            # Window-level alpha is deliberately NOT used: it needs a layered
            # window, which cannot keep a dark title bar.
            host = self.centralWidget()
            if host is not None:
                host.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
                host.setAutoFillBackground(False)

                # Prebuilt backdrop: the blur is done once a day and cached on
                # disk, so this usually loads a PNG instead of running Gaussian.
                self._backdrop = glassbackdrop.GlassBackdrop(host, self)
                self._backdrop.setGeometry(host.rect())
                self._backdrop.lower()
                self._backdrop.show()
                self._backdrop.snapshot()

                # react to other windows moving/appearing instead of polling
                self._watcher = glassbackdrop.DesktopWatcher(self._on_desktop_change)
                if not self._watcher.start():
                    self._watcher = None

        self._alpha_timer = QTimer(self)
        self._alpha_timer.setSingleShot(True)
        self._alpha_timer.timeout.connect(_apply_alpha)
        self._alpha_timer.start(50)

    # ---------------------------------------------------------- outline dragging
    #
    # While the mouse holds the title bar, hide the window body and show only a
    # thin outline frame; restore the real window on release.
    #
    # Why bother: the frosted backdrop has to be re-cropped on every move event,
    # and even at 2.7 ms that is visible during a fast drag. Hiding the body
    # removes the work entirely -- Windows' own drag loop moves a 1 px frame, and
    # the expensive surface is not composited at all.
    #
    # WM_ENTERSIZEMOVE / WM_EXITSIZEMOVE bracket exactly that loop, whether the
    # drag came from the system title bar or from startSystemMove().

    def nativeEvent(self, etype, message):
        try:
            from ctypes import wintypes as _wt
            msg = _wt.MSG.from_address(int(message))
            if msg.message == 0x0231:          # WM_ENTERSIZEMOVE
                self.chrome.begin_drag()
            elif msg.message == 0x0232:        # WM_EXITSIZEMOVE
                self.chrome.end_drag()
        except Exception:
            pass
        return super().nativeEvent(etype, message)

    # ---- window fade, used for the drag transition -------------------------
    def moveEvent(self, e):
        """Repaint the backdrop while the window moves.

        Qt does NOT repaint widget contents during a drag -- it blits the existing
        buffer to the new position, which made the backdrop travel with the window.

        Cost, measured on this machine (1980x1255 backdrop over a WebEngine view):
            window move alone              0.5 ms
            + backdrop repaint            12.4 ms
        The 11.9 ms is NOT the drawing: drawPixmap of the same region measures
        0.49 ms. It is the compositor re-blending a translucent surface against
        the WebEngine layer underneath, and it repeats for every move event.

        So the anchor is applied on a throttle rather than on every event: the
        backdrop still tracks the screen, but at ~30 fps instead of once per
        pixel of mouse movement. Below that the window visibly lags the cursor.

        Set BONSAI_BACKDROP_LIVE=0 to skip it entirely (backdrop then moves with
        the window during a drag, and snaps into place when you let go).
        """
        super().moveEvent(e)
        bd = getattr(self, "_backdrop", None)
        if bd is None:
            return

        if os.environ.get("BONSAI_BACKDROP_LIVE", "1") != "0":
            now = time.monotonic()
            if now - self._last_backdrop_paint >= 0.033:   # ~30 fps
                self._last_backdrop_paint = now
                bd.update()
        bd.schedule_snapshot()

    def _on_desktop_change(self):
        """A window moved / appeared / hid / changed focus."""
        if self.chrome.dragging:
            return
        if self.worker and self.worker.isRunning():
            return
        bd = getattr(self, "_backdrop", None)
        if bd is None:
            return
        try:
            bd.maybe_refresh()
        except Exception:
            pass

    def _check_cover(self):
        """Re-capture the backdrop when a window covers or uncovers this one."""
        # skip while dragging: the outline is showing, the surface is not
        if self.chrome.dragging:
            return
        if self.worker and self.worker.isRunning():
            return
        bd = getattr(self, "_backdrop", None)
        if bd is None:
            return
        try:
            bd.maybe_refresh()
        except Exception:
            pass

    def _rebuild_backdrop(self):
        bd = getattr(self, "_backdrop", None)
        if bd is not None:
            bd.snapshot()

    def resizeEvent(self, e):
        super().resizeEvent(e)
        bd = getattr(self, "_backdrop", None)
        if bd is not None:
            host = self.centralWidget()
            if host is not None:
                bd.setGeometry(host.rect())
                bd.lower()
            # recomposing costs ~90 ms; debounce so a drag does not rebuild
            # the pixmap dozens of times
            self._resize_debounce.start(150)

    def closeEvent(self, e):
        self._closing = True
        if self._snap_timer:
            self._snap_timer.stop()
        if getattr(self, "_watcher", None) is not None:
            self._watcher.stop()
            self._watcher = None
        # Ask everything to stop, then wait only for the threads whose work
        # actually matters.
        #
        # The snapshot worker was the reason closing felt like ~1 s. It runs
        # model_manager.status(), which on this machine costs 1.7 s by itself:
        # find_listener_pid spawns PowerShell (1.2 s) and port_up waits out a
        # connection timeout (0.4 s) when no model is loaded. None of that is
        # cancellable -- it is a blocking subprocess -- so waiting for it just
        # stalls the window for a query nobody will read.
        #
        # The task worker and background worker DO get waited on: they may be
        # mid-write to the session or memory files, and dropping them on exit is
        # how you get a half-written JSON.
        for th in (self.worker, self.bg):
            if th and th.isRunning():
                if hasattr(th, "cancel"):
                    th.cancel()
                th.wait(3000)

        snap = self._snap_worker
        if snap and snap.isRunning():
            # give it a short grace period in case it is nearly done, then let
            # the process exit take it down -- it holds no user data
            snap.wait(150)

        super().closeEvent(e)


def main():
    QApplication.setHighDpiScaleFactorRoundingPolicy(
        Qt.HighDpiScaleFactorRoundingPolicy.PassThrough)
    app = QApplication(sys.argv)
    app.setApplicationName("Bonsai")
    app.setStyleSheet(theme.qss())

    w = HarnessWindow(probe_resident_model=True)
    w.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
