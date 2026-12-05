# windowchrome.py - drag behaviour and window appearance
#
# Extracted from HarnessWindow, which had grown to 2020 lines and 57 methods with
# layout, signal wiring, Win32 interaction and idle detection all in one class.
# This is the lowest-risk slice: it touches only the window itself and a handful
# of flags, never the chat view, the workers or the memory store.
#
# What it owns:
#   * the fade animation used during a drag (setWindowOpacity + a manual timer)
#   * enter/exit drag handling, driven by WM_ENTERSIZEMOVE / WM_EXITSIZEMOVE
#
# Why the fade is window-level and not widget-level: fading only the backdrop left
# the panels and the transcript fully visible, so nothing appeared to change.
# setWindowOpacity requires a layered window and sets WS_EX_LAYERED itself; the
# cost is the dark title bar, which was already accepted (see
# translucent-backdrop.md -- the two are mutually exclusive).
#
# Why a QTimer instead of QPropertyAnimation: measured, QVariantAnimation emitted
# a single valueChanged at the end and skipped every intermediate frame, so the
# fade jumped instead of animating. The timer below interpolates by hand.
import time

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication, QWidget


class WindowChrome:
    """Drag-time appearance for one window.

    The window is NOT hidden and NOT resized during a drag. Both alternatives were
    tried and rejected:
      * hide() -- loses the mouse, the drag loop dies immediately
      * resize to a small frame -- changes the drop point, and the user ends up
        hunting for where the window went

    Keeping the geometry and only changing what gets painted gives the intended
    look without either problem. Measured cost per move event: cropped backdrop
    4.2 ms, flat fill 0.6 ms.
    """

    # how opaque the window stays while dragging. 0.0 makes it vanish entirely and
    # the user loses the boundary; 0.5 keeps the form readable while the desktop
    # still shows through.
    DRAG_OPACITY = 0.50

    # enables the fade-on-drag behaviour
    OUTLINE_DRAG = True

    def __init__(self, window, backdrop_getter=None):
        """
        window           the QMainWindow this chrome belongs to
        backdrop_getter  callable returning the backdrop widget, or None
        """
        self.win = window
        self._backdrop_getter = backdrop_getter or (lambda: None)

        self._wfade_timer = QTimer(window)
        self._wfade_timer.setInterval(16)      # ~60 Hz
        self._wfade_timer.timeout.connect(self._step_fade)
        self._wfade_from = 1.0
        self._wfade_to = 1.0
        self._wfade_t0 = 0.0
        self._wfade_ms = 160

        self._outline_active = False
        self._hidden_for_drag = []

    # ------------------------------------------------------------------ state
    @property
    def dragging(self):
        return self._outline_active

    def backdrop(self):
        return self._backdrop_getter()

    # ------------------------------------------------------------------- fade
    def fade(self, to_alpha, ms=160):
        """Animate the whole window's opacity."""
        self._wfade_timer.stop()
        self._wfade_from = float(self.win.windowOpacity())
        self._wfade_to = float(to_alpha)
        self._wfade_t0 = time.monotonic()
        self._wfade_ms = max(1, int(ms))
        self._wfade_timer.start()

    def _step_fade(self):
        elapsed = (time.monotonic() - self._wfade_t0) * 1000.0
        t = min(1.0, elapsed / self._wfade_ms)
        eased = 1.0 - pow(1.0 - t, 3)          # ease-out cubic
        v = self._wfade_from + (self._wfade_to - self._wfade_from) * eased
        self.win.setWindowOpacity(max(0.0, min(1.0, v)))
        if t >= 1.0:
            self._wfade_timer.stop()
            self.win.setWindowOpacity(self._wfade_to)

    def stop(self):
        self._wfade_timer.stop()

    # ------------------------------------------------------------------- drag
    def begin_drag(self):
        """Fade the form away so the desktop underneath reads as the reference.

        No mask and no outline ring: this is a native-framed window, so a mask ring
        composites on top of the DWM border and produced a ~3 px near-opaque black
        frame (measured alpha 214) rather than a soft outline. There is no room for
        a gradient in a 3 px ring anyway, and the pointer is a better position
        indicator than a rectangle nobody can see behind it.
        """
        if not self.OUTLINE_DRAG or self._outline_active:
            return
        self._outline_active = True

        self.fade(self.DRAG_OPACITY, ms=120)

        bd = self.backdrop()
        if bd is not None:
            # the whole window fades, so the backdrop needs no separate mode
            bd.set_outline(False, animate=False)

        # Hide the heavy children: panels and the web view would each re-composite
        # per move event.
        #
        # Collect FIRST, then hide. Hiding while iterating made parent visibility
        # change mid-loop: once a splitter or panel is hidden its children report
        # isVisible() == False, so they were skipped. Measured: iterating and
        # hiding gave 1 widget, collecting first gives 30. The old code had the
        # same flaw; it went unnoticed because hiding the parent is enough to make
        # the children invisible, but the bookkeeping was wrong and children were
        # left out of _hidden_for_drag.
        cw = self.win.centralWidget()
        if cw is not None:
            targets = [ch for ch in cw.findChildren(QWidget)
                       if ch is not bd and ch.isVisible()]
            for ch in targets:
                self._hidden_for_drag.append(ch)
                ch.hide()

    def end_drag(self):
        """Restore the full surface at the position the drag ended."""
        if not self._outline_active:
            return
        self._outline_active = False

        # Order matters: restore CONTENT first, then fade the window in.
        #
        # Starting the fade before showing the children made the window brighten
        # while still empty -- the user saw a blank rectangle fade up and only then
        # the panels appear. Painting everything back at the low opacity and then
        # raising the window alpha means the reveal is of the real interface.
        bd = self.backdrop()
        cw = self.win.centralWidget()
        if bd is not None and cw is not None:
            bd.set_outline(False)
            bd.setGeometry(cw.rect())

        for ch in self._hidden_for_drag:
            try:
                ch.show()
            except Exception:
                pass
        self._hidden_for_drag = []

        # let Qt lay everything out at the low opacity before starting the ramp,
        # otherwise the first faded frame is still blank
        if cw is not None:
            cw.update()
        QApplication.processEvents()

        self.fade(1.0, ms=200)

    # ----------------------------------------------------------- win32 events
    def handle_native_event(self, etype, message):
        """Call from QMainWindow.nativeEvent.

        Returns True when the message was handled.

        WM_ENTERSIZEMOVE / WM_EXITSIZEMOVE are the only reliable signals for "the
        user grabbed the title bar"; there is no Qt-level equivalent for a
        system-initiated move.
        """
        try:
            from ctypes import wintypes
            msg = wintypes.MSG.from_address(int(message))
            if msg.message == 0x0231:            # WM_ENTERSIZEMOVE
                self.begin_drag()
                return False                      # let Qt handle it too
            if msg.message == 0x0232:            # WM_EXITSIZEMOVE
                self.end_drag()
                return False
        except Exception:
            pass
        return False
