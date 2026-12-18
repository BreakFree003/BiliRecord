import http.server
import json
import os
import queue
import socketserver
import sys
import threading
import time
import urllib.parse

from .flv import (
    INIT_LEN,
    PREV_TAG_SIZE_LEN,
    TAG_AUDIO,
    TAG_HEADER_LEN,
    TAG_SCRIPT,
    TAG_VIDEO,
)
from .log import log

STATIC = os.path.join(os.path.dirname(__file__), "static")


class _HTTPServer(http.server.ThreadingHTTPServer):
    def server_bind(self):
        socketserver.TCPServer.server_bind(self)
        self.server_name = "localhost"
        self.server_port = self.server_address[1]

    def handle_error(self, request, client_address):
        # socketserver 默认会把整段 traceback 打到 stderr。客户端断开/写头失败
        # 不是服务端故障，这里统一记一行；方法名是 socketserver 的钩子，别删。
        exc = sys.exc_info()[1]
        log(f"http: 请求处理出错 {type(exc).__name__}: {exc}", "ERR")


class FLVSource:
    def __init__(self):
        self._lock = threading.Lock()
        self._ready = threading.Event()
        self._clients = []
        self._header = b""
        self._meta = bytearray()
        self._vcfg = b""
        self._acfg = b""
        self._first_key = b""
        self._gop = bytearray()
        self._buf = bytearray()
        self._header_done = False
        self._init = b""
        self.resyncs = 0
        self.config_updates = 0
        self.bytes_in = 0
        self.tags_in = 0
        self.dropped_clients = 0

    def feed(self, data):
        with self._lock:
            self.bytes_in += len(data)
            self._buf += data
            while self._parse():
                pass

    def _parse(self):
        if not self._header_done:
            if len(self._buf) < INIT_LEN:
                return False
            self._header = bytes(self._buf[:INIT_LEN])
            del self._buf[:INIT_LEN]
            self._header_done = True
            return True
        if len(self._buf) < TAG_HEADER_LEN:
            return False
        kind = self._buf[0] & 0x1F
        size = int.from_bytes(self._buf[1:4], "big")
        if kind not in (TAG_AUDIO, TAG_VIDEO, TAG_SCRIPT) or size > 8 * 1024 * 1024:
            # 数据错位（比如 ffmpeg 重启后接进来半个流）：丢掉缓冲重新找 FLV 头。
            self._header_done = False
            self._buf = bytearray()
            self.resyncs += 1
            return False
        total = TAG_HEADER_LEN + size + PREV_TAG_SIZE_LEN
        if len(self._buf) < total:
            return False
        tag = bytes(self._buf[:total])
        del self._buf[:total]
        self._on_tag(tag)
        return True

    def _on_tag(self, tag):
        self.tags_in += 1
        kind = tag[0]
        is_video = kind == 9 and len(tag) > 12
        is_audio = kind == 8 and len(tag) > 12
        keyframe = is_video and (tag[11] >> 4) == 1 and tag[12] == 1

        if kind == 18 and not self._first_key:
            self._meta = bytearray(tag)
        cfg = (is_video or is_audio) and len(tag) > 12 and tag[12] == 0
        changed = False
        if is_video and cfg and tag != self._vcfg:
            changed = bool(self._vcfg)
            self._vcfg = tag
        elif is_audio and cfg and tag != self._acfg:
            changed = bool(self._acfg)
            self._acfg = tag

        if cfg and self._first_key:
            # 音频配置有可能比首个关键帧晚到，到了要补进 init segment；
            # 已经发过 init 的客户端手里的那段已经不对，踢掉让它重连。
            self._rebuild_init()
            if changed:
                self.config_updates += 1
            for q in list(self._clients):
                try:
                    q.put_nowait(None)
                except queue.Full:
                    pass
            self._clients = []

        if keyframe:
            if not self._first_key:
                self._first_key = tag
                self._rebuild_init()
                self._ready.set()
            self._gop = bytearray(tag)
        elif self._first_key:
            self._gop += tag

        if not self._first_key:
            return
        for q in list(self._clients):
            try:
                q.put_nowait(tag)
            except queue.Full:
                self._clients.remove(q)
                self.dropped_clients += 1
                # 已经判定放弃这个慢订阅者：倒掉它积压的旧块，再塞 None 唤醒
                # handler 立即关流。队列满时直接 put_nowait(None) 必然再 Full，
                # handler 要等排空 2048 条后才空等 30s 超时。
                while True:
                    try:
                        q.get_nowait()
                    except queue.Empty:
                        break
                try:
                    q.put_nowait(None)
                except queue.Full:
                    pass

    def _rebuild_init(self):
        # 只发配置，不带首帧：新客户端从最近的 GOP（关键帧）开始解，
        # 否则会先收到时间戳很旧的帧，再跳到当前，中间空一大段。
        self._init = self._header + bytes(self._meta) + self._vcfg + self._acfg

    def subscribe(self, timeout=20.0):
        if not self._ready.is_set() and self.bytes_in == 0:
            # 还没开播/还没出流：立刻 503，别把 handler 线程挂 20 秒
            return None
        if not self._ready.wait(timeout):
            return None
        with self._lock:
            q = queue.Queue(maxsize=2048)
            q.put(self._init)
            if self._gop:
                q.put(bytes(self._gop))
            self._clients.append(q)
            return q

    def unsubscribe(self, q):
        with self._lock:
            if q in self._clients:
                self._clients.remove(q)

    @property
    def clients(self):
        with self._lock:
            return len(self._clients)


class FLVServer:
    def __init__(self, source, port, room=None, host="127.0.0.1", status=None):
        self.status = status
        self.source = source
        self.port = port
        self.room = str(room or "")
        self.host = host
        self._httpd = None
        self._thread = None

    def start(self):
        source = self.source
        room = self.room
        status_fn = self.status

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt, *args):
                pass

            def do_GET(self):
                # 前端会用 ?t=... 之类防缓存参数；路由按 path 匹配，query 忽略
                route = urllib.parse.urlsplit(self.path).path
                if route in ("/", "/index.html"):
                    self._page()
                elif route == "/flv.min.js":
                    self._static("flv.min.js", "application/javascript; charset=utf-8")
                elif route.startswith("/live/") and route.endswith(".flv"):
                    self._serve()
                elif route == "/status":
                    info = {
                        "clients": source.clients,
                        "bytes": source.bytes_in,
                        "tags": source.tags_in,
                        "dropped_clients": source.dropped_clients,
                        "resyncs": source.resyncs,
                        "config_updates": source.config_updates,
                    }
                    if status_fn is not None:
                        try:
                            info.update(status_fn())
                        except Exception as e:
                            info["status_error"] = type(e).__name__
                    body = json.dumps(info).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                else:
                    self.send_error(404)

            def _page(self):
                with open(os.path.join(STATIC, "player.html"), "rb") as fh:
                    body = fh.read().replace(b"__ROOM__", room.encode())
                self._send(body, "text/html; charset=utf-8")

            def _static(self, name, content_type):
                with open(os.path.join(STATIC, name), "rb") as fh:
                    body = fh.read()
                self._send(body, content_type)

            def _send(self, body, content_type):
                self.send_response(200)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)

            def _serve(self):
                q = source.subscribe()
                if q is None:
                    self.send_error(503, "stream not ready")
                    return
                started = time.monotonic()
                log(f"client: 已连接（{source.clients} 个客户端）")
                try:
                    # 写响应头就放在 try 里：客户端连上即 RST 时 send_response/
                    # end_headers 会抛 BrokenPipe/Reset，要把订阅一起退掉。
                    self.send_response(200)
                    self.send_header("Content-Type", "video/x-flv")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.close_connection = True
                    try:
                        self.connection.settimeout(20)
                    except OSError:
                        pass
                    while True:
                        try:
                            data = q.get(timeout=30)
                        except queue.Empty:
                            break
                        if data is None:
                            break
                        self.wfile.write(data)
                        self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, TimeoutError, OSError):
                    pass
                finally:
                    source.unsubscribe(q)
                    log(f"client: 已断开，看了 {time.monotonic() - started:.0f}s"
                        f"（剩 {source.clients} 个）")

        self._httpd = _HTTPServer(
            (self.host, self.port), Handler
        )
        self._httpd.daemon_threads = True
        self._thread = threading.Thread(
            target=self._httpd.serve_forever, name="flvserver", daemon=True
        )
        self._thread.start()

    def stop(self):
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None
