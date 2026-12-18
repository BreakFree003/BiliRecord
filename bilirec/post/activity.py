"""正在跑的后处理任务登记：复播时据此中止旧稿后处理。"""

import threading
import time
from dataclasses import dataclass, field


class CancelToken:
    """自己的取消事件 + 父级取消事件（扫描器停止）任一置位就算取消。"""

    def __init__(self, parent=None):
        self._own = threading.Event()
        self._parent = parent

    def set(self):
        self._own.set()

    def is_set(self):
        return self._own.is_set() or (
            self._parent is not None and self._parent.is_set()
        )

    def wait(self, timeout=None):
        deadline = None if timeout is None else time.monotonic() + timeout
        while not self.is_set():
            if deadline is not None and time.monotonic() >= deadline:
                return False
            step = 0.1 if deadline is None else min(0.1, max(0.0, deadline - time.monotonic()))
            time.sleep(step)
        return True


@dataclass
class PostActivity:
    room: str
    video: str
    cancel: object
    done: threading.Event = field(default_factory=threading.Event)
    killer: object = None


_LOCK = threading.Lock()
_ACTIVE = []


def register(room, video, cancel):
    activity = PostActivity(str(room), str(video), cancel)
    with _LOCK:
        _ACTIVE.append(activity)
    return activity


def unregister(activity):
    activity.done.set()
    with _LOCK:
        _ACTIVE[:] = [item for item in _ACTIVE if item is not activity]


def active(room=None):
    with _LOCK:
        items = list(_ACTIVE)
    if room is None:
        return items
    return [item for item in items if item.room == str(room)]


def set_killer(activity, killer):
    activity.killer = killer


def abort(items):
    for item in items:
        item.cancel.set()
        killer = getattr(item, "killer", None)
        if callable(killer):
            try:
                killer()
            except Exception:
                pass


def wait(items, timeout):
    deadline = time.monotonic() + max(0.0, timeout)
    for item in items:
        remaining = max(0.0, deadline - time.monotonic())
        if not item.done.wait(remaining):
            return False
    return True
