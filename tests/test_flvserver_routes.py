"""预览服务 HTTP 路由与直播流转发。

覆盖页面/静态脚本/状态接口、query 路由、404 与非 GET 拒绝、`/live/<room>.flv` 的
init+GOP+实时 tag 分块转发、晚到音频配置与配置变更踢客户端、客户端断开
清理、背压丢弃慢订阅者并尽快关流、暂停超时关闭、handler 异常单行日志。
全部走回环端口或直接驱动 FLVSource / 假队列，不接真实直播，也不等真实
30s 超时。
"""

import http.client
import json
import queue
import socket
import socketserver
import struct
import threading
import time
from pathlib import Path

import pytest

from _shared import wait_until
from bilirec import flvserver
from bilirec.flvserver import STATIC, FLVServer, FLVSource

FLV_HEADER = b"FLV\x01\x05\x00\x00\x00\x09" + b"\x00\x00\x00\x00"
VIDEO_CFG = b"\x17\x00" + b"vcfg"
VIDEO_CFG2 = b"\x17\x00" + b"vcfg2"
AUDIO_CFG = b"\xaf\x00" + b"acfg"
KEYFRAME = b"\x17\x01" + b"key"
INTER = b"\x27\x01" + b"inter"


def _tag(kind, body, ts=0):
    head = (
        bytes([kind])
        + len(body).to_bytes(3, "big")
        + (ts & 0xFFFFFF).to_bytes(3, "big")
        + bytes([(ts >> 24) & 0xFF])
        + b"\x00\x00\x00"
    )
    tag = head + body
    return tag + len(tag).to_bytes(4, "big")


def _video(body, ts=0):
    return _tag(9, body, ts)


def _audio(body, ts=0):
    return _tag(8, body, ts)


def _script(body, ts=0):
    return _tag(18, body, ts)


@pytest.fixture
def serve(monkeypatch):
    monkeypatch.setattr(flvserver, "log", lambda message, level="INFO": None)
    httpd_cls = getattr(flvserver, "_HTTPServer", None)
    if httpd_cls is not None:
        monkeypatch.setattr(
            httpd_cls,
            "serve_forever",
            lambda self, poll_interval=0.01: socketserver.BaseServer.serve_forever(
                self, poll_interval
            ),
        )
    servers = []

    def start(source, **kwargs):
        server = FLVServer(source, 0, room=10001, **kwargs)
        server.start()
        servers.append(server)
        return server, server._httpd.server_port

    yield start
    for server in servers:
        server.stop()


def _request(port, path, method="GET"):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
    try:
        conn.request(method, path)
        resp = conn.getresponse()
        headers = {k.lower(): v for k, v in resp.getheaders()}
        return resp.status, headers, resp.read()
    finally:
        conn.close()


def _open_stream(port, path):
    sock = socket.create_connection(("127.0.0.1", port), timeout=3)
    sock.sendall(f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n".encode())
    return sock


def _read_response_head(sock):
    buf = b""
    while b"\r\n\r\n" not in buf:
        chunk = sock.recv(4096)
        assert chunk, "连接在响应头之前关闭"
        buf += chunk
    head, _, rest = buf.partition(b"\r\n\r\n")
    lines = head.decode("latin-1").split("\r\n")
    headers = {}
    for line in lines[1:]:
        key, _, value = line.partition(": ")
        headers[key.lower()] = value
    return lines[0], headers, rest


def _read_exact(sock, buf, size):
    while len(buf) < size:
        chunk = sock.recv(65536)
        assert chunk, f"期望 {size} 字节，只收到 {len(buf)}"
        buf += chunk
    return buf[:size], buf[size:]


def _read_to_eof(sock):
    buf = b""
    while True:
        chunk = sock.recv(65536)
        if not chunk:
            return buf
        buf += chunk


def _reset_close(sock):
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
    sock.close()


class _ProbeSource:
    def __init__(self):
        self.clients = 0
        self.subscribed = 0
        self.unsubscribed = []

    def subscribe(self, timeout=20.0):
        self.subscribed += 1
        return None

    def unsubscribe(self, q):
        self.unsubscribed.append(q)


class _FakeQueue:
    def __init__(self, items=(), empty=False):
        self.items = list(items)
        self.empty = empty
        self.timeouts = []

    def get(self, timeout=None):
        self.timeouts.append(timeout)
        if self.empty or not self.items:
            raise queue.Empty
        return self.items.pop(0)


class _FakeSource:
    def __init__(self, q):
        self.q = q
        self.clients = 0
        self.subscribed = 0
        self.unsubscribed = []

    def subscribe(self, timeout=20.0):
        self.subscribed += 1
        return self.q

    def unsubscribe(self, q):
        self.unsubscribed.append(q)


class _BlockingSubscribeSource:
    """让 handler 停在 subscribe 里，够测试在响应头发出前 RST 断开。"""

    def __init__(self, inner):
        self.inner = inner
        self.entered = threading.Event()
        self.release = threading.Event()
        self.returned = threading.Event()

    @property
    def clients(self):
        return self.inner.clients

    def subscribe(self, timeout=20.0):
        self.entered.set()
        assert self.release.wait(2.0)
        q = self.inner.subscribe(timeout=timeout)
        self.returned.set()
        return q

    def unsubscribe(self, q):
        self.inner.unsubscribe(q)


def test_page_static_status_and_missing_routes(serve):
    source = FLVSource()
    _, port = serve(source, status=lambda: {"room": 10001, "native": True})

    status, headers, page = _request(port, "/")
    assert status == 200
    assert headers["content-type"] == "text/html; charset=utf-8"
    assert headers["cache-control"] == "no-store"
    assert headers["content-length"] == str(len(page))
    assert b'var room = "10001"' in page
    assert b"/flv.min.js" in page

    status, _, index_page = _request(port, "/index.html")
    assert status == 200
    assert index_page == page

    script = (Path(STATIC) / "flv.min.js").read_bytes()
    status, headers, body = _request(port, "/flv.min.js")
    assert status == 200
    assert headers["content-type"] == "application/javascript; charset=utf-8"
    assert body == script

    vcfg = _video(VIDEO_CFG)
    key = _video(KEYFRAME, ts=0)
    source.feed(FLV_HEADER + vcfg + key)
    status, headers, body = _request(port, "/status")
    assert status == 200
    assert headers["content-type"] == "application/json"
    info = json.loads(body)
    assert info["clients"] == 0
    assert info["bytes"] == len(FLV_HEADER) + len(vcfg) + len(key)
    assert info["tags"] == 2
    assert info["dropped_clients"] == 0
    assert info["resyncs"] == 0
    assert info["config_updates"] == 0
    assert info["room"] == 10001
    assert info["native"] is True

    for path in ("/nope", "/live/10001.mp4", "/live/10001.flv/extra", "/live/"):
        status, _, _ = _request(port, path)
        assert status == 404, path


def test_query_strings_are_ignored_for_all_routes(serve):
    source = FLVSource()
    _, port = serve(source, status=lambda: {"room": 10001})

    status, _, page = _request(port, "/")
    assert status == 200
    for path in ("/?t=123", "/index.html?t=123"):
        status, _, body = _request(port, path)
        assert status == 200, path
        assert body == page

    status, headers, body = _request(port, "/status?ts=1")
    assert status == 200
    assert headers["content-type"] == "application/json"
    assert json.loads(body)["room"] == 10001

    script = (Path(STATIC) / "flv.min.js").read_bytes()
    status, headers, body = _request(port, "/flv.min.js?v=1")
    assert status == 200
    assert headers["content-type"] == "application/javascript; charset=utf-8"
    assert body == script

    status, _, body = _request(port, "/live/10001.flv?t=1")
    assert status == 503
    assert b"stream not ready" in body

    status, _, _ = _request(port, "/nope?x=1")
    assert status == 404

    vcfg = _video(VIDEO_CFG)
    key = _video(KEYFRAME, ts=0)
    source.feed(FLV_HEADER + vcfg + key)
    sock = _open_stream(port, "/live/10001.flv?t=2")
    try:
        first_line, headers, rest = _read_response_head(sock)
        assert first_line.startswith("HTTP/1.1 200")
        assert headers["content-type"] == "video/x-flv"
        init = FLV_HEADER + vcfg
        body, rest = _read_exact(sock, rest, len(init) + len(key))
        assert body == init + key
    finally:
        sock.close()


def test_status_callback_failure_and_empty_stream_returns_503(serve):
    def boom():
        raise RuntimeError("status backend down")

    _, port = serve(FLVSource(), status=boom)

    status, _, body = _request(port, "/status")
    assert status == 200
    info = json.loads(body)
    assert info["status_error"] == "RuntimeError"
    assert info["clients"] == 0

    started = time.monotonic()
    status, _, body = _request(port, "/live/10001.flv")
    assert status == 503
    assert b"stream not ready" in body
    assert time.monotonic() - started < 2.0


def test_handler_errors_log_one_line_instead_of_traceback(serve, monkeypatch, capsys):
    records = []
    monkeypatch.setattr(
        flvserver,
        "log",
        lambda message, level="INFO": records.append((message, level)),
    )
    _, port = serve(FLVSource())

    sock = socket.create_connection(("127.0.0.1", port), timeout=3)
    sock.sendall(b"GET / HTTP/1.1\r\nHost: 127.0.0.1\r\n")
    _reset_close(sock)

    assert wait_until(
        lambda: any(message.startswith("http:") for message, _ in records), timeout=2.0
    ), records
    http_records = [
        (message, level) for message, level in records if message.startswith("http:")
    ]
    assert len(http_records) == 1
    message, level = http_records[0]
    assert message.startswith("http: 请求处理出错 ")
    assert "ConnectionResetError" in message or "BrokenPipeError" in message
    assert level == "ERR"

    out, err = capsys.readouterr()
    assert "Traceback" not in out
    assert "Traceback" not in err


@pytest.mark.parametrize("method", ["POST", "PUT", "DELETE"])
def test_non_get_methods_are_rejected_without_subscribing(serve, method):
    source = _ProbeSource()
    _, port = serve(source)

    status, _, _ = _request(port, "/live/10001.flv", method=method)
    assert status in (405, 501)
    assert source.subscribed == 0


def test_live_stream_forwards_init_gop_and_live_tags(serve):
    source = FLVSource()
    _, port = serve(source)
    meta_tag = _script(b"\x02\x00\x0aonMetaData")
    vcfg = _video(VIDEO_CFG)
    key1 = _video(KEYFRAME, ts=0)
    frame1 = _video(INTER, ts=40)
    source.feed(FLV_HEADER + meta_tag + vcfg + key1 + frame1)

    init = FLV_HEADER + meta_tag + vcfg
    sock = _open_stream(port, "/live/10001.flv")
    try:
        first_line, headers, rest = _read_response_head(sock)
        assert first_line.startswith("HTTP/1.1 200")
        assert headers["content-type"] == "video/x-flv"
        assert headers["connection"] == "close"
        assert "content-length" not in headers

        body, rest = _read_exact(sock, rest, len(init) + len(key1) + len(frame1))
        assert body == init + key1 + frame1
        assert rest == b""
        assert wait_until(lambda: source.clients == 1, timeout=1.0)

        status, _, status_body = _request(port, "/status")
        assert status == 200
        assert json.loads(status_body)["clients"] == 1

        live = _video(INTER, ts=80)
        source.feed(live)
        body, rest = _read_exact(sock, rest, len(live))
        assert body == live
        assert rest == b""

        key2 = _video(KEYFRAME, ts=1000)
        frame2 = _video(INTER, ts=1040)
        source.feed(key2 + frame2)
        body, rest = _read_exact(sock, rest, len(key2) + len(frame2))
        assert body == key2 + frame2
        assert rest == b""

        late = _open_stream(port, "/live/10001.flv")
        try:
            _, _, late_rest = _read_response_head(late)
            body, late_rest = _read_exact(
                late, late_rest, len(init) + len(key2) + len(frame2)
            )
            assert body == init + key2 + frame2
            assert late_rest == b""
        finally:
            late.close()
    finally:
        sock.close()


def test_late_audio_config_and_changed_config_kick_connected_clients(serve):
    source = FLVSource()
    _, port = serve(source)
    vcfg = _video(VIDEO_CFG)
    key1 = _video(KEYFRAME, ts=0)
    source.feed(FLV_HEADER + vcfg + key1)

    sock = _open_stream(port, "/live/10001.flv")
    _, _, rest = _read_response_head(sock)
    init1 = FLV_HEADER + vcfg
    body, rest = _read_exact(sock, rest, len(init1) + len(key1))
    assert body == init1 + key1
    assert rest == b""
    assert source.clients == 1

    acfg = _audio(AUDIO_CFG)
    source.feed(acfg)
    assert _read_to_eof(sock) == b""
    sock.close()
    assert wait_until(lambda: source.clients == 0, timeout=1.0)
    assert source.config_updates == 0

    key2 = _video(KEYFRAME, ts=1000)
    source.feed(key2)
    sock2 = _open_stream(port, "/live/10001.flv")
    _, _, rest2 = _read_response_head(sock2)
    init2 = FLV_HEADER + vcfg + acfg
    body, rest2 = _read_exact(sock2, rest2, len(init2) + len(key2))
    assert body == init2 + key2
    assert rest2 == b""

    vcfg2 = _video(VIDEO_CFG2)
    source.feed(vcfg2)
    assert _read_to_eof(sock2) == b""
    sock2.close()
    assert wait_until(lambda: source.clients == 0, timeout=1.0)
    assert source.config_updates == 1


def test_disconnect_unsubscribes_without_counting_as_backpressure_drop(serve):
    source = FLVSource()
    _, port = serve(source)
    vcfg = _video(VIDEO_CFG)
    key = _video(KEYFRAME, ts=0)
    source.feed(FLV_HEADER + vcfg + key)

    sock = _open_stream(port, "/live/10001.flv")
    _, _, rest = _read_response_head(sock)
    init = FLV_HEADER + vcfg
    body, rest = _read_exact(sock, rest, len(init) + len(key))
    assert body == init + key
    assert rest == b""
    assert source.clients == 1

    _reset_close(sock)
    for i in range(20):
        source.feed(_video(INTER, ts=40 + i))
        if wait_until(lambda: source.clients == 0, timeout=0.1):
            break
    assert source.clients == 0
    assert source.dropped_clients == 0

    source.feed(_video(INTER, ts=500))
    assert source.clients == 0
    assert source.dropped_clients == 0


def test_early_disconnect_before_headers_unsubscribes_without_traceback(serve, capsys):
    inner = FLVSource()
    inner.feed(FLV_HEADER)
    source = _BlockingSubscribeSource(inner)
    _, port = serve(source)

    sock = _open_stream(port, "/live/10001.flv")
    try:
        assert source.entered.wait(1.0)
    finally:
        _reset_close(sock)

    inner.feed(_video(KEYFRAME, ts=0))
    source.release.set()
    assert source.returned.wait(1.0)
    assert wait_until(lambda: inner.clients == 0, timeout=1.0)
    assert inner.dropped_clients == 0

    out, err = capsys.readouterr()
    assert "Traceback" not in out
    assert "Traceback" not in err


def test_kick_signal_and_idle_timeout_close_stream_and_unsubscribe(serve):
    kicked_q = _FakeQueue(items=[b"init", None, b"after-kick"])
    kicked = _FakeSource(kicked_q)
    _, port = serve(kicked)

    status, headers, body = _request(port, "/live/10001.flv")
    assert status == 200
    assert headers["content-type"] == "video/x-flv"
    assert body == b"init"
    assert kicked.unsubscribed == [kicked_q]
    assert len(kicked_q.timeouts) == 2
    assert all(0 < timeout <= 60 for timeout in kicked_q.timeouts)

    stalled_q = _FakeQueue(empty=True)
    stalled = _FakeSource(stalled_q)
    _, port2 = serve(stalled)

    status, headers, body = _request(port2, "/live/10001.flv")
    assert status == 200
    assert headers["content-type"] == "video/x-flv"
    assert body == b""
    assert stalled.unsubscribed == [stalled_q]
    assert len(stalled_q.timeouts) == 1
    assert 0 < stalled_q.timeouts[0] <= 60


def test_slow_subscriber_is_dropped_when_queue_fills():
    source = FLVSource()
    vcfg = _video(VIDEO_CFG)
    key = _video(KEYFRAME, ts=0)
    source.feed(FLV_HEADER + vcfg + key)

    q = source.subscribe(timeout=0.1)
    assert q is not None
    assert source.clients == 1
    assert q.get_nowait() == FLV_HEADER + vcfg
    assert q.get_nowait() == key

    capacity = q.maxsize - q.qsize()
    assert capacity > 0
    tags = [_video(INTER, ts=40 + i) for i in range(capacity)]
    source.feed(b"".join(tags))
    assert source.clients == 1
    assert source.dropped_clients == 0

    extra = _video(INTER, ts=9999)
    source.feed(extra)
    assert source.clients == 0
    assert source.dropped_clients == 1

    assert q.get_nowait() is None
    with pytest.raises(queue.Empty):
        q.get_nowait()

    source.feed(_video(INTER, ts=10000))
    assert source.dropped_clients == 1


def test_backpressure_drop_closes_real_connection_promptly(serve):
    source = FLVSource()
    _, port = serve(source)
    vcfg = _video(VIDEO_CFG)
    key = _video(KEYFRAME, ts=0)
    source.feed(FLV_HEADER + vcfg + key)

    sock = _open_stream(port, "/live/10001.flv")
    try:
        _, _, rest = _read_response_head(sock)
        init = FLV_HEADER + vcfg
        body, rest = _read_exact(sock, rest, len(init) + len(key))
        assert body == init + key
        assert rest == b""
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)

        frame = b"\x27\x01" + b"x" * 4094
        fed = 0
        deadline = time.monotonic() + 3.0
        while source.dropped_clients == 0 and time.monotonic() < deadline:
            source.feed(
                b"".join(_tag(9, frame, ts=40 + i) for i in range(fed, fed + 64))
            )
            fed += 64
        assert source.dropped_clients == 1
        assert source.clients == 0

        sock.settimeout(1.5)
        while sock.recv(65536):
            pass
    finally:
        sock.close()


def test_subscribe_fast_fails_when_no_bytes_and_times_out_before_first_keyframe():
    source = FLVSource()
    started = time.monotonic()
    assert source.subscribe(timeout=5.0) is None
    assert time.monotonic() - started < 0.5

    vcfg = _video(VIDEO_CFG)
    source.feed(FLV_HEADER + vcfg)
    started = time.monotonic()
    assert source.subscribe(timeout=0.05) is None
    elapsed = time.monotonic() - started
    assert 0.03 <= elapsed < 2.0
    assert source.clients == 0

    key = _video(KEYFRAME, ts=0)
    source.feed(key)
    q = source.subscribe(timeout=0.05)
    assert q is not None
    assert source.clients == 1
    assert q.get_nowait() == FLV_HEADER + vcfg
    assert q.get_nowait() == key
    source.unsubscribe(q)
    assert source.clients == 0
