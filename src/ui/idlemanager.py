# idlemanager.py - automatic model unload after inactivity
#
# Extracted from HarnessWindow. The policy is small but the guards are subtle and
# were worth separating from the window:
#
#   * a running task always counts as activity -- unloading mid-generation would
#     kill the answer being produced
#   * the model must actually be resident, otherwise there is nothing to free and
#     the check would fire every tick
#   * one attempt per idle period: after unloading the timestamp is reset so the
#     same idle stretch cannot loop back into another unload
#
# 8 GB of VRAM is the reason this exists at all: Bonsai 27B holds ~7.5 GB, so
# leaving it loaded while the machine is idle blocks anything else the user wants
# to do with the GPU.
import os
import time

from PySide6.QtCore import QTimer


class IdleManager:
    """Watches for inactivity and asks the app to unload the model.

    The window supplies three callables rather than the manager reaching into the
    main class:
        is_busy()     -> bool     any worker running
        on_unload()   -> None     perform the unload
        notify(msg)   -> None     tell the user (status bar + transcript)
    """

    DEFAULT_SECONDS = 300          # 5 minutes

    def __init__(self, window, is_busy, on_unload, notify,
                 check_interval_ms=15_000, seconds=None):
        self._is_busy = is_busy
        self._on_unload = on_unload
        self._notify = notify
        self._seconds = self.DEFAULT_SECONDS if seconds is None else seconds

        self._last_activity = time.monotonic()

        # A coarse tick is enough: the decision is "has it been quiet for minutes",
        # not "how many seconds exactly". 15 s keeps the timer cost negligible while
        # still reacting within a quarter of the threshold granularity.
        self._timer = QTimer(window)
        self._timer.setInterval(check_interval_ms)
        self._timer.timeout.connect(self.check)

    # ---------------------------------------------------------------- control
    def start(self):
        self._timer.start()

    def stop(self):
        self._timer.stop()

    def note_activity(self):
        """Mark the user as present. Called from every interaction entry point."""
        self._last_activity = time.monotonic()

    @property
    def seconds(self):
        """Effective threshold, honouring the environment override."""
        try:
            return int(os.environ.get("BONSAI_IDLE_UNLOAD", self._seconds))
        except (TypeError, ValueError):
            return self._seconds

    @property
    def idle_for(self):
        return time.monotonic() - self._last_activity

    # ------------------------------------------------------------------ check
    def check(self):
        """Called on every tick; unloads the model when the rules allow."""
        limit = self.seconds
        if limit <= 0:
            return False                # disabled

        # work in progress is activity
        if self._is_busy():
            self._last_activity = time.monotonic()
            return False

        # Activity from ANOTHER process counts too.
        #
        # The GUI and control_api are separate processes, so a task driven over
        # HTTP is invisible to the GUI's activity clock. Measured: the first API
        # task succeeded, the second failed with ConnectionRefusedError because
        # the idle manager had unloaded the model in between.
        #
        # The API writes a heartbeat file while a job is running; this checks its
        # mtime. Cheap: one stat() per tick, and the tick is 15 s.
        try:
            import activity as _activity
            if _activity.active_now():
                self._last_activity = time.monotonic()
                return False
        except Exception:
            pass

        if (time.monotonic() - self._last_activity) < limit:
            return False

        # Import here so this module stays importable without the model layer.
        import model_manager

        # Read the cache first (it is free), but never conclude "nothing to do"
        # from a cache that has not been filled: that would leave a model holding
        # VRAM indefinitely while the UI claims auto-unload is active. Refresh and
        # re-read when the cache looks empty.
        snap = model_manager.status_snapshot()
        if not snap or not (snap.get("models") or []):
            try:
                model_manager.publish_snapshot()
                snap = model_manager.status_snapshot()
            except Exception:
                pass
        resident = [m for m in (snap.get("models") or []) if m.get("running")]
        if not resident:
            # nothing to free; push the deadline out so we do not re-check every tick
            self._last_activity = time.monotonic()
            return False

        # status() rows use "label"; "name" never existed, so the message used
        # to read "正在卸载 ?" -- confusing when two models share a port and the
        # user needs to know which one is going away
        names = ", ".join(m.get("label") or m.get("key") or "?" for m in resident)
        minutes = limit // 60
        # reset first: the unload is asynchronous, and a second tick arriving
        # before it finishes would otherwise fire the notification twice
        self._last_activity = time.monotonic()
        self._notify(
            "空闲 %d 分钟，正在卸载 %s" % (minutes, names),
            "空闲 %d 分钟，已自动卸载模型 %s 以释放显存。"
            "下次发消息需要重新加载（约 10-20 秒）。" % (minutes, names),
        )
        self._on_unload()
        return True
