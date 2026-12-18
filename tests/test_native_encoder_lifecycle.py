"""编码器生命周期：收尾有界、QUIT 只走写线程、启动失败安全、退出码可读。"""

import subprocess
import threading
import time

import pytest

from bilirec import native_encoder as ne

QUIT = bytes((ne.CMD_QUIT,))


class RecordingStdin:
    """记录每次写来自哪个线程、是否与另一次写重叠；可按命令永久阻塞。"""

    def __init__(self, block_on_quit=False, write_delay=0.0):
        self.block_on_quit = block_on_quit
        self.write_delay = write_delay
        self.writes = []
        self.writer_threads = []
        self.overlaps = []
        self.release = threading.Event()
        self.closed = False
        self._active = 0
        self._lock = threading.Lock()

    def write(self, data):
        data = bytes(data)
        with self._lock:
            self._active += 1
            if self._active > 1:
                self.overlaps.append(threading.current_thread().name)
        try:
            self.writer_threads.append(threading.current_thread())
            if self.write_delay:
                time.sleep(self.write_delay)
            if self.block_on_quit and data == QUIT:
                self.release.wait(10)
            self.writes.append(data)
        finally:
            with self._lock:
                self._active -= 1
        return len(data)

    def flush(self):
        pass

    def close(self):
        self.closed = True


class RecordingProc:
    def __init__(self, stdin=None, exit_code=0, stubborn=False):
        self.stdin = stdin if stdin is not None else RecordingStdin()
        self.stdout = None
        self.stderr = None
        self.returncode = None
        self.exit_code = exit_code
        self.stubborn = stubborn
        self.terminated = False
        self.killed = False
        self.calls = []

    def wait(self, timeout=None):
        self.calls.append(("wait", timeout))
        if self.killed:
            self.returncode = -9
            return -9
        if self.stubborn:
            raise subprocess.TimeoutExpired("zc_pipe", timeout)
        self.returncode = self.exit_code
        return self.exit_code

    def terminate(self):
        self.calls.append(("terminate", None))
        self.terminated = True

    def kill(self):
        self.calls.append(("kill", None))
        self.killed = True


def _running_encoder(proc):
    enc = ne.NativeEncoder(320, 240)
    enc.proc = proc
    enc._writer = threading.Thread(target=enc._writer_loop, name="native-writer",
                                   daemon=True)
    enc._writer.start()
    return enc


def _budget(monkeypatch, drain=0.2, quit_wait=0.05, term=0.05, kill=0.05):
    monkeypatch.setattr(ne, "CLOSE_WRITER_JOIN_SECONDS", drain, raising=False)
    monkeypatch.setattr(ne, "CLOSE_QUIT_WAIT_SECONDS", quit_wait, raising=False)
    monkeypatch.setattr(ne, "CLOSE_TERMINATE_WAIT_SECONDS", term, raising=False)
    monkeypatch.setattr(ne, "CLOSE_KILL_WAIT_SECONDS", kill, raising=False)
    return drain + quit_wait + term + kill


def test_close_returns_when_stdin_permanently_blocks(monkeypatch):
    """stdin 永不接受 QUIT：close 必须在预算内返回，terminate→kill 有序，dead 置位。"""
    budget = _budget(monkeypatch)
    proc = RecordingProc(stdin=RecordingStdin(block_on_quit=True), stubborn=True)
    enc = _running_encoder(proc)
    assert enc._write(b"frame")

    started = time.monotonic()
    closer = threading.Thread(target=enc.close, daemon=True)
    closer.start()
    try:
        closer.join(budget + 3.0)
    finally:
        proc.stdin.release.set()
    elapsed = time.monotonic() - started

    assert not closer.is_alive(), f"close() 在 {elapsed:.1f}s 后仍阻塞"
    assert elapsed <= budget + 0.5, f"close() 用了 {elapsed:.2f}s，超过预算 {budget:.2f}s"
    signals = [name for name, _ in proc.calls if name in ("terminate", "kill")]
    assert signals == ["terminate", "kill"], f"收尾信号顺序不对：{proc.calls}"
    assert enc.dead.is_set()
    assert enc.exit_code == -9


def test_quit_is_written_by_writer_thread_without_overlap():
    """QUIT 只能由写线程按 FIFO 发出，且任何两次写不得重叠。"""
    stdin = RecordingStdin(write_delay=0.005)
    proc = RecordingProc(stdin=stdin)
    enc = _running_encoder(proc)
    writer = enc._writer
    for i in range(4):
        assert enc._write(bytes([i]))

    enc.close()

    assert stdin.writes == [bytes([i]) for i in range(4)] + [QUIT], stdin.writes
    assert stdin.writer_threads[-1] is writer, "QUIT 不是写线程发出的"
    assert all(t is writer for t in stdin.writer_threads), stdin.writer_threads
    assert stdin.overlaps == [], f"写管道出现并发写：{stdin.overlaps}"
    assert stdin.closed


def test_start_failure_leaves_close_safe(tmp_path, monkeypatch):
    """zc_pipe 缺失导致 start 抛错后，close 必须安全返回且不掩盖原异常。"""
    monkeypatch.setattr(ne, "BINARY", tmp_path / "missing" / "zc_pipe")
    enc = ne.NativeEncoder(320, 240)

    with pytest.raises(FileNotFoundError):
        enc.start()
    enc.close()

    assert enc.exit_code is None


def test_exit_code_is_readable_after_close():
    proc = RecordingProc(exit_code=3)
    enc = _running_encoder(proc)

    enc.close()

    assert enc.exit_code == 3
    assert enc.exit_code == 3
    assert proc.killed is False
