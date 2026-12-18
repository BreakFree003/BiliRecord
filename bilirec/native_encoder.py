"""原生 H.264/AAC 编码进程的 Python 侧封装。

Python 仍然负责 FLV 解封装、时间轴、弹幕和录制；这里只把压缩包和弹幕补丁送进
VideoToolbox/Metal 进程，再把 FLV 字节流交回现有的录制泵。
"""

import os
import queue
import struct
import subprocess
import threading
import time
from pathlib import Path

CMD_CONFIG = 1
CMD_VIDEO = 2
CMD_AUDIO = 3
CMD_PATCH = 4
CMD_QUIT = 6
CMD_DANMAKU = 7
CMD_CARD = 8
CMD_PATCH_UV = 9
CMD_RECONFIG = 10

BINARY = Path(__file__).resolve().parent.parent / "native" / "flv_probe" / "zc_pipe"

# 写管道的手笔：磁盘慢、GPU 慢都会让 zc_pipe 暂时不读 stdin，这是正常的背压，
# 不能一满就判死。真正要防的是「它永远不读」——那时候源线程会卡死在 write 里，
# worker 线程一直 alive，daemon 只认 is_alive，永远不重拉，这一路就此停录。
# 判据是两条同时成立：命令队列持续满 WRITE_STALL_SECONDS，且 stdout 这么久没吐出
# 任何字节。只有一条成立时更可能是单边慢，继续等。
WRITE_QUEUE_MAX = 64
WRITE_STALL_SECONDS = 10.0
WRITE_PUT_TIMEOUT = 1.0

# close() 的硬预算分解，最坏路径总和就是总上界：排空队列 2s、等 QUIT 退出 3s、
# terminate 后 2s、kill 后 1s。每段都只是等待上限，正常收尾会立刻返回。
CLOSE_WRITER_JOIN_SECONDS = 2.0
CLOSE_QUIT_WAIT_SECONDS = 3.0
CLOSE_TERMINATE_WAIT_SECONDS = 2.0
CLOSE_KILL_WAIT_SECONDS = 1.0

_WRITER_STOP = object()


class NativeEncoder:
    def __init__(self, width, height, fps=30, bitrate=4_950_000):
        self.width = width
        self.height = height
        self.fps = fps
        self.bitrate = bitrate
        self.proc = None
        self.stdout = None
        self.exit_code = None
        self.dead = threading.Event()
        self.blocked = threading.Event()
        self._stderr = []
        self._closed = False
        self._queue = queue.Queue(maxsize=WRITE_QUEUE_MAX)
        self._writer = None
        self._stderr_thread = None
        self._last_out_at = time.monotonic()
        self._stall_since = None

    def start(self, pacing=False):
        if not BINARY.is_file():
            raise FileNotFoundError(f"原生编码器不存在：{BINARY}")
        env = dict(os.environ)
        if pacing:
            env["BILIREC_NATIVE_PACING"] = "1"
        else:
            env.pop("BILIREC_NATIVE_PACING", None)
        self.proc = subprocess.Popen(
            [str(BINARY)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, bufsize=0, env=env,
        )
        self.stdout = self.proc.stdout
        self._last_out_at = time.monotonic()
        self._writer = threading.Thread(target=self._writer_loop, name="native-writer",
                                        daemon=True)
        self._writer.start()
        self._stderr_thread = threading.Thread(
            target=self._drain_stderr, name="native-stderr", daemon=True)
        self._stderr_thread.start()

    def note_output(self, _size=0):
        """泵线程每读到一段 stdout 就报一声：写管道判定卡死要看它最近有没有吐字节。"""
        self._last_out_at = time.monotonic()

    def _writer_loop(self):
        while True:
            data = self._queue.get()
            try:
                quit_after = data is _WRITER_STOP
                self.proc.stdin.write(bytes((CMD_QUIT,)) if quit_after else data)
                self.proc.stdin.flush()
                if quit_after:
                    return
            except (BrokenPipeError, OSError, ValueError):
                self.dead.set()
                return
            finally:
                self._queue.task_done()

    def _drain_stderr(self):
        try:
            for line in self.proc.stderr:
                self._stderr.append(line.decode("utf-8", "replace").rstrip())
                del self._stderr[:-40]
        except (OSError, ValueError):
            pass

    def stderr_text(self):
        return "\n".join(self._stderr)

    def _write(self, data):
        """把一条命令排进写线程的队列；真的卡死时返回 False 让上层收掉这一场。

        不在调用线程里直接 write：那样 zc_pipe 不读 stdin 时源线程永远出不来，
        stop() 也解不开，整个 worker 变成僵尸。队列满只说明慢，继续等；队列满
        且 stdout 也长时间没动静，才判定它死了。
        """
        if self._closed or self.dead.is_set():
            return False
        while not self._closed:
            if self.dead.is_set():
                return False
            try:
                self._queue.put(data, timeout=WRITE_PUT_TIMEOUT)
                self._stall_since = None
                return True
            except queue.Full:
                now = time.monotonic()
                if self._stall_since is None:
                    self._stall_since = now
                if (now - self._stall_since >= WRITE_STALL_SECONDS
                        and now - self._last_out_at >= WRITE_STALL_SECONDS):
                    self.dead.set()
                    return False
        return False

    def configure(self, video_extradata, audio_extradata, width=None, height=None,
                  fps=None, bitrate=None, source_fps=30):
        w = width or self.width
        h = height or self.height
        f = fps or self.fps
        b = bitrate or self.bitrate
        vex = bytes(video_extradata or b"")
        aex = bytes(audio_extradata or b"")
        head = struct.pack("<IIIIIII", w, h, f, b, len(vex), len(aex), int(source_fps))
        return self._write(bytes((CMD_CONFIG,)) + head + vex + aex)

    def reconfigure(self, video_extradata, width, height):
        """源分辨率/SPS 变了：只换解码器，输出画布和编码器不动。

        输出仍按最初 CONFIG 的尺寸写同一路 FLV；原生进程把新尺寸的帧缩放到
        画布。这样换分辨率不用另起文件。
        """
        vex = bytes(video_extradata or b"")
        head = struct.pack("<III", int(width), int(height), len(vex))
        return self._write(bytes((CMD_RECONFIG,)) + head + vex)

    def write_video(self, data, pts_ms, key):
        body = bytes(data)
        return self._write(bytes((CMD_VIDEO,)) + struct.pack("<qII", int(pts_ms), len(body), 1 if key else 0) + body)

    def write_audio(self, data, pts_ms):
        body = bytes(data)
        return self._write(bytes((CMD_AUDIO,)) + struct.pack("<qI", int(pts_ms), len(body)) + body)

    def patch(self, patch_id, y, a):
        h, w = y.shape
        return self._write(bytes((CMD_PATCH,)) + struct.pack("<III", patch_id, w, h)
                           + y.tobytes() + a.tobytes())

    def patch_uv(self, patch_id, uv):
        h, w = uv.shape[:2]
        return self._write(bytes((CMD_PATCH_UV,)) + struct.pack("<III", patch_id, w, h)
                           + uv.tobytes())

    def card(self, patch_id, x, y, expires_ms):
        return self._write(bytes((CMD_CARD,)) + struct.pack(
            "<Iiiq", int(patch_id), int(x), int(y), int(expires_ms)))

    def drop_card(self, patch_id):
        return self._write(bytes((CMD_CARD,)) + struct.pack(
            "<Iiiq", int(patch_id), 0, 0, 0))

    def danmaku(self, patch_id, y, mode, width, speed, life_ms):
        return self._write(bytes((CMD_DANMAKU,)) + struct.pack(
            "<IiiIII", int(patch_id), int(y), int(mode), int(width),
            int(speed), int(life_ms)))

    def close(self):
        if self._closed:
            return
        self._closed = True
        if self.proc is None:
            return
        writer_done = self._drain_writer()
        self.exit_code = self._reap(writer_done)
        if self._stderr_thread is not None:
            self._stderr_thread.join(timeout=2.0)

    def _drain_writer(self):
        if self._writer is None:
            return True
        deadline = time.monotonic() + CLOSE_WRITER_JOIN_SECONDS
        try:
            self._queue.put(_WRITER_STOP, timeout=CLOSE_WRITER_JOIN_SECONDS)
        except queue.Full:
            pass
        self._writer.join(timeout=max(0.0, deadline - time.monotonic()))
        return not self._writer.is_alive()

    def _reap(self, writer_done):
        if writer_done:
            self._close_stdin()
            code = self._wait_process(CLOSE_QUIT_WAIT_SECONDS)
            if code is not None:
                return code
        self.dead.set()
        self._signal_process("terminate")
        code = self._wait_process(CLOSE_TERMINATE_WAIT_SECONDS)
        if code is not None:
            return code
        self._signal_process("kill")
        code = self._wait_process(CLOSE_KILL_WAIT_SECONDS)
        return code if code is not None else self.proc.returncode

    def _close_stdin(self):
        try:
            self.proc.stdin.close()
        except (OSError, ValueError, AttributeError):
            pass

    def _wait_process(self, timeout):
        try:
            return self.proc.wait(timeout=timeout)
        except (subprocess.TimeoutExpired, OSError, ValueError):
            return None

    def _signal_process(self, name):
        try:
            getattr(self.proc, name)()
        except (OSError, AttributeError):
            pass
