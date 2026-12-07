"""加一个跨进程的「有人在用」信号。

问题：GUI 的空闲管理器会在 300 秒无操作后卸载模型。DSH 通过 control_api
跑任务时，GUI 看不到这个活动，模型会在任务中途被卸掉 —— 实测就是这样：
第一个任务成功，第二个任务 ConnectionRefusedError。

两个进程，不能直接调对方的方法。用一个心跳文件：API 在任务期间每 30 秒
更新一次 mtime，GUI 在判断空闲时看一眼这个文件是不是也旧了。

心跳文件放在 data/ 下，与其他运行时数据在一起。
"""
import os
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
HEARTBEAT = os.path.join(ROOT, "data", "activity.beat")

# 心跳超过这个秒数就认为「没人用」
STALE_SECONDS = 90


def touch():
    """Mark activity. Called by the API while a job is running."""
    try:
        d = os.path.dirname(HEARTBEAT)
        if d and not os.path.isdir(d):
            os.makedirs(d, exist_ok=True)
        with open(HEARTBEAT, "w", encoding="utf-8") as f:
            f.write(str(time.time()))
        return True
    except Exception:
        return False


def age():
    """Seconds since the last heartbeat, or None if there was never one."""
    try:
        return time.time() - os.path.getmtime(HEARTBEAT)
    except Exception:
        return None


def active_now():
    """True when something outside this process is working.

    Only the mtime matters; the content is a timestamp for humans reading the file.
    """
    a = age()
    return a is not None and a < STALE_SECONDS


def clear():
    try:
        os.remove(HEARTBEAT)
    except Exception:
        pass


if __name__ == "__main__":
    print("path:", HEARTBEAT)
    print("touch:", touch())
    print("age: %.1f s" % age())
    print("active_now:", active_now())
    print("stale threshold: %d s" % STALE_SECONDS)
