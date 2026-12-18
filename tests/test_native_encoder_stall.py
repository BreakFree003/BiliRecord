"""写管道：慢不是死，永远不读才要收场。"""

import threading
import time

from bilirec import native_encoder as ne


class FakeProc:
    def __init__(self, block=False):
        self.writes = []
        self.block = block
        self.release = threading.Event()
        self.stdin = self
        self.stdout = None
        self.stderr = None

    def write(self, data):
        if self.block:
            self.release.wait(5)
        self.writes.append(bytes(data))
        return len(data)

    def flush(self):
        pass

    def close(self):
        pass

    def wait(self, timeout=None):
        return 0

    def terminate(self):
        pass

    def kill(self):
        pass


def _encoder(monkeypatch, size=2, stall=0.2, put=0.05):
    monkeypatch.setattr(ne, "WRITE_QUEUE_MAX", size)
    monkeypatch.setattr(ne, "WRITE_STALL_SECONDS", stall)
    monkeypatch.setattr(ne, "WRITE_PUT_TIMEOUT", put)
    enc = ne.NativeEncoder(320, 240)
    enc.proc = FakeProc()
    return enc


def test_stalled_writer_is_detected(monkeypatch):
    """队列满、stdout 又一直不吐字节：这就是真卡死，要返回 False 让上层收场。"""
    enc = _encoder(monkeypatch)
    results = [enc._write(b"x") for _ in range(6)]
    assert results == [True, True, False, False, False, False], results
    assert enc.dead.is_set()


def test_slow_writer_with_output_is_not_killed(monkeypatch):
    """GPU 慢但还在出帧：只是背压，不能判死。"""
    enc = _encoder(monkeypatch, stall=0.3, put=0.05)
    stop = threading.Event()

    def heartbeat():
        while not stop.is_set():
            enc.note_output(1)
            time.sleep(0.02)

    threading.Thread(target=heartbeat, daemon=True).start()
    done = []

    def attempt():
        done.append(enc._write(b"x" * 8))

    t = threading.Thread(target=attempt, daemon=True)
    t.start()
    time.sleep(0.6)          # 已经超过 stall 窗口
    stop.set()
    enc._queue.get_nowait()  # 腾个位置，让那次写终于能进去
    t.join(2)
    assert done == [True], f"还在出帧的编码器被当成卡死了：{done}"
    assert not enc.dead.is_set()
