"""录制登记簿：开一段、封一段都记一行，崩溃后按记录恢复。

为什么需要它：只看文件名和目录扫不出「哪些段还欠一次封口」。段名虽然
自带房间和时间戳，但**没有记录说明这一段是谁开的、收没收尾**——进程崩在「文件已
创建、还没封口」之间时，磁盘上只有一个 `.part`，扫描只能靠猜。

设计要点：

- 追加写、一行一个事件，不重写整个文件。崩在写一行的中间最多损坏最后一行，
  读的时候丢掉那一行就行（这是**预期内**的情况，不是异常）。
- 事件只有三种：`open`（开了一场）、`seal`（封口成最终名）、`abort`（这一场
  没有产物，作废）。一场直播只写一个终结事件，`open` 之后必须有 `seal` 或 `abort`。
  `open` 记录 B 站 `live_time`，worker/daemon 重启时据此续写同一场。
- 恢复只看 `open` 没有对应终结事件的（崩在录制中）；剩下的一律靠扫目录兜底 ——
  登记簿丢了也只是退化成今天的行为，不会丢录像。
- 多房间共用一个文件，靠 `O_APPEND` + 进程内锁保证行不交错。
"""

import fcntl
import json
import os
import threading
import time
from typing import NamedTuple

INDEX_NAME = "index.jsonl"

EV_OPEN = "open"
EV_SEAL = "seal"
EV_ABORT = "abort"

_LOCK = threading.Lock()


def index_path(record_dir):
    return os.path.join(record_dir, INDEX_NAME)


def read_events(record_dir):
    """读全部事件；末尾写坏的那一行直接丢（崩溃时的正常现象）。

    中间行写坏也不抛：一条事件坏了只影响它自己，整体仍然可用。
    返回的每一项都带 `ev` 字段，非法行被跳过。
    """
    path = index_path(record_dir)
    events = []
    try:
        # `errors="replace"` 是必须的：事件里带中文 remark，磁盘满时的短写会截在
        # UTF-8 字符中间，默认的严格解码会抛 UnicodeDecodeError —— 而这条路径在
        # 每场开录和 daemon 启动时都会走，抛出去就是 daemon 起不来。
        with open(path, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    item = json.loads(line)
                except ValueError:
                    # 崩在写一行的中间：这一行不完整，丢掉
                    continue
                if isinstance(item, dict) and isinstance(item.get("ev"), str):
                    events.append(item)
    except (OSError, ValueError):
        # 读不了就当作没有登记簿：恢复会退回扫目录，不该让 daemon 直接起不来
        return events
    return events


def _append(record_dir, event):
    """追加一条事件。失败只记不抛：登记簿坏了不该让录制停下来。"""
    path = index_path(record_dir)
    line = json.dumps(event, ensure_ascii=False) + "\n"
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with _LOCK:
            # O_APPEND 让「定位到末尾 + 写入」成为一次原子操作；再加 flock 防止
            # 多进程同写时，一边失败回滚截断把另一边刚追加的完整事件一起截掉。
            data = line.encode("utf-8")
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
                start = os.fstat(fd).st_size
                try:
                    # 单次 write 可能短写（磁盘满时尤其），短写会留下半行。写完
                    # 为止；写不完就整条放弃并回滚到写前偏移——半行留着会污染
                    # 下一行，让下一条完整事件也解析失败被吞掉。
                    written = 0
                    while written < len(data):
                        n = os.write(fd, data[written:])
                        if n <= 0:
                            raise OSError("写入返回 0")
                        written += n
                    os.fsync(fd)
                except OSError:
                    try:
                        os.ftruncate(fd, start)
                        os.fsync(fd)
                    except OSError:
                        pass
                    raise
            finally:
                os.close(fd)
    except OSError:
        return False
    return True


def record_open(record_dir, room, remark, part, at=None, live_time=None,
                continuation=False):
    event = {
        "ev": EV_OPEN, "room": str(room), "remark": str(remark),
        "part": os.path.basename(part), "dir": os.path.dirname(part),
        "at": time.time() if at is None else at,
    }
    if isinstance(live_time, int) and not isinstance(live_time, bool) and live_time > 0:
        event["live_time"] = live_time
    if continuation:
        event["continuation"] = True
    return _append(record_dir, event)


def record_seal(record_dir, room, remark, part, final, at=None, broken=False):
    """封口成最终名；`broken=True` 表示这是「写坏了、改名留档」，不是可用的段。"""
    event = {
        "ev": EV_SEAL, "room": str(room), "remark": str(remark),
        "part": os.path.basename(part), "final": os.path.basename(final),
        "dir": os.path.dirname(final),
        "at": time.time() if at is None else at,
    }
    if broken:
        event["broken"] = True
    return _append(record_dir, event)


def record_abort(record_dir, room, remark, part, reason="", at=None):
    """这一场没有产出可用文件（0 包、启动失败、手动取消）：记一条终结事件。

    原来没产出文件的场次只写 `open`，孤儿事件会一直挂着，每次启动都被当成
    「还没封口」重新扫一遍，越积越多。
    """
    event = {
        "ev": EV_ABORT, "room": str(room), "remark": str(remark),
        "part": os.path.basename(part), "dir": os.path.dirname(part),
        "at": time.time() if at is None else at,
    }
    if reason:
        event["reason"] = str(reason)
    return _append(record_dir, event)


class Reconcile(NamedTuple):
    """事件流折叠出来的账：谁还欠封口。"""

    unsealed: list


class OpenSession(NamedTuple):
    """一场还没封口的录制：路径和开播标识。"""

    room: str
    remark: str
    dir: str
    part: str
    at: float
    live_time: int | None
    continuation: bool = False

    @property
    def path(self):
        return os.path.join(self.dir, self.part)

    @property
    def out(self):
        return self.path[:-len(".part")] if self.path.endswith(".part") else self.path


def _iter_folded(events):
    opened = {}
    for item in events:
        ev = item.get("ev")
        if ev == EV_OPEN:
            part = item.get("part")
            if part:
                opened[part] = (item.get("room", ""), item.get("remark", ""),
                                item.get("dir", ""), item)
        elif ev in (EV_SEAL, EV_ABORT):
            part = item.get("part")
            if part:
                opened.pop(part, None)
    return opened


def open_session(record_dir, room, remark=None):
    """这个房间当前欠封口的场次；同房间异常出现多条时取最晚开的那条。

    给了 remark 就同时按 (room, remark) 认领：room_id 被复用或 remark 改了以后，
    新主播不能接管旧主播还没封口的 .part。
    """
    entries = []
    for item_room, item_remark, directory, item in _iter_folded(
            read_events(record_dir)).values():
        if str(item_room) != str(room):
            continue
        if remark is not None and str(item_remark) != str(remark):
            continue
        live_time = item.get("live_time")
        if not isinstance(live_time, int) or isinstance(live_time, bool) or live_time <= 0:
            live_time = None
        try:
            at = float(item.get("at") or 0.0)
        except (TypeError, ValueError):
            at = 0.0
        part = item.get("part")
        if not part:
            continue
        entries.append(OpenSession(str(item_room), str(item_remark),
                                   str(directory), str(part), at, live_time,
                                   continuation=bool(item.get("continuation"))))
    if not entries:
        return None
    return max(entries, key=lambda e: (e.at, e.part))


def reconcile(events) -> Reconcile:
    """把事件流折叠成「谁还欠封口」。每项是 (room, remark, dir, 文件名)。"""
    opened = _iter_folded(events)
    unsealed = [(room, remark, d, name)
                for name, (room, remark, d, _item) in opened.items()]
    return Reconcile(unsealed)
